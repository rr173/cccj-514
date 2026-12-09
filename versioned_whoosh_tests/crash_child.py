"""Child-process helper for crash-recovery tests.

Invoked as::

    python3 -I crash_child.py <whoosh_src> <pkg_root> <mode> <lib_root>

The child performs library operations and then, depending on *mode*, kills
itself with os._exit() at a chosen point to simulate an abrupt process
crash.  The parent test then reopens the library and checks the state.
"""

import os
import sys

sys.path.insert(0, sys.argv[1])  # whoosh source tree
sys.path.insert(0, sys.argv[2])  # versioned_whoosh package root

MODE = sys.argv[3]
ROOT = sys.argv[4]

from versioned_whoosh import Library  # noqa: E402
from whoosh.analysis import (  # noqa: E402
    LowercaseFilter,
    RegexTokenizer,
    StandardAnalyzer,
)

NEW_ANALYZER = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()


def main():
    if MODE == "commit_then_crash":
        # Commit a batch, then die without closing anything.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.commit([("add", "a", "MS-19 meter"), ("add", "b", "plain body meter")])
        os._exit(1)

    elif MODE == "commit_wal_only_crash":
        # Die after the WAL record is written but before the index commit:
        # the batch must still take effect through WAL replay on reopen.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")

        def hook(phase):
            if phase == "batch_wal_written":
                os._exit(1)

        lib._test_hook = hook
        lib.commit([("add", "a", "MS-19 meter")])
        os._exit(0)  # not reached

    elif MODE == "switch_crash_mid":
        # Die in the middle of a switch (after the bulk reindex, before the
        # cutover).  The switch was never confirmed and must be discarded.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "MS-19 meter")

        def hook(phase):
            if phase == "reindexed":
                os._exit(1)

        lib.switch_version("v2-hyphen", NEW_ANALYZER, _phase_hook=hook)
        os._exit(0)  # not reached

    elif MODE == "switch_commit_written_crash":
        # Die after the switch_commit record is written to the WAL but
        # before the meta file is updated.  The switch must still take
        # effect on reopen.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "MS-19 meter")

        def hook(phase):
            if phase == "switch_commit_written":
                os._exit(1)

        lib._test_hook = hook
        lib.switch_version("v2-hyphen", NEW_ANALYZER)
        os._exit(0)  # not reached

    elif MODE == "switch_complete_crash":
        # Complete a switch, commit one more batch, then die.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "MS-19 meter")
        ok = lib.switch_version("v2-hyphen", NEW_ANALYZER)
        assert ok, "switch failed"
        lib.add("b", "MS-19 meter")
        os._exit(1)

    elif MODE == "two_switches_crash":
        # Two sequential switches with commits in between, then die.  The
        # WAL still holds both switch records.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "MS-19 meter")
        ok = lib.switch_version("v2-hyphen", NEW_ANALYZER)
        assert ok, "switch 1 failed"
        lib.add("b", "MS-19 meter")
        ok = lib.switch_version("v3-split-again", StandardAnalyzer())
        assert ok, "switch 2 failed"
        lib.add("c", "MS 19 meter")
        os._exit(1)

    elif MODE == "merge_crash":
        # Commit several batches, merge, commit again, then die.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        for i in range(5):
            lib.add("doc%d" % i, "body number %d meter" % i)
        lib.merge()
        lib.add("doc5", "body number 5 meter")
        os._exit(1)

    elif MODE == "subscription_journal_crash":
        # Die after the WAL record and the durable subscription journal
        # entry are written but before the index/meta commit: recovery must
        # rebuild the index from the WAL and the feed must still deliver the
        # batch, on the same commit history.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "first body")
        sub = lib.subscribe("station")
        sub.confirm_initial()

        def hook(phase):
            if phase == "batch_wal_written":
                os._exit(1)

        lib._test_hook = hook
        lib.update("a", "second body meter")
        os._exit(0)  # not reached

    elif MODE == "subscription_progress_crash":
        # Confirm subscription progress and one unconfirmed batch, leave a
        # half-created subscription directory behind, then die without
        # closing: confirmed progress and the unconfirmed batch must both
        # survive reopening.
        lib = Library.create(ROOT, StandardAnalyzer(), version="v1-split")
        lib.add("a", "a0 meter")
        sub = lib.subscribe("station")
        sub.confirm_initial()
        lib.add("b", "b0 meter")
        for batch in sub.read_batches():
            sub.confirm(batch.seq)
        lib.delete("b")
        os.makedirs(os.path.join(ROOT, "subscriptions", "halfabort"))
        os.makedirs(os.path.join(ROOT, "subscriptions", "snap_deadbeef_station"))
        os._exit(1)

    else:
        raise SystemExit("unknown mode %r" % MODE)


if __name__ == "__main__":
    main()
