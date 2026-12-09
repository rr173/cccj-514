"""Test suite for versioned_whoosh.

Run with::

    PYTHONPATH=/workspace/src:/workspace python3 -m unittest discover -s versioned_whoosh_tests -v
"""

import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from versioned_whoosh import (
    AlreadyOpenError,
    ClosedError,
    Library,
    LibraryError,
    NotInitializedError,
    Op,
    PHASE_BEGAN,
    PHASE_CUTOVER,
    PHASE_REINDEXED,
)
from versioned_whoosh.library import _encode_record, _phrase_query, _term_query
from whoosh import index as windex
from whoosh.analysis import LowercaseFilter, RegexTokenizer, StandardAnalyzer
from whoosh.fields import ID, TEXT, Schema
from whoosh.filedb.filestore import RamStorage

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

# Old rule: the stock StandardAnalyzer splits "MS-19" into "ms" and "19".
OLD_ANALYZER = StandardAnalyzer()
# New rule: keep device codes like "MS-19" as a single token.
NEW_ANALYZER = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()

V1 = "v1-split"
V2 = "v2-hyphen"


def fresh_hits(analyzer, docs, query_text, id_field="doc_id", body_field="body"):
    """The hit set of a freshly built plain Whoosh index.

    *docs* maps doc ids to bodies.  The query is built exactly the way the
    library builds it, so the comparison is about index content, not query
    parsing.
    """

    schema = Schema(
        **{
            id_field: ID(unique=True, stored=True),
            body_field: TEXT(stored=True, analyzer=analyzer),
        }
    )
    ix = RamStorage().create_index(schema)
    writer = ix.writer()
    for doc_id, body in docs.items():
        writer.add_document(**{id_field: doc_id, body_field: body})
    writer.commit()
    searcher = ix.searcher()
    text = query_text.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        q = _phrase_query(schema, body_field, text[1:-1])
    else:
        q = _term_query(schema, body_field, text)
    if q is None:
        return set()
    return {h[id_field] for h in searcher.search(q, limit=None)}


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vwhoosh_")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Basic operations
# ---------------------------------------------------------------------------


class TestBasicOps(TempDirTestCase):
    def test_term_and_phrase_search(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.commit(
            [
                Op.add("m/001", "MS-19 meter reading"),
                Op.add("m/002", "hello world meter"),
                Op.add("m/003", "unrelated content"),
            ]
        )
        with lib.open_view() as view:
            r = view.search("meter")
            self.assertEqual(r.version, V1)
            self.assertEqual(sorted(r.doc_ids()), ["m/001", "m/002"])
            bodies = {h.doc_id: h.body for h in r.hits}
            self.assertEqual(bodies["m/001"], "MS-19 meter reading")
            r2 = view.search('"MS-19 meter"')
            self.assertEqual(r2.doc_ids(), ["m/001"])
            r3 = view.search_phrase("hello world")
            self.assertEqual(r3.doc_ids(), ["m/002"])
            r4 = view.search_term("nonexistent")
            self.assertEqual(r4.doc_ids(), [])
        lib.close()

    def test_add_update_delete(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "first body")
        lib.update("a", "second body with meter")
        lib.add("b", "to be deleted meter")
        lib.delete("b")
        with lib.open_view() as view:
            r = view.search("meter")
            self.assertEqual(sorted(r.doc_ids()), ["a"])
            self.assertEqual(r.hits[0].body, "second body with meter")
            self.assertEqual(view.search("first").doc_ids(), [])
        lib.close()

    def test_batch_context_manager(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        with lib.batch() as b:
            b.add("a", "meter one")
            b.update("b", "meter two")
            b.delete("c")
        with lib.open_view() as view:
            self.assertEqual(sorted(view.search("meter").doc_ids()), ["a", "b"])
        lib.close()

    def test_batch_is_one_commit(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        seq0 = lib.last_seq
        seq = lib.commit([("add", "a", "one"), ("add", "b", "two")])
        self.assertEqual(seq, seq0 + 1)
        with lib.open_view() as view:
            self.assertEqual(view.seq, seq)
        lib.close()

    def test_last_op_wins_within_batch(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.commit([("add", "a", "old body"), ("update", "a", "new body meter")])
        with lib.open_view() as view:
            r = view.search("meter")
            self.assertEqual(r.doc_ids(), ["a"])
            self.assertEqual(r.hits[0].body, "new body meter")
        lib.close()

    def test_invalid_ops_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        for bad in [
            [("add", "", "body")],
            [("add", None, "body")],
            [("add", 123, "body")],
            [("add", "a", None)],
            [("add", "a", 42)],
            [("frobnicate", "a", "body")],
            [("add",)],
        ]:
            with self.assertRaises(ValueError, msg=bad):
                lib.commit(bad)
        # Nothing was committed.
        self.assertEqual(lib.last_seq, 0)
        lib.close()

    def test_multiword_unquoted_query_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "some body")
        with lib.open_view() as view:
            with self.assertRaises(ValueError):
                view.search("two words")
            with self.assertRaises(ValueError):
                view.search("")
        lib.close()

    def test_closed_library_and_view(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "body")
        view = lib.open_view()
        lib.close()
        with self.assertRaises(ClosedError):
            lib.commit([("add", "b", "x")])
        with self.assertRaises(ClosedError):
            lib.open_view()
        with self.assertRaises(ClosedError):
            lib.merge()
        with self.assertRaises(ClosedError):
            lib.switch_version(V2, NEW_ANALYZER)
        # The view outlives the library and still answers.
        self.assertEqual(view.search("body").doc_ids(), ["a"])
        view.close()
        with self.assertRaises(ClosedError):
            view.search("body")
        # Closing twice is fine.
        view.close()

    def test_double_open_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        with self.assertRaises(AlreadyOpenError):
            Library.open(self.root)
        lib.close()
        lib2 = Library.open(self.root)
        lib2.close()

    def test_open_nonexistent(self):
        with self.assertRaises(NotInitializedError):
            Library.open(os.path.join(self.root, "nope"))

    def test_create_on_nonempty_dir_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.close()
        with self.assertRaises(LibraryError):
            Library.create(self.root, OLD_ANALYZER, version=V1)


# ---------------------------------------------------------------------------
# The MS-19 scenario
# ---------------------------------------------------------------------------


class TestMS19Scenario(TempDirTestCase):
    def _adopted_library_with_old_manual(self):
        # Build a plain Whoosh index with the old (hyphen-splitting) rules
        # and one manual, then adopt it into a library.
        src = os.path.join(self.root, "old_index")
        os.makedirs(src)
        schema = Schema(
            doc_id=ID(unique=True, stored=True),
            body=TEXT(stored=True, analyzer=OLD_ANALYZER),
        )
        ix = windex.create_in(src, schema)
        writer = ix.writer()
        writer.add_document(doc_id="manuals/001", body="MS-19 meter")
        writer.commit()
        return Library.adopt(
            os.path.join(self.root, "lib"), src, version=V1
        )

    def test_ms19_full_scenario(self):
        lib = self._adopted_library_with_old_manual()

        # Before the switch: old rules.  "MS-19 meter" is tokenized as
        # (ms, 19, meter) at both index and query time, so the phrase hits.
        with lib.open_view() as view:
            self.assertEqual(view.version, V1)
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["manuals/001"])

        # Switch to the hyphen-preserving rules.  While the switch runs,
        # another manual with the same body is committed.
        def during_switch(phase):
            if phase == PHASE_BEGAN:
                lib.add("manuals/002", "MS-19 meter")

        ok = lib.switch_version(V2, NEW_ANALYZER, _phase_hook=during_switch)
        self.assertTrue(ok)
        self.assertEqual(lib.current_version, V2)

        # After the switch, the phrase uses the new rules on ALL documents:
        # the old manual (reindexed) and the one added during the switch.
        with lib.open_view() as view:
            self.assertEqual(view.version, V2)
            r = view.search('"MS-19 meter"')
            self.assertEqual(
                sorted(r.doc_ids()), ["manuals/001", "manuals/002"]
            )
            self.assertEqual(r.version, V2)
            # Term search treats MS-19 as one token now.
            self.assertEqual(
                sorted(view.search("MS-19").doc_ids()),
                ["manuals/001", "manuals/002"],
            )

        # A document whose body only *looks* similar must not be found by
        # the new rules (the phrase needs the single token "ms-19").
        lib.add("manuals/003", "MS 19 meter")
        with lib.open_view() as view:
            self.assertEqual(
                sorted(view.search('"MS-19 meter"').doc_ids()),
                ["manuals/001", "manuals/002"],
            )
            # But under the old rules it would have matched; verify that the
            # fresh-index comparison agrees with the view in both versions.
            docs = {
                "manuals/001": "MS-19 meter",
                "manuals/002": "MS-19 meter",
                "manuals/003": "MS 19 meter",
            }
            self.assertEqual(
                set(view.search('"MS-19 meter"').doc_ids()),
                fresh_hits(NEW_ANALYZER, docs, '"MS-19 meter"'),
            )
            self.assertEqual(
                fresh_hits(OLD_ANALYZER, docs, '"MS-19 meter"'),
                {"manuals/001", "manuals/002", "manuals/003"},
            )
        lib.close()

    def test_old_view_keeps_old_rules_after_switch(self):
        lib = self._adopted_library_with_old_manual()
        old_view = lib.open_view()
        ok = lib.switch_version(V2, NEW_ANALYZER)
        self.assertTrue(ok)
        lib.add("manuals/002", "MS-19 meter")
        # The old view still uses the old rules and the old content.
        self.assertEqual(old_view.version, V1)
        self.assertEqual(old_view.search('"MS-19 meter"').doc_ids(), ["manuals/001"])
        self.assertEqual(old_view.search("MS-19").doc_ids(), ["manuals/001"])
        old_view.close()
        lib.close()


# ---------------------------------------------------------------------------
# View pinning
# ---------------------------------------------------------------------------


class TestViewPinning(TempDirTestCase):
    def test_view_pinned_across_commits(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "meter one")
        view = lib.open_view()
        lib.add("b", "meter two")
        lib.delete("a")
        # The pinned view still sees the old state, including the deleted doc.
        self.assertEqual(view.search("meter").doc_ids(), ["a"])
        self.assertEqual(view.seq, 1)
        # A new view sees the new state.
        with lib.open_view() as view2:
            self.assertEqual(view2.search("meter").doc_ids(), ["b"])
            self.assertEqual(view2.seq, 3)
        view.close()
        lib.close()

    def test_view_pinned_across_switch(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        view = lib.open_view()
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        lib.add("b", "MS-19 meter")
        # Old view: old rules, old content; new view: new rules, all docs.
        self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        self.assertEqual(view.version, V1)
        with lib.open_view() as view2:
            self.assertEqual(
                sorted(view2.search('"MS-19 meter"').doc_ids()), ["a", "b"]
            )
            self.assertEqual(view2.version, V2)
        view.close()
        lib.close()

    def test_view_pinned_across_merge(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        for i in range(6):
            lib.add("doc%d" % i, "meter reading %d" % i)
        view = lib.open_view()
        lib.merge()
        self.assertEqual(len(view.search("meter").doc_ids()), 6)
        with lib.open_view() as view2:
            self.assertEqual(len(view2.search("meter").doc_ids()), 6)
        view.close()
        lib.close()

    def test_updated_doc_has_both_versions_in_views(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "before update alpha")
        view1 = lib.open_view()
        lib.update("a", "after update beta")
        with lib.open_view() as view2:
            self.assertEqual(view1.search("alpha").doc_ids(), ["a"])
            self.assertEqual(view1.search("beta").doc_ids(), [])
            self.assertEqual(view2.search("alpha").doc_ids(), [])
            self.assertEqual(view2.search("beta").doc_ids(), ["a"])
            self.assertEqual(view2.search("beta").hits[0].body, "after update beta")
        view1.close()
        lib.close()


# ---------------------------------------------------------------------------
# Rule-version switching
# ---------------------------------------------------------------------------


class TestSwitch(TempDirTestCase):
    def test_switch_same_version_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        with self.assertRaises(ValueError):
            lib.switch_version(V1, NEW_ANALYZER)
        lib.close()

    def test_switch_with_unpicklable_analyzer_rejected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)

        class CustomAnalyzer:
            def __init__(self):
                self.fn = lambda x: x  # not picklable

        with self.assertRaises(ValueError):
            lib.switch_version(V2, CustomAnalyzer())
        # The failed switch did not change anything.
        self.assertEqual(lib.current_version, V1)
        lib.close()

    def test_only_one_switch_at_a_time(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        for i in range(30):
            lib.add("doc%d" % i, "body %d meter" % i)
        started = threading.Event()
        release = threading.Event()
        results = {}

        def slow_hook(phase):
            if phase == PHASE_BEGAN:
                started.set()
                release.wait(timeout=10)

        def first_switch():
            results["first"] = lib.switch_version(
                V2, NEW_ANALYZER, _phase_hook=slow_hook
            )

        t = threading.Thread(target=first_switch)
        t.start()
        started.wait(timeout=10)
        # A second switch attempt while the first is running is rejected.
        results["second"] = lib.switch_version("v3-other", NEW_ANALYZER)
        release.set()
        t.join(timeout=30)
        self.assertTrue(results["first"])
        self.assertFalse(results["second"])
        self.assertEqual(lib.current_version, V2)
        lib.close()

    def test_writes_during_switch_visible_before_and_after(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        committed = []

        def hook(phase):
            if phase == PHASE_BEGAN:
                committed.append(lib.add("b", "MS-19 meter"))
            elif phase == PHASE_REINDEXED:
                committed.append(lib.add("c", "MS-19 meter"))

        ok = lib.switch_version(V2, NEW_ANALYZER, _phase_hook=hook)
        self.assertTrue(ok)
        self.assertEqual(len(committed), 2)
        # After the switch, new views use the new rules and include the
        # documents committed while the switch was running.
        with lib.open_view() as view:
            self.assertEqual(view.version, V2)
            self.assertEqual(
                sorted(view.search('"MS-19 meter"').doc_ids()), ["a", "b", "c"]
            )
            self.assertEqual(view.seq, lib.last_seq)
        lib.close()

    def test_views_during_switch_use_old_rules_with_fresh_content(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        views = []

        def hook(phase):
            if phase == PHASE_BEGAN:
                lib.add("b", "MS-19 meter")
                # A view opened mid-switch still uses the old rules but must
                # see the document committed just now.
                v = lib.open_view()
                views.append(v)

        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER, _phase_hook=hook))
        self.assertEqual(len(views), 1)
        v = views[0]
        self.assertEqual(v.version, V1)
        # Old rules: "MS 19 meter" (no hyphen) matches the phrase too.
        self.assertEqual(sorted(v.search('"MS-19 meter"').doc_ids()), ["a", "b"])
        v.close()
        lib.close()

    def test_interleaved_batch_is_atomic_across_switch(self):
        # A batch committed while the switch runs must appear, in queries,
        # as one complete commit: either fully under the old rules (views
        # opened before the cutover) or fully under the new rules (views
        # opened after), never split.
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        pre_cutover_views = []

        def hook(phase):
            if phase == PHASE_REINDEXED:
                lib.commit(
                    [("add", "b", "MS-19 meter"), ("add", "c", "MS 19 meter")]
                )
                pre_cutover_views.append(lib.open_view())

        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER, _phase_hook=hook))
        # Before the cutover (old rules): the whole batch is visible and
        # both "MS-19 meter" and "MS 19 meter" match the phrase.
        v = pre_cutover_views[0]
        self.assertEqual(v.version, V1)
        self.assertEqual(sorted(v.search('"MS-19 meter"').doc_ids()), ["a", "b", "c"])
        v.close()
        # After the cutover (new rules): the whole batch is visible, and
        # only the true hyphenated token matches.
        with lib.open_view() as view:
            self.assertEqual(view.version, V2)
            self.assertEqual(sorted(view.search('"MS-19 meter"').doc_ids()), ["a", "b"])
        lib.close()

    def test_old_views_do_not_block_switch(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        views = [lib.open_view() for _ in range(5)]
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        for v in views:
            self.assertEqual(v.search('"MS-19 meter"').doc_ids(), ["a"])
            v.close()
        lib.close()

    def test_sequential_switches(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        # Switch back to the old analyzer under a new version label.
        self.assertTrue(lib.switch_version("v3-split-again", OLD_ANALYZER))
        self.assertEqual(lib.current_version, "v3-split-again")
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        lib.close()

    def test_delete_before_switch_not_resurrected(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        lib.add("b", "MS-19 meter")
        lib.delete("a")
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["b"])
        lib.close()

    def test_update_before_switch_uses_new_body(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "old body alpha")
        lib.update("a", "new body beta")
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        with lib.open_view() as view:
            self.assertEqual(view.search("alpha").doc_ids(), [])
            self.assertEqual(view.search("beta").doc_ids(), ["a"])
            self.assertEqual(view.search("beta").hits[0].body, "new body beta")
        lib.close()

    def test_failed_switch_leaves_library_usable(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")

        class ExplodingAnalyzer:
            def __init__(self):
                self.x = lambda: 1

        with self.assertRaises(ValueError):
            lib.switch_version(V2, ExplodingAnalyzer())
        lib.add("b", "meter too")
        with lib.open_view() as view:
            self.assertEqual(sorted(view.search("meter").doc_ids()), ["a", "b"])
        # A later, valid switch still works.
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        lib.close()


# ---------------------------------------------------------------------------
# Equivalence with a fresh Whoosh index
# ---------------------------------------------------------------------------


class TestFreshIndexEquivalence(TempDirTestCase):
    QUERIES = [
        "MS-19",
        "meter",
        "gauge",
        "reading",
        "zz-absent",
        '"MS-19 meter"',
        '"MS 19"',
        '"19 meter"',
        '"meter reading"',
        '"no such phrase"',
    ]

    def _random_body(self, rng):
        tokens = ["MS-19", "MS", "19", "meter", "gauge", "reading", "alpha"]
        return " ".join(rng.choice(tokens) for _ in range(rng.randint(1, 6)))

    def test_equivalence_across_commits_and_switch(self):
        rng = random.Random(20261209)
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        docs = {}
        pool = ["doc%02d" % i for i in range(12)]
        analyzers = {V1: OLD_ANALYZER, V2: NEW_ANALYZER}
        try:
            for step in range(40):
                ops = []
                for _ in range(rng.randint(1, 4)):
                    doc_id = rng.choice(pool)
                    if rng.random() < 0.3 and doc_id in docs:
                        ops.append(("delete", doc_id))
                        docs.pop(doc_id, None)
                    else:
                        body = self._random_body(rng)
                        ops.append(("add", doc_id, body))
                        docs[doc_id] = body
                lib.commit(ops)
                if step == 20:
                    self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
                analyzer = analyzers[lib.current_version]
                with lib.open_view() as view:
                    self.assertEqual(view.seq, lib.last_seq)
                    for q in self.QUERIES:
                        got = set(view.search(q).doc_ids())
                        expected = fresh_hits(analyzer, docs, q)
                        self.assertEqual(
                            got,
                            expected,
                            "step %d query %r: got %r, expected %r"
                            % (step, q, got, expected),
                        )
        finally:
            lib.close()


# ---------------------------------------------------------------------------
# Segment merging
# ---------------------------------------------------------------------------


class TestMerge(TempDirTestCase):
    def test_merge_preserves_content(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        docs = {}
        for i in range(8):
            body = "meter reading %d" % i
            docs["doc%d" % i] = body
            lib.add("doc%d" % i, body)
        lib.delete("doc3")
        del docs["doc3"]
        lib.merge()
        with lib.open_view() as view:
            self.assertEqual(
                set(view.search("meter").doc_ids()), set(docs.keys())
            )
            self.assertEqual(
                set(view.search('"meter reading"').doc_ids()), set(docs.keys())
            )
        lib.close()

    def test_merge_during_switch(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        for i in range(10):
            lib.add("doc%d" % i, "body %d meter" % i)
        started = threading.Event()
        release = threading.Event()
        merge_done = []

        def hook(phase):
            if phase == PHASE_BEGAN:
                started.set()
                release.wait(timeout=10)

        def do_switch():
            self.switch_ok = lib.switch_version(V2, NEW_ANALYZER, _phase_hook=hook)

        self.switch_ok = None
        t = threading.Thread(target=do_switch)
        t.start()
        started.wait(timeout=10)
        # Merges and commits proceed while the switch is paused.
        lib.merge()
        lib.add("extra", "extra meter")
        merge_done.append(True)
        release.set()
        t.join(timeout=30)
        self.assertTrue(self.switch_ok)
        self.assertTrue(merge_done)
        with lib.open_view() as view:
            self.assertEqual(len(view.search("meter").doc_ids()), 11)
        lib.close()


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


class TestConcurrency(TempDirTestCase):
    def test_writers_readers_switch_and_merge_together(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        stop = threading.Event()
        errors = []
        written = {}
        written_lock = threading.Lock()

        def writer(tid):
            try:
                for i in range(15):
                    body = "writer %d doc %d MS-19 meter" % (tid, i)
                    doc_id = "w%dd%d" % (tid, i)
                    lib.add(doc_id, body)
                    with written_lock:
                        written[doc_id] = body
            except Exception as e:
                errors.append(("writer", tid, e))

        def reader():
            try:
                while not stop.is_set():
                    with lib.open_view() as view:
                        r = view.search('"MS-19 meter"')
                        self.assertIn(r.version, (V1, V2))
            except Exception as e:
                errors.append(("reader", None, e))

        def merger():
            try:
                for _ in range(3):
                    lib.merge()
                    time.sleep(0.01)
            except Exception as e:
                errors.append(("merger", None, e))

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(4)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        threads += [threading.Thread(target=merger)]
        for t in threads:
            t.start()
        time.sleep(0.05)
        switch_ok = lib.switch_version(V2, NEW_ANALYZER)
        stop.set()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertTrue(switch_ok)
        # Final state: every committed doc is present under the new rules.
        with lib.open_view() as view:
            self.assertEqual(view.version, V2)
            got = set(view.search('"MS-19 meter"').doc_ids())
            self.assertEqual(got, set(written.keys()))
            self.assertEqual(
                got, fresh_hits(NEW_ANALYZER, written, '"MS-19 meter"')
            )
        lib.close()


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------


class TestRecovery(TempDirTestCase):
    def _run_child(self, mode):
        child = os.path.join(os.path.dirname(__file__), "crash_child.py")
        src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        pkg = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-I", child, src, pkg, mode, self.root],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0, "child did not crash: %s" % result)
        return result

    def test_committed_batch_survives_crash(self):
        self._run_child("commit_then_crash")
        lib = Library.open(self.root)
        self.assertEqual(lib.current_version, V1)
        self.assertEqual(lib.last_seq, 1)
        with lib.open_view() as view:
            self.assertEqual(
                sorted(view.search("meter").doc_ids()), ["a", "b"]
            )
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        # The library is fully usable afterwards.
        lib.add("c", "another meter")
        lib.merge()
        with lib.open_view() as view:
            self.assertEqual(
                sorted(view.search("meter").doc_ids()), ["a", "b", "c"]
            )
        lib.close()

    def test_commit_with_only_wal_record_takes_effect(self):
        # The child died after writing the WAL record but before the index
        # commit; recovery replays the WAL and the batch is visible.
        self._run_child("commit_wal_only_crash")
        lib = Library.open(self.root)
        self.assertEqual(lib.last_seq, 1)
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        lib.close()

    def test_unconfirmed_switch_is_discarded(self):
        self._run_child("switch_crash_mid")
        lib = Library.open(self.root)
        # The switch was never confirmed: the old rules still apply and the
        # committed document is still there.
        self.assertEqual(lib.current_version, V1)
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        # The orphan generation directory was cleaned up.
        gens = [d for d in os.listdir(self.root) if d.startswith("gen_")]
        self.assertEqual(gens, ["gen_1"])
        # The switch may be re-initiated and now succeeds.
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        self.assertEqual(lib.current_version, V2)
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        lib.close()

    def test_confirmed_switch_survives_crash(self):
        # The child died after the switch_commit WAL record but before the
        # meta update; the switch still takes effect on reopen.
        self._run_child("switch_commit_written_crash")
        lib = Library.open(self.root)
        self.assertEqual(lib.current_version, V2)
        with lib.open_view() as view:
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["a"])
        lib.close()

    def test_switch_and_commits_survive_together(self):
        self._run_child("switch_complete_crash")
        lib = Library.open(self.root)
        self.assertEqual(lib.current_version, V2)
        with lib.open_view() as view:
            # Both the pre-switch and the post-switch document are found
            # under the new rules.
            self.assertEqual(sorted(view.search('"MS-19 meter"').doc_ids()), ["a", "b"])
            self.assertEqual(view.version, V2)
        lib.close()

    def test_two_switches_survive_crash(self):
        self._run_child("two_switches_crash")
        lib = Library.open(self.root)
        # The last confirmed switch (back to splitting rules) is in effect.
        self.assertEqual(lib.current_version, "v3-split-again")
        with lib.open_view() as view:
            # Under the splitting rules, "MS 19 meter" (doc c) matches the
            # phrase again, and all three docs are present.
            self.assertEqual(
                sorted(view.search('"MS-19 meter"').doc_ids()), ["a", "b", "c"]
            )
        # Only the current generation directory remains.
        gens = sorted(d for d in os.listdir(self.root) if d.startswith("gen_"))
        self.assertEqual(len(gens), 1)
        lib.close()

    def test_merge_then_crash(self):
        self._run_child("merge_crash")
        lib = Library.open(self.root)
        with lib.open_view() as view:
            self.assertEqual(len(view.search("meter").doc_ids()), 6)
        lib.merge()
        lib.close()

    def test_torn_wal_tail_is_ignored(self):
        lib = Library.create(self.root, OLD_ANALYZER, version=V1)
        lib.add("a", "MS-19 meter")
        lib.close()
        wal = os.path.join(self.root, "wal.log")
        # A half-written record at the tail (no newline, truncated JSON).
        with open(wal, "ab") as f:
            f.write(b'{"type":"batch","seq":2,"gen":1,"ops":[["upsert","b","he')
        lib = Library.open(self.root)
        with lib.open_view() as view:
            self.assertEqual(view.search("meter").doc_ids(), ["a"])
        self.assertEqual(lib.last_seq, 1)
        # And a complete record that never got applied to the index is
        # replayed and takes effect.
        rec = {"type": "batch", "seq": 2, "gen": 1,
               "ops": [["upsert", "b", "second meter"]]}
        with open(wal, "ab") as f:
            f.write(_encode_record(rec))
        lib.close()
        lib = Library.open(self.root)
        self.assertEqual(lib.last_seq, 2)
        with lib.open_view() as view:
            self.assertEqual(sorted(view.search("meter").doc_ids()), ["a", "b"])
        lib.close()

    def test_recovery_state_is_consistent(self):
        # Committed docs + committed switch + one more commit, then crash:
        # version, bodies and hits all come from the same complete state.
        self._run_child("switch_complete_crash")
        lib = Library.open(self.root)
        with lib.open_view() as view:
            self.assertEqual(view.version, V2)
            r = view.search('"MS-19 meter"')
            self.assertEqual(sorted(r.doc_ids()), ["a", "b"])
            bodies = {h.doc_id: h.body for h in r.hits}
            self.assertEqual(bodies, {"a": "MS-19 meter", "b": "MS-19 meter"})
            # Term and phrase queries agree on the same state.
            self.assertEqual(sorted(view.search("MS-19").doc_ids()), ["a", "b"])
        lib.close()


# ---------------------------------------------------------------------------
# Adopting an existing index
# ---------------------------------------------------------------------------


class TestAdopt(TempDirTestCase):
    def _make_plain_index(self, docs, analyzer=OLD_ANALYZER, schema=None, name="src_index"):
        src = os.path.join(self.root, name)
        os.makedirs(src)
        if schema is None:
            schema = Schema(
                doc_id=ID(unique=True, stored=True),
                body=TEXT(stored=True, analyzer=analyzer),
            )
        ix = windex.create_in(src, schema)
        writer = ix.writer()
        for doc_id, body in docs.items():
            fields = {"doc_id": doc_id}
            if "body" in schema.names():
                fields["body"] = body
            writer.add_document(**fields)
        writer.commit()
        return src

    def test_adopt_then_operate(self):
        src = self._make_plain_index({"m/001": "MS-19 meter", "m/002": "other"})
        lib = Library.adopt(os.path.join(self.root, "lib"), src, version=V1)
        with lib.open_view() as view:
            self.assertEqual(view.version, V1)
            self.assertEqual(view.search('"MS-19 meter"').doc_ids(), ["m/001"])
        lib.add("m/003", "MS-19 meter")
        self.assertTrue(lib.switch_version(V2, NEW_ANALYZER))
        with lib.open_view() as view:
            self.assertEqual(
                sorted(view.search('"MS-19 meter"').doc_ids()),
                ["m/001", "m/003"],
            )
        # The original index directory is untouched.
        src_ix = windex.open_dir(src)
        self.assertEqual(src_ix.doc_count(), 2)
        lib.close()

    def test_adopt_validates_schema(self):
        # Missing unique id field.
        src = self._make_plain_index(
            {"a": "x"},
            schema=Schema(
                doc_id=ID(stored=True),  # not unique
                body=TEXT(stored=True, analyzer=OLD_ANALYZER),
            ),
            name="src_index_bad1",
        )
        with self.assertRaises(ValueError):
            Library.adopt(os.path.join(self.root, "lib1"), src, version=V1)
        # Missing body field.
        src2 = self._make_plain_index(
            {"a": "x"},
            schema=Schema(doc_id=ID(unique=True, stored=True)),
            name="src_index_bad2",
        )
        with self.assertRaises(ValueError):
            Library.adopt(os.path.join(self.root, "lib2"), src2, version=V1)
        # Not an index at all.
        not_index = os.path.join(self.root, "not_index")
        os.makedirs(not_index)
        with self.assertRaises(ValueError):
            Library.adopt(os.path.join(self.root, "lib3"), not_index, version=V1)


if __name__ == "__main__":
    unittest.main()
