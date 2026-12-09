#!/usr/bin/env python3
"""Demo: the MS-19 problem and how the versioned library solves it.

Scenario from the field:

* The manual library is a Whoosh index whose body analyzer splits
  "MS-19" into the tokens "ms" and "19".
* A new rule keeps device codes like "MS-19" as one token.
* Naively opening the same index with the new analyzer and adding another
  manual makes phrase searches for "MS-19 meter" find only the new manual
  -- the old manual is invisible to the new rules and vice versa.

The versioned library instead *reindexes everything* when the rule
version is switched, so old and new manuals are both found, while views
opened earlier keep their original behavior.

Run with::

    PYTHONPATH=/workspace/src:/workspace python3 examples/ms19_demo.py
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from whoosh import index as windex
from whoosh.analysis import LowercaseFilter, RegexTokenizer, StandardAnalyzer
from whoosh.fields import ID, TEXT, Schema
from whoosh.qparser import QueryParser

from versioned_whoosh import Library

OLD_RULES = StandardAnalyzer()  # splits "MS-19" -> "ms", "19"
NEW_RULES = RegexTokenizer(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*") | LowercaseFilter()


def show(title, result):
    print("%-58s -> %s (rules: %s)" % (title, sorted(result.doc_ids()), result.version))


def main():
    work = tempfile.mkdtemp(prefix="ms19_demo_")
    try:
        # --------------------------------------------------------------
        # 1. The naive approach: one index, two analyzers -- broken.
        # --------------------------------------------------------------
        print("=" * 74)
        print("1. Naive approach: open the same index with the new analyzer")
        print("=" * 74)
        naive_dir = os.path.join(work, "naive")
        os.makedirs(naive_dir)
        schema = Schema(
            doc_id=ID(unique=True, stored=True),
            body=TEXT(stored=True, analyzer=OLD_RULES),
        )
        ix = windex.create_in(naive_dir, schema)
        w = ix.writer()
        w.add_document(doc_id="manuals/001", body="MS-19 meter")
        w.commit()

        # Reopen "with the new rules": swap the analyzer in the schema and
        # add another manual with the same body.
        new_schema = Schema(
            doc_id=ID(unique=True, stored=True),
            body=TEXT(stored=True, analyzer=NEW_RULES),
        )
        ix = windex.open_dir(naive_dir, schema=new_schema)
        w = ix.writer()
        w.add_document(doc_id="manuals/002", body="MS-19 meter")
        w.commit()

        q = QueryParser("body", new_schema).parse('"MS-19 meter"')
        hits = sorted(h["doc_id"] for h in ix.searcher().search(q, limit=None))
        print('phrase "MS-19 meter" with new rules finds: %s' % hits)
        print("  ^ only the newly added manual is found; the old manual is")
        print("    indexed under the old tokens and stays invisible.")
        print()

        # --------------------------------------------------------------
        # 2. The versioned library: adopt the old index, switch rules.
        # --------------------------------------------------------------
        print("=" * 74)
        print("2. Versioned library: adopt the old index, then switch rules")
        print("=" * 74)
        old_dir = os.path.join(work, "old_index")
        os.makedirs(old_dir)
        schema = Schema(
            doc_id=ID(unique=True, stored=True),
            body=TEXT(stored=True, analyzer=OLD_RULES),
        )
        ix = windex.create_in(old_dir, schema)
        w = ix.writer()
        w.add_document(doc_id="manuals/001", body="MS-19 meter")
        w.commit()

        lib = Library.adopt(os.path.join(work, "library"), old_dir, version="v1-split")

        with lib.open_view() as view:
            show('before switch: "MS-19 meter"', view.search('"MS-19 meter"'))

        # While the switch runs, another manual is committed -- it must
        # not be lost.
        def add_during_switch(phase):
            if phase == "began":
                lib.add("manuals/002", "MS-19 meter")

        ok = lib.switch_version("v2-hyphen", NEW_RULES, _phase_hook=add_during_switch)
        print("switch to v2-hyphen: %s" % ("succeeded" if ok else "rejected"))

        with lib.open_view() as view:
            show('after switch:  "MS-19 meter"', view.search('"MS-19 meter"'))
            show('after switch:  MS-19 (term)', view.search("MS-19"))

        # A view opened before the switch keeps its original behavior.
        print()
        print("=" * 74)
        print("3. Crash safety: reopen the library, state is intact")
        print("=" * 74)
        lib.close()  # (a real crash needs no close; see the test suite)
        lib = Library.open(os.path.join(work, "library"))
        with lib.open_view() as view:
            show('after reopen:  "MS-19 meter"', view.search('"MS-19 meter"'))
        lib.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
