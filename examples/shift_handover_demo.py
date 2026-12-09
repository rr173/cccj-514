"""Shift-handover demo: late edits from the previous crew must fail.

Scenario from the maintenance handbook problem:

* the night shift is editing a set of manuals and a slow offline edit can
  come back late;
* the supervisor hands the manuals over to the day shift, which submits the
  new official bodies first;
* the night shift's late edit for the same manual then arrives -- it must
  fail explicitly instead of silently overwriting the new content, while the
  day shift's credentialed submissions are accepted and mirrored as formal
  commits;
* retries use request numbers, so a crew that did not get an answer can
  resend safely without double-writing.

Run with::

    PYTHONPATH=src:. python3 examples/shift_handover_demo.py
"""

import shutil
import tempfile

from versioned_whoosh import (
    Credential,
    EditOwnershipError,
    Library,
    RequestConflictError,
)
from whoosh.analysis import StandardAnalyzer


def show(lib, title):
    print("\n=== %s ===" % title)
    with lib.open_view() as view:
        for stored in sorted(view._searcher.documents(),
                             key=lambda d: d[view._id_field]):
            print("  %s: %s" % (stored[view._id_field], stored[view._body_field]))


def main():
    root = tempfile.mkdtemp(prefix="shift_handover_")
    try:
        lib = Library.create(root, StandardAnalyzer(), version="v1")
        # Three manuals already exist in the library.
        lib.add("manuals/001", "pump schedule rev 1")
        lib.add("manuals/002", "valve checklist rev 1")
        lib.add("manuals/003", "gauge log rev 1")

        # The mirror station subscribes up front so it sees every formal
        # submission as one ordered change batch.
        mirror = lib.subscribe("station-mirror")
        mirror.confirm_initial()

        # 1) The supervisor hands the manuals to the night shift and gets a
        #    credential for this dispatch.
        night = lib.assign(
            ["manuals/001", "manuals/002", "manuals/003"], "night-shift"
        )
        print("night shift credential:", night.credential_id)

        # 2) The ordinary write entry point can no longer touch these
        #    manuals; only the holding credential can edit them.
        try:
            lib.update("manuals/001", "rogue direct edit")
        except EditOwnershipError:
            print("ordinary write to a dispatched manual: BLOCKED")

        # 3) Shift handover: the same manuals are handed to the day shift.
        #    Even though this is a fresh dispatch, it returns a NEW
        #    credential, so the night shift's credential loses every manual.
        day = lib.assign(
            ["manuals/001", "manuals/002", "manuals/003"], "day-shift"
        )
        print("day shift credential:  ", day.credential_id)
        assert day.credential_id != night.credential_id

        # 4) The day shift submits the new official bodies first.
        day_result = lib.submit_updates(
            day,
            request_no="day-batch-7",
            updates=[
                ("manuals/001", "pump schedule rev 2 (day)"),
                ("manuals/002", "valve checklist rev 2 (day)"),
                ("manuals/003", "gauge log rev 2 (day)"),
            ],
        )
        print("day shift committed at seq", day_result.seq)

        # 5) The night shift's offline edit finally comes back, carrying the
        #    old credential.  It must fail explicitly -- the search must end
        #    up showing the day shift's content, not the late edit.
        try:
            lib.submit_updates(
                night,
                request_no="night-late-99",
                updates=[("manuals/001", "pump schedule OLD late edit")],
            )
        except EditOwnershipError:
            print("night shift late edit: REJECTED (credential no longer holds it)")

        show(lib, "final search content (day shift bodies win)")

        # 6) The mirror received exactly one formal change batch, in order.
        batches = mirror.read_batches()
        print("\nmirror received %d change batch(es):" % len(batches))
        for batch in batches:
            print("  seq %d ->" % batch.seq,
                  {c.doc_id: c.body for c in batch.changes})

        # 7) Idempotent retry: if the day shift never got its answer, it can
        #    resend the same request; it gets the original result with no
        #    second write. Reusing the request number with new content is a
        #    conflict.
        retry = lib.submit_updates(
            day,
            request_no="day-batch-7",
            updates=[
                ("manuals/003", "gauge log rev 2 (day)"),
                ("manuals/002", "valve checklist rev 2 (day)"),
                ("manuals/001", "pump schedule rev 2 (day)"),
            ],
        )
        assert retry.seq == day_result.seq
        print("\nretry of day-batch-7 returned the original seq",
              retry.seq, "(no new mirror batch)")
        try:
            lib.submit_updates(
                day, request_no="day-batch-7",
                updates=[("manuals/001", "different payload")],
            )
        except RequestConflictError:
            print("reused request number with new content: REJECTED as conflict")

        lib.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
