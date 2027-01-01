#!/usr/bin/env python3
"""Import active Magpie file memories into memory-hub (with auto merge)."""
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402

MAGPIE_INDEX = r"C:\Users\Admin\.config\magpie\memory\index.json"
KIND_MAP = {"profile": "persona", "preference": "preference", "rule": "decision",
            "episode": "decision", "procedure": "pitfall", "reference": "fact", "fact": "fact"}


def main():
    hub.init_db()
    with open(MAGPIE_INDEX, encoding="utf-8") as f:
        idx = json.load(f)
    mems = [v["memory"] for v in idx["files"].values() if v["memory"].get("status") == "active"]
    mems.sort(key=lambda m: m.get("created") or "")
    print("active memories:", len(mems))
    actions = collections.Counter()
    pending = 0
    for m in mems:
        scope = m.get("scope") or "global"
        project = None
        if scope.startswith("project:"):
            p = scope[len("project:"):]
            if p.startswith("dir:"):
                p = p[4:]
            project = p
        kind = KIND_MAP.get(m.get("kind"), "fact")
        agent = "magpie"
        if m.get("sources"):
            agent = m["sources"][0].get("agent") or agent
        res = hub.memory_save(
            m.get("text", ""), project=project, kind=kind, why=m.get("why") or "", agent=agent)
        actions[res["action"]] += 1
        if res["action"] == "pending_merge":
            pending += 1
    print("actions:", dict(actions))
    s = hub.panel_summary()
    print("after import:", json.dumps(s["counts"], ensure_ascii=False))
    # topic size distribution
    con = hub.connect()
    dist = con.execute(
        "SELECT n, COUNT(*) FROM (SELECT topic_id, COUNT(*) AS n FROM items WHERE status='active' GROUP BY topic_id) GROUP BY n ORDER BY n"
    ).fetchall()
    print("topic size dist:", [(r[0], r[1]) for r in dist])
    con.close()


if __name__ == "__main__":
    main()
