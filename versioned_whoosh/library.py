"""A version-switchable document library on top of a Whoosh on-disk index.

This module wraps a plain Whoosh file index with:

* batch commits (add/update/delete) with a write-ahead log,
* read views that pin a consistent snapshot of committed content together
  with the analyzer ("rule version") that was in effect,
* rule-version switches: the operator submits a new version label plus a
  new (picklable) Whoosh analyzer for the body field.  The library
  reindexes all visible documents with the new analyzer in the background
  while writers keep committing; once the switch takes effect, every new
  view uses the new rules, and the hits of a view are exactly those of a
  freshly built Whoosh index using that analyzer over the same visible
  documents,
* crash recovery: committed document changes and committed rule switches
  survive an abrupt process exit; torn log tails and half-written index
  files are discarded; unconfirmed work may be redone.

On-disk layout under the library root::

    meta.json      committed state: seq, current generation, rule version
    wal.log        write-ahead log, one JSON record per line
    gen_<N>/       one Whoosh index directory per rule generation
    snapshots/     private snapshot copies used by open read views
    library.lock   advisory lock file (prevents two opens of one library)

There is a single logical entry point: the ``Library`` object.  Writes,
rule-version switches and view creation are all methods on it.
"""

from __future__ import annotations

import base64
import json
import os
import pickle
import shutil
import threading
import uuid
import weakref
from collections import namedtuple

from whoosh import index as windex
from whoosh import query as wquery
from whoosh.fields import ID, TEXT, Schema

from versioned_whoosh.dispatch import (
    REC_ASSIGN,
    Credential,
    DispatchError,
    DispatchMixin,
    EditOwnershipError,
    RequestConflictError,
    SubmissionResult,
    UnknownCredentialError,
    UnknownManualError,
)

__all__ = [
    "Library",
    "View",
    "Subscription",
    "Op",
    "Hit",
    "SearchResult",
    "InitialListing",
    "Document",
    "Change",
    "Batch",
    "Credential",
    "SubmissionResult",
    "LibraryError",
    "NotInitializedError",
    "AlreadyOpenError",
    "ClosedError",
    "CorruptionError",
    "DispatchError",
    "UnknownManualError",
    "UnknownCredentialError",
    "EditOwnershipError",
    "RequestConflictError",
    "PHASE_BEGAN",
    "PHASE_REINDEXED",
    "PHASE_CAUGHT_UP",
    "PHASE_CUTOVER",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

META_FILENAME = "meta.json"
WAL_FILENAME = "wal.log"
LOCK_FILENAME = "library.lock"
SNAPSHOTS_DIRNAME = "snapshots"
GEN_DIR_PREFIX = "gen_"

# Named subscriptions (mirror feeds) live under this directory.
SUBSCRIPTIONS_DIRNAME = "subscriptions"
# Durable per-commit change batches that lagging subscriptions may still
# need to fetch.  Each non-empty commit gets exactly one journal file.
JOURNAL_DIRNAME = "change_journal"
JOURNAL_FILE_PREFIX = "batch_"
JOURNAL_FILE_SUFFIX = ".json"
# 20 digits cover every sequence number that fits in 64 bits and keep the
# journal files sorted in commit order by filename.
JOURNAL_SEQ_WIDTH = 20
SUBSCRIPTION_STATE_FILENAME = "state.json"
SUBSCRIPTION_INITIAL_FILENAME = "initial.json"

OP_UPSERT = "upsert"
OP_DELETE = "delete"

DEFAULT_ID_FIELD = "doc_id"
DEFAULT_BODY_FIELD = "body"

# Switch phase names reported to the optional phase hook.
PHASE_BEGAN = "began"
PHASE_REINDEXED = "reindexed"
PHASE_CAUGHT_UP = "caught_up"
PHASE_CUTOVER = "cutover"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class LibraryError(Exception):
    """Base class for library errors."""


class NotInitializedError(LibraryError):
    """The given directory does not contain a library."""


class AlreadyOpenError(LibraryError):
    """The library is already open in this or another process."""


class ClosedError(LibraryError):
    """The library (or view) has been closed."""


class CorruptionError(LibraryError):
    """On-disk state is inconsistent in a way recovery cannot repair."""


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


class Op(namedtuple("Op", ["op", "doc_id", "body"])):
    """A single document operation inside a write batch.

    Use the constructors: ``Op.add(doc_id, body)``, ``Op.update(doc_id,
    body)`` and ``Op.delete(doc_id)``.  "add" and "update" behave the same
    (upsert): the body is stored under the id, replacing any previous one.
    Plain tuples like ``("add", id, body)`` or ``("delete", id)`` are
    accepted anywhere a list of operations is taken.
    """

    __slots__ = ()

    def __new__(cls, op, doc_id, body=None):
        return super(Op, cls).__new__(cls, op, doc_id, body)

    @staticmethod
    def add(doc_id, body):
        return Op("add", doc_id, body)

    @staticmethod
    def update(doc_id, body):
        return Op("update", doc_id, body)

    @staticmethod
    def delete(doc_id):
        return Op("delete", doc_id, None)


class Hit(namedtuple("Hit", ["doc_id", "body"])):
    """One matching document: its stable id and its stored body text."""

    __slots__ = ()


class SearchResult(namedtuple("SearchResult", ["version", "hits"])):
    """Search outcome.

    ``version`` is the rule version used by the read view that produced
    this result; ``hits`` is a list of :class:`Hit` objects.
    """

    __slots__ = ()

    def doc_ids(self):
        return [h.doc_id for h in self.hits]


class Document(namedtuple("Document", ["doc_id", "body"])):
    """One entry of a subscription's initial document listing."""

    __slots__ = ()


class InitialListing(namedtuple("InitialListing", ["seq", "documents"])):
    """A subscription's initial, self-contained snapshot.

    ``seq`` is the commit sequence number the listing was taken at;
    ``documents`` is a list of :class:`Document` objects giving the full
    committed content (every live id and its body) at that sequence.
    The same listing is returned on every reconnect with the same name
    until the subscriber confirms having applied it.
    """

    __slots__ = ()

    def doc_ids(self):
        return [d.doc_id for d in self.documents]


class Change(namedtuple("Change", ["doc_id", "body"])):
    """One document change inside a change :class:`Batch`.

    ``body`` is the new body text for an upsert, or ``None`` when the
    document was deleted.  Within one batch, each changed id appears only
    once, carrying its final outcome of that commit.
    """

    __slots__ = ()

    @property
    def deleted(self):
        """True when this change is a deletion marker."""

        return self.body is None


class Batch(namedtuple("Batch", ["seq", "changes"])):
    """One indivisible commit delivered to a subscription.

    ``seq`` is the original commit sequence number; ``changes`` is a list
    of :class:`Change` objects giving the complete outcome of that commit.
    Batches are delivered in commit order and are never split, skipped or
    merged with neighbouring commits.
    """

    __slots__ = ()

    def as_dict(self):
        """The batch as a ``{doc_id: body-or-None}`` final-state mapping."""

        return {c.doc_id: c.body for c in self.changes}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _fsync_dir(path):
    """fsync every regular file under *path* and the directories themselves.

    Process crashes are covered by the operating system page cache; this
    additionally guards against machine crashes.
    """

    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            fd = os.open(os.path.join(dirpath, name), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = os.open(dirpath, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_file_atomic(path, data):
    """Write *data* (bytes) to *path* atomically (temp file + rename)."""

    tmp = "%s.tmp.%s" % (path, uuid.uuid4().hex)
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dirfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def _copy_tree_hardlink(src, dst):
    """Copy all regular files of *src* into *dst* using hard links.

    Falls back to a real copy where hard links are unavailable.  Whoosh
    segment files are immutable and the TOC is replaced atomically, so the
    resulting directory is a stable point-in-time snapshot.  Subdirectories
    (transient writer temp dirs) are skipped.
    """

    os.makedirs(dst)
    for name in os.listdir(src):
        s = os.path.join(src, name)
        if not os.path.isfile(s):
            continue
        d = os.path.join(dst, name)
        try:
            os.link(s, d)
        except OSError:
            shutil.copy2(s, d)


def _encode_record(rec):
    return (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")


def _read_wal(path):
    """Read complete WAL records.

    Returns ``(records, valid_length)`` where ``valid_length`` is the byte
    offset just past the last complete record.  A torn tail (a final line
    without a terminating newline, or one that does not parse) is reported
    via ``valid_length`` so the caller can truncate it.  A corrupt record
    anywhere else raises :class:`CorruptionError`.
    """

    records = []
    if not os.path.exists(path):
        return records, 0
    with open(path, "rb") as f:
        data = f.read()
    pos = 0
    lines = data.split(b"\n")
    # If the file ends with "\n", the last element is b"" (not a record).
    for i, line in enumerate(lines):
        last = i == len(lines) - 1
        if line == b"":
            if last:
                break
            raise CorruptionError("empty line inside WAL at offset %d" % pos)
        offset = pos
        pos += len(line) + 1
        if last and not data.endswith(b"\n"):
            # Torn tail: an unterminated final line.  Ignore it.
            pos = offset
            break
        try:
            rec = json.loads(line.decode("utf-8"))
        except ValueError:
            if last:
                # Torn tail: partial record.  Ignore it.
                pos = offset
                break
            raise CorruptionError("corrupt WAL record at offset %d" % offset)
        if not isinstance(rec, dict) or "type" not in rec:
            raise CorruptionError("malformed WAL record at offset %d" % offset)
        required = {
            "batch": ("seq", "gen", "ops"),
            "switch_begin": ("seq", "new_gen", "version"),
            "switch_commit": ("seq", "new_gen", "version"),
            # A credentialed submission is a "batch" record carrying the
            # extra credential/request fields below; "assign" records only
            # move editing rights and never change document content.
            "assign": ("seq", "dispatch_seq", "credential_id", "crew", "manual_ids"),
        }.get(rec["type"])
        if required is None or any(k not in rec for k in required):
            raise CorruptionError(
                "malformed WAL record at offset %d" % offset
            )
        records.append(rec)
    return records, pos


def _normalize_ops(ops):
    """Validate and normalize a write batch.

    Accepts Op objects or plain tuples.  Returns a list of
    ``[op, doc_id, body]`` triples with at most one entry per document id
    (the last operation in the batch wins).
    """

    final = {}
    for raw in ops:
        if isinstance(raw, Op):
            op, doc_id, body = raw.op, raw.doc_id, raw.body
        else:
            parts = list(raw)
            if len(parts) == 2:
                op, doc_id, body = parts[0], parts[1], None
            elif len(parts) == 3:
                op, doc_id, body = parts
            else:
                raise ValueError("malformed operation %r" % (raw,))
        if op in ("add", "update", "upsert", OP_UPSERT):
            kind = OP_UPSERT
        elif op in ("delete", OP_DELETE):
            kind = OP_DELETE
        else:
            raise ValueError("unknown operation %r" % (op,))
        if not isinstance(doc_id, str) or not doc_id:
            raise ValueError("document id must be a non-empty string")
        if kind == OP_UPSERT and not isinstance(body, str):
            raise ValueError("add/update requires a body string")
        final[doc_id] = body if kind == OP_UPSERT else None
    return [
        [OP_UPSERT, doc_id, body] if body is not None else [OP_DELETE, doc_id, None]
        for doc_id, body in final.items()
    ]


def _apply_final_state(writer, id_field, body_field, final):
    """Apply a {doc_id: body-or-None} mapping to an open Whoosh writer.

    Every affected id is first deleted (so re-applying the same batch is
    idempotent), then the surviving bodies are added.
    """

    for doc_id in final:
        writer.delete_by_term(id_field, doc_id)
    for doc_id, body in final.items():
        if body is not None:
            writer.add_document(**{id_field: doc_id, body_field: body})


def _apply_normalized(writer, id_field, body_field, norm_ops):
    final = {}
    for op, doc_id, body in norm_ops:
        final[doc_id] = body if op == OP_UPSERT else None
    _apply_final_state(writer, id_field, body_field, final)


def _coalesce_batches(batches):
    """Merge several normalized batches into one {doc_id: body-or-None}."""

    final = {}
    for norm_ops in batches:
        for op, doc_id, body in norm_ops:
            final[doc_id] = body if op == OP_UPSERT else None
    return final


def _write_to_index(ix, apply_fn):
    """Open a Whoosh writer on *ix*, run *apply_fn* on it, and commit.

    On any error the writer is cancelled so the index write lock is
    released before the exception propagates.
    """

    writer = ix.writer()
    try:
        apply_fn(writer)
        writer.commit()
    except Exception:
        try:
            writer.cancel()
        except Exception:
            pass
        raise


def _term_query(schema, fieldname, word):
    """Build a Whoosh query for a single word against *fieldname*.

    The word is run through the field's analyzer (query mode).  No tokens
    means "matches nothing"; several tokens are ANDed.
    """

    field = schema[fieldname]
    texts = list(
        field.process_text(word, mode="query", tokenize=True, removestops=True)
    )
    if not texts:
        return None
    if len(texts) == 1:
        return wquery.Term(fieldname, texts[0])
    return wquery.And([wquery.Term(fieldname, t) for t in texts])


def _phrase_query(schema, fieldname, phrase):
    """Build a Whoosh phrase query for *phrase* against *fieldname*."""

    field = schema[fieldname]
    words = [t.text for t in field.tokenize(phrase, mode="query")]
    if not words:
        return None
    if len(words) == 1:
        return wquery.Term(fieldname, words[0])
    return wquery.Phrase(fieldname, words, slop=1)


def _make_schema(id_field, body_field, analyzer):
    return Schema(
        **{
            id_field: ID(unique=True, stored=True),
            body_field: TEXT(stored=True, analyzer=analyzer),
        }
    )


def _validate_version(version):
    if not isinstance(version, str) or not version:
        raise ValueError("version must be a non-empty string")


def _validate_analyzer(analyzer):
    try:
        pickle.dumps(analyzer)
    except Exception as e:
        raise ValueError("analyzer must be picklable so it can persist: %s" % e)


def _persist_analyzer(gen_dir, analyzer):
    with open(os.path.join(gen_dir, "analyzer.pkl"), "wb") as f:
        f.write(pickle.dumps(analyzer))


def _encode_meta(meta):
    return json.dumps(meta, ensure_ascii=False, indent=1).encode("utf-8")


def _index_openable(gen_dir):
    try:
        ix = windex.open_dir(gen_dir)
        reader = ix.reader()
        reader.close()
        return True
    except Exception:
        return False


def _validate_subscription_name(name):
    """A subscription name must be a safe single path component."""

    if not isinstance(name, str) or not name:
        raise ValueError("subscription name must be a non-empty string")
    if name in (".", "..") or os.sep in name or (os.altsep and os.altsep in name):
        raise ValueError("invalid subscription name %r" % name)
    if "/" in name or "\0" in name:
        raise ValueError("invalid subscription name %r" % name)


def _journal_filename(seq):
    return JOURNAL_FILE_PREFIX + str(seq).zfill(JOURNAL_SEQ_WIDTH) + JOURNAL_FILE_SUFFIX


def _journal_seq_of(filename):
    """Parse a journal filename into its sequence number, else ``None``."""

    if not (
        filename.startswith(JOURNAL_FILE_PREFIX)
        and filename.endswith(JOURNAL_FILE_SUFFIX)
    ):
        return None
    middle = filename[
        len(JOURNAL_FILE_PREFIX): len(filename) - len(JOURNAL_FILE_SUFFIX)
    ]
    if len(middle) != JOURNAL_SEQ_WIDTH or not middle.isdigit():
        return None
    return int(middle)


def _journal_path(root, seq):
    return os.path.join(root, JOURNAL_DIRNAME, _journal_filename(seq))


def _read_json_file(path):
    with open(path, "rb") as f:
        return json.loads(f.read().decode("utf-8"))


def _decode_batch_record(rec):
    """Turn a stored batch record (WAL or journal JSON) into a Batch."""

    changes = []
    for op, doc_id, body in rec["ops"]:
        if op == OP_UPSERT:
            changes.append(Change(doc_id, body))
        elif op == OP_DELETE:
            changes.append(Change(doc_id, None))
        else:  # pragma: no cover - defensive; writers only emit the two kinds
            raise CorruptionError("unknown journal operation %r" % op)
    return Batch(rec["seq"], changes)


# Registry of libraries open in this process (root path -> Library), and of
# live views (so a same-process reopen does not delete their snapshots).
_registry_lock = threading.Lock()
_open_libraries = {}
_live_views = weakref.WeakSet()


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------


class View(object):
    """A pinned read view: one committed content snapshot plus its rules.

    A view keeps returning its original hits and bodies no matter what
    happens afterwards (more commits, a rule-version switch, segment
    merges).  Views are independent of the library once opened.
    """

    def __init__(self, snap_path, ix, searcher, version, seq, id_field, body_field):
        self._snap_path = snap_path
        self._ix = ix
        self._searcher = searcher
        self._version = version
        self._seq = seq
        self._id_field = id_field
        self._body_field = body_field
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def version(self):
        """The rule version used by this view."""
        return self._version

    @property
    def seq(self):
        """The commit sequence number this view is pinned at."""
        return self._seq

    def _check_open(self):
        if self._closed:
            raise ClosedError("view is closed")

    def search(self, text):
        """Search the body field.

        *text* is either a single word (a term query) or a double-quoted
        phrase (a phrase query).  Returns a :class:`SearchResult`.
        """

        self._check_open()
        if not isinstance(text, str):
            raise ValueError("query text must be a string")
        text = text.strip()
        if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
            return self.search_phrase(text[1:-1])
        if not text or any(c.isspace() for c in text):
            raise ValueError(
                'only single words or "double quoted phrases" are supported'
            )
        return self.search_term(text)

    def search_term(self, word):
        """Search for a single word in the body field."""

        self._check_open()
        q = _term_query(self._searcher.schema, self._body_field, word)
        return self._run(q)

    def search_phrase(self, phrase):
        """Search for a phrase in the body field."""

        self._check_open()
        q = _phrase_query(self._searcher.schema, self._body_field, phrase)
        return self._run(q)

    def _run(self, q):
        if q is None:
            return SearchResult(self._version, [])
        results = self._searcher.search(q, limit=None)
        hits = []
        for h in results:
            fields = h.fields()
            hits.append(
                Hit(doc_id=fields.get(self._id_field),
                    body=fields.get(self._body_field))
            )
        return SearchResult(self._version, hits)

    def close(self):
        """Release the view's private snapshot.  Safe to call twice."""

        if self._closed:
            return
        self._closed = True
        try:
            self._searcher.close()
        except Exception:
            pass
        # Drop references to the whole reader graph so its file handles
        # (Whoosh mmaps the segment files) are released promptly instead of
        # waiting for garbage collection.
        self._searcher = None
        self._ix = None
        if self._snap_path is not None:
            shutil.rmtree(self._snap_path, ignore_errors=True)
            self._snap_path = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Named subscription
# ---------------------------------------------------------------------------


class Subscription(object):
    """A durable, named change feed for one mirror site.

    Obtain one with :meth:`Library.subscribe`.  A subscription starts with
    an :class:`InitialListing`: a complete, self-contained snapshot of the
    committed content at one sequence number.  Reconnecting with the same
    name before the listing is confirmed returns the very same listing.
    Once :meth:`confirm_initial` has been called, :meth:`read_batches`
    returns the per-commit change batches that follow it, in commit order,
    one indivisible :class:`Batch` per commit that actually changed a
    document.

    Progress is identified by sequence numbers and persisted at every
    confirmation, so a process can close the library, reopen it and resume
    exactly where it stopped.  Confirming an already-applied position never
    moves the subscription backwards.
    """

    def __init__(self, lib, name):
        self._lib = lib
        self._name = name
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check_open(self):
        if self._closed:
            raise ClosedError("subscription %r is closed" % self._name)
        self._lib._check_open()

    @property
    def name(self):
        """The subscription's persistent name."""

        return self._name

    def _state(self):
        self._check_open()
        with self._lib._lock:
            return self._lib._subscription_read_state(self._name)

    @property
    def seq(self):
        """The sequence number the feed is pinned at.

        Before the initial listing is confirmed this is the listing's
        sequence number; afterwards it is the last sequence confirmed via
        :meth:`confirm` (initially the same number).
        """

        return self._state()["confirmed_seq"]

    @property
    def initial_confirmed(self):
        """Whether the initial listing has been applied and confirmed."""

        return bool(self._state()["initial_confirmed"])

    def initial_listing(self):
        """Return this subscription's :class:`InitialListing`.

        The same listing is returned every time until it is confirmed, even
        across library close/reopen and intervening commits, merges and
        checkpoints.
        """

        self._check_open()
        with self._lib._lock:
            return self._lib._subscription_initial_listing(self._name)

    def confirm_initial(self):
        """Record that the initial listing has been applied.

        Idempotent: a second call is a no-op.  After this call the
        subscription is positioned at the listing's sequence number and
        change batches can be read from there onwards.
        """

        self._check_open()
        with self._lib._lock:
            self._lib._subscription_confirm_initial(self._name)

    def read_batches(self, limit=None):
        """Return the next change batches after the confirmed position.

        Each returned :class:`Batch` is one whole commit with its original
        sequence number; batches are returned in commit order and are never
        split, skipped or merged.  Commits that only change search rules,
        merge index segments or are empty produce no batch.  Returns an
        empty list when no new document-changing commit exists yet; the
        unread batches are kept and returned identically on the next call.

        *limit*, if given, caps how many batches are returned (the oldest
        ones first); the rest stay unread.
        """

        self._check_open()
        with self._lib._lock:
            return self._lib._subscription_read_batches(self._name, limit)

    def confirm(self, seq):
        """Record that every change up to and including *seq* is applied.

        Confirming a sequence that is not ahead of the current position is
        a no-op, so re-confirming applied work can never move the
        subscription backwards.  Raises :class:`ValueError` if *seq* names
        a commit the library does not know (beyond the last commit or a
        batch already reclaimed by all subscribers -- which cannot happen
        while this subscription still needs it).
        """

        self._check_open()
        with self._lib._lock:
            self._lib._subscription_confirm(self._name, seq)

    def close(self):
        """Close this read handle.

        The durable subscription and its progress are kept; reopen it with
        :meth:`Library.subscribe` using the same name.  Safe to call twice.
        """

        self._closed = True

    def __repr__(self):
        try:
            state = self._state()
            pos = state["confirmed_seq"]
            initial = state["initial_confirmed"]
        except Exception:
            pos, initial = "?", "?"
        return "Subscription(name=%r, seq=%r, initial_confirmed=%r)" % (
            self._name,
            pos,
            initial,
        )


# ---------------------------------------------------------------------------
# Write batch helper
# ---------------------------------------------------------------------------


class _Batch(object):
    """Collects operations; committed as a single batch on context exit."""

    def __init__(self, lib):
        self._lib = lib
        self._ops = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self._lib.commit(self._ops)
        return False

    def add(self, doc_id, body):
        self._ops.append(Op("add", doc_id, body))

    def update(self, doc_id, body):
        self._ops.append(Op("update", doc_id, body))

    def delete(self, doc_id):
        self._ops.append(Op("delete", doc_id, None))


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------

# Imported late (after the module-level helpers and data types above are
# defined) because revisions.py imports library helpers lazily and the
# revision mixin only needs the host class at subclass definition time.
from versioned_whoosh.revisions import RevisionMixin  # noqa: E402


class Library(RevisionMixin, DispatchMixin, object):
    """The single logical entry point of the versioned document library.

    Use :meth:`create` to start a new empty library, :meth:`adopt` to take
    over an existing Whoosh index directory, and :meth:`open` to reopen a
    library (reopening also performs crash recovery).

    In addition to ordinary batch commits, read views, rule-version
    switches and mirror subscriptions, the library supports editing-rights
    dispatch (:meth:`assign`) and credentialed crew submissions
    (:meth:`submit_updates`); see :mod:`versioned_whoosh.dispatch`.  It
    also supports named revision drafts (:meth:`create_revision`,
    :meth:`RevisionDraft.open_view`, :meth:`publish_revision`); see
    :mod:`versioned_whoosh.revisions`.
    """

    # -- construction ------------------------------------------------------

    def __init__(self, root):
        self._root = os.path.abspath(root)
        self._lock = threading.RLock()
        self._switch_lock = threading.Lock()
        self._closed = False
        self._switch = None  # dict(gen=..., queue=[...]) while switching
        self._ix = None
        self._wal_fd = None
        self._meta = None
        self._lock_fd = None
        # Editing-rights dispatch state (credentials, ownership, request
        # idempotency).  Initialized before recovery so WAL replay can apply
        # assign records and credentialed batches as it encounters them.
        self._dispatch_init()
        # Optional fault-injection hook for tests: called with a phase name
        # inside commit/switch critical sections (e.g. "batch_wal_written",
        # "switch_commit_written", "assign_wal_written").  A test may raise
        # or kill the process here to simulate a crash at a precise point.
        self._test_hook = None
        self._recover()

    @classmethod
    def open(cls, root):
        """Open an existing library, recovering from any crash."""

        return cls(root)

    @classmethod
    def create(cls, root, analyzer, version="v1", id_field=DEFAULT_ID_FIELD,
               body_field=DEFAULT_BODY_FIELD):
        """Create a new, empty library at *root*.

        *analyzer* is the Whoosh analyzer for the body field (the initial
        rule version); *version* is its label.  Both are persisted.
        """

        _validate_version(version)
        _validate_analyzer(analyzer)
        root = os.path.abspath(root)
        if os.path.exists(root) and os.listdir(root):
            raise LibraryError("directory %r is not empty" % root)
        os.makedirs(root, exist_ok=True)
        gen_dir = os.path.join(root, GEN_DIR_PREFIX + "1")
        os.makedirs(gen_dir)
        windex.create_in(gen_dir, _make_schema(id_field, body_field, analyzer))
        _persist_analyzer(gen_dir, analyzer)
        _fsync_dir(gen_dir)
        meta = {
            "seq": 0,
            "gen": 1,
            "version": version,
            "next_gen": 2,
            "id_field": id_field,
            "body_field": body_field,
        }
        _write_file_atomic(os.path.join(root, META_FILENAME), _encode_meta(meta))
        open(os.path.join(root, WAL_FILENAME), "ab").close()
        os.makedirs(os.path.join(root, SNAPSHOTS_DIRNAME), exist_ok=True)
        os.makedirs(os.path.join(root, JOURNAL_DIRNAME), exist_ok=True)
        os.makedirs(os.path.join(root, SUBSCRIPTIONS_DIRNAME), exist_ok=True)
        _fsync_dir(root)
        return cls(root)

    @classmethod
    def adopt(cls, root, source_index_dir, version="v1",
              id_field=DEFAULT_ID_FIELD, body_field=DEFAULT_BODY_FIELD):
        """Take over an existing Whoosh index directory as a library.

        The index at *source_index_dir* is copied into the new library as
        the first generation; its current analyzer becomes the initial rule
        version.  The index's schema must contain a unique, stored id field
        and a stored, analyzed body field (field names are configurable).
        """

        _validate_version(version)
        root = os.path.abspath(root)
        source_index_dir = os.path.abspath(source_index_dir)
        if os.path.exists(root) and os.listdir(root):
            raise LibraryError("directory %r is not empty" % root)
        try:
            src_ix = windex.open_dir(source_index_dir)
        except Exception as e:
            raise ValueError("%r is not a readable Whoosh index: %s"
                             % (source_index_dir, e))
        schema = src_ix.schema
        names = schema.names()
        if id_field not in names:
            raise ValueError("index has no id field %r" % id_field)
        idf = schema[id_field]
        if not getattr(idf, "unique", False) or not getattr(idf, "stored", False):
            raise ValueError("id field %r must be unique and stored" % id_field)
        if body_field not in names:
            raise ValueError("index has no body field %r" % body_field)
        bf = schema[body_field]
        if not getattr(bf, "stored", False):
            raise ValueError("body field %r must be stored" % body_field)
        if getattr(bf, "analyzer", None) is None:
            raise ValueError("body field %r must have an analyzer" % body_field)
        os.makedirs(root, exist_ok=True)
        gen_dir = os.path.join(root, GEN_DIR_PREFIX + "1")
        shutil.copytree(source_index_dir, gen_dir)
        _fsync_dir(gen_dir)
        meta = {
            "seq": 0,
            "gen": 1,
            "version": version,
            "next_gen": 2,
            "id_field": id_field,
            "body_field": body_field,
        }
        _write_file_atomic(os.path.join(root, META_FILENAME), _encode_meta(meta))
        open(os.path.join(root, WAL_FILENAME), "ab").close()
        os.makedirs(os.path.join(root, SNAPSHOTS_DIRNAME), exist_ok=True)
        os.makedirs(os.path.join(root, JOURNAL_DIRNAME), exist_ok=True)
        os.makedirs(os.path.join(root, SUBSCRIPTIONS_DIRNAME), exist_ok=True)
        _fsync_dir(root)
        return cls(root)

    # -- properties --------------------------------------------------------

    @property
    def current_version(self):
        """The rule version currently in effect for new views."""

        with self._lock:
            return self._meta["version"]

    @property
    def last_seq(self):
        """The sequence number of the last committed batch."""

        with self._lock:
            return self._meta["seq"]

    @property
    def closed(self):
        return self._closed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- internal state helpers --------------------------------------------

    def _check_open(self):
        if self._closed:
            raise ClosedError("library is closed")

    def _gen_dir(self, gen=None):
        gen = self._meta["gen"] if gen is None else gen
        return os.path.join(self._root, GEN_DIR_PREFIX + str(gen))

    def _write_meta(self):
        _write_file_atomic(
            os.path.join(self._root, META_FILENAME), _encode_meta(self._meta)
        )

    def _wal_append(self, rec):
        data = _encode_record(rec)
        os.write(self._wal_fd, data)
        os.fsync(self._wal_fd)

    # -- subscription journal and state --------------------------------------

    def _journal_dir(self):
        return os.path.join(self._root, JOURNAL_DIRNAME)

    def _subscriptions_dir(self):
        return os.path.join(self._root, SUBSCRIPTIONS_DIRNAME)

    def _subscription_dir(self, name):
        return os.path.join(self._subscriptions_dir(), name)

    def _journal_append(self, seq, norm_ops):
        """Durably store one document-changing commit in the journal."""

        path = _journal_path(self._root, seq)
        data = json.dumps(
            {"seq": seq, "ops": norm_ops}, ensure_ascii=False
        ).encode("utf-8")
        _write_file_atomic(path, data)

    def _subscription_state_path(self, name):
        return os.path.join(
            self._subscription_dir(name), SUBSCRIPTION_STATE_FILENAME
        )

    def _subscription_initial_path(self, name):
        return os.path.join(
            self._subscription_dir(name), SUBSCRIPTION_INITIAL_FILENAME
        )

    def _subscription_read_state(self, name):
        path = self._subscription_state_path(name)
        if not os.path.exists(path):
            raise LibraryError("no subscription named %r" % name)
        try:
            state = _read_json_file(path)
        except ValueError as e:
            raise CorruptionError(
                "unreadable subscription state %r: %s" % (path, e)
            )
        for key in ("name", "initial_seq", "confirmed_seq", "initial_confirmed"):
            if key not in state:
                raise CorruptionError(
                    "malformed subscription state %r" % path
                )
        return state

    def _subscription_write_state(self, name, state):
        _write_file_atomic(
            self._subscription_state_path(name),
            json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8"),
        )

    def _subscription_initial_listing(self, name):
        state = self._subscription_read_state(name)
        path = self._subscription_initial_path(name)
        if not os.path.exists(path):
            raise CorruptionError(
                "initial listing of subscription %r is gone before confirmation"
                % name
            )
        try:
            payload = _read_json_file(path)
        except ValueError as e:
            raise CorruptionError("unreadable initial listing %r: %s" % (path, e))
        documents = [Document(doc_id, body) for doc_id, body in payload["documents"]]
        return InitialListing(payload["seq"], documents)

    def _subscription_confirm_initial(self, name):
        state = self._subscription_read_state(name)
        if state["initial_confirmed"]:
            return
        state["initial_confirmed"] = True
        state["confirmed_seq"] = state["initial_seq"]
        self._subscription_write_state(name, state)

    def _subscription_read_batches(self, name, limit):
        state = self._subscription_read_state(name)
        if not state["initial_confirmed"]:
            raise LibraryError(
                "subscription %r must confirm its initial listing first" % name
            )
        if limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
                raise ValueError("limit must be a positive integer")
        journal_dir = self._journal_dir()
        if not os.path.isdir(journal_dir):
            return []
        seqs = sorted(
            s for s in (_journal_seq_of(n) for n in os.listdir(journal_dir))
            if s is not None
        )
        out = []
        next_seq = state["confirmed_seq"] + 1
        for seq in seqs:
            if seq < next_seq:
                continue
            if seq != next_seq:
                # A batch this feed still needs was reclaimed or lost: the
                # delivered stream would have a hole, which must never be
                # silently skipped.
                raise CorruptionError(
                    "journal batch %d missing for subscription %r"
                    % (next_seq, name)
                )
            try:
                rec = _read_json_file(_journal_path(self._root, seq))
            except ValueError as e:
                raise CorruptionError("unreadable journal batch %d: %s" % (seq, e))
            out.append(_decode_batch_record(rec))
            next_seq += 1
            if limit is not None and len(out) >= limit:
                break
        return out

    def _subscription_confirm(self, name, seq):
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise ValueError("seq must be a non-negative integer")
        state = self._subscription_read_state(name)
        if not state["initial_confirmed"]:
            raise LibraryError(
                "subscription %r must confirm its initial listing first" % name
            )
        if seq <= state["confirmed_seq"]:
            # Re-confirming applied work must never move progress backwards.
            return
        if seq > self._meta["seq"]:
            raise ValueError(
                "cannot confirm seq %d: last committed seq is %d"
                % (seq, self._meta["seq"])
            )
        if not os.path.exists(_journal_path(self._root, seq)):
            raise ValueError(
                "cannot confirm seq %d: that batch is no longer available" % seq
            )
        state["confirmed_seq"] = seq
        self._subscription_write_state(name, state)

    def _all_subscription_states(self):
        root = self._subscriptions_dir()
        if not os.path.isdir(root):
            return []
        states = []
        for name in os.listdir(root):
            state_path = os.path.join(root, name, SUBSCRIPTION_STATE_FILENAME)
            if not os.path.exists(state_path):
                continue
            try:
                state = _read_json_file(state_path)
            except ValueError as e:
                raise CorruptionError(
                    "unreadable subscription state %r: %s" % (state_path, e)
                )
            states.append(state)
        return states

    def _subscription_watermark(self):
        """The lowest confirmed sequence across all registered subscriptions.

        History up to and including the watermark is safe to reclaim;
        returns ``None`` when there are no registered subscriptions.
        """

        states = self._all_subscription_states()
        if not states:
            return None
        return min(s["confirmed_seq"] for s in states)

    # -- writes --------------------------------------------------------------

    def commit(self, ops):
        """Commit one batch of document operations through the ordinary entry.

        *ops* is an iterable of :class:`Op` objects or plain tuples:
        ``("add", doc_id, body)``, ``("update", doc_id, body)`` and
        ``("delete", doc_id)``.  The whole batch becomes visible to new
        views atomically.  Returns the commit sequence number.

        Manuals currently locked by a dispatch cannot be changed this way:
        they must be edited with the holding credential via
        :meth:`submit_updates`.  Manuals not under any dispatch keep using
        these ordinary operations exactly as before.
        """

        norm_ops = _normalize_ops(ops)
        with self._lock:
            self._check_open()
            if not norm_ops:
                return self._meta["seq"]
            self._guard_ordinary_write(norm_ops)
            return self._commit_locked(
                {"type": "batch",
                 "seq": self._meta["seq"] + 1,
                 "gen": self._meta["gen"],
                 "ops": norm_ops}
            )

    def _commit_locked(self, record):
        """Durably apply one fully built batch WAL *record*.

        The caller already holds :attr:`_lock` (and, for credentialed
        submissions, has verified ownership).  The record is written first
        and fsynced; everything derived from it -- the mirror journal, the
        Whoosh index, dispatch idempotency state and meta -- then follows in
        that order, so recovery always reconstructs one consistent commit.
        Returns the record's sequence number.
        """

        meta = self._meta
        seq = record["seq"]
        norm_ops = record["ops"]
        # Consume the sequence number immediately: even if this commit
        # fails partway, later commits use higher numbers, so the WAL
        # always replays as one clean prefix of the commit order.
        meta["seq"] = seq
        self._wal_append(record)
        # Persist the change into the durable subscription journal
        # before the index write: a crash between the two leaves the
        # journal entry recoverable from the WAL on reopen, while a
        # batch missing here could never be delivered to a mirror.
        self._journal_append(seq, norm_ops)
        if self._test_hook is not None:
            self._test_hook("batch_wal_written")
        _write_to_index(
            self._ix,
            lambda w: _apply_normalized(
                w, meta["id_field"], meta["body_field"], norm_ops
            ),
        )
        _fsync_dir(self._gen_dir())
        if self._switch is not None:
            self._switch["queue"].append(norm_ops)
        # A credentialed batch also makes its request idempotent from now
        # on.  This stays in the same critical section and is captured by
        # the dispatch snapshot written just below / on the next checkpoint,
        # while the WAL record alone is enough to restore it on recovery.
        if "credential_id" in record:
            self._dispatch_apply_submit_record(record)
            self._dispatch_write_snapshot()
        self._write_meta()
        return seq

    def add(self, doc_id, body):
        """Commit a single-document add (upsert)."""

        return self.commit([Op("add", doc_id, body)])

    def update(self, doc_id, body):
        """Commit a single-document update (upsert)."""

        return self.commit([Op("update", doc_id, body)])

    def delete(self, doc_id):
        """Commit a single-document delete."""

        return self.commit([Op("delete", doc_id, None)])

    def batch(self):
        """Return a context manager collecting operations into one commit."""

        return _Batch(self)

    # -- search views --------------------------------------------------------

    def open_view(self):
        """Open a read view pinned at the current committed state.

        The view keeps its own private snapshot of the index; it is not
        affected by later commits, switches, merges, or the library being
        closed.  Close it with :meth:`View.close` when done.
        """

        with self._lock:
            self._check_open()
            meta = self._meta
            snap_path = os.path.join(
                self._root, SNAPSHOTS_DIRNAME, "snap_" + uuid.uuid4().hex
            )
            _copy_tree_hardlink(self._gen_dir(), snap_path)
            version = meta["version"]
            seq = meta["seq"]
            id_field = meta["id_field"]
            body_field = meta["body_field"]
        ix = windex.open_dir(snap_path)
        searcher = ix.searcher()
        view = View(snap_path, ix, searcher, version, seq, id_field, body_field)
        _live_views.add(view)
        return view

    # -- named subscriptions --------------------------------------------------

    def subscribe(self, name):
        """Open (or resume) a durable named change subscription.

        A new subscription receives an :class:`InitialListing` -- the full
        committed content at the current commit, pinned to that sequence
        number -- which can be read slowly while the central library keeps
        accepting commits.  Reconnecting with the same *name* before the
        listing is confirmed returns the same listing; after
        :meth:`Subscription.confirm_initial`, the same handle resumes
        reading per-commit change batches from the pinned sequence onwards.

        Subscriptions are independent: two names may be initialized at two
        different commits, each confirms its own continuous prefix, and one
        subscription pausing does not block any other one.
        """

        _validate_subscription_name(name)
        with self._lock:
            self._check_open()
            sub_dir = self._subscription_dir(name)
            state_path = self._subscription_state_path(name)
            if os.path.exists(state_path):
                return Subscription(self, name)

            os.makedirs(sub_dir, exist_ok=True)
            meta = self._meta
            seq = meta["seq"]
            id_field = meta["id_field"]
            body_field = meta["body_field"]

            # Pin the current generation with a hard-link snapshot (the same
            # mechanism read views use): the listing is built from immutable
            # segment files, so later commits, segment merges and even
            # generation deletion cannot change what this subscription got.
            snap_path = os.path.join(
                self._subscriptions_dir(),
                "snap_" + uuid.uuid4().hex + "_" + name,
            )
            _copy_tree_hardlink(self._gen_dir(), snap_path)
            try:
                snap_ix = windex.open_dir(snap_path)
                searcher = snap_ix.searcher()
                try:
                    documents = [
                        (stored[id_field], stored[body_field])
                        for stored in sorted(
                            searcher.documents(), key=lambda d: d[id_field]
                        )
                    ]
                finally:
                    searcher.close()
            finally:
                shutil.rmtree(snap_path, ignore_errors=True)

            _write_file_atomic(
                self._subscription_initial_path(name),
                json.dumps(
                    {"seq": seq, "documents": documents}, ensure_ascii=False
                ).encode("utf-8"),
            )
            state = {
                "name": name,
                "initial_seq": seq,
                # Before the listing is confirmed the feed position is the
                # listing itself; no change batch is delivered yet.
                "confirmed_seq": seq,
                "initial_confirmed": False,
            }
            self._subscription_write_state(name, state)
            return Subscription(self, name)

    def drop_subscription(self, name):
        """Permanently remove a subscription and its retained feed state.

        After this call the name is unknown; a later :meth:`subscribe` with
        it starts a fresh initial listing at the current commit.  Dropping
        an unknown name is a no-op.
        """

        _validate_subscription_name(name)
        with self._lock:
            self._check_open()
            sub_dir = self._subscription_dir(name)
            if os.path.isdir(sub_dir):
                shutil.rmtree(sub_dir, ignore_errors=True)

    # -- rule version switch -------------------------------------------------

    def switch_version(self, version, analyzer, _phase_hook=None):
        """Switch the library to a new rule version.

        *version* is the new version label (it must differ from the current
        one); *analyzer* is the new Whoosh analyzer for the body field and
        must be picklable so it can be persisted.

        All currently visible documents are reindexed with the new analyzer
        in the background; writers may keep committing while this runs.
        When the switch takes effect, every new view uses the new rules and
        includes every document committed so far.  Returns True once the
        switch is durable.  Returns False if another switch is already in
        progress (only one switch is handled at a time).

        *_phase_hook* is an optional callable invoked with phase names
        ("began", "reindexed", "caught_up", "cutover"); it exists for tests
        and diagnostics and runs outside the write lock.
        """

        _validate_version(version)
        _validate_analyzer(analyzer)
        with self._lock:
            self._check_open()
            if version == self._meta["version"]:
                raise ValueError("version %r is already in effect" % version)
        if not self._switch_lock.acquire(False):
            return False
        try:
            try:
                self._switch_inner(version, analyzer, _phase_hook)
            except Exception:
                # A failed switch leaves no in-progress state behind; the
                # orphaned generation directory is removed on next open.
                with self._lock:
                    self._switch = None
                raise
            return True
        finally:
            self._switch_lock.release()

    def _switch_inner(self, version, analyzer, phase_hook):
        with self._lock:
            self._check_open()
            if version == self._meta["version"]:
                raise ValueError("version %r is already in effect" % version)
            meta = self._meta
            new_gen = meta["next_gen"]
            meta["next_gen"] = new_gen + 1
            self._write_meta()
            self._wal_append(
                {
                    "type": "switch_begin",
                    "seq": meta["seq"],
                    "new_gen": new_gen,
                    "version": version,
                    "analyzer": base64.b64encode(pickle.dumps(analyzer)).decode("ascii"),
                }
            )
            new_dir = self._gen_dir(new_gen)
            os.makedirs(new_dir)
            windex.create_in(
                new_dir,
                _make_schema(meta["id_field"], meta["body_field"], analyzer),
            )
            _persist_analyzer(new_dir, analyzer)
            _fsync_dir(new_dir)
            snap_path = os.path.join(
                self._root, SNAPSHOTS_DIRNAME, "reindex_" + uuid.uuid4().hex
            )
            _copy_tree_hardlink(self._gen_dir(), snap_path)
            self._switch = {"gen": new_gen, "queue": []}
            id_field = meta["id_field"]
            body_field = meta["body_field"]
        if phase_hook:
            phase_hook(PHASE_BEGAN)

        # Bulk reindex from the pinned snapshot (no lock held).
        snap_ix = windex.open_dir(snap_path)
        snap_searcher = snap_ix.searcher()
        new_ix = windex.open_dir(new_dir)
        try:
            count = 0
            writer = new_ix.writer()
            try:
                for stored in snap_searcher.documents():
                    writer.add_document(
                        **{id_field: stored[id_field], body_field: stored[body_field]}
                    )
                    count += 1
                    if count % 5000 == 0:
                        writer.commit()
                        writer = new_ix.writer()
                writer.commit()
            except Exception:
                try:
                    writer.cancel()
                except Exception:
                    pass
                raise
        finally:
            snap_searcher.close()
            shutil.rmtree(snap_path, ignore_errors=True)
        if phase_hook:
            phase_hook(PHASE_REINDEXED)

        # Catch up with batches committed while reindexing.
        while True:
            with self._lock:
                pending = self._switch["queue"]
                self._switch["queue"] = []
            if not pending:
                break
            final = _coalesce_batches(pending)
            _write_to_index(
                new_ix, lambda w: _apply_final_state(w, id_field, body_field, final)
            )
        if phase_hook:
            phase_hook(PHASE_CAUGHT_UP)

        # Cut over: brief lock, drain the tail, flip the current generation.
        with self._lock:
            self._check_open()
            pending = self._switch["queue"]
            self._switch["queue"] = []
            if pending:
                final = _coalesce_batches(pending)
                _write_to_index(
                    new_ix,
                    lambda w: _apply_final_state(w, id_field, body_field, final),
                )
            _fsync_dir(new_dir)
            cutover_seq = self._meta["seq"]
            self._wal_append(
                {
                    "type": "switch_commit",
                    "seq": cutover_seq,
                    "new_gen": new_gen,
                    "version": version,
                }
            )
            if self._test_hook is not None:
                self._test_hook("switch_commit_written")
            old_dir = self._gen_dir()
            self._meta["gen"] = new_gen
            self._meta["version"] = version
            self._write_meta()
            self._ix = new_ix
            self._switch = None
        if phase_hook:
            phase_hook(PHASE_CUTOVER)
        shutil.rmtree(old_dir, ignore_errors=True)

    # -- maintenance ---------------------------------------------------------

    def merge(self):
        """Merge the current generation's index segments into one.

        This never changes the logical content; open views and concurrent
        commits are unaffected.
        """

        with self._lock:
            self._check_open()
            self._ix.optimize()
            _fsync_dir(self._gen_dir())

    def checkpoint(self):
        """Reclaim history every registered subscription has confirmed.

        The change-journal batches and initial listings whose sequence is at
        or below the minimum confirmed position of all subscriptions are
        deleted, releasing the disk they occupy; batches a lagging
        subscription still needs are retained.  The write-ahead log is then
        truncated, as the durable meta state plus the surviving journal
        cover everything still outstanding.
        """

        with self._lock:
            self._check_open()
            watermark = self._subscription_watermark()
            if watermark is not None:
                journal_dir = self._journal_dir()
                if os.path.isdir(journal_dir):
                    for fname in os.listdir(journal_dir):
                        seq = _journal_seq_of(fname)
                        if seq is not None and seq <= watermark:
                            try:
                                os.remove(os.path.join(journal_dir, fname))
                            except OSError:
                                pass
                # A confirmed initial listing is part of the same reclaimable
                # prefix; an unconfirmed one must survive every checkpoint.
                for state in self._all_subscription_states():
                    if state["initial_confirmed"]:
                        initial_path = os.path.join(
                            self._subscription_dir(state["name"]),
                            SUBSCRIPTION_INITIAL_FILENAME,
                        )
                        if os.path.exists(initial_path):
                            try:
                                os.remove(initial_path)
                            except OSError:
                                pass
                dirfd = os.open(self._root, os.O_RDONLY)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
            # The dispatch snapshot must be durable before the WAL records
            # that carry assigns and credentialed requests are dropped, so a
            # crash after the truncation still restores every credential,
            # ownership mapping and idempotent request.
            self._dispatch_write_snapshot()
            os.ftruncate(self._wal_fd, 0)
            os.fsync(self._wal_fd)

    def close(self):
        """Close the library.  Open views remain usable."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._wal_fd is not None:
                try:
                    os.close(self._wal_fd)
                except OSError:
                    pass
                self._wal_fd = None
            if self._lock_fd is not None:
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass
                self._lock_fd = None
        with _registry_lock:
            if _open_libraries.get(self._root) is self:
                del _open_libraries[self._root]

    # -- recovery --------------------------------------------------------------

    def _recover(self):
        root = self._root
        try:
            self._recover_inner(root)
        except Exception:
            # Do not leak file descriptors when recovery/open fails.
            for fd in (self._wal_fd, self._lock_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._wal_fd = None
            self._lock_fd = None
            raise

    def _recover_inner(self, root):
        if not os.path.isdir(root):
            raise NotInitializedError("no library at %r" % root)

        # Prevent two live opens of the same library (this process and
        # others).  The OS lock is released automatically if we die.
        with _registry_lock:
            if root in _open_libraries:
                raise AlreadyOpenError("library at %r is already open" % root)
        lock_path = os.path.join(root, LOCK_FILENAME)
        self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            import fcntl

            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            pass  # no fcntl on this platform; the in-process registry helps
        except OSError:
            raise AlreadyOpenError("library at %r is already open" % root)

        meta_path = os.path.join(root, META_FILENAME)
        if not os.path.exists(meta_path):
            raise NotInitializedError("no library at %r" % root)
        try:
            with open(meta_path, "rb") as f:
                self._meta = json.loads(f.read().decode("utf-8"))
        except ValueError as e:
            raise CorruptionError("unreadable meta file %r: %s" % (meta_path, e))

        wal_path = os.path.join(root, WAL_FILENAME)
        records, valid_len = _read_wal(wal_path)
        if os.path.exists(wal_path) and os.path.getsize(wal_path) > valid_len:
            # Discard a torn tail left by a crashed write.
            with open(wal_path, "r+b") as f:
                f.truncate(valid_len)

        # Start dispatch recovery from the durable snapshot (this is all that
        # remains after a checkpoint truncated the WAL), then let the surviving
        # WAL replay below overwrite/extend it with anything newer.
        self._dispatch_load_snapshot()

        meta = self._meta

        # Work out which generation directories the WAL still refers to, so
        # only generations nothing can need anymore are deleted.
        keep = {GEN_DIR_PREFIX + str(meta["gen"])}
        for rec in records:
            if rec["type"] == "batch":
                keep.add(GEN_DIR_PREFIX + str(rec["gen"]))
            elif rec["type"] == "switch_commit":
                keep.add(GEN_DIR_PREFIX + str(rec["new_gen"]))
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if (
                name.startswith(GEN_DIR_PREFIX)
                and os.path.isdir(path)
                and name not in keep
            ):
                shutil.rmtree(path, ignore_errors=True)

        # Replay: batches not yet reflected in meta, then switch commits.
        # Dispatch records ("assign" and credentialed batches) are applied in
        # the same forward pass, so recovered editing rights and idempotency
        # state correspond to exactly the recovered commit order.
        changed = False
        for rec in records:
            rtype = rec["type"]
            if rtype == "batch":
                if rec["seq"] > meta["seq"]:
                    gen_dir = os.path.join(root, GEN_DIR_PREFIX + str(rec["gen"]))
                    if not os.path.isdir(gen_dir):
                        raise CorruptionError(
                            "WAL batch %r refers to missing generation %r"
                            % (rec["seq"], rec["gen"])
                        )
                    ix = windex.open_dir(gen_dir)
                    _write_to_index(
                        ix,
                        lambda w, r=rec: _apply_normalized(
                            w, meta["id_field"], meta["body_field"], r["ops"]
                        ),
                    )
                    meta["seq"] = rec["seq"]
                    changed = True
                # Restore request idempotency for every surviving
                # credentialed batch, including ones already reflected in
                # meta (their request must stay replayable after this open).
                if "credential_id" in rec:
                    self._dispatch_apply_submit_record(rec)
            elif rtype == REC_ASSIGN:
                # A surviving assign record is a confirmed dispatch even if
                # its snapshot write was lost; replay rebuilds ownership.
                self._dispatch_apply_assign_record(rec)
                changed = True
            elif rtype == "switch_commit":
                new_gen = rec["new_gen"]
                if new_gen != meta["gen"] and rec["seq"] >= meta["seq"]:
                    new_dir = os.path.join(root, GEN_DIR_PREFIX + str(new_gen))
                    if os.path.isdir(new_dir) and _index_openable(new_dir):
                        meta["gen"] = new_gen
                        meta["version"] = rec["version"]
                        meta["seq"] = rec["seq"]
                        changed = True
                    # else: the generation is gone; the switch is discarded
                    # (it was never confirmed to the operator).
            # "switch_begin" records need no action: an unfinished switch is
            # simply abandoned.

        # Persist the replayed state before deleting anything, so a crash
        # here can always be repaired by the WAL on the next open.
        if changed:
            self._write_meta()
            self._dispatch_write_snapshot()
            _fsync_dir(os.path.join(root, GEN_DIR_PREFIX + str(meta["gen"])))
        elif not os.path.exists(self._dispatch_state_path()):
            # No replay changed anything, but an older library may never have
            # written a dispatch snapshot; create an empty one so the state
            # file always matches the recovered maps.
            self._dispatch_write_snapshot()

        # Delete generations that are no longer current.
        current_dir_name = GEN_DIR_PREFIX + str(meta["gen"])
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if (
                name.startswith(GEN_DIR_PREFIX)
                and os.path.isdir(path)
                and name != current_dir_name
            ):
                shutil.rmtree(path, ignore_errors=True)

        # Remove torn TOC temp files and transient writer temp dirs from the
        # current generation; Whoosh ignores them, but keep things tidy.
        current_dir = os.path.join(root, current_dir_name)
        for name in os.listdir(current_dir):
            path = os.path.join(current_dir, name)
            if ".toc." in name or (os.path.isdir(path) and name.endswith(".tmp")):
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    try:
                        os.remove(path)
                    except OSError:
                        pass

        # Remove view snapshots left behind by a previous process.  Snapshots
        # belonging to views that are still alive in this process are kept.
        snap_root = os.path.join(root, SNAPSHOTS_DIRNAME)
        if os.path.isdir(snap_root):
            live_paths = {v._snap_path for v in list(_live_views) if v._snap_path}
            for name in os.listdir(snap_root):
                path = os.path.join(snap_root, name)
                if os.path.isdir(path) and path not in live_paths:
                    shutil.rmtree(path, ignore_errors=True)

        self._recover_subscriptions(records)

        # Reconcile named revision drafts: replay draft edit logs, rebuild
        # damaged draft indexes from their baselines and resolve any
        # publication intent against the surviving WAL token batches.  Must
        # run while the pre-truncation WAL records are available.
        self._recover_revisions(records)

        # The forward replay above (on top of the loaded snapshot) is the
        # source of truth for credentials, ownership and idempotency; persist
        # those rebuilt maps as the dispatch snapshot before dropping the WAL
        # records that describe them.
        self._dispatch_write_snapshot()

        # The WAL is now fully reflected in meta; start it afresh.
        self._wal_fd = os.open(wal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.ftruncate(self._wal_fd, 0)
        os.fsync(self._wal_fd)

        # Open the current generation index and make sure it is readable.
        self._ix = windex.open_dir(current_dir)
        reader = self._ix.reader()
        reader.close()

        with _registry_lock:
            _open_libraries[root] = self

    def _recover_subscriptions(self, wal_records):
        """Reconcile the change journal and subscription state with recovery.

        The replayed WAL determines the recovered library's one commit
        history, ending at ``meta.seq``.  Every deliverable journal batch
        must belong to that same history:

        * a batch whose WAL record survived but whose journal write did not
          is rebuilt from the WAL (journal writes are atomic temp+rename,
          so a partial file can never be mistaken for a batch),
        * a journal batch beyond the recovered last commit is removed --
          its commit never made it into the recovered history,
        * the remaining batches are checked for one continuous prefix,
        * half-created subscriptions and crashed initial-listing snapshots
          are removed, and every surviving subscription is checked against
          the journal so no feed points at a hole.
        """

        root = self._root
        meta = self._meta
        final_seq = meta["seq"]
        os.makedirs(self._journal_dir(), exist_ok=True)
        os.makedirs(self._subscriptions_dir(), exist_ok=True)

        # Rebuild any journal entry that the WAL confirms but the journal
        # lost to a crash between the two writes.
        wal_batches = {
            rec["seq"]: rec["ops"]
            for rec in wal_records
            if rec["type"] == "batch" and rec["seq"] <= final_seq
        }
        journal_dir = self._journal_dir()
        journal_seqs = set()
        for fname in os.listdir(journal_dir):
            seq = _journal_seq_of(fname)
            if seq is None:
                # Temp files of an interrupted atomic write.
                try:
                    os.remove(os.path.join(journal_dir, fname))
                except OSError:
                    pass
                continue
            if seq > final_seq:
                # The commit this batch belonged to did not survive.
                try:
                    os.remove(os.path.join(journal_dir, fname))
                except OSError:
                    pass
                continue
            journal_seqs.add(seq)
        for seq, ops in wal_batches.items():
            if seq not in journal_seqs:
                _write_file_atomic(_journal_path(root, seq),
                                   json.dumps({"seq": seq, "ops": ops},
                                              ensure_ascii=False).encode("utf-8"))
                journal_seqs.add(seq)

        # The surviving journal must be one continuous prefix of the commit
        # history ending no later than the recovered last commit.
        surviving = sorted(journal_seqs)
        if surviving:
            expected = surviving[0]
            for seq in surviving:
                if seq != expected:
                    raise CorruptionError(
                        "change journal has a hole: expected batch %d, found %d"
                        % (expected, seq)
                    )
                expected += 1
                try:
                    _read_json_file(_journal_path(root, seq))
                except ValueError as e:
                    raise CorruptionError(
                        "unreadable journal batch %d: %s" % (seq, e)
                    )

        # Clean up subscriptions that died while being created, and any
        # hard-link snapshot left by a crash during initial-listing build.
        subs_root = self._subscriptions_dir()
        for name in os.listdir(subs_root):
            path = os.path.join(subs_root, name)
            if not os.path.isdir(path):
                continue
            if name.startswith("snap_"):
                shutil.rmtree(path, ignore_errors=True)
                continue
            state_path = os.path.join(path, SUBSCRIPTION_STATE_FILENAME)
            if not os.path.exists(state_path):
                # Subscription registration never completed atomically.
                shutil.rmtree(path, ignore_errors=True)
                continue
            try:
                state = _read_json_file(state_path)
            except ValueError as e:
                raise CorruptionError(
                    "unreadable subscription state %r: %s" % (state_path, e)
                )
            for key in ("name", "initial_seq", "confirmed_seq",
                        "initial_confirmed"):
                if key not in state:
                    raise CorruptionError(
                        "malformed subscription state %r" % state_path
                    )
            if not state["initial_confirmed"]:
                initial_path = os.path.join(path, SUBSCRIPTION_INITIAL_FILENAME)
                if not os.path.exists(initial_path):
                    raise CorruptionError(
                        "subscription %r lost its unconfirmed initial listing"
                        % name
                    )
                try:
                    listing = _read_json_file(initial_path)
                except ValueError as e:
                    raise CorruptionError(
                        "unreadable initial listing %r: %s" % (initial_path, e)
                    )
                if listing.get("seq") != state["initial_seq"]:
                    raise CorruptionError(
                        "initial listing of subscription %r is mismatched" % name
                    )
            elif state["confirmed_seq"] < final_seq:
                # A streaming feed must be able to fetch every batch after
                # its confirmed position from this same history.
                needed = state["confirmed_seq"] + 1
                if needed not in journal_seqs:
                    raise CorruptionError(
                        "subscription %r needs batch %d which the recovered "
                        "journal does not contain" % (name, needed)
                    )

    # -- dunder ----------------------------------------------------------------

    def __repr__(self):
        return "Library(%r, version=%r, seq=%r)" % (
            self._root,
            self._meta["version"] if self._meta else None,
            self._meta["seq"] if self._meta else None,
        )
