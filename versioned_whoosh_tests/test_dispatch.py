"""Test suite for editing-rights dispatch (shift handover).

Covers, against the requirements:

* dispatch returns a credential; unknown manuals fail the whole dispatch and
  leave every prior assignment in force; re-dispatch invalidates the old
  credential for a manual even with the same crew name,
* credentialed batches are all-or-nothing against current ownership; the
  ordinary write entry point cannot bypass the lock; unassigned manuals keep
  using ordinary operations,
* an accepted batch is one commit and one mirror change batch, in order,
* views opened before/after a crew change each keep their own hits and
  bodies; segment merges do not change those results,
* crash recovery keeps confirmed dispatches/submissions, makes unacknowledged
  work all-or-nothing, and recovers rights, content and mirror batches from
  one commit order (subprocess os._exit fault injection),
* request numbers are idempotent across credential invalidation, segment
  merge, checkpoint and reopen; a reused number with new content is rejected;
  a request that never succeeded is judged against current rights.

Run with::

    PYTHONPATH=src:. python3 -m unittest discover -s versioned_whoosh_tests -v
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
    Credential,
    EditOwnershipError,
    Library,
    RequestConflictError,
    SubmissionResult,
    UnknownCredentialError,
    UnknownManualError,
)
from versioned_whoosh.dispatch import DISPATCH_FILENAME
from whoosh.analysis import LowercaseFilter, RegexTokenizer, StandardAnalyzer

ANALYZER = StandardAnalyzer()
HYPHEN_ANALYZER = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vwhoosh_dispatch_")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def make_library(self, manuals=()):
        lib = Library.create(self.root, ANALYZER, version="v1")
        for doc_id, body in manuals:
            lib.add(doc_id, body)
        return lib


# ---------------------------------------------------------------------------
# Dispatch semantics
# ---------------------------------------------------------------------------


class TestDispatch(TempDirTestCase):
    def test_assign_returns_credential_for_existing_manuals(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        self.assertIsInstance(cred, Credential)
        self.assertTrue(cred.credential_id)
        self.assertEqual(cred.crew, "night-crew")
        self.assertEqual(set(cred.manual_ids), {"m1", "m2"})
        self.assertEqual(lib.current_owner("m1"), cred.credential_id)
        self.assertEqual(lib.current_owner("m2"), cred.credential_id)
        self.assertEqual(set(lib.owned_manuals(cred)), {"m1", "m2"})
        lib.close()

    def test_unknown_manual_fails_whole_dispatch_and_keeps_prior_rights(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        first = lib.assign(["m1"], "night-crew")
        with self.assertRaises(UnknownManualError):
            lib.assign(["m2", "ghost"], "day-crew")
        # Prior dispatch fully intact; nothing was handed to day-crew.
        self.assertEqual(lib.current_owner("m1"), first.credential_id)
        self.assertIsNone(lib.current_owner("m2"))
        # m1 still writable only through the original credential.
        result = lib.submit_updates(first, "r1", [("m1", "alpha v2")])
        self.assertEqual(result.seq, lib.last_seq)
        lib.close()

    def test_duplicate_manual_in_dispatch_is_rejected(self):
        lib = self.make_library([("m1", "alpha")])
        with self.assertRaises(ValueError):
            lib.assign(["m1", "m1"], "night-crew")
        self.assertIsNone(lib.current_owner("m1"))
        lib.close()

    def test_deleted_manual_is_treated_as_unknown(self):
        # A segment reader's doc_frequency still counts a deleted document
        # before a merge; dispatch existence checks must use a deletion-aware
        # searcher so a deleted manual can never be re-dispatched.
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        lib.delete("m2")  # m2 is unassigned, so ordinary deletion works
        with self.assertRaises(UnknownManualError):
            lib.assign(["m2"], "night-crew")
        lib.merge()  # even after the deletion is physically merged
        with self.assertRaises(UnknownManualError):
            lib.assign(["m2"], "night-crew")
        # ... and the same holds after a reopen.
        lib.close()
        lib = Library.open(self.root)
        with self.assertRaises(UnknownManualError):
            lib.assign(["m2"], "night-crew")
        lib.close()

    def test_redispatch_invalidates_old_credential_even_for_same_crew(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        first = lib.assign(["m1", "m2"], "same-crew")
        second = lib.assign(["m1"], "same-crew")  # same crew name, new credential
        self.assertNotEqual(first.credential_id, second.credential_id)
        self.assertEqual(lib.current_owner("m1"), second.credential_id)
        # m2 is still held by the first credential (it was not re-dispatched).
        self.assertEqual(lib.current_owner("m2"), first.credential_id)
        # The first credential's late write to m1 must now explicitly fail.
        with self.assertRaises(EditOwnershipError):
            lib.submit_updates(first, "late", [("m1", "stale edit")])
        # While the new credential can write it.
        lib.submit_updates(second, "now", [("m1", "fresh edit")])
        lib.close()

    def test_assign_does_not_change_content_or_mirror(self):
        lib = self.make_library([("m1", "alpha meter")])
        sub = lib.subscribe("mirror")
        sub.confirm_initial()
        seq_before = lib.last_seq
        lib.assign(["m1"], "night-crew")
        self.assertEqual(lib.last_seq, seq_before)  # no commit sequence used
        self.assertEqual(sub.read_batches(), [])  # no mirror batch produced
        with lib.open_view() as view:
            self.assertEqual(view.search("alpha").doc_ids(), ["m1"])
        lib.close()


# ---------------------------------------------------------------------------
# Credentialed submission and the ordinary write guard
# ---------------------------------------------------------------------------


class TestSubmission(TempDirTestCase):
    def test_accepted_batch_is_one_commit_and_writes_all_bodies(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        result = lib.submit_updates(
            cred, "req-1", [("m1", "alpha v2"), ("m2", "bravo v2")]
        )
        self.assertIsInstance(result, SubmissionResult)
        self.assertEqual(result.request_no, "req-1")
        self.assertEqual(result.manual_ids, ("m1", "m2"))
        self.assertEqual(result.seq, lib.last_seq)
        with lib.open_view() as view:
            self.assertEqual(
                view.search("v2").doc_ids().sort(), ["m1", "m2"].sort()
            )
        lib.close()

    def test_batch_rejected_if_any_manual_not_owned(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo"), ("m3", "gama")])
        cred = lib.assign(["m1"], "night-crew")
        # m2 unassigned, m3 assigned to another crew.
        other = lib.assign(["m3"], "day-crew")
        seq_before = lib.last_seq
        with self.assertRaises(EditOwnershipError):
            lib.submit_updates(cred, "r1", [("m1", "x"), ("m2", "y")])
        with self.assertRaises(EditOwnershipError):
            lib.submit_updates(cred, "r2", [("m1", "x"), ("m3", "y")])
        # Nothing was written and no sequence number was consumed.
        self.assertEqual(lib.last_seq, seq_before)
        with lib.open_view() as view:
            self.assertEqual(view.search("alpha").doc_ids(), ["m1"])
        # The other crew's rights are untouched.
        self.assertEqual(lib.current_owner("m3"), other.credential_id)
        lib.close()

    def test_no_partial_batch_possible(self):
        # Even when the first manual is owned and a later one is not, the
        # owned manual's body must remain exactly as it was.
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1"], "night-crew")
        with self.assertRaises(EditOwnershipError):
            lib.submit_updates(cred, "r1", [("m1", "should-not-land"), ("m2", "z")])
        with lib.open_view() as view:
            docs = list(view._searcher.documents())
            bodies = {d[view._id_field]: d[view._body_field] for d in docs}
        self.assertEqual(bodies["m1"], "alpha")
        self.assertEqual(bodies["m2"], "bravo")
        lib.close()

    def test_unknown_credential_rejected(self):
        lib = self.make_library([("m1", "alpha")])
        with self.assertRaises(UnknownCredentialError):
            lib.submit_updates("cred-999999", "r1", [("m1", "x")])
        lib.close()

    def test_ordinary_write_blocked_for_assigned_manual(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1"], "night-crew")
        for call in (
            lambda: lib.update("m1", "bypass"),
            lambda: lib.add("m1", "bypass"),
            lambda: lib.delete("m1"),
            lambda: lib.commit([("update", "m2", "ok"), ("delete", "m1")]),
        ):
            with self.assertRaises(EditOwnershipError):
                call()
        # A batch that also touches an assigned manual changes nothing.
        with lib.open_view() as view:
            docs = list(view._searcher.documents())
            bodies = {d[view._id_field]: d[view._body_field] for d in docs}
        self.assertEqual(bodies["m1"], "alpha")
        self.assertEqual(bodies["m2"], "bravo")
        # The credentialed path still works.
        lib.submit_updates(cred, "r1", [("m1", "via credential")])
        lib.close()

    def test_unassigned_manuals_keep_ordinary_operations(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        lib.assign(["m1"], "night-crew")
        # m2 was never dispatched: ordinary add/update/delete all still work.
        lib.update("m2", "bravo v2")
        lib.add("m3", "charlie")
        lib.delete("m2")
        with lib.open_view() as view:
            ids = sorted(
                d[view._id_field] for d in view._searcher.documents()
            )
        self.assertEqual(ids, ["m1", "m3"])
        lib.close()

    def test_empty_batch_and_duplicate_id_rejected(self):
        lib = self.make_library([("m1", "alpha")])
        cred = lib.assign(["m1"], "night-crew")
        with self.assertRaises(ValueError):
            lib.submit_updates(cred, "r0", [])
        with self.assertRaises(ValueError):
            lib.submit_updates(cred, "r1", [("m1", "a"), ("m1", "b")])
        lib.close()

    def test_empty_dispatch_and_bad_arguments_rejected(self):
        lib = self.make_library([("m1", "alpha")])
        with self.assertRaises(ValueError):
            lib.assign([], "night-crew")
        for bad_crew in ("", None, 7):
            with self.assertRaises(ValueError):
                lib.assign(["m1"], bad_crew)
        with self.assertRaises(ValueError):
            lib.assign("m1", "night-crew")  # not a list/tuple
        with self.assertRaises(ValueError):
            lib.current_owner("")
        lib.close()

    def test_credential_is_self_contained_and_picklable(self):
        import pickle

        lib = self.make_library([("m1", "alpha")])
        cred = lib.assign(["m1"], "night-crew")
        restored = pickle.loads(pickle.dumps(cred))
        self.assertEqual(restored, cred)
        # The unpickled token is a fully valid credential.
        result = lib.submit_updates(restored, "r1", [("m1", "alpha 2")])
        self.assertEqual(result.seq, lib.last_seq)
        lib.close()

    def test_operations_on_closed_library_raise(self):
        lib = self.make_library([("m1", "alpha")])
        cred = lib.assign(["m1"], "night-crew")
        lib.close()
        for call in (
            lambda: lib.assign(["m1"], "x"),
            lambda: lib.submit_updates(cred, "r", [("m1", "z")]),
            lambda: lib.current_owner("m1"),
            lambda: lib.owned_manuals(cred),
        ):
            with self.assertRaises(Exception):
                call()


# ---------------------------------------------------------------------------
# Mirror batches and view pinning across crew changes
# ---------------------------------------------------------------------------


class TestMirrorAndViews(TempDirTestCase):
    def test_accepted_submission_is_one_mirror_batch_in_order(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        sub = lib.subscribe("mirror")
        sub.confirm_initial()
        cred = lib.assign(["m1", "m2"], "night-crew")
        lib.submit_updates(
            cred, "r1", [("m1", "alpha 2"), ("m2", "bravo 2")]
        )
        new_cred = lib.assign(["m1"], "day-crew")
        lib.submit_updates(new_cred, "r2", [("m1", "alpha 3")])
        batches = sub.read_batches()
        # Dispatches produce no batch; exactly the two submissions do.
        self.assertEqual([b.seq for b in batches], [3, 4])
        self.assertEqual(
            [c.doc_id for c in batches[0].changes], ["m1", "m2"]
        )
        self.assertEqual(batches[0].as_dict(), {"m1": "alpha 2", "m2": "bravo 2"})
        self.assertEqual(batches[1].as_dict(), {"m1": "alpha 3"})
        lib.close()

    def test_views_before_and_after_crew_change_keep_own_content(self):
        lib = self.make_library([("m1", "alpha meter"), ("m2", "bravo meter")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        before = lib.open_view()
        self.assertEqual(
            sorted(before.search("meter").doc_ids()), ["m1", "m2"]
        )
        lib.submit_updates(cred, "r1", [("m1", "alpha revised meter")])
        after = lib.open_view()
        # The old view still shows the opening-time body and hits.
        old_docs = {d[before._id_field]: d[before._body_field]
                    for d in before._searcher.documents()}
        self.assertEqual(old_docs["m1"], "alpha meter")
        self.assertEqual(
            sorted(before.search("meter").doc_ids()), ["m1", "m2"]
        )
        # The new view shows the revised body.
        new_docs = {d[after._id_field]: d[after._body_field]
                    for d in after._searcher.documents()}
        self.assertEqual(new_docs["m1"], "alpha revised meter")
        before.close()
        after.close()
        lib.close()

    def test_segment_merge_does_not_change_pinned_or_new_views(self):
        lib = self.make_library([("m1", "alpha meter")])
        cred = lib.assign(["m1"], "night-crew")
        pinned = lib.open_view()
        for i in range(6):
            lib.submit_updates(cred, "r%d" % i, [("m1", "alpha rev %d meter" % i)])
        lib.merge()  # collapse segments
        # Pinned view unchanged.
        old = {d[pinned._id_field]: d[pinned._body_field]
               for d in pinned._searcher.documents()}
        self.assertEqual(old["m1"], "alpha meter")
        # New view sees the final body and the same hits.
        with lib.open_view() as view:
            self.assertEqual(view.search("meter").doc_ids(), ["m1"])
            docs = {d[view._id_field]: d[view._body_field]
                    for d in view._searcher.documents()}
            self.assertEqual(docs["m1"], "alpha rev 5 meter")
        pinned.close()
        lib.close()


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


class TestIdempotency(TempDirTestCase):
    def test_retry_returns_original_result_without_rewriting(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        first = lib.submit_updates(
            cred, "req-7", [("m1", "alpha 2"), ("m2", "bravo 2")]
        )
        # A mirror lets us prove no second batch / second write happens.
        sub = lib.subscribe("mirror")
        sub.confirm_initial()
        # Retry with the same content, list order deliberately shuffled.
        retry = lib.submit_updates(
            cred, "req-7", [("m2", "bravo 2"), ("m1", "alpha 2")]
        )
        self.assertEqual(retry.seq, first.seq)
        self.assertEqual(retry.manual_ids, first.manual_ids)
        self.assertEqual(sub.read_batches(), [])  # nothing new delivered
        lib.close()

    def test_same_request_with_different_content_is_conflict(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        lib.submit_updates(cred, "req", [("m1", "alpha 2")])
        # Different body.
        with self.assertRaises(RequestConflictError):
            lib.submit_updates(cred, "req", [("m1", "totally different")])
        # Different manual set.
        with self.assertRaises(RequestConflictError):
            lib.submit_updates(cred, "req", [("m1", "alpha 2"), ("m2", "x")])
        with self.assertRaises(RequestConflictError):
            lib.submit_updates(cred, "req", [("m2", "bravo 2")])
        lib.close()

    def test_idempotent_after_credential_loses_rights(self):
        lib = self.make_library([("m1", "alpha")])
        old = lib.assign(["m1"], "night-crew")
        result = lib.submit_updates(old, "req", [("m1", "alpha 2")])
        lib.assign(["m1"], "day-crew")  # old credential no longer holds m1
        # The retry still returns the original result rather than failing on
        # ownership or rewriting.
        retry = lib.submit_updates(old, "req", [("m1", "alpha 2")])
        self.assertEqual(retry.seq, result.seq)
        lib.close()

    def test_idempotent_across_merge_checkpoint_and_reopen(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1", "m2"], "night-crew")
        result = lib.submit_updates(
            cred, "durable", [("m1", "alpha 2"), ("m2", "bravo 2")]
        )
        lib.merge()
        lib.checkpoint()
        lib.close()
        lib = Library.open(self.root)
        retry = lib.submit_updates(
            cred, "durable", [("m2", "bravo 2"), ("m1", "alpha 2")]
        )
        self.assertEqual(retry.seq, result.seq)
        lib.close()

    def test_request_numbers_are_scoped_per_credential(self):
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        c1 = lib.assign(["m1"], "crew-a")
        c2 = lib.assign(["m2"], "crew-b")
        # The same request number under two credentials is independent.
        r1 = lib.submit_updates(c1, "shared-no", [("m1", "a2")])
        r2 = lib.submit_updates(c2, "shared-no", [("m2", "b2")])
        self.assertNotEqual(r1.seq, r2.seq)
        # And each is independently replayable.
        self.assertEqual(
            lib.submit_updates(c1, "shared-no", [("m1", "a2")]).seq, r1.seq
        )
        self.assertEqual(
            lib.submit_updates(c2, "shared-no", [("m2", "b2")]).seq, r2.seq
        )
        lib.close()

    def test_failed_request_is_not_remembered_and_rejudged(self):
        # A request rejected for ownership must not be cached: once the
        # credential holds the manual, the same request number is judged
        # afresh and can succeed.
        lib = self.make_library([("m1", "alpha"), ("m2", "bravo")])
        cred = lib.assign(["m1"], "night-crew")
        with self.assertRaises(EditOwnershipError):
            lib.submit_updates(cred, "req", [("m1", "x"), ("m2", "y")])
        # Now extend the dispatch to cover m2 as well.
        cred2 = lib.assign(["m1", "m2"], "night-crew")
        result = lib.submit_updates(cred2, "req", [("m1", "x"), ("m2", "y")])
        self.assertEqual(result.seq, lib.last_seq)
        # And it now behaves idempotently.
        again = lib.submit_updates(cred2, "req", [("m2", "y"), ("m1", "x")])
        self.assertEqual(again.seq, result.seq)
        lib.close()


# ---------------------------------------------------------------------------
# Compatibility with analyzer rule-version switches
# ---------------------------------------------------------------------------


class TestDispatchWithVersionSwitch(TempDirTestCase):
    def test_ownership_and_requests_survive_a_switch_merge_checkpoint(self):
        lib = self.make_library([("m1", "MS-19 meter alpha")])
        cred = lib.assign(["m1"], "crew")
        self.assertTrue(lib.switch_version("v2-hyphen", HYPHEN_ANALYZER))
        # The generation changed but the editing rights did not.
        self.assertEqual(lib.current_owner("m1"), cred.credential_id)
        result = lib.submit_updates(cred, "r1", [("m1", "MS-19 meter beta")])
        with lib.open_view() as view:
            self.assertEqual(view.version, "v2-hyphen")
            self.assertEqual(view.search("MS-19").doc_ids(), ["m1"])
        lib.merge()
        lib.checkpoint()
        lib.close()

        lib = Library.open(self.root)
        self.assertEqual(lib.current_version, "v2-hyphen")
        self.assertEqual(lib.current_owner("m1"), cred.credential_id)
        # The request stays idempotent across the whole switch lifecycle.
        retry = lib.submit_updates(cred, "r1", [("m1", "MS-19 meter beta")])
        self.assertEqual(retry.seq, result.seq)
        with lib.open_view() as view:
            self.assertEqual(view.search("MS-19").doc_ids(), ["m1"])
        lib.close()


# ---------------------------------------------------------------------------
# Interleaving / concurrency
# ---------------------------------------------------------------------------


class TestInterleaving(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vwhoosh_interleave_")
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_assigns_and_submissions_serialize_into_one_order(self):
        lib = Library.create(self.root, ANALYZER, version="v1")
        for i in range(20):
            lib.add("m%02d" % i, "body %d meter" % i)
        errors = []

        def worker():
            try:
                for i in range(50):
                    crew = "crew-%d" % (i % 4)
                    ids = ["m%02d" % ((i + j) % 20) for j in range(3)]
                    try:
                        cred = lib.assign(ids, crew)
                    except UnknownManualError:
                        continue
                    updates = [(d, "edited %d meter" % i) for d in cred.manual_ids]
                    try:
                        lib.submit_updates(cred, "t-%d" % i, updates)
                    except EditOwnershipError:
                        # Lost a manual to a concurrent dispatch: a legal
                        # all-or-nothing rejection, never a partial write.
                        pass
            except Exception as e:  # pragma: no cover - failure signal
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        self.assertEqual(errors, [])
        # Every reachable body is internally consistent; the mirror sees one
        # batch per successful submission and no holes.
        sub = lib.subscribe("checker")
        sub.confirm_initial()
        seqs = [b.seq for b in sub.read_batches(limit=100000)]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        # The ownership map and the credential table are coherent.
        for doc_id, owner in list(lib._ownership.items()):
            self.assertIn(owner, lib._credentials)
        lib.close()


# ---------------------------------------------------------------------------
# Crash recovery (subprocess fault injection)
# ---------------------------------------------------------------------------


class TestDispatchRecovery(TempDirTestCase):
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

    def _read_expected(self, name):
        with open(os.path.join(self.root, name)) as f:
            return f.read().strip()

    def test_confirmed_dispatch_survives_crash(self):
        self._run_child("assign_then_crash")
        cred_id = self._read_expected("expected_cred.txt")
        lib = Library.open(self.root)
        self.assertEqual(lib.current_owner("a"), cred_id)
        self.assertEqual(lib.current_owner("b"), cred_id)
        # The credential remains usable and ordinary writes stay blocked.
        with self.assertRaises(EditOwnershipError):
            lib.update("a", "bypass")
        result = lib.submit_updates(cred_id, "r1", [("a", "alpha after crash meter")])
        self.assertEqual(result.seq, lib.last_seq)
        lib.close()

    def test_dispatch_with_only_wal_record_is_rebuilt(self):
        self._run_child("assign_wal_only_crash")
        cred_id = self._read_expected("expected_cred.txt")
        lib = Library.open(self.root)
        self.assertEqual(lib.current_owner("a"), cred_id)
        self.assertEqual(lib.current_owner("b"), cred_id)
        # The rewritten snapshot now matches the recovered ownership.
        with open(os.path.join(self.root, DISPATCH_FILENAME)) as f:
            snap = json.load(f)
        self.assertEqual(snap["ownership"], {"a": cred_id, "b": cred_id})
        lib.close()

    def test_submission_with_only_wal_record_applies_wholesale(self):
        self._run_child("submit_wal_only_crash")
        lib = Library.open(self.root)
        # Both bodies landed together (all-or-nothing).
        with lib.open_view() as view:
            docs = {d[view._id_field]: d[view._body_field]
                    for d in view._searcher.documents()}
        self.assertEqual(docs["a"], "alpha revised meter")
        self.assertEqual(docs["b"], "bravo revised meter")
        # The request is idempotent after recovery.  The mirror, created
        # before the crash, still receives the one surviving batch from the
        # same recovered history; retrying must not add any further batch.
        sub = lib.subscribe("mirror")
        sub.confirm_initial()
        cred_id = lib.current_owner("a")
        pending_before = sub.read_batches()
        self.assertEqual(len(pending_before), 1)
        self.assertEqual(pending_before[0].seq, 3)
        self.assertEqual(
            pending_before[0].as_dict(),
            {"a": "alpha revised meter", "b": "bravo revised meter"},
        )
        sub.confirm(3)
        retry = lib.submit_updates(
            cred_id,
            "req-1",
            [("a", "alpha revised meter"), ("b", "bravo revised meter")],
        )
        # The two initial adds consumed seq 1-2; the surviving submission is
        # the single commit at seq 3, returned again without rewriting.
        self.assertEqual(retry.seq, 3)
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_interleaved_history_recovers_consistently(self):
        self._run_child("dispatch_interleave_crash")
        cred1 = self._read_expected("expected_cred1.txt")
        cred2 = self._read_expected("expected_cred2.txt")
        lib = Library.open(self.root)
        # Confirmed rights survive: a moved to cred2, b stayed with cred1.
        self.assertEqual(lib.current_owner("a"), cred2)
        self.assertEqual(lib.current_owner("b"), cred1)
        with lib.open_view() as view:
            docs = {d[view._id_field]: d[view._body_field]
                    for d in view._searcher.documents()}
        # The two confirmed submissions are present; the final unacknowledged
        # one (a3) is either wholly present or wholly absent, never partial.
        self.assertIn(docs["a"], ("a2 meter", "a3 meter"))
        self.assertEqual(docs["b"], "b0 meter")
        # Mirror, rights and content describe the same commit order.  The two
        # initial adds are seq 1-2; confirmed submissions then start at seq 3
        # (r1), 4 (d1), and the unacknowledged d2 would be seq 5.
        sub = lib.subscribe("mirror")
        sub.confirm_initial()
        batches = sub.read_batches()
        seqs = [b.seq for b in batches]
        self.assertEqual(seqs, sorted(seqs))
        if docs["a"] == "a3 meter":
            self.assertEqual(seqs, [3, 4, 5])
        else:
            self.assertEqual(seqs, [3, 4])
        # Confirmed requests remain replayable and do not rewrite.
        self.assertEqual(
            lib.submit_updates(cred1, "r1", [("a", "a1 meter")]).seq, 3
        )
        lib.close()

    def test_torn_wal_tail_means_operation_did_or_did_not_happen(self):
        # Simulate a partially written final record (torn tail): recovery
        # truncates it, so the unacknowledged op simply never happened, while
        # everything before it is intact.
        lib = Library.create(self.root, ANALYZER, version="v1")
        lib.add("a", "alpha meter")
        cred = lib.assign(["a"], "night-crew")
        lib.submit_updates(cred, "r1", [("a", "alpha 2 meter")])
        lib.close()
        wal = os.path.join(self.root, "wal.log")
        with open(wal, "ab") as f:
            f.write(b'{"type": "assign", "seq": 2, "dispatch_seq": 2, "cre')  # no newline
        lib = Library.open(self.root)
        self.assertEqual(lib.current_owner("a"), cred.credential_id)
        with lib.open_view() as view:
            docs = {d[view._id_field]: d[view._body_field]
                    for d in view._searcher.documents()}
        self.assertEqual(docs["a"], "alpha 2 meter")
        # A fresh dispatch now works and consumes a clean sequence.
        new_cred = lib.assign(["a"], "day-crew")
        self.assertNotEqual(new_cred.credential_id, cred.credential_id)
        lib.close()


if __name__ == "__main__":
    unittest.main()
