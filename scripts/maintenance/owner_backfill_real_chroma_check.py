#!/usr/bin/env python3
"""Check the one-time owner backfill (``zoe_agent.backfill_owner_user_id``) against the REAL chromadb library, without pytest.

Run it with the zoe-data service's Python 3.12 venv interpreter (the one with chromadb installed), from the repo root:

    <venv python> -I scripts/maintenance/owner_backfill_real_chroma_check.py

It works ONLY in a fresh temporary directory it creates itself (``tempfile.mkdtemp``; ``--dir`` may name another one, which must
be an EMPTY directory under the system temp dir, else it refuses), pointed ``MEMPALACE_DATA_DIR`` there before importing anything,
and deletes it at the end. It never opens the live store. Rows use invented ids. Output names no path (``<temp dir>``).

Asserts: only the wing-only row and the blank-``user_id`` (``""``) row on a member's wing gain ``user_id``; their documents,
embeddings and other keys are unchanged; the owned row and the ``"zoe"``-wing ownerless rows are byte-identical; the ids file holds
only those ids, mode 0600; a second run (marker) and a forced
pass are no-ops; a v1 flag rewritten since the marker makes it stale and the next run is a forced pass; an update of a row erased meanwhile does not re-create it, and a row rejected meanwhile keeps its status; a forced
pass that fails part-way leaves no marker, so after a restart the unforced pass scans again and gives the re-tagged row its owner.
Then, with the known member ids given (a box whose marker predates that step): only the row whose ``user_id`` differs from a known
member id by case / surrounding spaces gets the canonical id (only that key); unknown, ambiguous and canonical owners are
byte-identical; the strict read finds it; the ids file records ``id<TAB>"previous id"``; the marker records the step; once only.
Exit 0 = all passed, 1 = a check failed, 2 = refused / chromadb missing.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile

ZOE_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "services", "zoe-data")


def _temp_dir(arg: str | None) -> str:
    if arg is None:
        return tempfile.mkdtemp(prefix="owner-backfill-check-")
    path = os.path.realpath(arg)
    base = os.path.realpath(tempfile.gettempdir())
    if os.path.commonpath([path, base]) != base or path == base or not os.path.isdir(path) or os.listdir(path):
        print("refused: --dir must be an existing EMPTY directory under the system temp dir")
        sys.exit(2)
    return path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=None, help="an empty directory under the system temp dir (default: a new one)")
    work = _temp_dir(ap.parse_args().dir)
    os.environ["MEMPALACE_DATA_DIR"] = os.path.join(work, "palace")      # before any import: never the live store
    sys.path.insert(0, os.path.realpath(ZOE_DATA))
    try:
        try:
            import chromadb
        except ImportError:
            print("refused: chromadb is not importable by this interpreter (use the zoe-data service's venv python)")
            return 2
        import zoe_agent

        print(f"chromadb {chromadb.__version__}; store in <temp dir>")
        client = chromadb.PersistentClient(path=os.path.join(work, "chroma"),
                                           settings=chromadb.Settings(anonymized_telemetry=False))
        col = client.get_or_create_collection("demo_drawers", embedding_function=None)
        rows = {
            "demo-wing-only": ("User keeps a demo kayak", {"wing": "demo-member", "status": "approved", "room": "hobbies"}),
            "demo-owned": ("User reads demo novels",
                           {"user_id": "demo-member", "wing": "demo-member", "status": "approved", "room": "books"}),
            "demo-shared": ("User liked the demo radio", {"wing": "zoe", "status": "approved", "room": "media"}),
            "demo-empty-owner": ("User flies a demo glider",
                                 {"user_id": "", "wing": "demo-member", "status": "approved", "room": "hobbies"}),
            "demo-shared-empty": ("User liked the demo gramophone",
                                  {"user_id": "", "wing": "zoe", "status": "approved", "room": "media"}),
        }
        col.add(ids=list(rows), documents=[d for d, _ in rows.values()], metadatas=[m for _, m in rows.values()],
                embeddings=[[0.1, 0.2, 0.3]] * len(rows))

        def snap() -> dict:
            got = col.get(ids=list(rows), include=["documents", "metadatas", "embeddings"])
            return {r: (d, dict(m), [float(x) for x in e])
                    for r, d, m, e in zip(got["ids"], got["documents"], got["metadatas"], got["embeddings"])}

        results = []

        def check(check_label: str, ok: bool) -> None:      # a fixed label of this script's own check, never stored words
            results.append(ok)
            print(("PASS " if ok else "FAIL ") + check_label)

        data = os.path.join(work, "palace")
        v1_flag = os.path.join(data, ".migration_v1_done")                  # v1 ran at an earlier start (long ago)
        os.makedirs(data, exist_ok=True)
        with open(v1_flag, "w") as fh:
            fh.write("migrated 0 records\n")
        os.utime(v1_flag, (1_000_000_000, 1_000_000_000))
        before = snap()
        check("first run touches exactly two rows", zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 2)
        after = snap()
        doc, meta, emb = after["demo-wing-only"]
        check("wing-only row: document unchanged", doc == before["demo-wing-only"][0])
        check("wing-only row: embedding unchanged", emb == before["demo-wing-only"][2])
        check("wing-only row: metadata = before + user_id only",
              meta == {**before["demo-wing-only"][1], "user_id": "demo-member"})
        doc, meta, emb = after["demo-empty-owner"]
        check("empty user_id row: document and embedding unchanged",
              doc == before["demo-empty-owner"][0] and emb == before["demo-empty-owner"][2])
        check("empty user_id row: metadata = before with user_id = wing only",
              meta == {**before["demo-empty-owner"][1], "user_id": "demo-member"})
        check("owned row byte-identical", after["demo-owned"] == before["demo-owned"])
        check("zoe-wing ownerless row byte-identical", after["demo-shared"] == before["demo-shared"])
        check("zoe-wing empty user_id row byte-identical", after["demo-shared-empty"] == before["demo-shared-empty"])
        ids_path = os.path.join(data, zoe_agent._OWNER_BACKFILL_IDS)
        check("ids file holds only those ids, mode 0600",
              sorted(open(ids_path).read().split()) == ["demo-empty-owner", "demo-wing-only"] and (os.stat(ids_path).st_mode & 0o777) == 0o600)
        check("second run (marker present) is a no-op", zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0)
        check("the marker vouches for the v1 flag it saw", zoe_agent.owner_backfill_marker_stale(data) is False)
        os.remove(v1_flag)                                                    # v1 ran again (flag off: marker left alone)
        with open(v1_flag, "w") as fh:
            fh.write("migrated 0 records\n")
        check("a v1 that ran since the marker makes it stale", zoe_agent.owner_backfill_marker_stale(data) is True)
        check("the stale marker's run is a forced pass that finds no target",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 0 and not zoe_agent.owner_backfill_marker_stale(data))
        check("a forced pass finds no target",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=col, force=True) == 0)
        check("store unchanged by the later runs", snap() == after)
        # the race inside v2: a row erased between its scan and its update is skipped by the update, never re-created
        from memory_service import MemoryService

        # (an id that is not in the collection is exactly what an erased row is to the update; this script removes nothing)
        gone = "demo-erased"
        MemoryService.stamp_owner_on_wing_only_rows_sync(col, [(gone, "demo-member")])
        check("an update of an erased row does not bring it back", col.get(ids=[gone])["ids"] == [])
        # ... and a row rejected meanwhile keeps its status and words (only user_id may be added)
        col.update(ids=["demo-owned"], metadatas=[{"status": "rejected"}])
        mid = snap()["demo-owned"]
        MemoryService.stamp_owner_on_wing_only_rows_sync(col, [("demo-owned", "demo-member")])
        check("a rejected row keeps its status and words", snap()["demo-owned"] == mid)
        # a FORCED pass (v1 re-tagged a row this start) that fails part-way, then a restart: the old marker went first, so the
        # next (unforced) start scans again and finishes, instead of trusting a stale marker
        marker = os.path.join(data, zoe_agent._OWNER_BACKFILL_DONE)
        col.add(ids=["demo-moved"], documents=["User keeps demo bees"], metadatas=[{"wing": "zoe", "status": "approved"}],
                embeddings=[[0.1, 0.2, 0.3]])
        col.update(ids=["demo-moved"], metadatas=[{"wing": "demo-member"}])         # what v1 does: wing only, no user_id

        class _FailingUpdate:                                                         # the real collection, but its update fails
            def get(self, **kw):
                return col.get(**kw)

            def update(self, **_kw):
                raise RuntimeError("store hiccup")
        check("a failed forced pass does not finish",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=_FailingUpdate(), force=True) is None)
        check("a failed forced pass leaves no marker", not os.path.exists(marker))
        check("after a restart the unforced pass scans again and finishes",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=col) == 1 and os.path.exists(marker))
        moved = col.get(ids=["demo-moved"], include=["metadatas"])["metadatas"][0]
        check("the re-tagged row now has its owner", moved.get("user_id") == "demo-member" and moved.get("wing") == "demo-member")
        # kind 2 (the known member ids given): a user_id that differs from a known member id only by case / surrounding spaces
        # is canonicalised, once, on a box whose marker predates the step; unknown, ambiguous and canonical owners are untouched
        members = ["demo-member", "demo-other", "Demo-Twin", "demo-twin"]
        extra = {
            "demo-padded": ("User keeps demo snails", {"user_id": "  DEMO-MEMBER ", "wing": "demo-member", "status": "approved"}),
            "demo-unknown": ("User keeps demo newts", {"user_id": " Demo-Stranger ", "wing": "demo-member", "status": "approved"}),
            "demo-ambiguous": ("User keeps demo toads", {"user_id": " DEMO-TWIN", "wing": "demo-member", "status": "approved"}),
            "demo-canonical": ("User keeps demo frogs", {"user_id": "demo-other", "wing": "demo-other", "status": "approved"}),
        }
        col.add(ids=list(extra), documents=[d for d, _ in extra.values()], metadatas=[m for _, m in extra.values()],
                embeddings=[[0.4, 0.5, 0.6]] * len(extra))
        rows.update(extra)
        pre = snap()
        check("an old marker (no canon line) is stale for a pass with the member ids",
              zoe_agent.owner_backfill_marker_stale(data, canon=True) is True
              and zoe_agent.owner_backfill_marker_stale(data) is False)
        check("the pass with the member ids touches exactly one row",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=members) == 1)
        post = snap()
        doc, meta, emb = post["demo-padded"]
        check("padded row: document and embedding unchanged",
              doc == pre["demo-padded"][0] and emb == pre["demo-padded"][2])
        check("padded row: metadata = before with user_id = the canonical id only",
              meta == {**pre["demo-padded"][1], "user_id": "demo-member"})
        check("unknown, ambiguous and canonical owners byte-identical",
              all(post[r] == pre[r] for r in ("demo-unknown", "demo-ambiguous", "demo-canonical")))
        check("every other row byte-identical", all(post[r] == pre[r] for r in pre if r != "demo-padded"))
        check("the strict read (id AND exact owner) now returns it",
              col.get(ids=["demo-padded"], where={"user_id": "demo-member"})["ids"] == ["demo-padded"])
        check("ids file records the id and the previous owner id for undo",
              open(ids_path).read().splitlines()[-1] == 'demo-padded\t"  DEMO-MEMBER "' and (os.stat(ids_path).st_mode & 0o777) == 0o600)
        check("the marker now records the step", zoe_agent._OWNER_CANON_LINE in open(marker).read().splitlines()
              and zoe_agent.owner_backfill_marker_stale(data, canon=True) is False)
        check("the next run with the member ids is a no-op",
              zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=members) == 0 and snap() == post)
        # the owner-scoped read's widened filter (memory_service.own_row_where) on the real library, with ids=[...]: exact
        # user_id, OR wing = the asker AND user_id exactly ""; and the stale full-write interleaving it covers
        from memory_service import own_row_where

        wide = {
            "demo-blank-mine": ("User keeps demo moths", {"user_id": "", "wing": "demo-member", "status": "approved"}),
            "demo-blank-other": ("User keeps demo crickets", {"user_id": "", "wing": "demo-other", "status": "approved"}),
            "demo-blank-shared": ("User keeps demo beetles", {"user_id": "", "wing": "zoe", "status": "approved"}),
            "demo-foreign-my-wing": ("User keeps demo ants", {"user_id": "demo-other", "wing": "demo-member", "status": "approved"}),
            "demo-spaces-mine": ("User keeps demo wasps", {"user_id": "  ", "wing": "demo-member", "status": "approved"}),
        }
        col.add(ids=list(wide), documents=[d for d, _ in wide.values()], metadatas=[m for _, m in wide.values()],
                embeddings=[[0.7, 0.8, 0.9]] * len(wide))

        def own(rid: str, who: str) -> list:
            return col.get(ids=[rid], where=own_row_where(who), include=["metadatas"])["ids"]
        check("widened read: a blank owner on my wing is mine, not another member's",
              own("demo-blank-mine", "demo-member") == ["demo-blank-mine"] and own("demo-blank-mine", "demo-other") == [])
        check("widened read: a blank owner on another wing or the shared wing is not mine",
              own("demo-blank-other", "demo-member") == [] and own("demo-blank-shared", "demo-member") == [])
        check("widened read: another member's row on my wing is never mine",
              own("demo-foreign-my-wing", "demo-member") == [] and own("demo-foreign-my-wing", "demo-other") == ["demo-foreign-my-wing"])
        check("widened read: a whitespace-only owner is not matched (left to the backfill)", own("demo-spaces-mine", "demo-member") == [])
        check("widened read: ids=[...] intersects (another id is never returned)",
              col.get(ids=["demo-blank-mine"], where=own_row_where("demo-other"), include=["metadatas"])["ids"] == [])
        # the interleaving: a writer reads the full metadata, the backfill stamps it and finishes, the writer writes its stale dict
        stale = dict(col.get(ids=["demo-blank-mine"], include=["metadatas"])["metadatas"][0])
        os.remove(marker)
        stamped = zoe_agent.backfill_owner_user_id(data_dir=data, col=col, member_ids=members)
        check("the backfill stamps the blank-owner row", stamped is not None and stamped >= 1
              and col.get(ids=["demo-blank-mine"], include=["metadatas"])["metadatas"][0].get("user_id") == "demo-member")
        col.update(ids=["demo-blank-mine"], metadatas=[{**stale, "consolidation_count": 1}])
        back = col.get(ids=["demo-blank-mine"], include=["metadatas"])["metadatas"][0]
        check("a stale full write puts the blank owner back (Chroma merges the given keys)", back.get("user_id") == "")
        check("the widened read still finds it after the stale write", own("demo-blank-mine", "demo-member") == ["demo-blank-mine"])
        print("ALL PASS" if all(results) else "SOME FAILED")
        return 0 if all(results) else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
