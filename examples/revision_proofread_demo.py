#!/usr/bin/env python3
"""Demo: proofreading a whole maintenance-handbook revision as a draft.

Story (the revision-draft task):

* the official library keeps serving formal search views and a mirror feed;
* before release, a proofreader opens a *named revision draft* pinned at one
  complete formal commit -- unmodified manuals keep their creation-time
  content and draft search uses the creation-time analysis rules;
* the proofreader edits the draft in several batches (replace / add /
  delete) and opens independent pinned draft search views; the formal
  library and the mirror are untouched;
* while proofreading, other people land formal edits;
* applying the whole draft classifies every changed id against the original
  baseline (O), the draft final (D) and the current formal content (C):
  C == O -> adopt; C == D -> already done; otherwise -> conflict;
* conflicts are reported for every id with all three contents; the draft
  stays editable; after resolving them the whole draft publishes as ONE
  formal commit and the mirror receives exactly that one batch;
* repeating the application (even after reopening) returns the original
  publication result.

Run with::

    PYTHONPATH=src:. python3 examples/revision_proofread_demo.py
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from whoosh.analysis import StandardAnalyzer  # noqa: E402

from versioned_whoosh import Library  # noqa: E402


def show_docs(title, docs):
    print("\n=== %s ===" % title)
    for doc_id in sorted(docs):
        print("  %-18s %r" % (doc_id, docs[doc_id]))


def formal_docs(lib):
    with lib.open_view() as view:
        return {
            st[view._id_field]: st[view._body_field]
            for st in view._searcher.documents()
        }


def main():
    root = tempfile.mkdtemp(prefix="revision_demo_")
    try:
        lib = Library.create(root, StandardAnalyzer(), version="v1")
        lib.add("manuals/001", "pump schedule MS-19, annual service")
        lib.add("manuals/002", "valve checklist, quarter inspection")
        lib.add("manuals/003", "gauge log, calibration entry")

        # The mirror station is subscribed before the proofreading work.
        mirror = lib.subscribe("station-mirror")
        mirror.confirm_initial()

        # 1) Open the named revision draft from the current formal state.
        draft = lib.create_revision("handbook-2026Q4-proof")
        print("draft %r created at formal seq %d with rules %r"
              % (draft.name, draft.base_seq, draft.base_version))

        # 2) Proofread in several batches.
        draft.update("manuals/001", "pump schedule MS-19, annual service (proofread)")
        with draft.batch() as b:
            b.update("manuals/002", "valve checklist, quarterly inspection (proofread)")
            b.add("manuals/004", "safety notice MS-20, lockout tagout")
        draft.delete("manuals/003")  # gauge log withdrawn in this revision

        # A draft search view uses the creation rules and pins its content.
        view = draft.open_view()
        try:
            hits = view.search("proofread")
            print("\ndraft search 'proofread' (rules %s): %s"
                  % (view.version, [h.doc_id for h in hits.hits]))
        finally:
            view.close()

        print("formal library during proofreading:", sorted(formal_docs(lib)))
        print("mirror batches while drafting:", len(mirror.read_batches()))

        # 3) Meanwhile another editor formally changes manuals/001 with a
        #    different wording and adds the same new safety manual with a
        #    different body -- both become conflicts.
        lib.update("manuals/001", "pump schedule MS-19, emergency revision")
        lib.add("manuals/004", "safety notice MS-20, lockout tagout v2")
        for batch in mirror.read_batches():
            mirror.confirm(batch.seq)

        # 4) First whole-draft application: conflicts, nothing written.
        result = lib.publish_revision(draft.name)
        print("\npublish attempt 1: %s" % result.kind)
        for c in result.conflicts:
            print("  CONFLICT %s" % c.doc_id)
            print("    original : %r" % c.original)
            print("    draft    : %r" % c.draft)
            print("    current  : %r" % c.current)
        assert result.kind == "conflict"
        assert {c.doc_id for c in result.conflicts} == {
            "manuals/001", "manuals/004"}
        print("draft still editable:", draft.status)

        # 5) The proofreader reconciles: accept the other editor's formal
        #    wording for 001 and the v2 safety notice for 004.
        draft.update("manuals/001", "pump schedule MS-19, emergency revision")
        draft.update("manuals/004", "safety notice MS-20, lockout tagout v2")

        # 6) Apply again: 001/004 already equal formal; 002 is adopted and
        #    003's deletion is adopted -- one formal commit.
        result = lib.publish_revision(draft.name)
        print("\npublish attempt 2: %s seq=%s" % (result.kind, result.seq))
        for change in result.changes:
            print("  change %s -> %r" % (change.doc_id, change.body))
        assert result.kind == "committed"
        assert [c.doc_id for c in result.changes] == [
            "manuals/002", "manuals/003"]

        batches = mirror.read_batches()
        print("\nmirror received %d batch(es); latest:" % len(batches))
        for batch in batches:
            print("  seq %d: %s" % (batch.seq, batch.as_dict()))
            mirror.confirm(batch.seq)
        assert len(batches) == 1

        show_docs("formal library after publication", formal_docs(lib))

        # 7) Repeated application returns the original result; reopen too.
        again = lib.publish_revision(draft.name)
        assert again.seq == result.seq
        print("\nrepeat publish returns original seq %s (no new commit)"
              % again.seq)
        lib.close()

        lib = Library.open(root)
        stored = lib.revision_publication("handbook-2026Q4-proof")
        print("after reopen, publication query: kind=%s seq=%s"
              % (stored.kind, stored.seq))
        assert lib.publish_revision("handbook-2026Q4-proof").seq == result.seq
        lib.close()
        print("\nDEMO OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
