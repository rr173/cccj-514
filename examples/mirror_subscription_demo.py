#!/usr/bin/env python3
"""Demo: mirroring a central manual library through a named subscription.

The central :class:`~versioned_whoosh.Library` keeps accepting commits
(manual replacements and withdrawals, rule-version switches, segment
merges, checkpoints) while a mirror site drains a durable, named change
feed:

1. a new subscription first receives a complete initial listing of every
   committed manual (id and body) and the sequence number it was taken at,
2. the mirror applies that listing at its own pace and confirms it,
3. afterwards each document-changing commit is delivered as one indivisible
   batch carrying its original sequence number; the mirror confirms a
   continuous prefix, so it can stop, reopen and resume at any time.

Run with::

    PYTHONPATH=src:. python3 examples/mirror_subscription_demo.py
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from whoosh.analysis import StandardAnalyzer  # noqa: E402

from versioned_whoosh import Library  # noqa: E402


def main():
    root = tempfile.mkdtemp(prefix="mirror_demo_")
    mirror_root = tempfile.mkdtemp(prefix="mirror_state_")
    try:
        lib = Library.create(root, StandardAnalyzer(), version="v1")
        lib.add("manuals/001", "MS-19 meter operating manual")
        lib.add("manuals/002", "MS 20 gauge service guide")

        # The mirror station registers a named subscription.
        sub = lib.subscribe("station-alpha")
        listing = sub.initial_listing()
        print("initial listing pinned at seq %d:" % listing.seq)
        mirror = {}
        for doc in listing.documents:
            mirror[doc.doc_id] = doc.body
            print("  %s -> %r" % (doc.doc_id, doc.body))
        sub.confirm_initial()

        # The center keeps changing while the mirror would otherwise be busy.
        lib.update("manuals/001", "MS-19 meter manual, revision 2")
        lib.delete("manuals/002")  # a manual is withdrawn
        lib.add("manuals/003", "MS-19 meter spare parts list")
        lib.merge()
        lib.checkpoint()

        # Drain the feed one commit-batch at a time.
        for batch in sub.read_batches():
            print("batch seq %d:" % batch.seq)
            for change in batch.changes:
                if change.deleted:
                    mirror.pop(change.doc_id, None)
                    print("  DELETE %s" % change.doc_id)
                else:
                    mirror[change.doc_id] = change.body
                    print("  UPSERT %s -> %r" % (change.doc_id, change.body))
            sub.confirm(batch.seq)

        # The mirror now equals the center's committed content.
        with lib.open_view() as view:
            center = {
                doc[view._id_field]: doc[view._body_field]
                for doc in view._searcher.documents()
            }
        print("mirror equals center at seq %d: %s"
              % (lib.last_seq, mirror == center))
        assert mirror == center

        # Persist the mirror's applied position somewhere, then "reboot".
        applied = sub.seq
        lib.close()
        lib = Library.open(root)
        resumed = lib.subscribe("station-alpha")
        print("resumed at seq %d (last applied was %d)"
              % (resumed.seq, applied))
        assert resumed.seq == applied
        lib.close()
        print("mirror state directory kept by the mirror: %s" % mirror_root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(mirror_root, ignore_errors=True)


if __name__ == "__main__":
    main()
