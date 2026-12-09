"""Named revision drafts (proofreading manuscripts) on top of the library.

A *revision draft* (a.k.a. manuscript / ``Draft``) is a named, isolated
editing workspace created from one complete committed formal state:

* the creation-time formal content is preserved forever as the draft's
  immutable *baseline* (``baseline.json``) together with the rule version
  label and a pickle of the body analyzer in effect at creation;
* draft edits (batches of add/replace/delete) are appended to the draft's
  own JSONL edit log and applied to a private Whoosh index built with the
  creation-time analyzer -- the draft's search views therefore always use
  the creation rules, even after the formal library switches rule versions;
* an opened draft view is a hard-link snapshot of the draft index, exactly
  like a formal :class:`~versioned_whoosh.library.View`, so it keeps its
  hits and bodies for its whole lifetime regardless of later draft edits
  or publication;
* drafts never touch the formal index, formal search results or the mirror
  change stream until a whole-draft publication;
* publication is a single all-or-nothing decision against three contents
  per changed id -- original (baseline ``O``), draft final (``D``) and
  current formal (``C``):

  - ``C == O``: the draft result is adopted by one ordinary formal commit;
  - ``C == D``: the formal library already has the draft result, no write;
  - anything else is a conflict, reported for *every* conflicting id with
    all three contents; the draft stays editable;

  nonexistent manuals participate through ``None`` (absent on one side).
* the actual formal write set still passes the existing editing-rights
  guard, so a changed id currently held by a dispatch rejects the whole
  publication;
* a successful publication is recorded durably on the draft and is
  idempotent: repeating the application (also after close/reopen) returns
  the original commit sequence or the no-change result and never writes a
  second commit or mirror batch.

Crash safety mirrors the library's own WAL protocol.  Before a non-empty
publication commit the draft writes a ``publish.json`` *intent* carrying a
random token and the exact write operations; the formal commit is an
ordinary ``batch`` WAL record carrying the same token.  On reopen the
host WAL records are reconciled with the intent: a surviving token batch
means the publication landed and recovery marks the draft published with
that batch's sequence (the host replay makes the formal index and the
mirror journal consistent); a missing token batch means the unanswered
publication never reached the WAL and the draft returns to editing.  A
publication marker is only written after the formal commit is fully
durable, so a draft can never show "published" without the formal effect.
"""

from __future__ import annotations

import json
import os
import pickle
import shutil
import uuid
from collections import namedtuple

from whoosh import index as windex

__all__ = [
    "DRAFTS_DIRNAME",
    "STATUS_EDITING",
    "STATUS_PUBLISHED",
    "KIND_COMMITTED",
    "KIND_NO_CHANGE",
    "KIND_CONFLICT",
    "RevisionError",
    "RevisionNotFoundError",
    "RevisionAlreadyExistsError",
    "RevisionClosedError",
    "RevisionConflictError",
    "RevisionConflict",
    "PublishResult",
    "RevisionDraft",
    "RevisionMixin",
    # Convenience aliases for callers that use the "draft" vocabulary.
    "DraftError",
    "DraftNotFoundError",
    "DraftAlreadyExistsError",
    "DraftClosedError",
    "DraftConflictError",
    "DraftConflict",
    "Conflict",
    "DraftPublishResult",
    "RevisionPublishResult",
    "RevisionResult",
    "DraftResult",
    "PublishOutcome",
    "RevisionPublish",
    "DraftPublish",
    "RevisionOutcome",
    "DraftOutcome",
    "Draft",
    "Revision",
]

# ---------------------------------------------------------------------------
# On-disk layout (all paths are inside <root>/drafts/<name>/)
# ---------------------------------------------------------------------------

DRAFTS_DIRNAME = "drafts"
DRAFT_META_FILENAME = "draft.json"
DRAFT_BASELINE_FILENAME = "baseline.json"
DRAFT_ANALYZER_FILENAME = "analyzer.pkl"
DRAFT_INDEX_DIRNAME = "index"
DRAFT_EDIT_LOG_FILENAME = "edit.log"
DRAFT_PUBLISH_FILENAME = "publish.json"
DRAFT_SNAPSHOTS_DIRNAME = "snapshots"

STATUS_EDITING = "editing"
STATUS_PUBLISHED = "published"

# Publish result kinds.
KIND_COMMITTED = "committed"
KIND_NO_CHANGE = "no_change"
KIND_CONFLICT = "conflict"

# Internal operation tags (mirror library.OP_* values).
_OP_UPSERT = "upsert"
_OP_DELETE = "delete"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class RevisionError(Exception):
    """Base class for revision-draft errors."""


class RevisionNotFoundError(RevisionError):
    """No revision draft with the given name exists in the library."""


class RevisionAlreadyExistsError(RevisionError):
    """A revision draft with the given name already exists."""


class RevisionClosedError(RevisionError):
    """A published draft no longer accepts edits."""


# "Draft" vocabulary aliases.
DraftError = RevisionError
DraftNotFoundError = RevisionNotFoundError
DraftAlreadyExistsError = RevisionAlreadyExistsError
DraftClosedError = RevisionClosedError


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


class RevisionConflict(
    namedtuple("RevisionConflict", ["doc_id", "original", "draft", "current"])
):
    """One conflicting manual in a whole-draft publication.

    ``original`` is the content at draft creation (``None`` if the manual
    did not exist then); ``draft`` is the draft's final content (``None``
    if the draft deleted it); ``current`` is the formal content at
    publication decision time (``None`` if it is currently absent).
    """

    __slots__ = ()

    # Attribute aliases for callers using other vocabulary.
    @property
    def manual_id(self):
        return self.doc_id

    @property
    def base(self):
        return self.original

    @property
    def original_body(self):
        return self.original

    @property
    def draft_body(self):
        return self.draft

    @property
    def revised(self):
        return self.draft

    @property
    def official(self):
        return self.current

    @property
    def current_body(self):
        return self.current

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._asdict()[key]
        return super(RevisionConflict, self).__getitem__(key)


class PublishResult(
    namedtuple("PublishResult", ["name", "kind", "seq", "conflicts", "changes"])
):
    """Outcome of applying a whole revision draft for publication.

    ``kind`` is one of :data:`KIND_COMMITTED` (the draft's actual changes
    became one formal commit at ``seq``; ``changes`` is the tuple of
    :class:`~versioned_whoosh.library.Change` objects in that commit),
    :data:`KIND_NO_CHANGE` (every changed id was already equal to the
    formal content or the draft had no changes; no commit, ``seq`` is
    ``None``) or :data:`KIND_CONFLICT` (``conflicts`` is the complete
    tuple of :class:`RevisionConflict`; nothing was written and the draft
    stays editable).

    Repeating a successful publication with the same draft name returns an
    equal result (same ``seq`` / no-change outcome) and never writes again.
    """

    __slots__ = ()

    @property
    def draft_name(self):
        return self.name

    @property
    def status(self):
        """Alias for :attr:`kind`."""

        return self.kind

    @property
    def ok(self):
        """True when the publication succeeded (committed or no-change)."""

        return self.kind in (KIND_COMMITTED, KIND_NO_CHANGE)

    success = ok

    @property
    def published(self):
        return self.ok

    @property
    def is_conflict(self):
        return self.kind == KIND_CONFLICT

    @property
    def has_conflicts(self):
        return self.kind == KIND_CONFLICT

    @property
    def conflict_ids(self):
        return tuple(c.doc_id for c in self.conflicts)

    @property
    def conflict(self):
        """Alias for :attr:`conflicts`."""

        return self.conflicts

    @property
    def errors(self):
        """Alias for :attr:`conflicts`."""

        return self.conflicts

    @property
    def changed(self):
        """Alias for :attr:`changes`."""

        return self.changes

    def __getitem__(self, key):
        if isinstance(key, str):
            mapping = self._asdict()
            if key == "draft_name":
                return self.name
            if key == "status":
                return self.kind
            if key == "is_conflict":
                return self.is_conflict
            return mapping[key]
        return super(PublishResult, self).__getitem__(key)

    def as_dict(self):
        return {
            "name": self.name,
            "kind": self.kind,
            "seq": self.seq,
            "conflicts": [c._asdict() for c in self.conflicts],
            "changes": [[c.doc_id, c.body] for c in self.changes],
        }


# "Draft" vocabulary aliases.
DraftConflict = RevisionConflict
Conflict = RevisionConflict
DraftPublishResult = PublishResult
RevisionPublishResult = PublishResult
RevisionResult = PublishResult
DraftResult = PublishResult
PublishOutcome = PublishResult
RevisionPublish = PublishResult
DraftPublish = PublishResult
RevisionOutcome = PublishResult
DraftOutcome = PublishResult


class RevisionConflictError(RevisionError):
    """Raised by strict-style callers when a publication has conflicts.

    The default :meth:`RevisionMixin.publish_revision` returns a
    :class:`PublishResult` with ``kind="conflict"`` (per the task's
    "return all conflicts" contract); this exception type is provided for
    callers/tests that prefer an exception and is not raised by the
    result-returning entry point.  ``conflicts`` holds the same tuple of
    :class:`RevisionConflict` the result would carry.
    """

    def __init__(self, conflicts):
        self.conflicts = tuple(conflicts)
        ids = ", ".join(c.doc_id for c in self.conflicts)
        super(RevisionConflictError, self).__init__(
            "revision publication has conflicts: %s" % ids
        )


DraftConflictError = RevisionConflictError


# ---------------------------------------------------------------------------
# Small local helpers (library helpers are imported lazily to avoid an
# import cycle: library.py imports the mixin late in its module body).
# ---------------------------------------------------------------------------


def _validate_revision_name(name):
    """A draft name must be a safe single path component."""

    if not isinstance(name, str) or not name:
        raise ValueError("revision draft name must be a non-empty string")
    if name in (".", "..") or os.sep in name or "\0" in name:
        raise ValueError("invalid revision draft name %r" % name)
    if "/" in name:
        raise ValueError("invalid revision draft name %r" % name)
    if name.endswith(" ") or name != name.strip():
        raise ValueError("invalid revision draft name %r (leading/trailing whitespace)"
                         % name)


def _read_jsonl_records(path):
    """Read complete JSON-lines records from *path*.

    Like the library WAL reader, a final line without a terminating newline
    or with invalid JSON is a torn tail and is ignored; its byte offset is
    returned as ``valid_len`` so the caller can truncate it.  A malformed
    record anywhere else is a corruption error.
    """

    from versioned_whoosh.library import CorruptionError

    records = []
    if not os.path.exists(path):
        return records, 0
    with open(path, "rb") as f:
        data = f.read()
    pos = 0
    lines = data.split(b"\n")
    for i, line in enumerate(lines):
        last = i == len(lines) - 1
        if line == b"":
            if last:
                break
            raise CorruptionError("empty line inside draft edit log at offset %d" % pos)
        offset = pos
        pos += len(line) + 1
        if last and not data.endswith(b"\n"):
            pos = offset
            break
        try:
            rec = json.loads(line.decode("utf-8"))
        except ValueError:
            if last:
                pos = offset
                break
            raise CorruptionError("corrupt draft edit record at offset %d" % offset)
        if not isinstance(rec, dict) or "ops" not in rec:
            raise CorruptionError("malformed draft edit record at offset %d" % offset)
        records.append(rec)
    return records, pos


def _result_from_dict(data):
    """Rebuild a :class:`PublishResult` from its JSON persistence form."""

    from versioned_whoosh.library import Change

    if data is None:
        return None
    conflicts = tuple(
        RevisionConflict(
            doc_id=c["doc_id"],
            original=c.get("original"),
            draft=c.get("draft"),
            current=c.get("current"),
        )
        for c in data.get("conflicts", ())
    )
    changes = tuple(
        Change(doc_id=doc_id, body=body)
        for doc_id, body in data.get("changes", ())
    )
    return PublishResult(
        name=data["name"],
        kind=data["kind"],
        seq=data.get("seq"),
        conflicts=conflicts,
        changes=changes,
    )


def _result_to_dict(result):
    return {
        "name": result.name,
        "kind": result.kind,
        "seq": result.seq,
        "conflicts": [c._asdict() for c in result.conflicts],
        "changes": [[c.doc_id, c.body] for c in result.changes],
    }


# ---------------------------------------------------------------------------
# Draft handle
# ---------------------------------------------------------------------------


class RevisionDraft(object):
    """A named revision draft handle.

    Obtain one with :meth:`RevisionMixin.create_revision` or
    :meth:`RevisionMixin.get_revision`.  The handle is stateless apart from
    its name: every property and operation reads the durable draft state
    through the owning library, so a handle obtained before a publication
    (or before a close/reopen) observes the current status and result.
    """

    def __init__(self, lib, name):
        self._lib = lib
        self._name = name

    def __repr__(self):
        try:
            meta = self._meta()
            status = meta.get("status")
            base_version = meta.get("base_version")
            base_seq = meta.get("base_seq")
        except Exception:
            status, base_version, base_seq = "?", "?", "?"
        return "RevisionDraft(name=%r, status=%r, base_version=%r, base_seq=%r)" % (
            self._name, status, base_version, base_seq
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Draft handles hold no resources; views opened from them are closed
        # by the caller or individually.
        return False

    # -- identity / state ---------------------------------------------------

    @property
    def name(self):
        """The draft's unique name within the library."""

        return self._name

    def _meta(self):
        return self._lib._revision_read_meta(self._name)

    @property
    def metadata(self):
        """The durable ``draft.json`` dict (read fresh on every access)."""

        return self._meta()

    @property
    def status(self):
        """``"editing"`` or ``"published"``."""

        return self._meta()["status"]

    @property
    def published(self):
        """True once the draft has been successfully published."""

        return self.status == STATUS_PUBLISHED

    @property
    def base_seq(self):
        """The formal commit sequence the draft was created from."""

        return self._meta()["base_seq"]

    @property
    def base_version(self):
        """The formal rule-version label in effect at draft creation."""

        return self._meta()["base_version"]

    @property
    def id_field(self):
        return self._meta()["id_field"]

    @property
    def body_field(self):
        return self._meta()["body_field"]

    @property
    def publication(self):
        """The stored :class:`PublishResult` after publication, else None."""

        meta = self._meta()
        return _result_from_dict(meta.get("publication"))

    @property
    def result(self):
        """Alias for :attr:`publication`."""

        return self.publication

    # -- editing -------------------------------------------------------------

    def commit(self, ops):
        """Commit one batch of draft operations.

        Accepts :class:`~versioned_whoosh.library.Op` objects or plain
        tuples (``("add", id, body)`` / ``("update", id, body)`` /
        ``("delete", id)``); within one batch the last operation on an id
        wins.  The batch is durable before this returns and is visible to
        newly opened draft views.  Returns the draft edit revision number.
        Raises :class:`RevisionClosedError` once the draft is published.
        """

        return self._lib._revision_commit_ops(self._name, ops)

    edit = commit
    apply = commit
    modify = commit
    write_ops = commit
    submit_edits = commit

    def add(self, doc_id, body):
        """Add or replace one manual in the draft."""

        return self.commit([("add", doc_id, body)])

    def update(self, doc_id, body):
        """Replace one manual's body in the draft (upsert)."""

        return self.commit([("update", doc_id, body)])

    def delete(self, doc_id):
        """Delete one manual from the draft (it stays in the formal library)."""

        return self.commit([("delete", doc_id)])

    def batch(self):
        """Return a context manager collecting draft ops into one batch."""

        return _RevisionBatch(self)

    # -- reading the draft's current content ---------------------------------

    def documents(self):
        """Return the draft's current visible manuals as ``Document`` list."""

        return self._lib._revision_documents(self._name)

    def all_documents(self):
        """Alias for :meth:`documents`."""

        return self.documents()

    def content_map(self):
        """Return ``{doc_id: body}`` for every live manual in the draft."""

        return {d.doc_id: d.body for d in self.documents()}

    def get_body(self, doc_id):
        """Return the draft's current body for *doc_id*, or None if absent."""

        for doc in self.documents():
            if doc.doc_id == doc_id:
                return doc.body
        return None

    def get_document(self, doc_id):
        """Return the draft's current :class:`Document` or None if absent."""

        for doc in self.documents():
            if doc.doc_id == doc_id:
                return doc
        return None

    # -- search views --------------------------------------------------------

    def open_view(self):
        """Open an independent, pinned read view on this draft.

        The view snapshots the draft index at call time and uses the
        creation-time analysis rules; later draft edits and the eventual
        publication do not change its hits or bodies.
        """

        return self._lib._revision_open_view(self._name)

    open_search_view = open_view

    def search(self, text):
        """Search the draft body field through a short-lived pinned view.

        Returns a :class:`~versioned_whoosh.library.SearchResult`.  For a
        view that stays pinned across later edits, use :meth:`open_view`.
        """

        with self.open_view() as view:
            return view.search(text)

    def search_term(self, word):
        with self.open_view() as view:
            return view.search_term(word)

    def search_phrase(self, phrase):
        with self.open_view() as view:
            return view.search_phrase(phrase)

    # -- publication ---------------------------------------------------------

    def publish(self):
        """Apply this whole draft for publication; see
        :meth:`RevisionMixin.publish_revision`."""

        return self._lib.publish_revision(self._name)

    publish_revision = publish
    publish_draft = publish


# The class-level aliases used by importers that prefer the word "Draft".
Draft = RevisionDraft
Revision = RevisionDraft


class _RevisionBatch(object):
    """Collects draft operations; committed as one batch on context exit."""

    def __init__(self, draft):
        self._draft = draft
        self._ops = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self._draft.commit(self._ops)
        return False

    def add(self, doc_id, body):
        self._ops.append(("add", doc_id, body))

    def update(self, doc_id, body):
        self._ops.append(("update", doc_id, body))

    def delete(self, doc_id):
        self._ops.append(("delete", doc_id))


# ---------------------------------------------------------------------------
# Library mixin
# ---------------------------------------------------------------------------


class RevisionMixin(object):
    """Named revision-draft support mixed into :class:`Library`.

    The host provides ``self._root``, ``self._lock`` (an RLock),
    ``self._meta``, ``self._ix`` (the open formal Whoosh index),
    ``self._test_hook``, :meth:`_commit_locked` and
    :meth:`_guard_ordinary_write`.
    """

    # -- paths ---------------------------------------------------------------

    def _drafts_dir(self):
        return os.path.join(self._root, DRAFTS_DIRNAME)

    def _draft_dir(self, name):
        return os.path.join(self._drafts_dir(), name)

    def _draft_meta_path(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_META_FILENAME)

    def _draft_baseline_path(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_BASELINE_FILENAME)

    def _draft_analyzer_path(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_ANALYZER_FILENAME)

    def _draft_index_dir(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_INDEX_DIRNAME)

    def _draft_edit_log_path(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_EDIT_LOG_FILENAME)

    def _draft_publish_path(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_PUBLISH_FILENAME)

    def _draft_snapshots_dir(self, name):
        return os.path.join(self._draft_dir(name), DRAFT_SNAPSHOTS_DIRNAME)

    # -- durable meta --------------------------------------------------------

    def _revision_read_meta(self, name):
        from versioned_whoosh.library import CorruptionError, _read_json_file

        path = self._draft_meta_path(name)
        if not os.path.exists(path):
            raise RevisionNotFoundError("no revision draft named %r" % name)
        try:
            meta = _read_json_file(path)
        except ValueError as e:
            raise CorruptionError("unreadable revision draft meta %r: %s" % (path, e))
        for key in ("name", "status", "base_seq", "base_version",
                    "id_field", "body_field", "next_rev", "publication"):
            if key not in meta:
                raise CorruptionError("malformed revision draft meta %r (missing %s)"
                                      % (path, key))
        if meta["name"] != name:
            raise CorruptionError(
                "revision draft meta %r names %r instead of %r"
                % (path, meta["name"], name)
            )
        return meta

    def _revision_write_meta(self, name, meta):
        from versioned_whoosh.library import _write_file_atomic

        _write_file_atomic(
            self._draft_meta_path(name),
            json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8"),
        )

    def _revision_write_publish(self, name, record):
        from versioned_whoosh.library import _write_file_atomic

        _write_file_atomic(
            self._draft_publish_path(name),
            json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8"),
        )

    def _revision_read_baseline(self, name):
        from versioned_whoosh.library import CorruptionError, _read_json_file

        path = self._draft_baseline_path(name)
        if not os.path.exists(path):
            raise CorruptionError("revision draft %r lost its baseline" % name)
        try:
            payload = _read_json_file(path)
        except ValueError as e:
            raise CorruptionError("unreadable draft baseline %r: %s" % (path, e))
        if "documents" not in payload:
            raise CorruptionError("malformed draft baseline %r" % path)
        return payload

    # -- creation / lookup / listing ----------------------------------------

    def create_revision(self, name, analyzer=None):
        """Create a new named revision draft from the current formal state.

        *name* must be a non-empty, safe single path component and unique
        within the library (a draft with the same name raises
        :class:`RevisionAlreadyExistsError`).  The draft captures the full
        committed content at the current sequence and, by default, the body
        analyzer / rule version currently in effect -- the creation-time
        rules the draft searches must use.  An explicit picklable *analyzer*
        may be supplied to pin a different rule set for this draft; this is
        normally unnecessary.  Later formal commits, rule switches, merges
        and checkpoints do not change the draft's reference or rules.

        Returns a :class:`RevisionDraft` handle.
        """

        _validate_revision_name(name)
        from versioned_whoosh.library import (
            _fsync_dir,
            _make_schema,
            _validate_analyzer,
            _write_file_atomic,
        )

        if analyzer is not None:
            _validate_analyzer(analyzer)

        with self._lock:
            self._check_open()
            drafts_root = self._drafts_dir()
            os.makedirs(drafts_root, exist_ok=True)
            ddir = self._draft_dir(name)
            meta_path = self._draft_meta_path(name)
            if os.path.exists(meta_path):
                raise RevisionAlreadyExistsError(
                    "revision draft %r already exists" % name
                )
            if os.path.exists(ddir):
                # An orphaned directory from a creation that crashed or
                # failed in this process; recovery removes such orphans on
                # the next open.  Under the write lock no other creator can
                # be racing us in this single-opener library.
                shutil.rmtree(ddir, ignore_errors=True)

            os.makedirs(ddir)
            try:
                meta = self._meta
                id_field = meta["id_field"]
                body_field = meta["body_field"]

                # Full formal content at this instant, through a
                # deletion-aware searcher.
                searcher = self._ix.searcher()
                try:
                    documents = [
                        (stored[id_field], stored[body_field])
                        for stored in sorted(
                            searcher.documents(), key=lambda d: d[id_field]
                        )
                    ]
                finally:
                    searcher.close()

                # The creation-time analysis rules.  The live schema's
                # analyzer is the one the current generation was built with
                # (and is the same object Whoosh pickled into the TOC); an
                # explicit override wins when the caller asked for it.
                if analyzer is None:
                    analyzer = self._ix.schema[body_field].analyzer
                with open(self._draft_analyzer_path(name), "wb") as f:
                    f.write(pickle.dumps(analyzer))
                    f.flush()
                    os.fsync(f.fileno())

                baseline = {
                    "name": name,
                    "base_seq": meta["seq"],
                    "base_version": meta["version"],
                    "id_field": id_field,
                    "body_field": body_field,
                    "documents": [[doc_id, body] for doc_id, body in documents],
                }
                _write_file_atomic(
                    self._draft_baseline_path(name),
                    json.dumps(baseline, ensure_ascii=False).encode("utf-8"),
                )

                # Build the draft's private index from the baseline content
                # using the captured creation-time analyzer.  A fresh index
                # (rather than a hard-link copy of the formal generation)
                # keeps the draft fully isolated from later generation
                # deletion and segment merging.
                index_dir = self._draft_index_dir(name)
                os.makedirs(index_dir)
                dix = windex.create_in(
                    index_dir, _make_schema(id_field, body_field, analyzer)
                )
                writer = dix.writer()
                try:
                    for doc_id, body in documents:
                        writer.add_document(**{id_field: doc_id, body_field: body})
                    writer.commit()
                except Exception:
                    try:
                        writer.cancel()
                    except Exception:
                        pass
                    raise
                _fsync_dir(index_dir)

                open(self._draft_edit_log_path(name), "ab").close()
                os.makedirs(self._draft_snapshots_dir(name), exist_ok=True)

                dmeta = {
                    "name": name,
                    "status": STATUS_EDITING,
                    "base_seq": meta["seq"],
                    "base_version": meta["version"],
                    "id_field": id_field,
                    "body_field": body_field,
                    "next_rev": 1,
                    "last_rev": 0,
                    "publication": None,
                }
                self._revision_write_meta(name, dmeta)
                _fsync_dir(ddir)
            except Exception:
                # A failed creation must not leave a name that can never be
                # reused; crash leftovers are swept by recovery instead.
                shutil.rmtree(ddir, ignore_errors=True)
                raise
            return RevisionDraft(self, name)

    # "draft" vocabulary aliases.
    create_draft = create_revision
    new_revision = create_revision
    new_draft = create_revision
    create_revision_draft = create_revision

    def get_revision(self, name):
        """Return a :class:`RevisionDraft` handle for an existing draft.

        Raises :class:`RevisionNotFoundError` if no draft of that name
        exists.  The handle works across close/reopen.
        """

        _validate_revision_name(name)
        with self._lock:
            self._check_open()
            self._revision_read_meta(name)
            return RevisionDraft(self, name)

    get_draft = get_revision
    open_revision = get_revision
    open_draft = get_revision

    def revision(self, name):
        """Alias for :meth:`get_revision`."""

        return self.get_revision(name)

    def draft(self, name):
        """Alias for :meth:`get_revision`."""

        return self.get_revision(name)

    def list_revisions(self):
        """Return all known drafts as :class:`RevisionDraft` handles, name-sorted."""

        with self._lock:
            self._check_open()
            root = self._drafts_dir()
            if not os.path.isdir(root):
                return []
            handles = []
            for name in sorted(os.listdir(root)):
                if os.path.exists(self._draft_meta_path(name)):
                    handles.append(RevisionDraft(self, name))
            return handles

    list_drafts = list_revisions
    revisions = list_revisions
    drafts = list_revisions

    def revision_names(self):
        """Return the sorted names of all known drafts."""

        return [d.name for d in self.list_revisions()]

    def revision_publication(self, name):
        """Return the stored :class:`PublishResult` of a published draft.

        Returns ``None`` while the draft is still being edited.  The result
        is the original publication outcome and is stable across reopen,
        merge, checkpoint and rule switches.
        """

        _validate_revision_name(name)
        with self._lock:
            self._check_open()
            meta = self._revision_read_meta(name)
            return _result_from_dict(meta.get("publication"))

    draft_publication = revision_publication
    get_revision_publication = revision_publication
    get_draft_publication = revision_publication
    revision_result = revision_publication
    draft_result = revision_publication

    def revision_status(self, name):
        """Return the draft's status string (``editing``/``published``)."""

        _validate_revision_name(name)
        with self._lock:
            self._check_open()
            return self._revision_read_meta(name)["status"]

    draft_status = revision_status

    def drop_revision(self, name):
        """Permanently remove a draft and all its private state.

        Unknown names are a no-op.  Dropping a published draft also removes
        its stored publication record, so a later publish with the same
        name starts a fresh draft (the name can be recreated).
        """

        _validate_revision_name(name)
        with self._lock:
            self._check_open()
            ddir = self._draft_dir(name)
            if os.path.isdir(ddir):
                shutil.rmtree(ddir, ignore_errors=True)

    delete_revision = drop_revision
    remove_revision = drop_revision
    drop_draft = drop_revision
    delete_draft = drop_revision

    # -- draft editing -------------------------------------------------------

    def _revision_commit_ops(self, name, ops):
        from versioned_whoosh.library import (
            _apply_normalized,
            _encode_record,
            _normalize_ops,
            _write_to_index,
            _fsync_dir,
        )

        norm_ops = _normalize_ops(ops)
        with self._lock:
            self._check_open()
            dmeta = self._revision_read_meta(name)
            if dmeta["status"] != STATUS_EDITING:
                raise RevisionClosedError(
                    "revision draft %r is already published and closed for editing"
                    % name
                )
            if not norm_ops:
                return int(dmeta.get("last_rev", 0))

            rev = int(dmeta.get("next_rev", 1))
            record = {"type": "draft_edit", "rev": rev, "ops": norm_ops}
            data = _encode_record(record)
            log_path = self._draft_edit_log_path(name)
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)

            if self._test_hook is not None:
                self._test_hook("draft_edit_log_written")

            index_dir = self._draft_index_dir(name)
            dix = windex.open_dir(index_dir)
            _write_to_index(
                dix,
                lambda w: _apply_normalized(
                    w, dmeta["id_field"], dmeta["body_field"], norm_ops
                ),
            )
            _fsync_dir(index_dir)

            dmeta["next_rev"] = rev + 1
            dmeta["last_rev"] = rev
            self._revision_write_meta(name, dmeta)
            return rev

    # Library-level convenience wrappers for callers that pass the draft name.
    def revision_commit(self, name, ops):
        return self.get_revision(name).commit(ops)

    def revision_add(self, name, doc_id, body):
        return self.get_revision(name).add(doc_id, body)

    def revision_update(self, name, doc_id, body):
        return self.get_revision(name).update(doc_id, body)

    def revision_delete(self, name, doc_id):
        return self.get_revision(name).delete(doc_id)

    def revision_open_view(self, name):
        return self.get_revision(name).open_view()

    draft_commit = revision_commit
    draft_add = revision_add
    draft_update = revision_update
    draft_delete = revision_delete
    draft_open_view = revision_open_view

    def _revision_documents(self, name):
        from versioned_whoosh.library import Document

        dmeta = self._revision_read_meta(name)
        state = self._revision_index_state(name, dmeta)
        return [Document(doc_id, body) for doc_id, body in sorted(state.items())]

    def _revision_index_state(self, name, dmeta=None):
        """Current live ``{doc_id: body}`` content of a draft's index."""

        dmeta = dmeta or self._revision_read_meta(name)
        index_dir = self._draft_index_dir(name)
        ix = windex.open_dir(index_dir)
        searcher = ix.searcher()
        try:
            id_field = dmeta["id_field"]
            body_field = dmeta["body_field"]
            return {
                stored[id_field]: stored[body_field]
                for stored in searcher.documents()
            }
        finally:
            searcher.close()

    def _revision_baseline_state(self, name):
        payload = self._revision_read_baseline(name)
        return {doc_id: body for doc_id, body in payload["documents"]}

    def _revision_formal_state_locked(self):
        """Current live formal ``{doc_id: body}`` content.

        The caller must hold ``self._lock``; the publish decision uses the
        same lock as every formal write, so the comparison is linearizable
        with respect to formal commits.
        """

        meta = self._meta
        searcher = self._ix.searcher()
        try:
            id_field = meta["id_field"]
            body_field = meta["body_field"]
            return {
                stored[id_field]: stored[body_field]
                for stored in searcher.documents()
            }
        finally:
            searcher.close()

    # -- draft search views --------------------------------------------------

    def _revision_open_view(self, name):
        from versioned_whoosh.library import View, _copy_tree_hardlink

        with self._lock:
            self._check_open()
            dmeta = self._revision_read_meta(name)
            index_dir = self._draft_index_dir(name)
            if not os.path.isdir(index_dir):
                from versioned_whoosh.library import CorruptionError

                raise CorruptionError(
                    "revision draft %r index is missing" % name
                )
            snap_root = self._draft_snapshots_dir(name)
            os.makedirs(snap_root, exist_ok=True)
            snap_path = os.path.join(snap_root, "snap_" + uuid.uuid4().hex)
            _copy_tree_hardlink(index_dir, snap_path)
            version = dmeta["base_version"]
            seq = dmeta["base_seq"]
            id_field = dmeta["id_field"]
            body_field = dmeta["body_field"]
            last_rev = int(dmeta.get("last_rev", 0))

        ix = windex.open_dir(snap_path)
        searcher = ix.searcher()
        view = View(snap_path, ix, searcher, version, seq, id_field, body_field)
        # Extra provenance so callers/diagnostics can tell draft views apart.
        view.draft_name = name
        view.draft_rev = last_rev
        view.is_revision_view = True
        from versioned_whoosh.library import _live_views

        _live_views.add(view)
        return view

    # -- publication decision ------------------------------------------------

    def _revision_decide_locked(self, name, dmeta):
        """Compute the three-way publication decision.

        Returns a dict with ``conflicts`` (list of RevisionConflict),
        ``adopt_ops`` (normalized batch ops that must be written formally)
        and ``already`` (ids whose formal content already equals the draft).
        """

        baseline = self._revision_baseline_state(name)
        draft_state = self._revision_index_state(name, dmeta)
        formal_state = self._revision_formal_state_locked()

        conflicts = []
        adopt_ops = []
        already = []
        # Union of ids: drafts may add manuals absent at creation and may
        # delete manuals that existed in the baseline.
        for doc_id in sorted(set(baseline) | set(draft_state)):
            original = baseline.get(doc_id)
            draft_body = draft_state.get(doc_id)
            if draft_body == original:
                # Draft left this manual at its creation content.  It is not
                # part of the publication's changes.
                continue
            current = formal_state.get(doc_id)
            if current == original:
                # Formal library is still at the creation state: adopt the
                # draft result (upsert body, or delete when the draft removed
                # the manual / added-then... draft_body is None here only for
                # a baseline manual the draft deleted).
                if draft_body is None:
                    adopt_ops.append([_OP_DELETE, doc_id, None])
                else:
                    adopt_ops.append([_OP_UPSERT, doc_id, draft_body])
            elif current == draft_body:
                # Someone (or an earlier equivalent publication) already
                # made the formal content equal to the draft result.
                already.append(doc_id)
            else:
                conflicts.append(
                    RevisionConflict(doc_id, original, draft_body, current)
                )
        return {
            "conflicts": conflicts,
            "adopt_ops": adopt_ops,
            "already": already,
        }

    # -- publication ---------------------------------------------------------

    def publish_revision(self, name):
        """Apply the whole named draft to the formal library.

        The decision is computed under the library write lock against the
        draft's final content, the immutable creation baseline and the
        current formal content.

        Returns a :class:`PublishResult`:

        * ``kind="conflict"`` with every conflicting id and its original,
          draft and current formal contents -- nothing is written and the
          draft remains editable;
        * ``kind="no_change"`` when there is nothing to commit (all changed
          ids already match formally or the draft is unchanged) -- no
          document commit and no mirror batch is produced;
        * ``kind="committed"`` with ``seq`` the single formal commit that
          contains exactly the ids needing adoption -- mirror feeds receive
          exactly that one batch of actual changes and later independent
          formal commits are preserved.

        The actual write set is checked against the existing editing-rights
        rules; if any id that would be written is currently held by a
        dispatch, :class:`~versioned_whoosh.dispatch.EditOwnershipError` is
        raised and the whole publication is rejected.

        A successful publication closes the draft for editing and is
        idempotent: calling this again with the same name (including after
        close/reopen) returns the original result.
        """

        _validate_revision_name(name)
        from versioned_whoosh.dispatch import EditOwnershipError  # noqa: F401

        with self._lock:
            self._check_open()
            dmeta = self._revision_read_meta(name)

            # Idempotent replay of an already completed publication (the
            # durable marker survives merge/checkpoint/switch/reopen).
            if dmeta["status"] == STATUS_PUBLISHED and dmeta.get("publication"):
                return _result_from_dict(dmeta["publication"])

            decision = self._revision_decide_locked(name, dmeta)
            if decision["conflicts"]:
                # Report all conflicts; persist nothing and leave the draft
                # fully editable.
                return PublishResult(
                    name=name,
                    kind=KIND_CONFLICT,
                    seq=None,
                    conflicts=tuple(decision["conflicts"]),
                    changes=(),
                )

            adopt_ops = decision["adopt_ops"]

            # Existing editing-rights limit applies to the ids the
            # publication would actually modify.  Check before any intent or
            # write so a rejected publication leaves no trace.
            if adopt_ops:
                self._guard_ordinary_write(adopt_ops)

            token = uuid.uuid4().hex
            changes = tuple(
                # Imported lazily to keep the module import cycle free.
                self._change_from_op(op, doc_id, body)
                for op, doc_id, body in adopt_ops
            )

            if not adopt_ops:
                # Nothing actually needs a formal document commit.  Record
                # the no-change publication atomically; this is itself the
                # complete, durable outcome.
                result = PublishResult(
                    name=name, kind=KIND_NO_CHANGE, seq=None,
                    conflicts=(), changes=(),
                )
                result_dict = _result_to_dict(result)
                dmeta["status"] = STATUS_PUBLISHED
                dmeta["publication"] = result_dict
                self._revision_write_meta(name, dmeta)
                self._revision_write_publish(name, {
                    "token": token,
                    "phase": "committed",
                    "kind": KIND_NO_CHANGE,
                    "seq": None,
                    "ops": [],
                    "result": result_dict,
                })
                return result

            # Non-empty publication.  Persist the decision/intent BEFORE the
            # formal commit so a crash at any point can reconcile via the
            # token carried by the commit's WAL record.
            self._revision_write_publish(name, {
                "token": token,
                "phase": "decided",
                "kind": KIND_COMMITTED,
                "ops": adopt_ops,
                "base_seq": dmeta["base_seq"],
            })
            # Fault-injection point: the durable decision intent exists but
            # the formal commit's WAL record has not been written yet.
            if self._test_hook is not None:
                self._test_hook("revision_publish_intent_written")

            record = {
                "type": "batch",
                "seq": self._meta["seq"] + 1,
                "gen": self._meta["gen"],
                "ops": adopt_ops,
                # Tie the formal commit back to this draft publication.
                "draft_publish": name,
                "publish_token": token,
            }
            seq = self._commit_locked(record)

            # Fault-injection point: the formal commit is fully durable
            # (WAL + journal + index + meta) but the draft's published
            # marker has not been written yet.  A crash here is reconciled
            # on reopen through the intent + token WAL record.
            if self._test_hook is not None:
                self._test_hook("revision_publish_committed")

            result = PublishResult(
                name=name,
                kind=KIND_COMMITTED,
                seq=seq,
                conflicts=(),
                changes=changes,
            )
            result_dict = _result_to_dict(result)
            dmeta = self._revision_read_meta(name)
            dmeta["status"] = STATUS_PUBLISHED
            dmeta["publication"] = result_dict
            self._revision_write_meta(name, dmeta)
            self._revision_write_publish(name, {
                "token": token,
                "phase": "committed",
                "kind": KIND_COMMITTED,
                "seq": seq,
                "ops": adopt_ops,
                "result": result_dict,
            })
            return result

    publish_draft = publish_revision
    publish_revision_draft = publish_revision
    publish_draft_revision = publish_revision
    apply_revision = publish_revision
    apply_draft = publish_revision
    submit_revision = publish_revision
    submit_draft = publish_revision
    release_revision = publish_revision
    release_draft = publish_revision
    publish = publish_revision

    @staticmethod
    def _change_from_op(op, doc_id, body):
        from versioned_whoosh.library import Change

        if op == _OP_DELETE:
            return Change(doc_id, None)
        return Change(doc_id, body)

    # -- crash recovery ------------------------------------------------------

    def _recover_revisions(self, wal_records):
        """Reconcile every draft after the host's WAL replay.

        Called from :meth:`Library._recover_inner` while the pre-truncation
        WAL records are still available.  Responsibilities:

        * sweep draft directories left by a crashed creation (no meta) and
          torn atomic-write temp files / dead view snapshots;
        * rebuild an unreadable draft index from baseline + edit log and
          replay confirmed draft edits idempotently;
        * reconcile an unresolved publication intent against the surviving
          WAL token batch: landed -> mark the draft published with the
          recovered sequence; not landed -> drop the intent and leave the
          draft editable for a fresh application.
        """

        from versioned_whoosh.library import (
            _fsync_dir,
            _index_openable,
            _live_views,
            _make_schema,
            _read_json_file,
            _write_file_atomic,
        )

        drafts_root = self._drafts_dir()
        if not os.path.isdir(drafts_root):
            return
        os.makedirs(drafts_root, exist_ok=True)

        # token -> WAL batch record for draft publications that survived.
        token_records = {}
        for rec in wal_records:
            if isinstance(rec, dict) and rec.get("type") == "batch" \
                    and rec.get("publish_token"):
                token_records[(rec.get("draft_publish"), rec["publish_token"])] = rec

        live_snap_paths = {
            v._snap_path for v in list(_live_views) if getattr(v, "_snap_path", None)
        }

        for name in sorted(os.listdir(drafts_root)):
            ddir = os.path.join(drafts_root, name)
            if not os.path.isdir(ddir) or name.startswith("snap_"):
                continue
            meta_path = os.path.join(ddir, DRAFT_META_FILENAME)
            if not os.path.exists(meta_path):
                # Creation never reached its durable meta write: the whole
                # directory is an unacknowledged creation.
                shutil.rmtree(ddir, ignore_errors=True)
                continue

            try:
                dmeta = _read_json_file(meta_path)
            except ValueError as e:
                from versioned_whoosh.library import CorruptionError

                raise CorruptionError(
                    "unreadable revision draft meta %r: %s" % (meta_path, e)
                )

            # Remove leftovers of interrupted atomic writes.
            for fname in os.listdir(ddir):
                fpath = os.path.join(ddir, fname)
                if os.path.isfile(fpath) and ".tmp." in fname:
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass

            # Drop view snapshots left by a previous process, keeping those
            # belonging to views still alive in this process.
            snap_root = os.path.join(ddir, DRAFT_SNAPSHOTS_DIRNAME)
            if os.path.isdir(snap_root):
                for sname in os.listdir(snap_root):
                    spath = os.path.join(snap_root, sname)
                    if os.path.isdir(spath) and spath not in live_snap_paths:
                        shutil.rmtree(spath, ignore_errors=True)

            # Recover the draft index and replay the edit log.
            self._revision_recover_index(ddir, dmeta)

            # Reconcile a publication intent.
            intent_path = os.path.join(ddir, DRAFT_PUBLISH_FILENAME)
            if not os.path.exists(intent_path):
                continue
            try:
                intent = _read_json_file(intent_path)
            except ValueError as e:
                from versioned_whoosh.library import CorruptionError

                raise CorruptionError(
                    "unreadable draft publish intent %r: %s" % (intent_path, e)
                )

            phase = intent.get("phase")
            if phase == "committed":
                # Normal completed publication (or one already reconciled):
                # make sure draft.json carries the same durable result.
                result_dict = intent.get("result")
                if result_dict is None:
                    result = _result_from_dict(
                        {"name": name, "kind": intent.get("kind", KIND_COMMITTED),
                         "seq": intent.get("seq"), "conflicts": (),
                         "changes": intent.get("ops", [])}
                    )
                    result_dict = _result_to_dict(result)
                if dmeta.get("status") != STATUS_PUBLISHED \
                        or dmeta.get("publication") != result_dict:
                    dmeta["status"] = STATUS_PUBLISHED
                    dmeta["publication"] = result_dict
                    self._revision_write_meta(name, dmeta)
                continue

            if phase != "decided":
                from versioned_whoosh.library import CorruptionError

                raise CorruptionError(
                    "malformed draft publish intent %r (phase=%r)"
                    % (intent_path, phase)
                )

            token = intent.get("token")
            wal_rec = token_records.get((name, token)) if token else None
            if wal_rec is not None:
                # The publication's formal batch survived in the WAL; the
                # host replay has applied (or will apply) it to the formal
                # index and the journal reconciliation rebuilt its mirror
                # batch.  Confirm the publication with the recovered seq.
                seq = wal_rec["seq"]
                ops = wal_rec.get("ops", intent.get("ops", []))
                result = PublishResult(
                    name=name,
                    kind=KIND_COMMITTED,
                    seq=seq,
                    conflicts=(),
                    changes=tuple(
                        self._change_from_op(op, doc_id, body)
                        for op, doc_id, body in ops
                    ),
                )
                result_dict = _result_to_dict(result)
                dmeta["status"] = STATUS_PUBLISHED
                dmeta["publication"] = result_dict
                self._revision_write_meta(name, dmeta)
                _write_file_atomic(intent_path, json.dumps({
                    "token": token,
                    "phase": "committed",
                    "kind": KIND_COMMITTED,
                    "seq": seq,
                    "ops": ops,
                    "result": result_dict,
                }, ensure_ascii=False, indent=1).encode("utf-8"))
            else:
                # The unanswered publication never made it into the durable
                # WAL (torn tail or crash before the append): treat it as
                # not having happened.  The draft returns to editing and a
                # fresh application decides against the recovered formal
                # state.
                try:
                    os.remove(intent_path)
                except OSError:
                    pass

    def _revision_recover_index(self, ddir, dmeta):
        """Ensure the draft Whoosh index is complete and replay edit log."""

        from versioned_whoosh.library import (
            _apply_final_state,
            _fsync_dir,
            _index_openable,
            _make_schema,
            _read_json_file,
            _write_to_index,
        )

        name = dmeta["name"]
        index_dir = os.path.join(ddir, DRAFT_INDEX_DIRNAME)
        analyzer_path = os.path.join(ddir, DRAFT_ANALYZER_FILENAME)
        baseline_path = os.path.join(ddir, DRAFT_BASELINE_FILENAME)

        if not (os.path.isdir(index_dir) and _index_openable(index_dir)):
            # Rebuild the draft index from the immutable baseline and the
            # persisted creation analyzer.
            if os.path.exists(index_dir):
                shutil.rmtree(index_dir, ignore_errors=True)
            os.makedirs(index_dir)
            with open(analyzer_path, "rb") as f:
                analyzer = pickle.loads(f.read())
            baseline = _read_json_file(baseline_path)
            ix = windex.create_in(
                index_dir,
                _make_schema(dmeta["id_field"], dmeta["body_field"], analyzer),
            )
            writer = ix.writer()
            try:
                for doc_id, body in baseline["documents"]:
                    writer.add_document(
                        **{dmeta["id_field"]: doc_id, dmeta["body_field"]: body}
                    )
                writer.commit()
            except Exception:
                try:
                    writer.cancel()
                except Exception:
                    pass
                raise
            _fsync_dir(index_dir)

        # Clean Whoosh TOC temp files / writer temp dirs in the draft index.
        for fname in os.listdir(index_dir):
            fpath = os.path.join(index_dir, fname)
            if ".toc." in fname or (os.path.isdir(fpath) and fname.endswith(".tmp")):
                if os.path.isdir(fpath):
                    shutil.rmtree(fpath, ignore_errors=True)
                else:
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass

        # Replay the edit log.  Every record is applied through
        # delete-by-id-then-add, and all batches are coalesced to their
        # final folded state, so replaying on every open is idempotent.
        log_path = os.path.join(ddir, DRAFT_EDIT_LOG_FILENAME)
        records, valid_len = _read_jsonl_records(log_path)
        if os.path.exists(log_path) and os.path.getsize(log_path) > valid_len:
            with open(log_path, "r+b") as f:
                f.truncate(valid_len)
        if records:
            final = {}
            max_rev = int(dmeta.get("next_rev", 1)) - 1
            for rec in records:
                max_rev = max(max_rev, int(rec.get("rev", 0)))
                for op, doc_id, body in rec["ops"]:
                    final[doc_id] = body if op == _OP_UPSERT else None
            if final:
                ix = windex.open_dir(index_dir)
                _write_to_index(
                    ix,
                    lambda w: _apply_final_state(
                        w, dmeta["id_field"], dmeta["body_field"], final
                    ),
                )
                _fsync_dir(index_dir)
            new_next = max_rev + 1
            if int(dmeta.get("next_rev", 1)) < new_next:
                dmeta["next_rev"] = new_next
                dmeta["last_rev"] = max_rev
                self._revision_write_meta(name, dmeta)
