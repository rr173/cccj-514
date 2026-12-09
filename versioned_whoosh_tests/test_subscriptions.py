"""Test suite for named mirror subscriptions on top of the versioned library.

A subscription gives a mirror site:

* a durable initial listing of every committed document at one sequence
  number, stable until it is confirmed,
* then the per-commit change batches in commit order, one indivisible
  batch per document-changing commit, with independent, durable progress
  per subscription name,
* history reclamation once every registered subscription has confirmed,
  while lagging subscriptions keep every batch they still need,
* crash safety: confirmed progress survives an abrupt exit; unconfirmed
  work is all-or-nothing and every deliverable batch belongs to the same
  commit history as the recovered library.

Run with::

    PYTHONPATH=src:. python3 -m unittest discover -s versioned_whoosh_tests -v
"""

import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

from versioned_whoosh import (
    Batch,
    Change,
    ClosedError,
    Document,
    InitialListing,
    Library,
    LibraryError,
    Op,
)
from versioned_whoosh.library import JOURNAL_DIRNAME, _journal_seq_of
from whoosh.analysis import (
    LowercaseFilter,
    RegexTokenizer,
    StandardAnalyzer,
)

OLD_ANALYZER = StandardAnalyzer()
NEW_ANALYZER = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()


def disk_bytes(path):
    """Allocated disk bytes (counting hard-linked blocks once per link)."""

    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            total += os.stat(os.path.join(dirpath, name)).st_blocks * 512
    return total


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vwhoosh_sub_")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def make_library(self):
        return Library.create(self.root, OLD_ANALYZER, version="v1-split")


# ---------------------------------------------------------------------------
# Initial listing
# ---------------------------------------------------------------------------


class TestInitialListing(TempDirTestCase):
    def test_new_subscription_gets_full_listing_and_seq(self):
        lib = self.make_library()
        lib.add("a", "body a")
        lib.add("b", "body b")
        sub = lib.subscribe("station")
        listing = sub.initial_listing()
        self.assertIsInstance(listing, InitialListing)
        self.assertEqual(listing.seq, 2)
        self.assertEqual(listing.doc_ids(), ["a", "b"])
        self.assertEqual(
            listing.documents,
            [Document("a", "body a"), Document("b", "body b")],
        )
        self.assertFalse(sub.initial_confirmed)
        self.assertEqual(sub.seq, 2)
        lib.close()

    def test_listing_is_stable_until_confirmed(self):
        lib = self.make_library()
        lib.add("a", "old body")
        sub = lib.subscribe("station")
        # The center keeps changing while the mirror reads slowly.
        lib.update("a", "new body")
        lib.add("b", "another body")
        lib.merge()
        lib.checkpoint()
        # Reconnecting with the same name returns the original listing.
        same = lib.subscribe("station")
        listing = same.initial_listing()
        self.assertEqual(listing.seq, 1)
        self.assertEqual(listing.documents, [Document("a", "old body")])
        self.assertFalse(same.initial_confirmed)
        lib.close()

    def test_listing_survives_reopen_until_confirmed(self):
        lib = self.make_library()
        lib.add("a", "body a")
        lib.add("b", "body b")
        lib.subscribe("station")
        lib.add("c", "later body")
        lib.close()

        lib = Library.open(self.root)
        sub = lib.subscribe("station")
        listing = sub.initial_listing()
        self.assertEqual(listing.seq, 2)
        self.assertEqual(listing.doc_ids(), ["a", "b"])
        lib.close()

    def test_empty_library_listing(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        listing = sub.initial_listing()
        self.assertEqual(listing.seq, 0)
        self.assertEqual(listing.documents, [])
        sub.confirm_initial()
        self.assertEqual(sub.read_batches(), [])
        lib.close()

    def test_invalid_names_rejected(self):
        lib = self.make_library()
        for bad in ["", "a/b", ".", "..", "a\0b", 123]:
            with self.assertRaises(ValueError, msg=bad):
                lib.subscribe(bad)
        lib.close()

    def test_read_batches_before_confirm_rejected(self):
        lib = self.make_library()
        lib.add("a", "body")
        sub = lib.subscribe("station")
        with self.assertRaises(LibraryError):
            sub.read_batches()
        with self.assertRaises(LibraryError):
            sub.confirm(1)
        lib.close()


# ---------------------------------------------------------------------------
# Change batches
# ---------------------------------------------------------------------------


class TestChangeBatches(TempDirTestCase):
    def test_batches_follow_commit_order_one_per_commit(self):
        lib = self.make_library()
        lib.add("a", "a0")
        sub = lib.subscribe("station")
        sub.confirm_initial()
        lib.commit([Op.update("a", "a1"), Op.add("b", "b0")])  # seq 2
        lib.delete("b")                                          # seq 3
        lib.add("c", "c0")                                       # seq 4

        batches = sub.read_batches()
        self.assertEqual([b.seq for b in batches], [2, 3, 4])
        self.assertIsInstance(batches[0], Batch)
        self.assertEqual(batches[0].as_dict(), {"a": "a1", "b": "b0"})
        self.assertEqual(batches[1].as_dict(), {"b": None})
        self.assertTrue(batches[1].changes[0].deleted)
        self.assertEqual(batches[2].as_dict(), {"c": "c0"})
        lib.close()

    def test_last_change_per_id_wins_within_batch(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        lib.commit(
            [
                Op.add("a", "first"),
                Op.update("a", "second"),
                Op.add("b", "keep"),
                Op.delete("b"),
                Op.add("b", "revived"),
            ]
        )
        batch = sub.read_batches()[0]
        self.assertEqual(
            sorted((c.doc_id, c.body) for c in batch.changes),
            [("a", "second"), ("b", "revived")],
        )
        lib.close()

    def test_empty_commit_rule_switch_merge_make_no_batch(self):
        lib = self.make_library()
        lib.add("a", "MS-19 meter")
        sub = lib.subscribe("station")
        sub.confirm_initial()
        before = lib.last_seq
        self.assertEqual(lib.commit([]), before)  # empty commit, no seq
        self.assertTrue(lib.switch_version("v2-hyphen", NEW_ANALYZER))
        lib.merge()
        lib.checkpoint()
        self.assertEqual(sub.read_batches(), [])
        # A real document change afterwards still comes through.
        lib.add("b", "MS-19 meter")
        batches = sub.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].as_dict(), {"b": "MS-19 meter"})
        lib.close()

    def test_batches_are_not_split_or_merged(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        for i in range(10):
            lib.add("doc%d" % i, "body %d" % i)
        # Reading with a limit never splits a batch and never loses one.
        first = sub.read_batches(limit=1)
        self.assertEqual([b.seq for b in first], [1])
        rest = sub.read_batches()
        self.assertEqual([b.seq for b in rest], list(range(1, 11)))
        self.assertEqual(len(rest), 10)
        # Unread batches are re-read with identical content.
        again = sub.read_batches()
        self.assertEqual(again, rest)
        lib.close()

    def test_apply_through_every_seq_matches_center_state(self):
        """Mirror content equals the center content at every returned seq."""

        lib = self.make_library()
        rng = random.Random(20261209)
        lib.add("seed", "seed body")
        sub = lib.subscribe("station")
        mirror = {d.doc_id: d.body for d in sub.initial_listing().documents}
        oracle = dict(mirror)
        sub.confirm_initial()
        pool = ["doc%02d" % i for i in range(8)]
        for _ in range(40):
            ops = []
            for _ in range(rng.randint(1, 4)):
                doc_id = rng.choice(pool)
                if rng.random() < 0.3 and doc_id in oracle:
                    ops.append(Op.delete(doc_id))
                    oracle.pop(doc_id, None)
                else:
                    body = "body %d meter" % rng.randint(0, 1000)
                    ops.append(Op.add(doc_id, body))
                    oracle[doc_id] = body
            lib.commit(ops)
            for batch in sub.read_batches():
                for change in batch.changes:
                    if change.deleted:
                        mirror.pop(change.doc_id, None)
                    else:
                        mirror[change.doc_id] = change.body
                sub.confirm(batch.seq)
                # The center's content at this exact commit.
                with lib.open_view() as view:
                    center = {
                        d[view._id_field]: d[view._body_field]
                        for d in view._searcher.documents()
                    }
                self.assertEqual(mirror, center, "seq %d" % batch.seq)
                self.assertEqual(mirror, oracle)
        lib.close()


# ---------------------------------------------------------------------------
# Confirmation and independent progress
# ---------------------------------------------------------------------------


class TestConfirmation(TempDirTestCase):
    def test_confirm_advances_and_never_regresses(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        for i in range(5):
            lib.add("d%d" % i, "body %d" % i)
        sub.confirm(3)
        self.assertEqual(sub.seq, 3)
        sub.confirm(3)  # duplicate confirm: no-op
        self.assertEqual(sub.seq, 3)
        sub.confirm(1)  # behind: no-op
        self.assertEqual(sub.seq, 3)
        self.assertEqual([b.seq for b in sub.read_batches()], [4, 5])
        lib.close()

    def test_confirm_rejects_unknown_positions(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        lib.add("a", "body")
        with self.assertRaises(ValueError):
            sub.confirm(99)  # beyond the last commit
        with self.assertRaises(ValueError):
            sub.confirm(-1)
        lib.close()

    def test_confirm_initial_is_idempotent(self):
        lib = self.make_library()
        lib.add("a", "body")
        sub = lib.subscribe("station")
        sub.confirm_initial()
        self.assertTrue(sub.initial_confirmed)
        sub.confirm_initial()  # again: no-op
        self.assertTrue(sub.initial_confirmed)
        lib.close()

    def test_two_stations_progress_independently(self):
        lib = self.make_library()
        lib.add("a", "a0")
        lib.add("b", "b0")
        early = lib.subscribe("early")
        early.confirm_initial()  # pinned at seq 2
        lib.update("a", "a1")   # 3
        lib.add("c", "c0")      # 4
        late = lib.subscribe("late")
        self.assertEqual(late.initial_listing().seq, 4)
        late.confirm_initial()

        # The early station must receive the intermediate batches; the late
        # station starts after them and sees nothing.
        self.assertEqual([b.seq for b in early.read_batches()], [3, 4])
        self.assertEqual(late.read_batches(), [])

        lib.add("d", "d0")  # 5
        # "late" pauses; "early" keeps confirming.
        for batch in early.read_batches():
            early.confirm(batch.seq)
        self.assertEqual(early.seq, 5)
        self.assertEqual(late.seq, 4)
        self.assertEqual([b.seq for b in late.read_batches()], [5])

        # A checkpoint with one lagging station keeps the needed batch.
        lib.checkpoint()
        journal = os.path.join(self.root, JOURNAL_DIRNAME)
        kept = {_journal_seq_of(n) for n in os.listdir(journal)}
        self.assertIn(5, kept)
        self.assertNotIn(3, kept)
        self.assertEqual([b.seq for b in late.read_batches()], [5])
        lib.close()

    def test_progress_survives_reopen(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        for i in range(6):
            lib.add("d%d" % i, "body %d" % i)
        sub.confirm(4)
        lib.close()

        lib = Library.open(self.root)
        resumed = lib.subscribe("station")
        self.assertTrue(resumed.initial_confirmed)
        self.assertEqual(resumed.seq, 4)
        batches = resumed.read_batches()
        self.assertEqual([b.seq for b in batches], [5, 6])
        # Unconfirmed batches keep identical sequence numbers and content.
        self.assertEqual(batches[0].as_dict(), {"d4": "body 4"})
        lib.close()

    def test_closed_handle_and_library(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.close()
        with self.assertRaises(ClosedError):
            sub.read_batches()
        # The durable subscription still exists and can be reopened.
        again = lib.subscribe("station")
        self.assertFalse(again.initial_confirmed)
        again.confirm_initial()
        lib.close()
        with self.assertRaises(ClosedError):
            again.read_batches()

    def test_drop_subscription(self):
        lib = self.make_library()
        lib.add("a", "body")
        lib.subscribe("station")
        lib.drop_subscription("station")
        # Unknown name drop is a no-op.
        lib.drop_subscription("station")
        fresh = lib.subscribe("station")
        self.assertEqual(fresh.initial_listing().seq, 1)
        lib.close()


# ---------------------------------------------------------------------------
# History reclamation and the disk budget
# ---------------------------------------------------------------------------


class TestReclamation(TempDirTestCase):
    def test_checkpoint_keeps_lagging_history(self):
        lib = self.make_library()
        fast = lib.subscribe("fast")
        fast.confirm_initial()
        slow = lib.subscribe("slow")
        slow.confirm_initial()
        for i in range(6):
            lib.add("d%d" % i, "body %d" % i)
        for batch in fast.read_batches()[:4]:
            fast.confirm(batch.seq)  # fast is at seq 4, slow still at 0
        lib.checkpoint()
        journal = os.path.join(self.root, JOURNAL_DIRNAME)
        kept = sorted(_journal_seq_of(n) for n in os.listdir(journal))
        # Watermark is the slow station's position: nothing it needs is gone.
        self.assertEqual(kept, [1, 2, 3, 4, 5, 6])
        self.assertEqual(
            [b.seq for b in slow.read_batches()], list(range(1, 7))
        )
        lib.close()

    def test_checkpoint_reclaims_when_all_confirmed(self):
        lib = self.make_library()
        sub = lib.subscribe("station")
        sub.confirm_initial()
        for i in range(4):
            lib.add("d%d" % i, "body %d" % i)
        for batch in sub.read_batches():
            sub.confirm(batch.seq)
        initial_path = os.path.join(
            self.root, "subscriptions", "station", "initial.json"
        )
        self.assertTrue(os.path.exists(initial_path))
        lib.checkpoint()
        self.assertEqual(os.listdir(os.path.join(self.root, JOURNAL_DIRNAME)), [])
        self.assertFalse(os.path.exists(initial_path))
        # The feed remains usable after full reclamation.
        lib.add("next", "next body")
        self.assertEqual(sub.read_batches()[0].seq, 5)
        lib.close()

    def test_disk_budget_after_256_large_batches(self):
        """The headline scenario: 256 x ~16 KiB batches, two live manuals."""

        lib = self.make_library()
        rng = random.Random(0xBADF00D)

        def big_body():
            alphabet = string.ascii_letters + string.digits + string.punctuation
            return "".join(rng.choice(alphabet) for _ in range(16 * 1024))

        lib.add("manual/1", big_body())
        lib.add("manual/2", big_body())
        station_a = lib.subscribe("a")
        station_b = lib.subscribe("b")
        station_a.confirm_initial()
        station_b.confirm_initial()
        lib.merge()
        lib.checkpoint()
        baseline = disk_bytes(self.root)

        for i in range(256):
            doc_id = "manual/1" if i % 2 == 0 else "manual/2"
            lib.update(doc_id, big_body())
        self.assertEqual(lib.last_seq, 258)

        # Before catching up, a lagging station must find every missing batch.
        all_batches = station_a.read_batches()
        self.assertEqual([b.seq for b in all_batches], list(range(3, 259)))
        self.assertEqual(len(all_batches), 256)
        self.assertEqual(station_a.read_batches(), all_batches)

        for batch in all_batches:
            station_a.confirm(batch.seq)
            station_b.confirm(batch.seq)
        station_a.close()
        station_b.close()
        lib.checkpoint()
        lib.merge()
        lib.checkpoint()
        growth = disk_bytes(self.root) - baseline
        self.assertLessEqual(growth, 1024 * 1024, "grew %d bytes" % growth)
        lib.close()

        # The mirror can still subscribe to the next change after all that.
        lib = Library.open(self.root)
        feed = lib.subscribe("a")
        self.assertEqual(feed.seq, 258)
        self.assertEqual(feed.read_batches(), [])
        lib.update("manual/1", big_body())
        new_batches = feed.read_batches()
        self.assertEqual(len(new_batches), 1)
        self.assertEqual(new_batches[0].seq, 259)
        lib.close()


# ---------------------------------------------------------------------------
# Crash recovery (subprocess, abrupt os._exit)
# ---------------------------------------------------------------------------


class TestSubscriptionRecovery(TempDirTestCase):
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
            timeout=180,
        )
        self.assertNotEqual(result.returncode, 0, "child did not crash: %s" % result)

    def test_journal_written_but_index_not_is_recovered(self):
        self._run_child("subscription_journal_crash")
        lib = Library.open(self.root)
        self.assertEqual(lib.last_seq, 2)
        sub = lib.subscribe("station")
        self.assertTrue(sub.initial_confirmed)
        batches = sub.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].as_dict(), {"a": "second body meter"})
        # The delivered batch belongs to the same history as the index.
        with lib.open_view() as view:
            center = {
                d["doc_id"]: d["body"] for d in view._searcher.documents()
            }
        self.assertEqual(center, {"a": "second body meter"})
        lib.close()

    def test_confirmed_progress_and_unconfirmed_batch_survive(self):
        self._run_child("subscription_progress_crash")
        lib = Library.open(self.root)
        # The half-created subscription and the crash snapshot are gone.
        subs = os.listdir(os.path.join(self.root, "subscriptions"))
        self.assertEqual(sorted(subs), ["station"])
        sub = lib.subscribe("station")
        self.assertEqual(sub.seq, 2)
        batches = sub.read_batches()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].seq, 3)
        self.assertEqual(batches[0].as_dict(), {"b": None})
        sub.confirm(3)
        lib.checkpoint()
        self.assertEqual(os.listdir(os.path.join(self.root, JOURNAL_DIRNAME)), [])
        lib.close()


if __name__ == "__main__":
    unittest.main()
