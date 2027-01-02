#!/usr/bin/env python3
"""LLM memory tidy (port of magpie's "整理记忆" dream pass).

Per scope (global + each project): merge memories that say the same thing into one
new item, archive memories that are no longer true. Personal-info memories are
untouched (red line, enforced in prompt + hub.dream_apply). Results are applied via
hub.dream_apply and can be undone from the panel.
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402
import llm  # noqa: E402

KINDS = ("fact", "preference", "decision", "pitfall", "persona")
MAX_ITEMS_PER_SCOPE = 120

PROMPT = """你负责整理一份记忆列表：把说同一件事的多条记忆合并成一条，把已经不再成立的记忆归档。不要合并不相关的记忆，只允许改动给出的编号。

只输出一个 JSON 对象：
{"merge":[{"ids":[1,2],"text":"合并后保留的一条记忆","kind":"persona|preference|decision|pitfall|fact"}],"archive":[{"id":3,"why":"为什么它不再成立"}]}

不需要改动的不要写；什么都不用改就输出 {}。
要求：
1. merge 至少 2 个编号；text 要保留各条的有效信息，简洁完整，用中文。
2. archive 只用于已过期、被取代或明确不再成立的记忆，why 用一句中文说明原因。
3. 红线：涉及用户个人信息（姓名、手机号、邮箱、住址、证件号、账号密码、健康、财务、家庭关系等）的条目一律不要合并、不要归档。
4. 与当前项目无关的全局记忆不要因为项目变化而归档。"""


def parse_reply(content):
    """严格校验模型输出：只允许 merge / archive，不符合约定直接报错。"""
    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("模型输出无法解析为整理结果 JSON：" + text[:160])
    try:
        obj = json.loads(m.group(0))
    except Exception as e:
        raise ValueError(f"模型输出不是合法 JSON（{e}）：" + text[:160])
    if not isinstance(obj, dict):
        raise ValueError("模型输出不符合约定：应为 JSON 对象")
    unknown = set(obj) - {"merge", "archive"}
    if unknown:
        raise ValueError(f"模型输出不符合约定：未知字段 {','.join(sorted(unknown))}")
    if "merge" in obj and not isinstance(obj["merge"], list):
        raise ValueError("模型输出不符合约定：merge 应为数组")
    if "archive" in obj and not isinstance(obj["archive"], list):
        raise ValueError("模型输出不符合约定：archive 应为数组")
    merges = []
    for i, m in enumerate(obj.get("merge") or []):
        if not isinstance(m, dict) or not isinstance(m.get("ids"), list):
            raise ValueError(f"模型输出不符合约定：merge[{i}].ids 应为数组")
        if not str(m.get("text") or "").strip():
            raise ValueError(f"模型输出不符合约定：merge[{i}].text 不能为空")
        ids = []
        for x in m["ids"]:
            try:
                v = int(x)
            except (TypeError, ValueError):
                continue
            if v not in ids:
                ids.append(v)
        if len(ids) < 2:
            raise ValueError(f"模型输出不符合约定：merge[{i}] 至少需要 2 个编号")
        kind = str(m.get("kind") or "fact").strip().lower()
        merges.append({"ids": ids, "text": str(m["text"]).strip()[:500],
                       "kind": kind if kind in KINDS else "fact"})
    archives = []
    for i, a in enumerate(obj.get("archive") or []):
        if not isinstance(a, dict):
            raise ValueError(f"模型输出不符合约定：archive[{i}] 应为对象")
        try:
            mid = int(a.get("id"))
        except (TypeError, ValueError):
            mid = 0
        if mid <= 0:
            raise ValueError(f"模型输出不符合约定：archive[{i}].id 应为正整数")
        archives.append({"id": mid, "why": str(a.get("why") or "").strip()[:300]})
    return merges, archives


def tidy_scope(rows, scope_name, run_id):
    lines = []
    for i, r in enumerate(rows, 1):
        day = time.strftime("%Y-%m-%d", time.localtime((r["updated_at"] or 0) / 1000))
        lines.append(f"{i} | {r['kind']} | {day} | {r['content'][:180]}")
    prompt = PROMPT + f"\n\n范围：{scope_name}\n记忆列表：\n" + "\n".join(lines)
    reply = llm.chat(prompt)
    merges, archives = parse_reply(reply)
    by_num = {i: r for i, r in enumerate(rows, 1)}
    mapped_merges = []
    for m in merges:
        ids = [by_num[n]["id"] for n in m["ids"] if n in by_num]
        if len(ids) >= 2:
            mapped_merges.append({"ids": ids, "text": m["text"], "kind": m["kind"]})
    mapped_archives = [{"id": by_num[a["id"]]["id"], "why": a["why"]} for a in archives if a["id"] in by_num]
    if not mapped_merges and not mapped_archives:
        return 0, 0
    expect = {str(r["id"]): r["updated_at"] for r in rows}
    res = hub.dream_apply(mapped_merges, mapped_archives, run_id=run_id, expect_updated=expect)
    return res.get("merged", 0), res.get("archived", 0)


def main():
    hub.init_db()
    run_id = f"run-{int(time.time() * 1000)}"
    con = hub.connect()
    try:
        projects = con.execute(
            "SELECT id, name FROM projects ORDER BY updated_at DESC LIMIT 6"
        ).fetchall()
        scopes = [(None, "全局")] + [(p["id"], p["name"] or f"项目 #{p['id']}") for p in projects]
        batches = []
        personal_skipped = 0
        for pid, name in scopes:
            rows = con.execute(
                "SELECT i.id, i.topic_id, i.content, i.kind, i.updated_at FROM items i "
                "JOIN topics t ON t.id=i.topic_id WHERE i.status='active' AND t.status='active' "
                "AND t.project_id IS ? ORDER BY i.updated_at DESC, i.id DESC LIMIT ?",
                (pid, MAX_ITEMS_PER_SCOPE),
            ).fetchall()
            personal_topics = {r["topic_id"] for r in rows if hub.is_personal_memory(r["content"])}
            kept = [r for r in rows if r["topic_id"] not in personal_topics]
            personal_skipped += len(rows) - len(kept)
            if len(kept) >= 2:
                batches.append((name, kept))
    finally:
        con.close()
    if not batches:
        print("not enough active memories to tidy (personal kept untouched: %d)" % personal_skipped)
        print("stats:", json.dumps({"dream_merged": 0, "archived": 0,
                                    "personal_skipped": personal_skipped}, ensure_ascii=False))
        return
    print("model:", llm.resolve(llm.current_spec())["spec"])
    total_merged = total_archived = 0
    for name, rows in batches:
        merged, archived = tidy_scope(rows, name, run_id)
        total_merged += merged
        total_archived += archived
        if merged or archived:
            print(f"scope {name}: merged={merged} archived={archived}")
    print("dream:", json.dumps({"merged": total_merged, "archived": total_archived,
                                "personal_skipped": personal_skipped}, ensure_ascii=False))
    print("stats:", json.dumps({"dream_merged": total_merged, "archived": total_archived,
                                "personal_skipped": personal_skipped}, ensure_ascii=False))


if __name__ == "__main__":
    main()
