#!/usr/bin/env python3
"""Second pass: merge topic cards that describe the same subject (per scope) via DeepSeek."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402
import llm  # noqa: E402


def main():
    con = hub.connect()
    rows = con.execute(
        "SELECT t.id, t.name, t.key, t.project_id, COUNT(i.id) n FROM topics t "
        "JOIN items i ON i.topic_id=t.id AND i.status='active' WHERE t.status='active' "
        "GROUP BY t.id ORDER BY t.project_id IS NOT NULL, t.project_id, t.id"
    ).fetchall()
    blocks = {}
    personal_topics = set()
    for t in rows:
        contents = [r["content"] for r in con.execute(
            "SELECT content FROM items WHERE topic_id=? AND status='active' ORDER BY id", (t["id"],)).fetchall()]
        # 红线：主题卡里只要有一条个人信息类记忆，整张卡不参与合并
        if any(hub.is_personal_memory(c) for c in contents):
            personal_topics.add(t["id"])
            continue
        brief = " / ".join(c[:58] for c in contents[:2])
        scope = "global" if t["project_id"] is None else f"project-{t['project_id']}"
        blocks.setdefault(scope, []).append(f"[{t['id']}] {t['name']}（{t['n']}条）: {brief}")
    con.close()

    lines = []
    for scope, ls in blocks.items():
        lines.append(f"【{scope}】")
        lines.extend(ls)
    if not blocks:
        print("no mergeable topics (personal memories kept untouched: %d)" % len(personal_topics))
        print("stats:", json.dumps({"grouped": 0, "topics": 0, "merges": 0}, ensure_ascii=False))
        return
    prompt = (
        "下面按项目分组列出了当前的记忆主题卡（格式：[topic_id] 名称（条数）: 摘要）。\n"
        "请找出属于同一主题/同一对象/同一流程的主题卡并建议合并（例如同一对象的两组壁纸主题、同一套测试规范）。\n"
        "要求：\n"
        "1. 只能在同一【】分组内合并，不要跨组。\n"
        "2. 只有确实讲同一件事时才合并；不确定不动。\n"
        "3. 每个组给出合并后的中文主题名 name（6-14字）、英文 key（小写连字符）和要合并的 topic_ids（含保留的主卡）。\n"
        "4. 只输出 JSON：{\"merges\":[{\"name\":\"...\",\"key\":\"...\",\"topic_ids\":[1,2]}]}\n"
        "5. 红线：涉及用户个人信息（姓名、手机号、邮箱、住址、证件号、账号密码、健康、财务、家庭关系等）"
        "的主题卡一律不要合并，保持原样。\n\n"
        + "\n".join(lines)
    )
    reply = llm.chat(prompt)
    m = re.search(r"\{.*\}", reply, re.S)
    data = json.loads(m.group(0))
    merges = data.get("merges") or []

    con = hub.connect()
    merged_count = 0
    moved_items = 0
    applied_groups = 0
    for g in merges:
        ids = [int(x) for x in g.get("topic_ids", []) if str(x).isdigit()]
        if any(i in personal_topics for i in ids):
            continue
        rows2 = [con.execute("SELECT * FROM topics WHERE id=? AND status='active'", (i,)).fetchone() for i in ids]
        rows2 = [r for r in rows2 if r]
        if len(rows2) < 2:
            continue
        # only same project scope
        projs = {r["project_id"] for r in rows2}
        if len(projs) > 1:
            continue
        # host = topic with most active items
        best = None
        for r in rows2:
            n = con.execute("SELECT COUNT(*) FROM items WHERE topic_id=? AND status='active'", (r["id"],)).fetchone()[0]
            if best is None or n > best[1]:
                best = (r["id"], n)
        host_id = best[0]
        name = (g.get("name") or "").strip()[:30] or rows2[0]["name"]
        key = re.sub(r"[^a-z0-9\-]+", "-", (g.get("key") or "").lower()).strip("-")[:40] or rows2[0]["key"]
        for r in rows2:
            if r["id"] == host_id:
                continue
            cur = con.execute("UPDATE items SET topic_id=?, updated_at=? WHERE topic_id=? AND status='active'",
                              (host_id, hub.now(), r["id"]))
            moved_items += max(0, cur.rowcount or 0)
            con.execute("UPDATE topics SET status='merged', updated_at=? WHERE id=?", (hub.now(), r["id"]))
            merged_count += 1
        applied_groups += 1
        con.execute("UPDATE topics SET name=?, key=?, updated_at=? WHERE id=?", (name, key, hub.now(), host_id))
        hub._event(con, "ai_merge_topics", actor="ai-tidy", topic_id=host_id,
                   detail=f"主题合并「{name}」← topics {ids}")
    con.commit()
    n_topics = con.execute("SELECT COUNT(*) FROM topics WHERE status='active'").fetchone()[0]
    con.close()
    print("merges applied:", len(merges), "retired topics:", merged_count, "active topics now:", n_topics)
    print("stats:", json.dumps({"grouped": moved_items, "topics": merged_count, "merges": applied_groups}, ensure_ascii=False))


if __name__ == "__main__":
    main()
