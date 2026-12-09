"""Test suite for named revision drafts (whole-manuscript proofreading).

Covers the task requirements end to end:

* named drafts are unique per library and start from one complete formal
  committed state (content + creation-time analyzer rules);
* drafts accept batches of add/replace/delete, stay isolated from each
  other and from formal search / mirror streams;
* draft views are independent pinned snapshots using creation rules, and
  stay pinned across later edits, publication, merge, checkpoint, rule
  switch and library close/reopen;
* close/reopen, segment merge, checkpoint and rule switch never lose a
  draft or its original reference content;
* whole-draft publication implements the three-way rule
  (C == O adopt, C == D already done, else conflict) for every changed id,
  including ids that do not exist on one side; conflicts are returned all
  at once with original/draft/current contents and leave the draft editable;
* a conflict-free publication is exactly one formal commit containing only
  the actual changes, preserving independent formal edits, and the mirror
  receives exactly that one batch; no-change publications add no commit;
* publication obeys the dispatch editing-rights guard on the ids it would
  actually write;
* successful publication closes the draft and repeated applications (also
  after recovery) return the original seq / no-change result;
* crash injection (subprocess os._exit at precise points around edit log
  and publication) gives all-or-nothing recovery with reconciled draft
  markers, formal index and mirror batches; reapplying after recovery is
  consistent and never duplicates a batch or overwrites later edits.

Run with::

    PYTHONPATH=src:. python3 -m unittest versioned_whoosh_tests.test_revisions -v
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from versioned_whoosh import (
    DraftConflict,
    EditOwnershipError,
    Library,
    PublishResult,
    RevisionAlreadyExistsError,
    RevisionConflict,
    RevisionClosedError,
    RevisionNotFoundError,
    RevisionDraft,
)
from versioned_whoosh.revisions import (
    DRAFT_META_FILENAME,
    DRAFTS_DIRNAME,
    KIND_COMMITTED,
    KIND_CONFLICT,
    KIND_NO_CHANGE,
)
from whoosh.analysis import LowercaseFilter, RegexTokenizer, StandardAnalyzer

ANALYZER = StandardAnalyzer()
# Keeps "MS-19" as a single token instead of splitting on the hyphen.
HYPHEN_ANALYZER = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vwhoosh_rev_")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def make_library(self, manuals=(), analyzer=ANALYZER, version="v1"):
        lib = Library.create(self.root, analyzer, version=version)
        for doc_id, body in manuals:
            lib.add(doc_id, body)
        return lib

    def formal_docs(self, lib):
        with lib.open_view() as view:
            return {
                stored[view._id_field]: stored[view._body_field]
                for stored in view._searcher.documents()
            }

    @staticmethod
    def drain_mirror(mirror):
        """Read and confirm every currently available mirror batch."""

        batches = mirror.read_batches()
        for batch in batches:
            mirror.confirm(batch.seq)
        return batches


# ---------------------------------------------------------------------------
# Creation, naming and baseline capture
# ---------------------------------------------------------------------------


class TestRevisionCreation(TempDirTestCase):
    def test_create_returns_handle_capturing_full_state(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        draft = lib.create_revision("proof-1")
        self.assertIsInstance(draft, RevisionDraft)
        self.assertEqual(draft.name, "proof-1")
        self.assertEqual(draft.status, "editing")
        self.assertFalse(draft.published)
        self.assertIsNone(draft.publication)
        self.assertEqual(draft.base_seq, lib.last_seq)
        self.assertEqual(draft.base_version, "v1")
        self.assertEqual(
            draft.content_map(), {"m1": "alpha", "m2": "bravo"}
        )
        # The durable baseline carries the original reference content.
        baseline_path = os.path.join(
            self.root, DRAFTS_DIRNAME, "proof-1", "baseline.json"
        )
        with open(baseline_path, "rb") as f:
            baseline = json.loads(f.read().decode("utf-8"))
        self.assertEqual(baseline["base_seq"], lib.last_seq)
        self.assertEqual(baseline["base_version"], "v1")
        self.assertEqual(
            sorted(baseline["documents"]),
            [["m1", "alpha"], ["m2", "bravo"]],
        )
        lib.close()

    def test_draft_name_unique_within_library(self):
        lib = self.make_library([("m1", "alpha")])
        lib.create_revision("same-name")
        with self.assertRaises(RevisionAlreadyExistsError):
            lib.create_revision("same-name")
        # The draft is still usable and the name still resolves.
        draft = lib.get_revision("same-name")
        self.assertEqual(draft.name, "same-name")
        # Alias entry points enforce uniqueness too.
        with self.assertRaises(RevisionAlreadyExistsError):
            lib.create_draft("same-name")
        lib.close()

    def test_invalid_draft_names_rejected(self):
        lib = self.make_library()
        for bad in ("", " ", "a/b", "..", ".", "a\x00b", "a/b/c"):
            with self.assertRaises(ValueError):
                lib.create_revision(bad)
        lib.close()

    def test_get_missing_draft_raises(self):
        lib = self.make_library()
        with self.assertRaises(RevisionNotFoundError):
            lib.get_revision("ghost")
        with self.assertRaises(RevisionNotFoundError):
            lib.revision_publication("ghost")
        lib.close()

    def test_list_revisions_sorted_and_handles(self):
        lib = self.make_library([("m1", "a")])
        lib.create_revision("zeta")
        lib.create_revision("alpha")
        lib.create_revision("mid")
        names = [d.name for d in lib.list_revisions()]
        self.assertEqual(names, ["alpha", "mid", "zeta"])
        self.assertEqual(lib.revision_names(), ["alpha", "mid", "zeta"])
        self.assertEqual([d.name for d in lib.drafts()], names)
        lib.close()

    def test_create_empty_library_draft_can_add(self):
        lib = Library.create(self.root, ANALYZER, version="v1")
        draft = lib.create_revision("from-empty")
        self.assertEqual(draft.documents(), [])
        draft.add("new", "first manual body")
        self.assertEqual(draft.content_map(), {"new": "first manual body"})
        res = lib.publish_revision("from-empty")
        self.assertEqual(res.kind, KIND_COMMITTED)
        self.assertEqual(res.seq, 1)
        self.assertEqual(self.formal_docs(lib), {"new": "first manual body"})
        lib.close()


# ---------------------------------------------------------------------------
# Draft editing and isolation
# ---------------------------------------------------------------------------


class TestDraftEditing(TempDirTestCase):
    def test_batch_add_replace_delete_with_last_op_wins(self):
        lib = self.make_library([("m1", "orig1"), ("m2", "orig2"), ("m3", "orig3")])
        draft = lib.create_revision("r")
        rev = draft.commit([
            ("add", "m1", "first"),
            ("update", "m1", "replace"),
            ("add", "m4", "new"),
            ("delete", "m2"),
        ])
        self.assertGreaterEqual(rev, 1)
        self.assertEqual(
            draft.content_map(),
            {"m1": "replace", "m3": "orig3", "m4": "new"},
        )
        # Context-manager batch.
        with draft.batch() as b:
            b.update("m3", "m3 changed")
            b.delete("m4")
        self.assertEqual(
            draft.content_map(), {"m1": "replace", "m3": "m3 changed"}
        )
        lib.close()

    def test_draft_edits_never_change_formal_or_mirror(self):
        lib = self.make_library([("m1", "orig1"), ("m2", "orig2")])
        mirror = lib.subscribe("mirror")
        mirror.confirm_initial()
        draft = lib.create_revision("r")
        draft.add("m3", "draft only")
        draft.update("m1", "draft only edit")
        draft.delete("m2")
        self.assertEqual(
            self.formal_docs(lib), {"m1": "orig1", "m2": "orig2"}
        )
        self.assertEqual(mirror.read_batches(), [])
        # A freshly opened formal view agrees.
        with lib.open_view() as view:
            ids = {stored[view._id_field]
                   for stored in view._searcher.documents()}
            self.assertEqual(ids, {"m1", "m2"})
        lib.close()

    def test_two_drafts_are_independent(self):
        lib = self.make_library([("m1", "orig")])
        d1 = lib.create_revision("draft-1")
        d2 = lib.create_revision("draft-2")
        d1.update("m1", "draft one body")
        d1.add("only-in-1", "x")
        d2.update("m1", "draft two body")
        d2.add("only-in-2", "y")
        self.assertEqual(d1.content_map(),
                         {"m1": "draft one body", "only-in-1": "x"})
        self.assertEqual(d2.content_map(),
                         {"m1": "draft two body", "only-in-2": "y"})
        # Neither leaked into the formal library.
        self.assertEqual(self.formal_docs(lib), {"m1": "orig"})
        # Publishing one does not publish the other.
        res1 = lib.publish_revision("draft-1")
        self.assertEqual(res1.kind, KIND_COMMITTED)
        self.assertEqual(
            self.formal_docs(lib),
            {"m1": "draft one body", "only-in-1": "x"},
        )
        self.assertEqual(d2.status, "editing")
        res2 = lib.publish_revision("draft-2")
        # m1 now formally equals d1's body, which differs from d2's body and
        # from d2's original -> conflict; d2's new id is adoptable.
        self.assertEqual(res2.kind, KIND_CONFLICT)
        self.assertEqual(res2.conflict_ids, ("m1",))
        lib.close()

    def test_editing_published_draft_rejected(self):
        lib = self.make_library([("m1", "orig")])
        draft = lib.create_revision("r")
        draft.update("m1", "new")
        lib.publish_revision("r")
        with self.assertRaises(RevisionClosedError):
            draft.add("m2", "x")
        with self.assertRaises(RevisionClosedError):
            draft.commit([("delete", "m1")])
        lib.close()


# ---------------------------------------------------------------------------
# Draft search views and creation-time rules
# ---------------------------------------------------------------------------


class TestDraftViews(TempDirTestCase):
    def test_draft_view_sees_draft_content_with_creation_version(self):
        lib = self.make_library([("m1", "pump MS-19 manual"),
                                 ("m2", "valve guide")])
        draft = lib.create_revision("r")
        draft.update("m1", "pump MS-19 revised")
        view = draft.open_view()
        try:
            self.assertEqual(view.version, "v1")
            result = view.search("pump")
            self.assertEqual(result.doc_ids(), ["m1"])
            hit = result.hits[0]
            self.assertEqual((hit.doc_id, hit.body),
                             ("m1", "pump MS-19 revised"))
        finally:
            view.close()
        lib.close()

    def test_open_draft_view_pins_against_later_edits_and_publish(self):
        lib = self.make_library([("m1", "original pump body")])
        draft = lib.create_revision("r")
        draft.update("m1", "draft version A pump")
        pinned = draft.open_view()
        try:
            self.assertEqual(
                pinned.search("pump").hits[0].body, "draft version A pump"
            )
            # Subsequent edit changes the draft index...
            draft.update("m1", "draft version B pump")
            self.assertEqual(
                pinned.search("pump").hits[0].body, "draft version A pump"
            )
            # ...and publication changes the formal library; the draft view
            # is unaffected.
            lib.publish_revision("r")
            self.assertEqual(
                pinned.search("pump").hits[0].body, "draft version A pump"
            )
            self.assertEqual(pinned.version, "v1")
        finally:
            pinned.close()
        lib.close()

    def test_draft_keeps_creation_analyzer_after_formal_switch(self):
        # v1 uses StandardAnalyzer, which splits "MS-19" into ms/19; the
        # switched v2 uses a hyphen-aware analyzer that keeps "MS-19" whole.
        lib = self.make_library(
            [("m1", "MS-19 meter"), ("m2", "MS20 gauge")],
            analyzer=ANALYZER, version="v1-standard",
        )
        # A draft created (and a view opened) before the switch.
        early = lib.create_revision("early")
        early.update("m1", "MS-19 meter edited early")
        early_view = early.open_view()
        self.assertEqual(early_view.version, "v1-standard")

        # Another draft created before the switch whose view is opened only
        # after the switch.
        draft = lib.create_revision("r")
        draft.update("m1", "MS-19 meter revised")

        self.assertTrue(lib.switch_version("v2-hyphen", HYPHEN_ANALYZER))
        self.assertEqual(lib.current_version, "v2-hyphen")

        # A new formal view now uses the hyphen rules.
        with lib.open_view() as formal:
            self.assertEqual(formal.version, "v2-hyphen")
            # Single word query "MS-19" is one token under the new rules.
            self.assertEqual(formal.search_term("MS-19").doc_ids(), ["m1"])

        # The pre-switch draft's already-open view keeps its rules and
        # pinned content.
        try:
            self.assertEqual(early_view.version, "v1-standard")
            self.assertEqual(
                early_view.search_phrase("MS-19 meter").doc_ids(), ["m1"]
            )
            self.assertEqual(
                early_view.search_term("MS-19").hits[0].body,
                "MS-19 meter edited early",
            )
        finally:
            early_view.close()

        # A draft view opened after the switch still applies the creation
        # (standard) rules and reports the creation version.
        view = draft.open_view()
        try:
            self.assertEqual(view.version, "v1-standard")
            q = view.search_term("MS-19")
            # Standard analysis of the query yields ms AND 19; the draft
            # document "MS-19 meter revised" matches both tokens.
            self.assertEqual(q.doc_ids(), ["m1"])
            phrase = view.search_phrase("MS-19 meter")
            self.assertEqual(phrase.doc_ids(), ["m1"])
        finally:
            view.close()
        lib.close()

    def test_draft_view_equivalent_to_fresh_index_with_baseline_rules(self):
        from whoosh import index as windex
        from whoosh.fields import ID, TEXT, Schema

        lib = self.make_library([
            ("m1", "alpha MS-19 pump"),
            ("m2", "beta valve"),
            ("m3", "gamma gauge MS20"),
        ])
        draft = lib.create_revision("r")
        draft.add("m4", "delta MS-19 meter")
        draft.update("m1", "alpha MS-19 pump revised")
        draft.delete("m3")

        # Build the reference fresh index with the creation analyzer over
        # the draft's final content.
        ref_root = os.path.join(self.root, "ref_index")
        os.makedirs(ref_root)
        schema = Schema(doc_id=ID(unique=True, stored=True),
                        body=TEXT(stored=True, analyzer=ANALYZER))
        ref_ix = windex.create_in(ref_root, schema)
        w = ref_ix.writer()
        for doc_id, body in sorted(draft.content_map().items()):
            w.add_document(doc_id=doc_id, body=body)
        w.commit()
        ref_searcher = ref_ix.searcher()
        try:
            with draft.open_view() as view:
                for query_text in ("MS-19", "pump", '"MS-19 pump"', "valve"):
                    got = sorted(h.doc_id for h in view.search(query_text).hits)
                    if query_text.startswith('"'):
                        from versioned_whoosh.library import _phrase_query
                        qobj = _phrase_query(schema, "body", query_text[1:-1])
                    else:
                        from versioned_whoosh.library import _term_query
                        qobj = _term_query(schema, "body", query_text)
                    expected = sorted(
                        h["doc_id"] for h in ref_searcher.search(qobj, limit=None)
                    ) if qobj is not None else []
                    self.assertEqual(got, expected, query_text)
        finally:
            ref_searcher.close()
        lib.close()


# ---------------------------------------------------------------------------
# Persistence across close/reopen and maintenance
# ---------------------------------------------------------------------------


class TestRevisionPersistence(TempDirTestCase):
    def test_drafts_and_edits_survive_close_reopen(self):
        lib = self.make_library([("m1", "orig1"), ("m2", "orig2")])
        draft = lib.create_revision("keep-me")
        draft.update("m1", "edited after creation")
        draft.add("m3", "added in draft")
        lib.close()

        lib = Library.open(self.root)
        self.assertEqual(lib.revision_names(), ["keep-me"])
        draft = lib.get_revision("keep-me")
        self.assertEqual(draft.status, "editing")
        self.assertEqual(
            draft.content_map(),
            {"m1": "edited after creation", "m2": "orig2", "m3": "added in draft"},
        )
        # Continue editing after reopen.
        draft.delete("m2")
        draft.update("m3", "added then changed")
        self.assertEqual(
            draft.content_map(),
            {"m1": "edited after creation", "m3": "added then changed"},
        )
        # Baseline reference is still the creation state.
        baseline = draft._lib._revision_read_baseline("keep-me")
        self.assertEqual(
            sorted(baseline["documents"]),
            [["m1", "orig1"], ["m2", "orig2"]],
        )
        lib.close()

    def test_draft_survives_merge_checkpoint_and_switch(self):
        lib = self.make_library([("m1", "MS-19 pump orig"),
                                 ("m2", "valve orig")])
        mirror = lib.subscribe("mirror")
        mirror.confirm_initial()
        draft = lib.create_revision("maint")
        draft.update("m1", "MS-19 pump draft")
        # Formal activity and maintenance around the draft.
        lib.add("m3", "formal extra")
        lib.merge()
        lib.checkpoint()
        lib.switch_version("v2-hyphen", HYPHEN_ANALYZER)
        lib.merge()
        lib.checkpoint()
        draft.add("m4", "draft extra after maintenance")
        self.assertEqual(
            draft.content_map(),
            {"m1": "MS-19 pump draft", "m2": "valve orig",
             "m4": "draft extra after maintenance"},
        )
        with draft.open_view() as view:
            self.assertEqual(view.version, "v1")
            self.assertEqual(view.search("pump").doc_ids(), ["m1"])
        lib.close()

        lib = Library.open(self.root)
        draft = lib.get_revision("maint")
        self.assertEqual(draft.status, "editing")
        self.assertIn("m4", draft.content_map())
        # Publication still works and produces one formal batch.
        result = lib.publish_revision("maint")
        self.assertEqual(result.kind, KIND_COMMITTED)
        sub = lib.subscribe("mirror")
        pending = sub.read_batches()
        # Formal m3 add was seq 3; publish is the next document batch after
        # the switch (switch consumes no seq): seq 4.
        pub_batch = [b for b in pending if b.seq == result.seq]
        self.assertEqual(len(pub_batch), 1)
        self.assertEqual(
            pub_batch[0].as_dict(),
            {"m1": "MS-19 pump draft", "m4": "draft extra after maintenance"},
        )
        lib.close()

    def test_open_draft_view_survives_library_close_and_reopen_in_process(self):
        lib = self.make_library([("m1", "pump body one")])
        draft = lib.create_revision("r")
        draft.update("m1", "pump body draft pinned")
        view = draft.open_view()
        try:
            self.assertEqual(view.search("pump").hits[0].body,
                             "pump body draft pinned")
            lib.close()
            # The view's private snapshot keeps working even though the
            # library handle was closed and a new one opened.
            lib2 = Library.open(self.root)
            try:
                self.assertEqual(view.search("pump").hits[0].body,
                                 "pump body draft pinned")
                draft2 = lib2.get_revision("r")
                self.assertEqual(draft2.content_map()["m1"],
                                 "pump body draft pinned")
            finally:
                lib2.close()
        finally:
            view.close()


# ---------------------------------------------------------------------------
# Publication decision and outcomes
# ---------------------------------------------------------------------------


class TestRevisionPublication(TempDirTestCase):
    def _setup_conflict_library(self):
        lib = self.make_library([
            ("m1", "orig m1"), ("m2", "orig m2"),
            ("m3", "orig m3"), ("m4", "orig m4"),
        ])
        mirror = lib.subscribe("mirror")
        mirror.confirm_initial()
        draft = lib.create_revision("proof")
        return lib, mirror, draft

    def test_adopt_fast_forward_is_one_commit_one_mirror_batch(self):
        lib, mirror, draft = self._setup_conflict_library()
        draft.update("m1", "draft m1")
        draft.delete("m2")
        draft.add("m5", "draft new manual")
        # m3/m4 untouched in the draft.
        result = lib.publish_revision("proof")
        self.assertIsInstance(result, PublishResult)
        self.assertEqual(result.kind, KIND_COMMITTED)
        # Four initial adds are seq 1..4; the publication is the next commit.
        self.assertEqual(result.seq, 5)
        self.assertEqual(result.seq, lib.last_seq)
        self.assertEqual(
            {c.doc_id: c.body for c in result.changes},
            {"m1": "draft m1", "m2": None, "m5": "draft new manual"},
        )
        # Formal state now equals the draft's final state for changed ids;
        # untouched m3/m4 remain at creation content.
        self.assertEqual(
            self.formal_docs(lib),
            {"m1": "draft m1", "m3": "orig m3", "m4": "orig m4",
             "m5": "draft new manual"},
        )
        # Exactly one mirror batch with exactly the actual changes.
        batches = mirror.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].seq, 5)
        self.assertEqual(
            batches[0].as_dict(),
            {"m1": "draft m1", "m2": None, "m5": "draft new manual"},
        )
        mirror.confirm(5)
        self.assertEqual(mirror.read_batches(), [])
        # Draft closed and queryable.
        self.assertTrue(draft.published)
        self.assertEqual(lib.revision_publication("proof").seq, 5)
        lib.close()

    def test_repeated_publish_returns_original_result_no_duplicate(self):
        lib, mirror, draft = self._setup_conflict_library()
        draft.update("m1", "draft m1")
        first = lib.publish_revision("proof")
        self.assertEqual(first.seq, 5)
        batches = mirror.read_batches()
        self.assertEqual([b.seq for b in batches], [5])
        mirror.confirm(5)
        again = lib.publish_revision("proof")
        self.assertEqual(again, first)
        self.assertEqual(again.seq, first.seq)
        self.assertEqual(mirror.read_batches(), [])
        # Reopening and repeating still returns the original seq; the resumed
        # feed (position 5) has no new batches.
        lib.close()
        lib = Library.open(self.root)
        replayed = lib.publish_revision("proof")
        self.assertEqual(replayed.seq, first.seq)
        self.assertEqual(replayed.kind, KIND_COMMITTED)
        sub = lib.subscribe("mirror")
        self.assertTrue(sub.initial_confirmed)
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_already_equal_id_needs_no_change(self):
        lib, mirror, draft = self._setup_conflict_library()
        draft.update("m1", "same body")
        # Another formal edit produces exactly the draft result first.
        lib.update("m1", "same body")
        draft.update("m2", "draft m2")  # still adoptable
        # Drain the independent formal change (seq 5) so the feed position
        # is at the setup prefix.
        pre = self.drain_mirror(mirror)
        self.assertEqual([b.seq for b in pre], [5])
        result = lib.publish_revision("proof")
        self.assertEqual(result.kind, KIND_COMMITTED)
        # Only m2 is in the formal commit; m1 is skipped as already equal.
        self.assertEqual(
            [(c.doc_id, c.body) for c in result.changes],
            [("m2", "draft m2")],
        )
        batches = mirror.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].seq, 6)
        self.assertEqual(batches[0].as_dict(), {"m2": "draft m2"})
        lib.close()

    def test_all_ids_already_equal_is_no_change(self):
        lib, mirror, draft = self._setup_conflict_library()
        draft.update("m1", "same")
        lib.update("m1", "same")  # independent formal commit, seq 5
        self.assertEqual([b.seq for b in self.drain_mirror(mirror)], [5])
        result = lib.publish_revision("proof")
        self.assertEqual(result.kind, KIND_NO_CHANGE)
        self.assertIsNone(result.seq)
        self.assertTrue(result.ok)
        self.assertEqual(lib.last_seq, 5)  # 4 adds + 1 formal update
        # The no-change publication produced no mirror batch.
        self.assertEqual(mirror.read_batches(), [])
        # The draft is published/closed and the no-change result repeats.
        self.assertTrue(draft.published)
        repeat = lib.publish_revision("proof")
        self.assertEqual(repeat.kind, KIND_NO_CHANGE)
        self.assertIsNone(repeat.seq)
        self.assertEqual(lib.revision_publication("proof").kind, KIND_NO_CHANGE)
        lib.close()

    def test_unchanged_draft_publish_is_no_change(self):
        lib = self.make_library([("m1", "orig")])
        draft = lib.create_revision("r")
        result = lib.publish_revision("r")
        self.assertEqual(result.kind, KIND_NO_CHANGE)
        self.assertIsNone(result.seq)
        self.assertEqual(lib.last_seq, 1)
        lib.close()

    def test_conflict_returns_all_with_three_contents_and_keeps_editable(self):
        lib, mirror, draft = self._setup_conflict_library()
        draft.update("m1", "draft m1")            # O orig m1
        draft.delete("m2")                         # O orig m2, D None
        draft.add("new1", "draft new")             # O None
        draft.update("m3", "m3 shared")            # will be C == D
        draft.update("m4", "draft m4")             # clean adopt
        # Concurrent formal modifications.
        lib.update("m1", "formal m1")
        lib.update("m2", "formal m2 rewritten")
        lib.add("new1", "formal new different")
        lib.update("m3", "m3 shared")

        seq_before = lib.last_seq
        # The four independent formal writes are real mirror batches; drain
        # them so the assertion below isolates the rejected publication.
        pre_batches = self.drain_mirror(mirror)
        self.assertEqual([b.seq for b in pre_batches], [5, 6, 7, 8])
        result = lib.publish_revision("proof")
        self.assertEqual(result.kind, KIND_CONFLICT)
        self.assertIsNone(result.seq)
        self.assertEqual(result.conflict_ids, ("m1", "m2", "new1"))
        by_id = {c.doc_id: c for c in result.conflicts}
        self.assertIsInstance(by_id["m1"], RevisionConflict)
        self.assertEqual((by_id["m1"].original, by_id["m1"].draft,
                         by_id["m1"].current),
                        ("orig m1", "draft m1", "formal m1"))
        self.assertEqual((by_id["m2"].original, by_id["m2"].draft,
                         by_id["m2"].current),
                        ("orig m2", None, "formal m2 rewritten"))
        self.assertEqual((by_id["new1"].original, by_id["new1"].draft,
                         by_id["new1"].current),
                        (None, "draft new", "formal new different"))
        # String-key mapping access is also supported.
        self.assertEqual(by_id["m1"]["original"], "orig m1")
        # No formal commit happened and the rejected publication produced no
        # mirror batch (the four formal writes are seq 5..8).
        self.assertEqual(lib.last_seq, seq_before)
        self.assertEqual(mirror.read_batches(), [])
        # Draft remains editable; resolving every conflict to the current
        # formal content makes the publication succeed with only m4.
        draft.update("m1", "formal m1")
        draft.update("m2", "formal m2 rewritten")
        draft.update("new1", "formal new different")
        resolved = lib.publish_revision("proof")
        self.assertEqual(resolved.kind, KIND_COMMITTED)
        self.assertEqual(
            [(c.doc_id, c.body) for c in resolved.changes],
            [("m4", "draft m4")],
        )
        lib.close()

    def test_conflict_then_other_formal_change_not_overwritten(self):
        lib = self.make_library([("m1", "orig"), ("m2", "orig2")])
        draft = lib.create_revision("r")
        draft.update("m1", "draft")
        lib.update("m1", "formal other")
        result = lib.publish_revision("r")
        self.assertEqual(result.kind, KIND_CONFLICT)
        # While resolving, someone else changes m2 formally.
        lib.update("m2", "formal m2 later")
        draft.update("m1", "formal other")  # align
        result2 = lib.publish_revision("r")
        # m1 now already equal; m2 was never changed in the draft so it is
        # not part of the publication; no adopt ops -> no_change.
        self.assertEqual(result2.kind, KIND_NO_CHANGE)
        self.assertEqual(
            self.formal_docs(lib),
            {"m1": "formal other", "m2": "formal m2 later"},
        )
        lib.close()

    def test_publish_uses_rules_in_effect_at_publication(self):
        lib = self.make_library(
            [("m1", "MS-19 pump orig")], analyzer=ANALYZER, version="v1-standard"
        )
        draft = lib.create_revision("r")
        draft.update("m1", "MS-19 pump revised")
        self.assertTrue(lib.switch_version("v2-hyphen", HYPHEN_ANALYZER))
        result = lib.publish_revision("r")
        self.assertEqual(result.kind, KIND_COMMITTED)
        # The formal commit was indexed with the publication-time analyzer.
        with lib.open_view() as view:
            self.assertEqual(view.version, "v2-hyphen")
            self.assertEqual(view.search_term("MS-19").doc_ids(), ["m1"])
            self.assertEqual(view.search_phrase("MS-19 pump").doc_ids(), ["m1"])
        lib.close()

    def test_publish_respects_dispatch_ownership(self):
        lib = self.make_library([("a", "A orig"), ("b", "B orig")])
        cred = lib.assign(["a"], "crew")
        draft = lib.create_revision("r")
        draft.update("a", "A draft")
        draft.update("b", "B draft")
        with self.assertRaises(EditOwnershipError):
            lib.publish_revision("r")
        # Whole draft rejected: no commit, draft still editing.
        self.assertEqual(lib.last_seq, 2)
        self.assertEqual(lib.get_revision("r").status, "editing")
        self.assertEqual(self.formal_docs(lib), {"a": "A orig", "b": "B orig"})
        # The credential can still write a; an unrelated draft stays blocked
        # until the owned id is already equal formally (then it needs no
        # ordinary write and does not block the other adopt id).
        lib.submit_updates(cred, "req-1", [("a", "A draft")])
        result = lib.publish_revision("r")
        self.assertEqual(result.kind, KIND_COMMITTED)
        self.assertEqual([c.doc_id for c in result.changes], ["b"])
        lib.close()

    def test_publish_rejects_when_any_actual_write_is_locked(self):
        lib = self.make_library([("a", "A"), ("b", "B"), ("c", "C")])
        lib.assign(["b"], "crew")
        draft = lib.create_revision("r")
        draft.update("a", "A2")
        draft.update("b", "B2")  # locked and still at baseline formally
        draft.update("c", "C2")
        with self.assertRaises(EditOwnershipError):
            lib.publish_revision("r")
        self.assertEqual(lib.last_seq, 3)
        lib.close()

    def test_publish_batch_is_atomic_with_existing_formal_commits(self):
        # Deterministic interleaving: a formal commit lands between draft
        # creation and publication; the decision sees the newest state.
        lib = self.make_library([("m1", "orig")])
        draft = lib.create_revision("r")
        draft.update("m1", "draft result")
        lib.update("m1", "independent formal change")
        result = lib.publish_revision("r")
        self.assertEqual(result.kind, KIND_CONFLICT)
        self.assertEqual(result.conflicts[0].original, "orig")
        self.assertEqual(result.conflicts[0].draft, "draft result")
        self.assertEqual(result.conflicts[0].current, "independent formal change")
        lib.close()


# ---------------------------------------------------------------------------
# Crash recovery (subprocess fault injection)
# ---------------------------------------------------------------------------


class TestRevisionCrashRecovery(TempDirTestCase):
    CHILD = os.path.join(os.path.dirname(__file__), "revision_crash_child.py")

    def _run_child(self, mode):
        src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        pkg = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-I", self.CHILD, src, pkg, mode, self.root],
            env=env, capture_output=True, text=True, timeout=180,
        )
        self.assertNotEqual(
            result.returncode, 0,
            "child did not crash for mode %s: %s\n%s"
            % (mode, result.stdout, result.stderr),
        )
        return result

    def _mirror(self, lib):
        sub = lib.subscribe("mirror")
        return sub

    def test_confirmed_draft_edits_replayed_after_log_only_crash(self):
        self._run_child("draft_edit_log_crash")
        lib = Library.open(self.root)
        draft = lib.get_revision("proof")
        docs = draft.content_map()
        # The edit that returned is present; the edit killed right after its
        # log record was fsynced is reconstructed by replaying the log.
        self.assertEqual(docs["a"], "alpha edit one")
        self.assertEqual(docs["b"], "bravo edit two")
        self.assertEqual(docs["c"], "charlie manual orig")
        # Formal library never saw draft edits.
        self.assertEqual(
            self.formal_docs(lib),
            {"a": "alpha manual orig", "b": "bravo manual orig",
             "c": "charlie manual orig"},
        )
        # Editing continues after recovery.
        draft.update("c", "charlie continued")
        self.assertEqual(draft.content_map()["c"], "charlie continued")
        lib.close()

    def test_publish_intent_crash_means_not_happened_then_reapply(self):
        self._run_child("publish_intent_crash")
        lib = Library.open(self.root)
        draft = lib.get_revision("proof")
        self.assertEqual(draft.status, "editing")
        self.assertIsNone(lib.revision_publication("proof"))
        # Formal and mirror are untouched by the unanswered publish.
        self.assertEqual(
            self.formal_docs(lib),
            {"a": "alpha manual orig", "b": "bravo manual orig",
             "c": "charlie manual orig"},
        )
        sub = self._mirror(lib)
        self.assertEqual(sub.read_batches(), [])

        result = lib.publish_revision("proof")
        self.assertEqual(result.kind, KIND_COMMITTED)
        self.assertEqual(result.seq, 4)  # three initial adds -> seq3
        self.assertEqual(
            {c.doc_id: c.body for c in result.changes},
            {"a": "alpha manual REVISED meter", "b": None},
        )
        batches = sub.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].seq, 4)
        self.assertEqual(batches[0].as_dict(),
                         {"a": "alpha manual REVISED meter", "b": None})
        sub.confirm(4)
        # Repeated application returns the original result with no new batch.
        self.assertEqual(lib.publish_revision("proof").seq, 4)
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_publish_wal_crash_is_reconciled_as_landed(self):
        self._run_child("publish_wal_crash")
        lib = Library.open(self.root)
        draft = lib.get_revision("proof")
        # Recovery tied the intent to the surviving token WAL batch.
        self.assertEqual(draft.status, "published")
        pub = draft.publication
        self.assertEqual(pub.kind, KIND_COMMITTED)
        self.assertEqual(pub.seq, 4)
        self.assertEqual(
            {c.doc_id: c.body for c in pub.changes},
            {"a": "alpha manual REVISED meter", "b": None},
        )
        # The recovered formal index has the complete publish effect.
        self.assertEqual(
            self.formal_docs(lib),
            {"a": "alpha manual REVISED meter", "c": "charlie manual orig"},
        )
        # The mirror receives exactly the one publish batch from the same
        # recovered history.
        sub = self._mirror(lib)
        batches = sub.read_batches()
        self.assertEqual([b.seq for b in batches], [4])
        self.assertEqual(batches[0].as_dict(),
                         {"a": "alpha manual REVISED meter", "b": None})
        sub.confirm(4)
        # Re-applying after recovery returns the recovered original result
        # and never delivers the batch again.
        self.assertEqual(lib.publish_revision("proof").seq, 4)
        self.assertEqual(sub.read_batches(), [])
        lib.close()

        # A second reopen keeps the reconciled result.
        lib = Library.open(self.root)
        self.assertEqual(lib.publish_revision("proof").seq, 4)
        sub = lib.subscribe("mirror")
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_publish_marker_crash_is_reconciled_as_landed(self):
        self._run_child("publish_marker_crash")
        lib = Library.open(self.root)
        draft = lib.get_revision("proof")
        self.assertEqual(draft.status, "published")
        self.assertEqual(draft.publication.seq, 4)
        self.assertEqual(
            self.formal_docs(lib),
            {"a": "alpha manual REVISED meter", "c": "charlie manual orig"},
        )
        sub = self._mirror(lib)
        batches = sub.read_batches()
        self.assertEqual([b.seq for b in batches], [4])
        sub.confirm(4)
        self.assertEqual(lib.publish_revision("proof").seq, 4)
        lib.close()

    def test_recovered_publish_does_not_overwrite_later_formal_commit(self):
        self._run_child("publish_then_other_write_crash")
        with open(os.path.join(self.root, "expected_pub_seq.txt")) as f:
            pub_seq = int(f.read().strip())
        lib = Library.open(self.root)
        self.assertEqual(lib.get_revision("proof").publication.seq, pub_seq)
        # The independent later formal edit survived and is untouched.
        self.assertEqual(
            self.formal_docs(lib),
            {"a": "alpha manual REVISED meter",
             "c": "charlie independent later edit"},
        )
        # Re-applying the published draft returns its original seq.
        self.assertEqual(lib.publish_revision("proof").seq, pub_seq)
        sub = self._mirror(lib)
        batches = sub.read_batches()
        self.assertEqual([b.seq for b in batches], [pub_seq, pub_seq + 1])
        self.assertEqual(batches[0].as_dict(),
                         {"a": "alpha manual REVISED meter", "b": None})
        self.assertEqual(batches[1].as_dict(),
                         {"c": "charlie independent later edit"})
        for b in batches:
            sub.confirm(b.seq)
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_torn_draft_edit_tail_is_discarded(self):
        lib = self.make_library([("a", "alpha")])
        draft = lib.create_revision("r")
        draft.update("a", "committed edit")
        lib.close()
        log = os.path.join(self.root, DRAFTS_DIRNAME, "r", "edit.log")
        with open(log, "ab") as f:
            f.write(b'{"type": "draft_edit", "rev": 2, "ops": [["upsert", "a", "partial')
        lib = Library.open(self.root)
        draft = lib.get_revision("r")
        self.assertEqual(draft.content_map()["a"], "committed edit")
        # The torn tail was truncated and a fresh edit gets the next rev.
        draft.update("a", "fresh edit")
        self.assertEqual(draft.content_map()["a"], "fresh edit")
        lib.close()

    def test_orphan_draft_directory_from_failed_creation_is_swept(self):
        lib = self.make_library([("a", "alpha")])
        lib.close()
        # Simulate a creation that died after making the directory but
        # before writing draft.json.
        os.makedirs(os.path.join(self.root, DRAFTS_DIRNAME, "halfborn"))
        lib = Library.open(self.root)
        self.assertEqual(lib.revision_names(), [])
        # The name can now be used.
        draft = lib.create_revision("halfborn")
        draft.add("x", "y")
        self.assertEqual(draft.content_map(), {"a": "alpha", "x": "y"})
        lib.close()


# ---------------------------------------------------------------------------
# Concurrency / interleaving
# ---------------------------------------------------------------------------


class TestRevisionInterleaving(TempDirTestCase):
    def test_concurrent_draft_edits_and_formal_commits(self):
        lib = self.make_library([("m0", "base 0")])
        drafts = [lib.create_revision("d%d" % i) for i in range(4)]
        errors = []

        def draft_worker(i):
            try:
                d = drafts[i]
                for j in range(40):
                    d.update("shared-%d" % (i % 2), "draft %d body %d" % (i, j))
                    d.add("d%d-doc%d" % (i, j), "unique %d %d" % (i, j))
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        def formal_worker():
            try:
                for j in range(40):
                    lib.update("m0", "formal body %d" % j)
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=draft_worker, args=(i,))
                   for i in range(4)]
        threads.append(threading.Thread(target=formal_worker))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # Formal history is a clean contiguous prefix; every draft is still
        # usable and its final content is intact.
        self.assertGreaterEqual(lib.last_seq, 40)
        for i, d in enumerate(drafts):
            self.assertIn("d%d-doc39" % i, d.content_map())
        lib.close()

    def test_publish_interleaved_with_rule_switch_is_one_complete_commit(self):
        # A publish lands while the switch's bulk reindex is running (the
        # write lock is free outside the switch critical sections).  The
        # publish must be one complete decision/effect, ride the switch
        # catch-up into the new generation and reach the mirror once.
        lib = self.make_library([("m1", "MS-19 pump orig"),
                                 ("m2", "valve orig")],
                                analyzer=ANALYZER, version="v1")
        mirror = lib.subscribe("mirror")
        mirror.confirm_initial()
        draft = lib.create_revision("r")
        draft.update("m1", "MS-19 pump DRAFT")
        draft.add("m3", "MS-20 new manual")
        outcome = {}

        def phase_hook(phase):
            if phase == "reindexed":
                outcome["result"] = lib.publish_revision("r")

        self.assertTrue(
            lib.switch_version("v2-hyphen", HYPHEN_ANALYZER,
                               _phase_hook=phase_hook)
        )
        result = outcome["result"]
        self.assertEqual(result.kind, KIND_COMMITTED)
        self.assertEqual(result.seq, 3)  # two initial adds -> seq2
        self.assertEqual(
            {c.doc_id: c.body for c in result.changes},
            {"m1": "MS-19 pump DRAFT", "m3": "MS-20 new manual"},
        )
        with lib.open_view() as view:
            self.assertEqual(view.version, "v2-hyphen")
            docs = {st[view._id_field]: st[view._body_field]
                    for st in view._searcher.documents()}
            self.assertEqual(
                docs,
                {"m1": "MS-19 pump DRAFT", "m2": "valve orig",
                 "m3": "MS-20 new manual"},
            )
            self.assertEqual(view.search_term("MS-19").doc_ids(), ["m1"])
        batches = mirror.read_batches()
        self.assertEqual([b.seq for b in batches], [3])
        self.assertEqual(
            batches[0].as_dict(),
            {"m1": "MS-19 pump DRAFT", "m3": "MS-20 new manual"},
        )
        # The draft itself still searches with the creation rules.
        with draft.open_view() as dv:
            self.assertEqual(dv.version, "v1")
            self.assertEqual(dv.search_term("MS-19").doc_ids(), ["m1"])
        lib.close()

    def test_publish_interleaved_with_merge(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        draft = lib.create_revision("r")
        draft.update("m1", "alpha draft")
        # Merge on another thread while publishing is serialized by the lock;
        # either ordering must leave a consistent single commit.
        errors = []

        def merge_worker():
            try:
                for _ in range(10):
                    lib.merge()
            except Exception as e:  # pragma: no cover
                errors.append(e)

        t = threading.Thread(target=merge_worker)
        t.start()
        result = lib.publish_revision("r")
        t.join()
        self.assertEqual(errors, [])
        self.assertEqual(result.kind, KIND_COMMITTED)
        self.assertEqual(
            self.formal_docs(lib), {"m1": "alpha draft", "m2": "bravo"}
        )
        lib.merge()
        lib.close()


# ---------------------------------------------------------------------------
# Package surface / alias compatibility
# ---------------------------------------------------------------------------


class TestRevisionApiSurface(TempDirTestCase):
    def test_alias_modules_and_names(self):
        import versioned_whoosh.revision as singular
        from versioned_whoosh import (
            Draft, DraftConflict, DraftPublishResult, Revision,
            RevisionConflict as RC, RevisionDraft as RD,
            RevisionNotFoundError as RNF,
        )
        self.assertIs(Revision, RevisionDraft)
        self.assertIs(Draft, RevisionDraft)
        self.assertIs(DraftConflict, RevisionConflict)
        self.assertIs(DraftPublishResult, PublishResult)
        self.assertIs(singular.RevisionDraft, RevisionDraft)
        lib = self.make_library([("m1", "a")])
        d = lib.create_draft("alias-name")
        self.assertIsInstance(d, RD)
        self.assertIsInstance(lib.get_draft("alias-name"), RevisionDraft)
        res = lib.publish_draft("alias-name")
        self.assertIsInstance(res, PublishResult)
        self.assertIsNotNone(lib.draft_publication("alias-name"))
        with self.assertRaises(RNF):
            lib.get_draft("nope")
        lib.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
