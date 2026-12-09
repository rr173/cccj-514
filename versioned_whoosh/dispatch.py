"""Editing-rights dispatch (shift handover) on top of the versioned library.

The :class:`DispatchMixin` in this module extends
:class:`versioned_whoosh.library.Library` with two ideas:

* **Dispatch**: a supervisor hands a set of existing manuals over to a
  named crew.  The call returns a :class:`Credential` that the crew later
  presents together with a request number to submit body updates.  Every
  dispatch of a manual creates a brand-new credential id, so re-dispatching
  the same manual -- even to the same crew -- invalidates the previous
  dispatch for that manual.

* **Credentialed submission**: a crew submits a batch of body updates
  carrying its credential and a per-credential request number.  The whole
  batch is accepted only if every manual currently belongs to that
  credential; otherwise nothing is written.  An accepted batch is one
  ordinary library commit, so search views and mirror batches behave
  exactly as for any other commit.  Manuals currently under some dispatch
  cannot be changed through the ordinary write entry point, while manuals
  that have never (or no longer) belong to a dispatch keep using the
  ordinary operations.

Both dispatches and credentialed submissions are serialized through the
library's single write lock and its write-ahead log, so interleavings are
just one total commit order and crash recovery reuses the existing
machinery: confirmed dispatches and submissions survive, unacknowledged
operations apply completely or not at all, and the recovered editing
rights, search content and mirror batches all correspond to the same
commit order.

Request numbers make retries idempotent.  A request that already
succeeded returns its original result and is never written a second time,
even if the credential has since lost the manuals, index segments were
merged, or a checkpoint ran.  Reusing the same credential and request
number with different manuals or bodies is rejected; a request that never
succeeded is re-judged against the current editing rights.
"""

from __future__ import annotations

import json
from collections import namedtuple

__all__ = [
    "Credential",
    "SubmissionResult",
    "DispatchError",
    "UnknownManualError",
    "UnknownCredentialError",
    "EditOwnershipError",
    "RequestConflictError",
]

# On-disk name of the dispatch-state snapshot (written atomically, in the
# WAL-before-snapshot order used by meta.json).
DISPATCH_FILENAME = "dispatch.json"

# WAL record type used by a dispatch.  A credentialed submission does not get
# its own record type: it is an ordinary "batch" record carrying extra
# credential/request fields, so one accepted submission is exactly one WAL
# record and one library commit.
REC_ASSIGN = "assign"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DispatchError(Exception):
    """Base class for editing-rights dispatch errors."""


class UnknownManualError(DispatchError):
    """A dispatch names a manual that does not exist in the library."""


class UnknownCredentialError(DispatchError):
    """A submission presents a credential the library never issued."""


class EditOwnershipError(DispatchError):
    """A write targets a manual not currently held by the given credential.

    Raised both when a credentialed batch contains a manual the credential
    does not currently hold, and when an ordinary write targets a manual
    currently locked by some dispatch.
    """


class RequestConflictError(DispatchError):
    """A request number is reused with the same credential but new content.

    The original request already succeeded; retries must carry the very
    same manuals and bodies.
    """


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


class Credential(namedtuple("Credential", ["credential_id", "crew", "manual_ids"])):
    """A dispatch credential returned to a supervisor.

    ``credential_id`` is the opaque token the crew presents on submission;
    ``crew`` is the crew name given at dispatch time; ``manual_ids`` is the
    tuple of manual ids handed over in that dispatch.  The object is
    self-contained and safe to pickle/serialize.
    """

    __slots__ = ()

    def __str__(self):
        return self.credential_id


class SubmissionResult(namedtuple("SubmissionResult", ["seq", "request_no", "manual_ids"])):
    """The outcome of an accepted (or replayed) credentialed submission.

    ``seq`` is the library commit sequence number of the single commit the
    batch produced (identical on every replay of the same request);
    ``request_no`` echoes the request number; ``manual_ids`` is the tuple
    of manual ids the batch wrote, in submission order.
    """

    __slots__ = ()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_manual_id(doc_id):
    if not isinstance(doc_id, str) or not doc_id:
        raise ValueError("manual id must be a non-empty string")


def _validate_crew(crew):
    if not isinstance(crew, str) or not crew:
        raise ValueError("crew must be a non-empty string")


def _validate_request_no(request_no):
    if not isinstance(request_no, str) or not request_no:
        raise ValueError("request number must be a non-empty string")


def _normalize_updates(updates):
    """Validate a credentialed batch of ``(manual_id, body)`` updates.

    Returns a list of ``[manual_id, body]`` pairs preserving submission
    order.  A repeated manual id inside one batch is a caller error rather
    than something silently coalesced, because a batch is meant to be one
    explicit, all-or-nothing request.
    """

    normalized = []
    seen = set()
    for item in updates:
        parts = tuple(item)
        if len(parts) != 2:
            raise ValueError("each update must be a (manual_id, body) pair")
        doc_id, body = parts
        _validate_manual_id(doc_id)
        if not isinstance(body, str):
            raise ValueError("update body must be a string")
        if doc_id in seen:
            raise ValueError("manual %r appears more than once in one batch" % doc_id)
        seen.add(doc_id)
        normalized.append([doc_id, body])
    return normalized


def _fingerprint(updates):
    """Canonical content identity of a request's batch.

    The fingerprint covers both the set of manuals and their bodies, so
    reusing a request number with different manuals or bodies is detected.
    Order is irrelevant to the identity: the same set of final bodies is
    the same request regardless of how the caller ordered the list.
    """

    return json.dumps(sorted((doc_id, body) for doc_id, body in updates),
                      ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# Mixin
# ---------------------------------------------------------------------------


class DispatchMixin(object):
    """Editing-rights dispatch and credentialed submission for a Library.

    The host class must provide the write lock ``self._lock``, the meta
    dict ``self._meta``, the WAL helper ``self._wal_append``, the atomic
    commit path ``self._commit_locked`` and an open Whoosh index at
    ``self._ix`` (see :class:`versioned_whoosh.library.Library`).
    """

    # -- construction and durable state ------------------------------------

    def _dispatch_init(self):
        """Initialize in-memory dispatch state.

        Called once by the host before crash recovery runs, so replay can
        apply dispatch records as it encounters them.
        """

        # credential id -> {"crew": name, "created_seq": int}
        self._credentials = {}
        # manual id -> credential id currently holding its editing rights
        self._ownership = {}
        # (credential id, request number) -> stored successful request
        self._idempotency = {}
        # monotonic counter backing fresh credential ids
        self._next_dispatch_seq = 1

    def _dispatch_state_path(self):
        import os

        return os.path.join(self._root, DISPATCH_FILENAME)

    def _dispatch_default_snapshot(self):
        return {
            "credentials": {},
            "ownership": {},
            "idempotency": [],
            "next_dispatch_seq": 1,
        }

    def _dispatch_load_snapshot(self):
        """Load the durable dispatch snapshot as the recovery baseline.

        Called before WAL replay.  The snapshot reflects every dispatch and
        credentialed request that had been confirmed when the snapshot (or a
        checkpoint) was last written; the surviving WAL is replayed on top,
        so records newer than the snapshot simply overwrite/extend these
        maps.  A missing file means nothing was ever snapshotted.
        """

        import os

        from versioned_whoosh.library import CorruptionError

        path = self._dispatch_state_path()
        if not os.path.exists(path):
            snap = self._dispatch_default_snapshot()
        else:
            try:
                with open(path, "rb") as f:
                    snap = json.loads(f.read().decode("utf-8"))
            except ValueError as e:
                raise CorruptionError(
                    "unreadable dispatch snapshot %r: %s" % (path, e)
                )
        for key in ("credentials", "ownership", "idempotency", "next_dispatch_seq"):
            if key not in snap:
                raise CorruptionError(
                    "malformed dispatch snapshot %r (missing %s)" % (path, key)
                )
        self._credentials = dict(snap["credentials"])
        self._ownership = dict(snap["ownership"])
        self._idempotency = {
            tuple(entry["key"]): {
                "fingerprint": entry["fingerprint"],
                "seq": entry["seq"],
                "updates": [list(pair) for pair in entry["updates"]],
            }
            for entry in snap["idempotency"]
        }
        self._next_dispatch_seq = int(snap["next_dispatch_seq"])

    def _dispatch_write_snapshot(self):
        """Atomically persist the current dispatch state."""

        from versioned_whoosh.library import _write_file_atomic

        snap = {
            "credentials": self._credentials,
            "ownership": self._ownership,
            "idempotency": [
                {
                    "key": list(key),
                    "fingerprint": entry["fingerprint"],
                    "seq": entry["seq"],
                    "updates": entry["updates"],
                }
                for key, entry in sorted(self._idempotency.items())
            ],
            "next_dispatch_seq": self._next_dispatch_seq,
        }
        _write_file_atomic(
            self._dispatch_state_path(),
            json.dumps(snap, ensure_ascii=False, indent=1).encode("utf-8"),
        )

    # -- replay hooks (driven by the host's WAL recovery) -------------------

    def _dispatch_apply_assign_record(self, rec):
        """Apply a replayed ``assign`` WAL record to the in-memory maps."""

        cred_id = rec["credential_id"]
        self._credentials[cred_id] = {
            "crew": rec["crew"],
            "created_seq": rec["seq"],
        }
        for doc_id in rec["manual_ids"]:
            # The latest dispatch wins; even the same crew re-dispatching
            # gets a new credential id and thus invalidates the old one.
            self._ownership[doc_id] = cred_id
        nxt = int(rec["dispatch_seq"]) + 1
        if nxt > self._next_dispatch_seq:
            self._next_dispatch_seq = nxt

    def _dispatch_apply_submit_record(self, rec):
        """Apply a replayed credentialed-submission record.

        The document bodies themselves are replayed by the host's ordinary
        batch replay; here we only restore the idempotency entry so a retry
        after recovery still returns the original result without rewriting.
        Credentialed batch records carry their payload as ``ops`` (the same
        shape as every batch WAL record); only ``(manual_id, body)`` pairs
        are stored, since such a batch never contains deletions.
        """

        key = (rec["credential_id"], rec["request_no"])
        updates = [[doc_id, body] for _op, doc_id, body in rec["ops"]]
        self._idempotency[key] = {
            "fingerprint": rec["fingerprint"],
            "seq": rec["seq"],
            "updates": updates,
        }

    # -- small queries ------------------------------------------------------

    def _manual_exists(self, doc_id):
        """Whether *doc_id* is a live document in the current index.

        A searcher (rather than a raw segment reader) is used on purpose:
        segment readers' ``doc_frequency`` still counts documents that were
        deleted in a later segment but not merged away, whereas the searcher
        applies the deletion set and reports only live manuals.
        """

        from whoosh import query as wquery

        searcher = self._ix.searcher()
        try:
            results = searcher.search(
                wquery.Term(self._meta["id_field"], doc_id), limit=1
            )
            return len(results) > 0
        finally:
            searcher.close()

    @staticmethod
    def _as_credential_id(credential):
        if isinstance(credential, Credential):
            return credential.credential_id
        if isinstance(credential, str) and credential:
            return credential
        raise ValueError("credential must be a Credential or its id string")

    def current_owner(self, manual_id):
        """Return the credential id currently holding *manual_id*, or None."""

        _validate_manual_id(manual_id)
        with self._lock:
            self._check_open()
            return self._ownership.get(manual_id)

    def owned_manuals(self, credential):
        """Return the sorted manual ids the credential currently holds."""

        cred_id = self._as_credential_id(credential)
        with self._lock:
            self._check_open()
            if cred_id not in self._credentials:
                raise UnknownCredentialError("unknown credential %r" % cred_id)
            return sorted(
                doc_id for doc_id, owner in self._ownership.items() if owner == cred_id
            )

    # -- dispatch -----------------------------------------------------------

    def assign(self, manual_ids, crew):
        """Hand existing manuals over to *crew* and return a credential.

        Every manual id must refer to an existing manual; if any one does
        not, the whole dispatch fails and every prior dispatch stays in
        force.  Duplicate ids inside *manual_ids* are rejected.  On success
        each manual's editing rights move to a freshly issued
        :class:`Credential`; re-dispatching a manual therefore invalidates
        the previous credential for it even when the crew name is the same.

        A dispatch changes editing rights only: search content and mirror
        batches are untouched.
        """

        _validate_crew(crew)
        if not isinstance(manual_ids, (list, tuple)):
            raise ValueError("manual_ids must be a list or tuple of ids")
        ids = list(manual_ids)
        if not ids:
            raise ValueError("a dispatch must hand over at least one manual")
        seen = set()
        for doc_id in ids:
            _validate_manual_id(doc_id)
            if doc_id in seen:
                raise ValueError("manual %r appears more than once in the dispatch"
                                 % doc_id)
            seen.add(doc_id)

        with self._lock:
            self._check_open()
            # Validate everything before writing anything: an unknown id
            # must leave all existing dispatches untouched.
            missing = [doc_id for doc_id in ids if not self._manual_exists(doc_id)]
            if missing:
                raise UnknownManualError(
                    "unknown manuals: %s" % ", ".join(sorted(missing))
                )

            dispatch_seq = self._next_dispatch_seq
            self._next_dispatch_seq = dispatch_seq + 1
            cred_id = "cred-%06d" % dispatch_seq
            seq = self._meta["seq"]
            record = {
                "type": REC_ASSIGN,
                "seq": seq,
                "dispatch_seq": dispatch_seq,
                "credential_id": cred_id,
                "crew": crew,
                "manual_ids": list(ids),
            }
            self._wal_append(record)
            if self._test_hook is not None:
                self._test_hook("assign_wal_written")
            self._dispatch_apply_assign_record(record)
            self._dispatch_write_snapshot()
            return Credential(cred_id, crew, tuple(ids))

    # -- credentialed submission --------------------------------------------

    def submit_updates(self, credential, request_no, updates):
        """Submit one all-or-nothing batch of body updates.

        *credential* is a :class:`Credential` or its id string;
        *request_no* is a non-empty string chosen by the crew and scoped to
        that credential; *updates* is an iterable of ``(manual_id, body)``
        pairs.

        The batch is accepted only if every manual currently belongs to the
        credential -- otherwise :class:`EditOwnershipError` is raised and
        nothing is written (no partial batch can ever commit).  An accepted
        batch becomes one ordinary library commit and therefore one mirror
        change batch in commit order.

        Retries are idempotent: the same credential and request number
        return the original :class:`SubmissionResult` without rewriting, no
        matter what happened since (lost ownership, segment merge,
        checkpoint, reopen).  Reusing the pair with different manuals or
        bodies raises :class:`RequestConflictError`.  A request that never
        succeeded is judged afresh against the current editing rights.
        """

        cred_id = self._as_credential_id(credential)
        _validate_request_no(request_no)
        norm_updates = _normalize_updates(updates)
        if not norm_updates:
            raise ValueError("an update batch must contain at least one manual")

        with self._lock:
            self._check_open()
            if cred_id not in self._credentials:
                raise UnknownCredentialError("unknown credential %r" % cred_id)

            key = (cred_id, request_no)
            fp = _fingerprint(norm_updates)
            stored = self._idempotency.get(key)
            if stored is not None:
                # Idempotency wins over everything else: a confirmed request
                # keeps returning its original outcome even if the crew has
                # since lost the manuals.  A changed payload is a conflict.
                if stored["fingerprint"] != fp:
                    raise RequestConflictError(
                        "request %r of credential %r was already submitted "
                        "with different content" % (request_no, cred_id)
                    )
                return SubmissionResult(
                    seq=stored["seq"],
                    request_no=request_no,
                    manual_ids=tuple(doc_id for doc_id, _body in stored["updates"]),
                )

            # A request that never succeeded is judged against the rights in
            # force now.  Check every manual first so the batch can never be
            # half-written.
            not_owned = [
                doc_id
                for doc_id, _body in norm_updates
                if self._ownership.get(doc_id) != cred_id
            ]
            if not_owned:
                raise EditOwnershipError(
                    "credential %r does not currently hold: %s"
                    % (cred_id, ", ".join(sorted(not_owned)))
                )

            # One WAL record carries both the ordinary document batch and
            # its idempotency/dispatch metadata, so recovery applies them
            # together as a single commit.
            seq = self._meta["seq"] + 1
            record = {
                "type": "batch",
                "seq": seq,
                "gen": self._meta["gen"],
                "ops": [
                    ["upsert", doc_id, body] for doc_id, body in norm_updates
                ],
                "credential_id": cred_id,
                "request_no": request_no,
                "fingerprint": fp,
            }
            result_seq = self._commit_locked(record)
            # _commit_locked applies the idempotency entry as part of the
            # commit; return the durable result straight from the map.
            stored = self._idempotency[key]
            return SubmissionResult(
                seq=result_seq,
                request_no=request_no,
                manual_ids=tuple(doc_id for doc_id, _body in norm_updates),
            )

    # -- ordinary-write guard -----------------------------------------------

    def _guard_ordinary_write(self, norm_ops):
        """Reject ordinary writes to manuals currently under a dispatch.

        Manuals that have never been dispatched (or whose dispatch has been
        superseded by no current holder of this id -- ownership always has a
        holder once dispatched) keep using the ordinary operations.  The
        guard is deliberately based solely on current ownership so the
        credentialed entry point remains the only way past it.
        """

        locked = [
            doc_id
            for op, doc_id, _body in norm_ops
            if doc_id in self._ownership
        ]
        if locked:
            raise EditOwnershipError(
                "manuals currently locked by a dispatch must be edited with a "
                "credential: %s" % ", ".join(sorted(locked))
            )
