#!/usr/bin/env python3
"""Distill memories from finished conversations and existing memory files (magpie-style).

Two sources:
1. Finished sessions from the six agent stores (quiet for ≥30 min, within the selected range).
   Every extracted item must quote the user's own words; the quote is verified against the
   user messages before the item is accepted. Existing memories are passed as "Already known".
2. Existing markdown memory / instruction files (WorkBuddy user profile memory, per-workspace
   .workbuddy/memory/*.md, Claude/OpenCode instruction & memory files).

Accepted items go through hub.memory_save (auto dedupe). Processed sources are recorded in
hub.distill_sources with a content digest, so repeated runs only look at new or changed sources.
Env: MEMORY_HUB_DISTILL_DAYS (default 7; 0 = all history).
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hub  # noqa: E402
import llm  # noqa: E402
import sessions as src  # noqa: E402

SYSTEM = "你是记忆提炼助手，只输出约定格式的 JSON，不要输出解释或 Markdown。"

KIND_MAP = {
    "persona": "persona", "profile": "persona",
    "preference": "preference",
    "decision": "decision", "episode": "decision",
    "pitfall": "pitfall", "lesson": "pitfall", "rule": "pitfall", "procedure": "pitfall",
    "fact": "fact", "reference": "fact",
}

SESSION_PROMPT = """你负责阅读一段用户与编程助手之间的对话，记下以后对话或这个项目里值得记住的内容。

只保留在这次对话之后仍然成立、且之后的助手看代码也学不到的内容：
- persona：用户是谁（角色、语言、知识背景）
- preference：用户希望事情怎么做（明确说过，或通过纠正表现出来）
- decision：已经做出的决定，以及原因
- pitfall：踩坑经验、运维约束、避免重复犯错的流程
- fact：代码里看不出来的项目事实

每一条都必须有用户在本次对话中亲口说出的原话：quote 要逐字摘录用户原话，不能是助手说的内容。
不要记：助手自己说的规则或它遵循的说明、任务本身与进度、只属于这次对话的信息、仓库里看得到的代码细节、
项目说明文件里的规则约定（除非它体现用户一贯的工作方式）、密钥/令牌/密码等秘密、以及 "Already known" 里已有的内容。
没有值得记的就输出 []。

只输出一个 JSON 数组，最多 5 条：
[{"text":"一句简短概括（用用户使用的语言）","kind":"persona|preference|decision|pitfall|fact","scope":"global|project","why":"对话里哪一点说明它值得记","quote":"用户原话，逐字摘录，简短"}]
scope："project" 表示只在当前项目成立；"global" 表示对用户在任何地方都成立。"""

FILE_PROMPT = """你负责阅读一份已有的记忆文件（用户在某个助手或某个项目里已经写下的长期记忆 / 记忆日志 / 指令文件），从中提炼值得放进共享记忆库的条目。

只保留以后仍然有用、跨会话成立的内容：
- persona：用户是谁（角色、语言、知识背景）
- preference：用户希望事情怎么做（明确偏好、习惯、纠正）
- decision：已经做出的决定，以及原因
- pitfall：踩坑经验、运维约束、避免重复犯错的流程
- fact：代码里看不出来的项目事实
不要保留：某次任务的进度和流水账、一次性操作、临时状态、密钥/令牌/密码等秘密、与 "Already known" 重复的内容。
没有值得记的就输出 []。

只输出一个 JSON 数组，最多 8 条：
[{"text":"一句简短概括（用原文使用的语言）","kind":"persona|preference|decision|pitfall|fact","scope":"global|project","why":"原文哪一点体现它"}]
scope："project" 表示只在当前项目成立；"global" 表示对用户在任何地方都成立。"""

MAX_SESSIONS_PER_RUN = 20
MAX_FILES_PER_RUN = 30


def _bare(s):
    s = str(s or "")
    for ch in "\"'“”‘’「」『』":
        s = s.replace(ch, "")
    return re.sub(r"\s+", "", s)


def _extract_json(reply):
    text = str(reply or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    m = re.search(r"\[.*\]", text, re.S)
    if m:
        try:
            arr = json.loads(m.group(0))
            if isinstance(arr, list):
                return arr
        except Exception:
            pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                arr = obj.get("memories") if isinstance(obj.get("memories"), list) else obj.get("items")
                if isinstance(arr, list):
                    return arr
        except Exception:
            pass
    raise ValueError("模型输出无法解析为 JSON 数组：" + text[:160])


def parse_items(reply, need_quote=False, user_text="", max_items=5):
    """Validate the model's JSON array. For conversations, items without a verbatim user quote are dropped."""
    arr = _extract_json(reply)
    said = _bare(user_text) if need_quote else ""
    seen, out = set(), []
    for raw in arr:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()[:500]
        if not text or text in seen:
            continue
        kind = KIND_MAP.get(str(raw.get("kind") or "").strip().lower(), "fact")
        scope = "project" if str(raw.get("scope") or "").strip().lower() == "project" else "global"
        quote = str(raw.get("quote") or "").strip()
        if need_quote:
            q = _bare(quote).rstrip("….")
            if len(q) < 2 or q not in said:
                continue
        why = str(raw.get("why") or "").strip() or quote
        out.append({"text": text, "kind": kind, "scope": scope, "why": why[:300]})
        seen.add(text)
        if len(out) >= max_items:
            break
    return out


def _known_block(project):
    try:
        lines = hub.known_memory_lines(project or None, 40)
    except Exception:
        lines = []
    return "\n".join(f"- {c[:160]}" for c in lines) if lines else "(nothing)"


def build_session_prompt(doc, known_block):
    parts = []
    if doc.get("project"):
        parts.append(f"Project: {doc['project']}")
    if doc.get("title"):
        parts.append(f"Title: {doc['title']}")
    parts.append("Already known:\n" + known_block)
    parts.append("\nConversation:\n")
    parts.append(doc["text"])
    return "\n".join(parts)


def build_file_prompt(doc, known_block):
    parts = [
        f"Source: {doc.get('title') or doc.get('key')}（来自 {doc.get('agent') or 'unknown'}）",
        f"Project: {doc.get('project') or '(global)'}",
        "Already known:\n" + known_block,
        "\nMemory file:\n",
        doc["text"],
    ]
    return "\n".join(parts)


def _apply_items(items, project, source_agent, ref, origin_label):
    added = dups = 0
    for it in items:
        proj = project if (it["scope"] == "project" and project) else None
        why = (it.get("why") or "").strip()
        why = (why + "；来自 " + origin_label) if why else ("来自 " + origin_label)
        r = hub.memory_save(it["text"], project=proj, kind=it["kind"], why=why[:280],
                            agent="ai-distill", session=ref)
        if r.get("action") == "merged_duplicate":
            dups += 1
        else:
            added += 1
    return added, dups


def _days_from_env():
    raw = str(os.environ.get("MEMORY_HUB_DISTILL_DAYS", "7")).strip().lower()
    if raw in ("all", "0", "-1"):
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 7


def _already_done(prev, digest):
    return bool(prev and not prev.get("error") and prev.get("digest") == digest)


def _model_spec():
    try:
        return llm.resolve(llm.current_spec())["spec"]
    except Exception:
        return ""


def main():
    hub.init_db()
    days = _days_from_env()
    stats = {"distilled_sessions": 0, "distilled_files": 0, "distilled_added": 0,
             "distilled_duplicates": 0, "distilled_skipped": 0, "distilled_errors": 0}
    errors, ok_sources = [], 0
    existing = hub.distill_sources()
    model_printed = False

    def _print_model():
        nonlocal model_printed
        if not model_printed:
            print("model:", _model_spec())
            model_printed = True

    # ---- 1) finished conversations -------------------------------------------------
    try:
        session_docs = src.collect_sessions(days=days)
    except Exception as e:
        session_docs = []
        errors.append(f"sessions scan: {e}")
    todo = []
    for d in session_docs:
        if _already_done(existing.get(d["key"]), d["digest"]):
            stats["distilled_skipped"] += 1
            continue
        todo.append(d)
    for doc in todo[:MAX_SESSIONS_PER_RUN]:
        try:
            _print_model()
            prompt = build_session_prompt(doc, _known_block(doc.get("project")))
            reply = llm.chat(prompt, system=SYSTEM, timeout=180, max_tokens=2048)
            items = parse_items(reply, need_quote=True, user_text=doc["user_text"], max_items=5)
            added, dups = _apply_items(items, doc.get("project") or None, doc["agent"], doc["ref"],
                                       f"{doc['agent']} 会话 {doc['ref'][:8]}")
            hub.record_distill_source(doc["key"], kind="session", agent=doc["agent"], ref=doc["ref"],
                                      project=doc.get("project") or "", digest=doc["digest"],
                                      added=added, duplicates=dups, error="")
            stats["distilled_sessions"] += 1
            stats["distilled_added"] += added
            stats["distilled_duplicates"] += dups
            ok_sources += 1
            print(f"session {doc['key']}: items={len(items)} added={added} duplicates={dups}")
        except Exception as e:
            msg = str(e)[:280]
            errors.append(f"session {doc['key']}: {msg}")
            stats["distilled_errors"] += 1
            try:
                hub.record_distill_source(doc["key"], kind="session", agent=doc["agent"], ref=doc["ref"],
                                          project=doc.get("project") or "", digest=doc["digest"],
                                          added=0, duplicates=0, error=msg)
            except Exception:
                pass

    # ---- 2) existing memory files --------------------------------------------------
    try:
        file_docs = src.collect_memory_sources()
    except Exception as e:
        file_docs = []
        errors.append(f"memory files scan: {e}")
    todo = []
    for d in file_docs:
        if _already_done(existing.get(d["key"]), d["digest"]):
            stats["distilled_skipped"] += 1
            continue
        todo.append(d)
    for doc in todo[:MAX_FILES_PER_RUN]:
        try:
            _print_model()
            prompt = build_file_prompt(doc, _known_block(doc.get("project")))
            reply = llm.chat(prompt, system=SYSTEM, timeout=180, max_tokens=2048)
            items = parse_items(reply, user_text="", max_items=8)
            added, dups = _apply_items(items, doc.get("project") or None, doc["agent"], doc["key"][:80],
                                       f"{doc.get('title') or doc['key']}")
            hub.record_distill_source(doc["key"], kind="file", agent=doc["agent"], ref=doc["ref"][:300],
                                      project=doc.get("project") or "", digest=doc["digest"],
                                      added=added, duplicates=dups, error="")
            stats["distilled_files"] += 1
            stats["distilled_added"] += added
            stats["distilled_duplicates"] += dups
            ok_sources += 1
            print(f"file {doc['key']}: items={len(items)} added={added} duplicates={dups}")
        except Exception as e:
            msg = str(e)[:280]
            errors.append(f"file {doc['key']}: {msg}")
            stats["distilled_errors"] += 1
            try:
                hub.record_distill_source(doc["key"], kind="file", agent=doc["agent"], ref=doc["ref"][:300],
                                          project=doc.get("project") or "", digest=doc["digest"],
                                          added=0, duplicates=0, error=msg)
            except Exception:
                pass

    _print_model()
    print("stats:", json.dumps(stats, ensure_ascii=False))
    if errors:
        print(f"distill errors ({len(errors)}): " + " | ".join(errors[:5]), file=sys.stderr)
        if ok_sources == 0 and any(e.startswith("session ") or e.startswith("file ") for e in errors):
            sys.exit(1)


if __name__ == "__main__":
    main()
