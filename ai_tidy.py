#!/usr/bin/env python3
"""Semantic topic clustering for memory-hub via DeepSeek (one-shot tidy).

Groups related active items into shared topic cards; leaves content intact.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402
import llm  # noqa: E402


def parse_json(text):
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no json in LLM reply: " + text[:200])
    return json.loads(m.group(0))


def select_tidy_rows(rows):
    """红线：个人信息类记忆整张主题卡跳过，不参与归组/改名。

    返回 (可整理的条目, 被跳过的条目数)。
    """
    personal_topics = {r["topic_id"] for r in rows if hub.is_personal_memory(r["content"])}
    kept = [r for r in rows if r["topic_id"] not in personal_topics]
    return kept, len(rows) - len(kept)


def main():
    hub.init_db()
    con = hub.connect()
    rows = con.execute(
        "SELECT i.id, i.content, i.topic_id, t.project_id FROM items i JOIN topics t ON t.id=i.topic_id "
        "WHERE i.status='active' AND t.status='active' ORDER BY i.id"
    ).fetchall()
    con.close()
    rows, personal_skipped = select_tidy_rows(rows)
    if not rows:
        if personal_skipped:
            print("no active items to tidy (personal memories kept untouched: %d)" % personal_skipped)
            print("stats:", json.dumps({"grouped": 0, "groups": 0, "personal_skipped": personal_skipped}, ensure_ascii=False))
        else:
            print("no active items")
        return
    print("model:", llm.resolve(llm.current_spec())["spec"])
    if personal_skipped:
        print("personal memories skipped (red line): %d" % personal_skipped)

    # cluster per scope (project/global) so cards do not mix projects
    buckets = {}
    for r in rows:
        buckets.setdefault(r["project_id"], []).append(r)

    total_groups = 0
    total_applied = 0
    total_moved = 0
    for pid, items in buckets.items():
        lines = "\n".join(f"[{r['id']}] {r['content'][:140]}" for r in items)
        prompt = (
            f"下面是我记忆库里的 {len(items)} 条记忆（格式：[id] 文本）。\n"
            "请把讲同一件事、同一主题、同一对象或流程的条目分到一组，每组给出简短中文主题名（6-14字）和英文键（小写连字符）。\n"
            "要求：\n"
            "1. 只有确实相关才归一组；不确定的单独成组。\n"
            "2. 每条记忆只能出现在一个组里。\n"
            "3. 只输出 JSON，格式：{\"groups\":[{\"name\":\"主题名\",\"key\":\"topic-key\",\"ids\":[1,2,3]}]}\n"
            "4. 红线：涉及用户个人信息的记忆（姓名、手机号、邮箱、住址、证件号、账号密码、健康、财务、家庭关系等）"
            "一律不要归组、不要改名、不要移动，保持原样，即使彼此相似也不要合并。\n"
            f"记忆列表：\n{lines}"
        )
        reply = llm.chat(prompt)
        data = parse_json(reply)
        groups = data.get("groups") or []
        st = apply_groups(items, groups)
        total_groups += len(groups)
        total_applied += st["groups"]
        total_moved += st["moved"]
        print(f"scope project_id={pid}: {len(items)} items -> {len(groups)} groups")

    con = hub.connect()
    n_topics = con.execute("SELECT COUNT(*) FROM topics WHERE status='active'").fetchone()[0]
    n_items = con.execute("SELECT COUNT(*) FROM items WHERE status='active'").fetchone()[0]
    con.close()
    print("after ai tidy:", {"active_topics": n_topics, "active_items": n_items, "groups": total_groups})
    print("stats:", json.dumps({"grouped": total_moved, "groups": total_applied,
                                "personal_skipped": personal_skipped}, ensure_ascii=False))


def apply_groups(items, groups):
    by_id = {r["id"]: r for r in items}
    used = set()
    applied = 0
    moved = 0
    con = hub.connect()
    try:
        for g in groups:
            gid = [int(x) for x in (g.get("ids") or []) if str(x).isdigit()]
            ids = []
            for i in gid:
                if i in by_id and i not in used:
                    ids.append(i)
                    used.add(i)
            if not ids:
                continue
            name = (g.get("name") or "").strip()[:30]
            key = re.sub(r"[^a-z0-9\-]+", "-", (g.get("key") or "").lower()).strip("-")[:40]
            if not key:
                key = "topic"
            tids = {by_id[i]["topic_id"] for i in ids}
            if len(ids) == 1:
                # single-item group: just rename the existing topic if it is still unnamed auto-topic
                t = con.execute("SELECT * FROM topics WHERE id=?", (by_id[ids[0]]["topic_id"],)).fetchone()
                if t and t["key"].startswith("auto-") and name:
                    con.execute("UPDATE topics SET name=?, updated_at=? WHERE id=?", (name, hub.now(), t["id"]))
                continue
            # pick a host topic: prefer one that already owns the most of these items
            host = None
            for tid in tids:
                cnt = sum(1 for i in ids if by_id[i]["topic_id"] == tid)
                if host is None or cnt > host[1]:
                    host = (tid, cnt)
            host_id = host[0]
            con.execute("UPDATE topics SET name=?, key=?, updated_at=? WHERE id=?", (name or key, key, hub.now(), host_id))
            for i in ids:
                if by_id[i]["topic_id"] != host_id:
                    con.execute("UPDATE items SET topic_id=?, updated_at=? WHERE id=?", (host_id, hub.now(), i))
                    moved += 1
            # retire empty topics
            for tid in tids:
                n = con.execute("SELECT COUNT(*) FROM items WHERE topic_id=? AND status='active'", (tid,)).fetchone()[0]
                if n == 0:
                    con.execute("UPDATE topics SET status='merged', updated_at=? WHERE id=?", (hub.now(), tid))
            hub._event(con, "ai_cluster", actor="ai-tidy", topic_id=host_id, detail=f"语义归组「{name}」: " + ",".join(str(i) for i in ids))
            applied += 1
        con.commit()
    finally:
        con.close()
    return {"groups": applied, "moved": moved}


if __name__ == "__main__":
    main()
