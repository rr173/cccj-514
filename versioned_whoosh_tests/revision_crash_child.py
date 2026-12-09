"""Child-process helper for revision-draft crash-recovery tests.

Invoked as::

    python3 -I revision_crash_child.py <whoosh_src> <pkg_root> <mode> <lib_root>

The child sets up a library with one revision draft and kills itself with
``os._exit`` at a precise point around draft edits or whole-draft
publication.  The parent test reopens the library and verifies the
all-or-nothing recovery guarantees.
"""

import os
import sys

sys.path.insert(0, sys.argv[1])  # whoosh source tree
sys.path.insert(0, sys.argv[2])  # versioned_whoosh package root

MODE = sys.argv[3]
ROOT = sys.argv[4]

from versioned_whoosh import Library  # noqa: E402
from whoosh.analysis import StandardAnalyzer  # noqa: E402

DRAFT_NAME = "proof"


def build_library():
    lib = Library.create(ROOT, StandardAnalyzer(), version="v1")
    lib.add("a", "alpha manual orig")
    lib.add("b", "bravo manual orig")
    lib.add("c", "charlie manual orig")
    sub = lib.subscribe("mirror")
    sub.confirm_initial()
    draft = lib.create_revision(DRAFT_NAME)
    return lib, draft


def draft_final_ops():
    # The draft's intended final content:
    #   a -> revised alpha (adopt: formal still original)
    #   b -> deleted in draft (adopt deletion)
    #   c -> unchanged (not part of the publication)
    return [
        ("update", "a", "alpha manual REVISED meter"),
        ("delete", "b"),
    ]


def main():
    if MODE == "draft_edit_log_crash":
        # One confirmed draft edit returns, then a second edit dies right
        # after its edit-log record is fsynced but before the draft index
        # is applied.  Reopen must replay the log and keep both edits.
        lib, draft = build_library()
        draft.update("a", "alpha edit one")

        def hook(phase):
            if phase == "draft_edit_log_written":
                os._exit(1)

        lib._test_hook = hook
        draft.update("b", "bravo edit two")
        os._exit(0)  # not reached

    elif MODE == "publish_intent_crash":
        # Die after the publish decision intent is durable but before the
        # formal commit WAL record exists: the unanswered publication is
        # allowed to be "not happened"; reopen must return the draft to
        # editing with the formal library and mirror untouched.
        lib, draft = build_library()
        draft.commit(draft_final_ops())

        def hook(phase):
            if phase == "revision_publish_intent_written":
                os._exit(1)

        lib._test_hook = hook
        lib.publish_revision(DRAFT_NAME)
        os._exit(0)  # not reached

    elif MODE == "publish_wal_crash":
        # Die inside the formal publish commit right after the WAL record
        # and mirror journal batch are written but before the index commit
        # and meta update.  Recovery must complete the publication and tie
        # the draft marker to the recovered sequence.
        lib, draft = build_library()
        draft.commit(draft_final_ops())

        def hook(phase):
            if phase == "batch_wal_written":
                os._exit(1)

        lib._test_hook = hook
        lib.publish_revision(DRAFT_NAME)
        os._exit(0)  # not reached

    elif MODE == "publish_marker_crash":
        # The formal commit is fully durable (WAL/journal/index/meta) but
        # the draft's published marker has not been written yet.  Recovery
        # must reconcile the landed token batch and mark the draft
        # published with the original sequence.
        lib, draft = build_library()
        draft.commit(draft_final_ops())

        def hook(phase):
            if phase == "revision_publish_committed":
                os._exit(1)

        lib._test_hook = hook
        lib.publish_revision(DRAFT_NAME)
        os._exit(0)  # not reached

    elif MODE == "publish_then_other_write_crash":
        # Land the publish (marker written), then let the child perform one
        # independent formal commit and die without closing.  After recovery
        # the republished draft must return its original seq and must not
        # touch the later formal change or redeliver the publish batch.
        lib, draft = build_library()
        draft.commit(draft_final_ops())
        result = lib.publish_revision(DRAFT_NAME)
        with open(os.path.join(ROOT, "expected_pub_seq.txt"), "w") as f:
            f.write(str(result.seq))
        lib.update("c", "charlie independent later edit")
        os._exit(1)

    else:
        raise SystemExit("unknown mode %r" % MODE)


if __name__ == "__main__":
    main()
