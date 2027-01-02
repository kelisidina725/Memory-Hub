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
import heapq
import json
import os
import re
import sys
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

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
MAX_WORKERS = 3
MAX_RETRIES = 2                 # retries per source on retryable model errors
RETRY_BASE_DELAY = 1.0          # exponential backoff: 1s, 2s, ...
RETRY_MAX_DELAY = 8.0
RETRY_AFTER_CAP = 30.0          # honour upstream Retry-After up to this many seconds
BREAKER_THRESHOLD = 3           # consecutive retryable failures -> stop dispatching
DEFAULT_BUDGET_S = 900          # wall-clock budget for one distill run (15 min)
POLL_S = 0.25                   # scheduler tick while waiting / checking the deadline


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
                for key in ("memories", "items", "new_memories"):
                    if isinstance(obj.get(key), list):
                        return obj[key]
        except Exception:
            pass
    raise ValueError("模型输出无法解析为 JSON 数组：" + text[:160])


SKIP_STATUS = {"unanswered", "rejected", "archived", "expired", "obsolete",
               "invalid", "skipped", "discarded", "draft"}


def _field(raw, names, default=""):
    """Read the first non-empty value from alias keys; accept str or list."""
    for name in names:
        v = raw.get(name)
        if v is None:
            continue
        if isinstance(v, list):
            v = " ".join(str(x) for x in v if x)
        v = str(v).strip()
        if v:
            return v
    return default


def parse_items(reply, need_quote=False, user_text="", max_items=5):
    """Validate the model's JSON array (canonical schema or object-shaped replies).

    For conversations, items without a verbatim user quote are dropped.
    """
    arr = _extract_json(reply)
    said = _bare(user_text) if need_quote else ""
    seen, out = set(), []
    for raw in arr:
        if not isinstance(raw, dict):
            continue
        if _field(raw, ("status", "state")).lower() in SKIP_STATUS:
            continue
        text = _field(raw, ("text", "content", "summary", "title"))[:500]
        if not text or text in seen:
            continue
        kind = KIND_MAP.get(_field(raw, ("kind", "type", "category")).lower(), "fact")
        scope = "project" if _field(raw, ("scope",)).lower() == "project" else "global"
        quote = _field(raw, ("quote", "verbatim", "user_quote"))
        if need_quote:
            q = _bare(quote).rstrip("….")
            if len(q) < 2 or q not in said:
                continue
        why = _field(raw, ("why", "reason", "source", "evidence")) or quote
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


def _known_of(doc):
    """Known-memory block; prefetched on the main thread, DB is never touched by workers."""
    if "_known" in doc:
        return doc["_known"]
    return _known_block(doc.get("project"))


def _distill_session(doc):
    """One model call for a conversation; runs in a worker thread and touches no DB."""
    prompt = build_session_prompt(doc, _known_of(doc))
    reply = llm.chat(prompt, system=SYSTEM, timeout=180, max_tokens=2048)
    return parse_items(reply, need_quote=True, user_text=doc["user_text"], max_items=5)


def _distill_file(doc):
    """One model call for a memory file; runs in a worker thread and touches no DB."""
    prompt = build_file_prompt(doc, _known_of(doc))
    reply = llm.chat(prompt, system=SYSTEM, timeout=180, max_tokens=2048)
    return parse_items(reply, user_text="", max_items=8)


def _budget_from_env():
    raw = str(os.environ.get("MEMORY_HUB_DISTILL_BUDGET", "")).strip()
    if not raw:
        return float(DEFAULT_BUDGET_S)
    try:
        v = float(raw)
    except ValueError:
        return float(DEFAULT_BUDGET_S)
    return v if v > 0 else float(DEFAULT_BUDGET_S)


_RETRY_TEXT_RE = re.compile(
    r"HTTP (?:408|425|429|5\d\d)\b|timed out|timeout|temporarily|unreachable|"
    r"connection (?:reset|refused|aborted)", re.I)


def _is_retryable(exc):
    """True for rate limits, 5xx, timeouts and connection errors (see llm.ChatError)."""
    flag = getattr(exc, "retryable", None)
    if flag is not None:
        return bool(flag)
    return bool(_RETRY_TEXT_RE.search(str(exc)))


def _retry_delay(attempt, retry_after=None):
    """Delay before the next attempt; honours upstream Retry-After when given."""
    if retry_after is not None:
        try:
            ra = float(retry_after)
        except (TypeError, ValueError):
            ra = 0.0
        if ra > 0:
            return min(max(ra, RETRY_BASE_DELAY), RETRY_AFTER_CAP)
    return min(RETRY_BASE_DELAY * (2 ** attempt), RETRY_MAX_DELAY)


class _RunState:
    """Per-run scheduler state: concurrency degrade, breaker and total time budget."""

    def __init__(self, budget_s):
        self.budget_s = float(budget_s)
        self.deadline = time.monotonic() + self.budget_s
        self.workers = MAX_WORKERS
        self.degraded = False
        self.fail_streak = 0
        self.tripped = False
        self.stop_reason = ""      # "" | "breaker" | "budget"
        self.deferred = 0          # sources left untouched for the next run

    def out_of_time(self):
        return time.monotonic() >= self.deadline

    def note_upstream_error(self, label, msg):
        """First retryable error: drop from parallel to one request at a time."""
        if not self.degraded:
            self.degraded = True
            self.workers = 1
            print(f"degrade: concurrency -> 1 after {label}: {msg[:120]}", flush=True)

    def note_final_failure(self, label, msg):
        """A source ran out of retries: three such sources in a row open the breaker."""
        self.fail_streak += 1
        if self.fail_streak >= BREAKER_THRESHOLD and not self.tripped:
            self.tripped = True
            if not self.stop_reason:
                self.stop_reason = "breaker"
            print(f"breaker: tripped after {self.fail_streak} consecutive failed sources", flush=True)

    def note_success(self):
        self.fail_streak = 0


def _label(doc, kind):
    return f"session {doc['key']}" if kind == "session" else f"file {doc['key']}"


def _record_source(doc, kind, added, dups, error):
    if kind == "session":
        hub.record_distill_source(doc["key"], kind="session", agent=doc["agent"], ref=doc["ref"],
                                  project=doc.get("project") or "", digest=doc["digest"],
                                  added=added, duplicates=dups, error=error)
    else:
        hub.record_distill_source(doc["key"], kind="file", agent=doc["agent"], ref=doc["ref"][:300],
                                  project=doc.get("project") or "", digest=doc["digest"],
                                  added=added, duplicates=dups, error=error)


def _run_phase(pool, docs, kind, state, stats, errors):
    """Distill one batch with bounded concurrency, per-source retry, degrade and breaker.

    Only this (main) thread writes to the DB; worker threads only call the model.
    """
    fn = _distill_session if kind == "session" else _distill_file
    known_cache = {}
    for doc in docs:
        proj = doc.get("project") or ""
        if proj not in known_cache:
            known_cache[proj] = _known_block(proj)
        doc["_known"] = known_cache[proj]
    pending = deque((doc, 0) for doc in docs)   # not attempted yet
    ready_retries = deque()                     # failed once, backoff elapsed, retry first
    delayed = []                                # heap of (ready_at, seq, doc, attempts)
    inflight = {}                               # future -> (doc, attempts)
    seq = 0

    def _apply_success(doc, items):
        try:
            if kind == "session":
                added, dups = _apply_items(items, doc.get("project") or None, doc["agent"], doc["ref"],
                                           f"{doc['agent']} 会话 {doc['ref'][:8]}")
            else:
                added, dups = _apply_items(items, doc.get("project") or None, doc["agent"], doc["key"][:80],
                                           f"{doc.get('title') or doc['key']}")
            _record_source(doc, kind, added, dups, "")
            stats["distilled_sessions" if kind == "session" else "distilled_files"] += 1
            stats["distilled_added"] += added
            stats["distilled_duplicates"] += dups
            label = _label(doc, kind)
            print(f"{label}: items={len(items)} added={added} duplicates={dups}", flush=True)
        except Exception as e:
            msg = str(e)[:280]
            errors.append(f"{_label(doc, kind)}: {msg}")
            stats["distilled_errors"] += 1
            try:
                _record_source(doc, kind, 0, 0, msg)
            except Exception:
                pass

    while pending or delayed or ready_retries or inflight:
        now = time.monotonic()
        if not state.stop_reason and state.out_of_time() and (pending or delayed or ready_retries):
            state.stop_reason = "budget"
            print(f"budget: {state.budget_s:g}s exceeded, no new sources will be scheduled", flush=True)
        if state.stop_reason:
            state.deferred += len(pending) + len(delayed) + len(ready_retries)
            pending.clear()
            delayed.clear()
            ready_retries.clear()
        else:
            while delayed and delayed[0][0] <= now:
                _, _, doc, att = heapq.heappop(delayed)
                ready_retries.append((doc, att))
        while not state.stop_reason and len(inflight) < state.workers:
            if ready_retries:
                doc, att = ready_retries.popleft()
            elif pending and not (state.degraded and delayed):
                # while retries are cooling down in serial mode, hold fresh sources back
                doc, att = pending.popleft()
            else:
                break
            inflight[pool.submit(fn, doc)] = (doc, att)
        if not inflight:
            if delayed and not state.stop_reason:
                time.sleep(min(max(0.0, delayed[0][0] - time.monotonic()), POLL_S))
                continue
            if not pending and not ready_retries and not state.stop_reason:
                break
            continue
        done, _ = wait(list(inflight.keys()), timeout=POLL_S, return_when=FIRST_COMPLETED)
        for fut in done:
            doc, att = inflight.pop(fut)
            label = _label(doc, kind)
            try:
                items = fut.result()
            except Exception as e:
                msg = str(e)[:280]
                retryable = _is_retryable(e)
                if retryable:
                    stopped_before = bool(state.stop_reason)
                    if not stopped_before:
                        state.note_upstream_error(label, msg)
                    if att < MAX_RETRIES:
                        if state.stop_reason:
                            # stopped (breaker/budget) before retries ran out: leave for the next run
                            state.deferred += 1
                            errors.append(f"{label}: {msg} (deferred)")
                            continue
                        delay = _retry_delay(att, getattr(e, "retry_after", None))
                        seq += 1
                        heapq.heappush(delayed, (time.monotonic() + delay, seq, doc, att + 1))
                        print(f"retry {label} in {delay:.1f}s (attempt {att + 2}/{MAX_RETRIES + 1}): "
                              f"{msg[:120]}", flush=True)
                        continue
                    if not stopped_before:
                        state.note_final_failure(label, msg)
                errors.append(f"{label}: {msg}")
                stats["distilled_errors"] += 1
                try:
                    _record_source(doc, kind, 0, 0, msg)
                except Exception:
                    pass
            else:
                state.note_success()
                _apply_success(doc, items)


def main():
    hub.init_db()
    days = _days_from_env()
    state = _RunState(_budget_from_env())
    stats = {"distilled_sessions": 0, "distilled_files": 0, "distilled_added": 0,
             "distilled_duplicates": 0, "distilled_skipped": 0, "distilled_errors": 0,
             "distilled_deferred": 0}
    errors = []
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
    session_batch = todo[:MAX_SESSIONS_PER_RUN]
    if session_batch:
        _print_model()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        if session_batch:
            _run_phase(pool, session_batch, "session", state, stats, errors)

        # ---- 2) existing memory files ----------------------------------------------
        if not state.stop_reason:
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
            file_batch = todo[:MAX_FILES_PER_RUN]
            if file_batch:
                _print_model()
                _run_phase(pool, file_batch, "file", state, stats, errors)

    stats["distilled_deferred"] = state.deferred
    _print_model()
    print("stats:", json.dumps(stats, ensure_ascii=False))
    if state.stop_reason:
        why = ("breaker tripped after repeated upstream errors" if state.stop_reason == "breaker"
               else f"time budget ({state.budget_s:g}s) exceeded")
        print(f"distill stopped early: {why}; {state.deferred} source(s) deferred to the next run",
              file=sys.stderr)
    if errors:
        print(f"distill errors ({len(errors)}): " + " | ".join(errors[:5]), file=sys.stderr)
    succeeded = stats["distilled_sessions"] + stats["distilled_files"]
    source_errors = any(e.startswith("session ") or e.startswith("file ") for e in errors)
    if state.stop_reason or (succeeded == 0 and source_errors):
        sys.exit(1)


if __name__ == "__main__":
    main()
