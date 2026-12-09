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

__all__ = [
    "Library",
    "View",
    "Op",
    "Hit",
    "SearchResult",
    "LibraryError",
    "NotInitializedError",
    "AlreadyOpenError",
    "ClosedError",
    "CorruptionError",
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


class Library(object):
    """The single logical entry point of the versioned document library.

    Use :meth:`create` to start a new empty library, :meth:`adopt` to take
    over an existing Whoosh index directory, and :meth:`open` to reopen a
    library (reopening also performs crash recovery).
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
        # Optional fault-injection hook for tests: called with a phase name
        # inside commit/switch critical sections (e.g. "batch_wal_written",
        # "switch_commit_written").  A test may raise or kill the process
        # here to simulate a crash at a precise point.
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

    # -- writes --------------------------------------------------------------

    def commit(self, ops):
        """Commit one batch of document operations.

        *ops* is an iterable of :class:`Op` objects or plain tuples:
        ``("add", doc_id, body)``, ``("update", doc_id, body)`` and
        ``("delete", doc_id)``.  The whole batch becomes visible to new
        views atomically.  Returns the commit sequence number.
        """

        norm_ops = _normalize_ops(ops)
        with self._lock:
            self._check_open()
            if not norm_ops:
                return self._meta["seq"]
            meta = self._meta
            seq = meta["seq"] + 1
            # Consume the sequence number immediately: even if this commit
            # fails partway, later commits use higher numbers, so the WAL
            # always replays as one clean prefix of the commit order.
            meta["seq"] = seq
            self._wal_append(
                {"type": "batch", "seq": seq, "gen": meta["gen"], "ops": norm_ops}
            )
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
        """Truncate the write-ahead log once the meta state covers it."""

        with self._lock:
            self._check_open()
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
            _fsync_dir(os.path.join(root, GEN_DIR_PREFIX + str(meta["gen"])))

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

    # -- dunder ----------------------------------------------------------------

    def __repr__(self):
        return "Library(%r, version=%r, seq=%r)" % (
            self._root,
            self._meta["version"] if self._meta else None,
            self._meta["seq"] if self._meta else None,
        )
