"""Session watcher: turns interrupted agent sessions into handoff cards (manual export by default).

Sources:
- workbuddy: ~/.workbuddy/projects/<enc>/<session>.jsonl (acp-terminal-state)
- opencode:  ~/.local/share/opencode/opencode.db (idle outcome failed/interrupted)
- claude:    ~/.claude/projects/<enc>/<session>.jsonl (system/api_error tail)
- quark:     ~/AppData/Local/Quark/User Data/quark-agent/<account>/projects/.../thread-events.jsonl (turn_completed error)
- doubao:    ~/AppData/Local/Doubao/User Data/Default/.doubao/agent_mode/workspace/.sessions/<conv>/agents/<agent>/system/trajectory.jsonl (tool error / pending)
- dsh:       ~/.dsh/sessions/<workspace>/session-<uuid>/session.v4.jsonl.zstd (zstd jsonl, turn/end aborted)

Sessions are only listed by default; automatic card creation is opt-in
(auto_handoff in config.json, off by default). History entries are exported
only when asked from the panel.
"""
import json
import os
import re
import shutil
import sqlite3
import threading

import paths  # noqa: E402
import hub  # noqa: E402
import llm  # noqa: E402

BASE = paths.BASE
_localappdata = paths.env_path("LOCALAPPDATA", default=r"~\AppData\Local")
WB_ROOT = paths.env_path("WORKBUDDY_PROJECTS_DIR",
                         default=os.path.join(paths.env_path("WORKBUDDY_HOME", default=r"~\.workbuddy"), "projects"))
OC_DB = paths.env_path("OPENCODE_DB", default=r"~\.local\share\opencode\opencode.db")
CL_ROOT = paths.env_path("CLAUDE_PROJECTS_DIR", default=r"~\.claude\projects")
QUARK_ROOT = paths.env_path("QUARK_AGENT_HOME",
                            default=os.path.join(_localappdata, "Quark", "User Data", "quark-agent"))
DOUBAO_ROOT = paths.env_path("DOUBAO_SESSIONS_DIR",
                             default=os.path.join(_localappdata, "Doubao", "User Data", "Default",
                                                  ".doubao", "agent_mode", "workspace", ".sessions"))
DSH_ROOT = paths.env_path("DSH_HOME", default=r"~\.dsh")
try:
    import pyzstd as _pyzstd
except ImportError:
    _pyzstd = None
STATE_PATH = os.path.join(BASE, "watcher_state.json")
AGENT = "workbuddy"

AUTO_CODES = {"usage_limit_exceeded", "insufficient_quota", "quota_exceeded",
              "provider.free-limit", "FreeUsageLimitError"}
CL_AUTO_RE = re.compile(r"429|rate.?limit|usage.?limit|quota|credit|insufficient", re.I)
DB_ERR_RE = re.compile(r"DEADLINE_EXCEEDED|APPEND_FILE_FAILED|PROCESS_SPAWN_FAILED|MCP_\w+|"
                       r"exited with code [1-9]\d*|permission denied|access is denied|"
                       r"429|rate.?limit|usage.?limit|quota|credit|insufficient|"
                       r"\b(?:error|failed|exception)\b", re.I)
OC_DB_TIMEOUT = 5.0
HISTORY_LIMIT = 20
STALL_MS = 10 * 60 * 1000
MAX_ASSISTANT = 3
MAX_CLIP = 600
MAX_FILES = 30

_LOCK = threading.RLock()
_STATE = None

_SYS_RE = re.compile(r"<system-reminder[^>]*>.*?</system-reminder>", re.S)
_ADD_RE = re.compile(r"<additional-data[^>]*>.*?</additional-data>", re.S)
_QUERY_RE = re.compile(r"<user_query>(.*?)</user_query>", re.S)
_CWD_RE = re.compile(rb'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')

REASON_LABELS = {
    "usage_limit_exceeded": "额度耗尽",
    "insufficient_quota": "额度耗尽",
    "quota_exceeded": "额度耗尽",
    "provider.free-limit": "额度耗尽",
    "FreeUsageLimitError": "额度耗尽",
    "internal_error": "内部错误",
    "api_error": "接口错误",
    "cancelled": "已取消",
    "stalled": "长时间无进展",
    "PROVIDER_ERROR": "模型提供方错误",
    "DEADLINE_EXCEEDED": "执行超时/取消",
    "doubao_tool_error": "工具执行失败",
    "doubao_incomplete": "会话疑似未收尾",
    "dsh_error": "会话异常",
}


def _now():
    return hub.now()


def _fmt(ms):
    return hub._fmt_ts(ms)


def _load_state():
    global _STATE
    if _STATE is not None:
        return _STATE
    st = None
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            st = None
    if not isinstance(st, dict):
        st = {"since": _now(), "initialized_at": _now(), "files": {}, "history": [], "history_done": False}
    st.setdefault("files", {})
    st.setdefault("history", [])
    st.setdefault("since", _now())
    st.setdefault("initialized_at", st["since"])
    st.setdefault("history_done", False)
    st.setdefault("history_done_sources", {})
    st.setdefault("ignored", [])  # 用户手动移除（仅软件内）的会话，扫描时跳过
    if not st.get("doubao_v2"):
        # v2: Doubao only flags a *trailing* tool failure as a candidate (mid-run failed commands are normal)
        st["files"] = {k: v for k, v in (st.get("files") or {}).items() if (v.get("agent") or "") != "doubao"}
        st["history"] = [h for h in (st.get("history") or []) if h.get("agent") != "doubao"]
        st["history_done_sources"].pop("doubao", None)
        st["doubao_v2"] = True
        try:
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, STATE_PATH)
        except OSError:
            pass
    _STATE = st
    return st


def _save_state():
    st = _load_state()
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


def _ignored_refs(st):
    return set(st.get("ignored") or [])


def _new_entry(session_id, path, agent=AGENT):
    return {
        "session_id": session_id, "file": path, "agent": agent, "offset": 0, "cwd": "", "title": "",
        "last_user": "", "assistant": [], "files": [], "pending": {}, "incomplete": [],
        "last_ts": 0, "state": "running", "reason": "", "terminal": None, "eval_key": "",
        "handoff_id": None, "exported_at": None, "export_path": "",
    }


def _clean(s):
    s = s or ""
    queries = _QUERY_RE.findall(s)
    if queries:
        return "\n".join(q.strip() for q in queries if q.strip()).strip()
    s = _SYS_RE.sub("", s)
    s = _ADD_RE.sub("", s)
    return s.strip()


def _clip(s, n=MAX_CLIP):
    s = (s or "").strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _one_line(s, n=300):
    s = re.sub(r"\s+", " ", s or "").strip()
    return _clip(s, n)


def _msg_text(d, role):
    parts = d.get("content")
    texts = []
    if isinstance(parts, str):
        texts = [parts]
    elif isinstance(parts, list):
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip():
                texts.append(p["text"])
    if role == "user":
        return "\n".join(x for x in (_clean(t) for t in texts) if x).strip()
    return "\n".join(t.strip() for t in texts if t.strip())


def _add_file(ent, fp):
    norm = (fp or "").strip().replace("\\", "/").rstrip("/")
    if not norm:
        return
    low = norm.lower()
    for i, x in enumerate(ent["files"]):
        xl = x.lower()
        if xl == low or xl.endswith("/" + low):
            return
        if low.endswith("/" + xl):
            ent["files"][i] = norm
            return
    ent["files"].append(norm)
    del ent["files"][:-MAX_FILES]


def _fold(ent, d):
    """Fold one transcript record into the session accumulator; returns a terminal event or None."""
    ts = d.get("timestamp") or 0
    if ts > ent.get("last_ts", 0):
        ent["last_ts"] = ts
    if d.get("cwd") and not ent.get("cwd"):
        ent["cwd"] = d["cwd"]
    t = d.get("type")
    if t == "ai-title":
        if d.get("aiTitle"):
            ent["title"] = str(d["aiTitle"])[:120]
    elif t == "message":
        role = d.get("role")
        pdata = d.get("providerData") or {}
        if role == "user":
            if pdata.get("isMeta"):
                return None
            text = _msg_text(d, "user")
            if text:
                ent["last_user"] = _clip(text, 1200)
                ent["state"] = "running"
                ent["reason"] = ""
                ent["terminal"] = None
                ent["eval_key"] = ""
        elif role == "assistant":
            # incomplete / failed turns only carry upstream error text (e.g. "429 ..."), not real output
            if d.get("status") not in (None, "completed"):
                return None
            text = _msg_text(d, "assistant")
            if text and not re.match(r"^\s*(429|5\d\d)\b", text):
                ent["assistant"].append(_clip(text))
                del ent["assistant"][:-MAX_ASSISTANT]
    elif t == "function_call":
        name = d.get("name") or ""
        args = d.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        if isinstance(args, dict) and name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            _add_file(ent, args.get("file_path") or args.get("path") or "")
        cid = d.get("callId")
        if cid:
            ent["pending"][cid] = (name or "tool")[:40]
            while len(ent["pending"]) > 5:
                ent["pending"].pop(next(iter(ent["pending"])), None)
    elif t == "function_call_result":
        cid = d.get("callId")
        ent["pending"].pop(cid, None)
        if d.get("status") not in (None, "completed"):
            nm = (d.get("name") or "tool")[:40]
            if nm not in ent["incomplete"]:
                ent["incomplete"].append(nm)
                del ent["incomplete"][:-5]
    elif t == "file-history-snapshot":
        snap = d.get("snapshot") or {}
        for fp in (snap.get("trackedFileBackups") or {}):
            _add_file(ent, fp)
    elif t == "acp-terminal-state":
        stop = d.get("stopReason") or ""
        err = d.get("error") or {}
        code = err.get("code") or ""
        msg = err.get("message") or ""
        if err.get("additionalDetails"):
            msg = f"{msg} / {err['additionalDetails']}" if msg else str(err["additionalDetails"])
        term = {"key": f"{ts}:{stop}:{code}", "stop": stop, "code": code,
                "msg": str(msg)[:300], "ts": ts}
        if stop == "end_turn" or stop == "refusal":
            ent["state"] = "exported" if ent.get("handoff_id") else "idle"
            ent["reason"] = "" if not ent.get("handoff_id") else ent.get("reason", "")
        return term
    return None


def _evaluate(ent, allow_auto):
    t = ent.get("terminal")
    if not t:
        return
    key = t["key"]
    if key == ent.get("eval_key"):
        return
    ent["eval_key"] = key
    if t["stop"] in ("end_turn", "refusal"):
        ent["state"] = "exported" if ent.get("handoff_id") else "idle"
        if not ent.get("handoff_id"):
            ent["reason"] = ""
        return
    if t["stop"] == "error" and (t["code"] in AUTO_CODES or t.get("status") == 429) and allow_auto:
        ent["reason"] = t["code"]
        _export(ent)
        return
    if t["stop"] in ("error", "cancelled"):
        ent["state"] = "candidate"
        ent["reason"] = t["code"] or t["stop"]


def _ingest(ent, records, since, allow_auto=False):
    for d in records:
        term = _fold(ent, d)
        if not term:
            continue
        ent["terminal"] = term
        if (term.get("ts") or 0) >= since:
            _evaluate(ent, allow_auto)
        else:
            # pre-enable interruption: list it, never auto-export
            ent["eval_key"] = term["key"]
            if term["stop"] in ("error", "cancelled"):
                ent["state"] = "candidate"
                ent["reason"] = term["code"] or term["stop"]


def _read_from(path, offset):
    """Read complete lines from offset; returns (records, new_offset)."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], offset
    chunk = data[:cut + 1]
    recs = []
    for raw in chunk.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            recs.append(json.loads(raw.decode("utf-8", "ignore")))
        except Exception:
            continue
    return recs, offset + len(chunk)


def _parse_file(ent, since, allow_auto=False):
    recs, off = _read_from(ent["file"], 0)
    _ingest(ent, recs, since, allow_auto)
    ent["offset"] = off


def _find_cwd(path):
    try:
        with open(path, "rb") as f:
            head = f.read(256 * 1024)
        m = _CWD_RE.search(head)
        if m:
            try:
                return json.loads('"' + m.group(1).decode("utf-8", "ignore") + '"')
            except Exception:
                return ""
    except OSError:
        pass
    return ""


def _iso_ms(s):
    if not s:
        return 0
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


def _oc_connect(ro=True):
    flag = "ro" if ro else "rwc"
    uri = "file:" + OC_DB.replace("\\", "/") + f"?mode={flag}"
    con = sqlite3.connect(uri, uri=True, timeout=OC_DB_TIMEOUT)
    con.row_factory = sqlite3.Row
    return con


# ---------- OpenCode adapter ----------

def _oc_tool_file(inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("path", "file_path", "filePath", "notebook_path"):
        v = inp.get(k)
        if isinstance(v, str):
            return v
    return ""


def _oc_fold(ent, kind, d):
    ts = int(d.get("_ts") or 0)
    if ts > ent.get("last_ts", 0):
        ent["last_ts"] = ts
    if kind == "user":
        text = _clean(str(d.get("text") or ""))
        if text:
            ent["last_user"] = _clip(text, 1200)
            ent["state"] = "running"
            ent["reason"] = ""
            ent["terminal"] = None
            ent["eval_key"] = ""
    elif kind == "text":
        txt = str(d.get("text") or "").strip()
        if txt:
            ent["assistant"].append(_clip(txt))
            del ent["assistant"][:-MAX_ASSISTANT]
    elif kind == "tool":
        name = str(d.get("name") or "tool")[:40]
        stx = d.get("state") or {}
        status = stx.get("status")
        fp = _oc_tool_file(stx.get("input"))
        if fp:
            _add_file(ent, fp)
        cid = str(d.get("id") or d.get("call_id") or "")
        if cid:
            if status in ("completed", "error"):
                ent["pending"].pop(cid, None)
                if status == "error" and name not in ent["incomplete"]:
                    ent["incomplete"].append(name)
                    del ent["incomplete"][:-5]
            else:
                ent["pending"][cid] = name
                while len(ent["pending"]) > 5:
                    ent["pending"].pop(next(iter(ent["pending"])), None)
    elif kind == "idle":
        oc = d.get("outcome") or ""
        err = d.get("error") or {}
        code = str(err.get("type") or "")
        ts = ts or int(((d.get("time") or {}).get("created")) or 0)
        if oc == "succeeded":
            ent["state"] = "exported" if ent.get("handoff_id") else "idle"
            if not ent.get("handoff_id"):
                ent["reason"] = ""
            return {"key": f"{ts}:end_turn", "stop": "end_turn", "code": "", "msg": "", "ts": ts}
        if oc == "failed":
            t = {"key": f"{ts}:error:{code}", "stop": "error", "code": code,
                 "msg": str(err.get("message") or "")[:300], "ts": ts}
            if err.get("status") == 429:
                t["status"] = 429
            return t
        if oc == "interrupted":
            return {"key": f"{ts}:cancelled", "stop": "cancelled", "code": "cancelled",
                    "msg": "用户中断", "ts": ts}
    return None


def _oc_ingest(con, ent, since, allow_auto):
    sid = ent["session_id"]
    wm = int(ent.get("oc_wm") or 0)
    seen = ent.setdefault("seen", {})
    changed = False
    try:
        msgs = con.execute(
            "SELECT id, type, time_created, time_updated, data FROM session_message "
            "WHERE session_id=? AND time_updated > ? ORDER BY time_created", (sid, wm)).fetchall()
        parts = con.execute(
            "SELECT message_id, ordinal, type, call_id, time_created, time_updated, data FROM session_part "
            "WHERE session_id=? AND time_updated > ? ORDER BY time_created", (sid, wm)).fetchall()
    except sqlite3.Error:
        return False
    events = []
    msg_created = {}
    for r in msgs:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        msg_created[r["id"]] = int(r["time_created"] or 0)
        events.append((int(r["time_created"] or 0), 0, str(r["id"]), r["type"], d, int(r["time_updated"] or 0)))
    for r in parts:
        try:
            d = json.loads(r["data"])
        except Exception:
            continue
        pid = f"{r['message_id']}:{r['ordinal']}"
        events.append((int(r["time_created"] or 0), 1, pid, r["type"], d, int(r["time_updated"] or 0)))
    events.sort(key=lambda x: (x[0], x[1], x[2]))
    wm2 = wm
    for ts, _, eid, kind, d, tu in events:
        wm2 = max(wm2, tu)
        if kind == "tool":
            # tool parts are re-folded on state change (pending -> completed/error)
            d["_ts"] = ts
            term = _oc_fold(ent, "tool", d)
        else:
            if eid in seen:
                continue
            seen[eid] = 1
            if kind in ("assistant", "user", "idle", "text", "system"):
                d["_ts"] = ts
                term = _oc_fold(ent, {"assistant": None, "user": "user", "idle": "idle",
                                      "text": "text", "system": None}.get(kind), d)
            else:
                term = None
        if term:
            ent["terminal"] = term
            changed = True
    ent["oc_wm"] = wm2
    if len(seen) > 800:
        for k in list(seen)[: len(seen) - 400]:
            seen.pop(k, None)
    term = ent.get("terminal")
    if term:
        if (term.get("ts") or 0) >= since:
            before = (ent.get("state"), ent.get("handoff_id"))
            _evaluate(ent, allow_auto)
            if before != (ent.get("state"), ent.get("handoff_id")):
                changed = True
        elif term["key"] != ent.get("eval_key"):
            ent["eval_key"] = term["key"]
            if term["stop"] in ("error", "cancelled"):
                ent["state"] = "candidate"
                ent["reason"] = term["code"] or term["stop"]
                changed = True
    return changed


def _scan_oc(st, since, allow_auto):
    try:
        con = _oc_connect()
    except Exception:
        return False
    changed = False
    try:
        ignored = _ignored_refs(st)
        rows = con.execute(
            "SELECT id, title, directory, time_updated FROM session_v2 "
            "WHERE time_updated >= ? ORDER BY time_updated DESC LIMIT 40", (since,)).fetchall()
        for s in rows:
            key = f"opencode:{s['id']}"
            ent = st["files"].get(key)
            if ent is None:
                if key in ignored:
                    continue
                ent = _new_entry(s["id"], "", "opencode")
                st["files"][key] = ent
            ent["title"] = ent.get("title") or (s["title"] or "")
            ent["cwd"] = ent.get("cwd") or (s["directory"] or "")
            changed |= _oc_ingest(con, ent, since, allow_auto)
        if not st.setdefault("history_done_sources", {}).get("opencode"):
            hist = st.setdefault("history", [])
            have = {h.get("session_id") for h in hist}
            hrows = con.execute(
                "SELECT id, title, directory, time_updated, idle_outcome FROM session_v2 "
                "WHERE idle_outcome IN ('failed','interrupted') ORDER BY time_updated DESC LIMIT ?",
                (HISTORY_LIMIT * 2,)).fetchall()
            for s in hrows:
                if len(hist) >= HISTORY_LIMIT * 3 or s["id"] in have:
                    continue
                if f"opencode:{s['id']}" in st["files"] or f"opencode:{s['id']}" in ignored:
                    continue
                r = con.execute(
                    "SELECT data FROM session_message WHERE session_id=? AND type='idle' "
                    "ORDER BY time_created DESC LIMIT 1", (s["id"],)).fetchone()
                try:
                    d = json.loads(r[0]) if r else {}
                except Exception:
                    d = {}
                err = d.get("error") or {}
                oc = d.get("outcome") or s["idle_outcome"] or ""
                hist.append({"session_id": s["id"], "agent": "opencode", "file": "",
                             "title": s["title"] or "", "project": s["directory"] or "",
                             "stop": "error" if oc == "failed" else "cancelled",
                             "code": str(err.get("type") or ("cancelled" if oc != "failed" else "api_error")),
                             "msg": str(err.get("message") or "")[:300],
                             "ts": int((d.get("time") or {}).get("created") or s["time_updated"] or 0),
                             "reason": str(err.get("type") or ("cancelled" if oc != "failed" else "api_error")),
                             "handoff_id": None})
            changed = True
        if changed:
            st.setdefault("history_done_sources", {})["opencode"] = True
    finally:
        con.close()
    return changed


# ---------- Claude adapter ----------

def _cl_items(m):
    c = (m or {}).get("content")
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    if isinstance(c, list):
        return [x for x in c if isinstance(x, dict)]
    return []


def _cl_error_term(ent, ts, msg):
    ent["cl_err_n"] = int(ent.get("cl_err_n") or 0) + 1
    return {"key": f"cl:{ts}:error:{ent['cl_err_n']}", "stop": "error",
            "code": "usage_limit_exceeded" if CL_AUTO_RE.search(msg or "") else "api_error",
            "msg": (msg or "")[:300], "ts": ts}


def _cl_activity(ent, ts):
    """Real assistant/user/tool activity after an error or interrupt means recovery."""
    ts = ts or 0
    ent["cl_sig_ts"] = max(ent.get("cl_sig_ts") or 0, ts)
    err = ent.get("cl_err")
    if err and ts >= (err.get("ts") or 0):
        ent["cl_err"] = None
    it = ent.get("cl_interrupt_ts") or 0
    if it and ts >= it:
        ent["cl_interrupt_ts"] = 0


def _fold_cl(ent, d):
    if d.get("isSidechain"):
        return None
    t = d.get("type")
    ts = _iso_ms(d.get("timestamp"))
    if ts > ent.get("last_ts", 0):
        ent["last_ts"] = ts
    if d.get("cwd") and not ent.get("cwd"):
        ent["cwd"] = d["cwd"]
    if t == "custom-title":
        ct = d.get("customTitle")
        if ct:
            ent["title"] = str(ct)[:120]
        return None
    if t == "user":
        interrupted = False
        for c in _cl_items(d.get("message")):
            if c.get("type") == "text":
                txt = c.get("text") or ""
                if "[Request interrupted by user]" in txt:
                    interrupted = True
                    continue
                if d.get("isMeta"):
                    continue
                clean = _clean(txt)
                if clean.strip():
                    ent["last_user"] = _clip(clean, 1200)
                    ent["state"] = "running"
                    ent["reason"] = ""
                    ent["terminal"] = None
                    ent["eval_key"] = ""
                    ent["cl_err"] = None
                    ent["cl_interrupt_ts"] = 0
                    ent["cl_sig_ts"] = ts
            elif c.get("type") == "tool_result":
                ent["pending"].pop(str(c.get("tool_use_id") or ""), None)
                _cl_activity(ent, ts)
        if interrupted:
            ent["cl_interrupt_ts"] = ts
        return None
    if t == "assistant":
        m = d.get("message") or {}
        items = _cl_items(m)
        if d.get("isApiErrorMessage") or m.get("model") == "<synthetic>":
            msg = " ".join(str(c.get("text") or "") for c in items if c.get("type") == "text").strip()
            if not msg:
                msg = str(d.get("error") or "api error")
            term = _cl_error_term(ent, ts, msg)
            ent["cl_err"] = term
            return term
        for c in items:
            if c.get("type") == "text":
                txt = (c.get("text") or "").strip()
                if txt:
                    ent["assistant"].append(_clip(txt))
                    del ent["assistant"][:-MAX_ASSISTANT]
            elif c.get("type") == "tool_use":
                name = str(c.get("name") or "tool")[:40]
                inp = c.get("input") or {}
                fp = ""
                if isinstance(inp, dict):
                    for k in ("file_path", "path", "notebook_path"):
                        if isinstance(inp.get(k), str):
                            fp = inp[k]
                            break
                if fp:
                    _add_file(ent, fp)
                cid = str(c.get("id") or "")
                if cid:
                    ent["pending"][cid] = name
                    while len(ent["pending"]) > 5:
                        ent["pending"].pop(next(iter(ent["pending"])), None)
        _cl_activity(ent, ts)
        return None
    if t == "system" and d.get("subtype") == "api_error":
        err = d.get("error") or {}
        msg = str(err.get("message") or "")
        att, mx = d.get("retryAttempt"), d.get("maxRetries")
        try:
            if att is not None and mx is not None and int(att) < int(mx):
                return None  # intermediate retry: not terminal yet
        except (TypeError, ValueError):
            pass
        term = _cl_error_term(ent, ts, msg)
        ent["cl_err"] = term
        return term
    return None


def _cl_settle(ent, since, allow_auto):
    """A Claude error/interrupt is terminal only when no real activity follows it."""
    err = ent.get("cl_err")
    sig = ent.get("cl_sig_ts") or 0
    it = ent.get("cl_interrupt_ts") or 0
    term = None
    if err and (err.get("ts") or 0) >= sig and (err.get("ts") or 0) >= it:
        term = err
    elif it and it >= sig:
        term = {"key": f"cl:{it}:cancelled", "stop": "cancelled", "code": "cancelled",
                "msg": "用户中断", "ts": it}
    if not term or term["key"] == ent.get("eval_key"):
        return False
    ent["terminal"] = term
    if (term.get("ts") or 0) >= since:
        _evaluate(ent, allow_auto)
    else:
        ent["eval_key"] = term["key"]
        if term["stop"] in ("error", "cancelled"):
            ent["state"] = "candidate"
            ent["reason"] = term["code"] or term["stop"]
    return True


def _scan_cl(st, since, allow_auto):
    found = []
    try:
        for proj in os.scandir(CL_ROOT):
            if not proj.is_dir():
                continue
            try:
                for e in os.scandir(proj.path):
                    if e.is_file() and e.name.endswith(".jsonl"):
                        found.append(e.path)
            except OSError:
                continue
    except OSError:
        return False
    changed = False
    ignored = _ignored_refs(st)
    if not st.setdefault("history_done_sources", {}).get("claude"):
        hist = st.setdefault("history", [])
        have = {h.get("session_id") for h in hist}
        infos = []
        for p in found:
            try:
                infos.append((os.path.getmtime(p), p))
            except OSError:
                continue
        infos.sort(reverse=True)
        for _, p in infos[: HISTORY_LIMIT * 3]:
            m = _tail_meta_cl(p)
            if not m or m["sid"] in have or f"claude:{m['sid']}" in st["files"]:
                continue
            if f"claude:{m['sid']}" in ignored:
                continue
            if m["last_kind"] not in ("error", "interrupt"):
                continue
            hist.append({"session_id": m["sid"], "agent": "claude", "file": p,
                         "title": m["title"], "project": m["cwd"],
                         "stop": "error" if m["last_kind"] == "error" else "cancelled",
                         "code": m["code"], "msg": m["msg"], "ts": m["ts"],
                         "reason": m["code"], "handoff_id": None})
            if len(hist) >= HISTORY_LIMIT * 3:
                break
        changed = True
        st.setdefault("history_done_sources", {})["claude"] = True
    files = st["files"]
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        ent = files.get(key)
        try:
            stt = os.stat(p)
        except OSError:
            continue
        mtime = stt.st_mtime * 1000
        if ent is None:
            sid = os.path.splitext(os.path.basename(p))[0]
            if f"claude:{sid}" in ignored:
                continue
            if mtime < since:
                continue
            ent = _new_entry(sid, p, "claude")
            files[key] = ent
            changed = True
        if stt.st_size < int(ent.get("offset") or 0):
            ent["offset"] = 0
            ent["terminal"] = None
        if stt.st_size > int(ent.get("offset") or 0):
            recs, off = _read_from(p, int(ent.get("offset") or 0))
            ent["offset"] = off
            for d in recs:
                _fold_cl(ent, d)
            changed = True
        changed |= _cl_settle(ent, since, allow_auto)
    return changed


_CL_SKIP_TAIL = {"api-request", "api-request-route", "api-request-blob", "call-started",
                 "cost-state", "last-prompt", "attachment", "queue-operation", "agent-name",
                 "atis-latch", "file-history-snapshot", "summary"}


def _tail_meta_cl(path):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 256 * 1024))
            data = f.read()
    except OSError:
        return None
    title = cwd = msg = code = ""
    last_kind = ""
    ts = 0
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw.startswith(b"{"):
            continue
        try:
            d = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            continue
        if d.get("isSidechain"):
            continue
        if d.get("cwd") and not cwd:
            cwd = d["cwd"]
        if d.get("type") == "custom-title" and d.get("customTitle"):
            title = str(d["customTitle"])[:120]
        if d.get("type") == "last-prompt" and not title:
            title = str(d.get("lastPrompt") or "")[:120]
        tt = d.get("type")
        t2 = _iso_ms(d.get("timestamp")) or 0
        if t2 > ts:
            ts = t2
        if tt == "system" and d.get("subtype") == "api_error":
            last_kind = "error"
            msg = str((d.get("error") or {}).get("message") or "")[:300]
            code = "usage_limit_exceeded" if CL_AUTO_RE.search(msg) else "api_error"
        elif tt == "assistant":
            m = d.get("message") or {}
            items = _cl_items(m)
            if d.get("isApiErrorMessage") or m.get("model") == "<synthetic>":
                last_kind = "error"
                msg = " ".join(str(c.get("text") or "") for c in items
                               if c.get("type") == "text").strip()[:300] or str(d.get("error") or "api error")
                code = "usage_limit_exceeded" if CL_AUTO_RE.search(msg) else "api_error"
            elif any(c.get("type") in ("text", "tool_use") for c in items):
                last_kind = "activity"
                code = ""
        elif tt == "user":
            if d.get("isMeta"):
                continue
            texts = [c.get("text") or "" for c in _cl_items(d.get("message")) if c.get("type") == "text"]
            joined = "\n".join(texts)
            if "[Request interrupted by user]" in joined:
                last_kind = "interrupt"
                code = "cancelled"
                msg = "用户中断"
            elif joined.strip():
                last_kind = "activity"
                code = ""
    return {"sid": os.path.splitext(os.path.basename(path))[0], "title": title, "cwd": cwd,
            "last_kind": last_kind, "code": code, "msg": msg, "ts": ts}


# --- Quark Agent (夸克) session source ---
def _quark_paths():
    import glob
    if not os.path.isdir(QUARK_ROOT):
        return []
    return sorted(glob.glob(os.path.join(QUARK_ROOT, "*", "projects", "*", "sessions", "*", "thread-events.jsonl")))


def _quark_text(val):
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        parts = []
        c = val.get("content")
        if isinstance(c, list):
            for it in c:
                if isinstance(it, dict) and it.get("type") in ("text", None) and isinstance(it.get("text"), str):
                    parts.append(it["text"])
        elif isinstance(val.get("text"), str):
            parts.append(val["text"])
        return "\n".join(parts)
    return ""


def _fold_quark(ent, d):
    t = d.get("type")
    ts = _iso_ms(d.get("timestamp"))
    if ts > ent.get("last_ts", 0):
        ent["last_ts"] = ts
    p = d.get("payload") or {}
    if t == "session_meta":
        sess = p.get("session") or {}
        if sess.get("title"):
            ent["title"] = str(sess["title"])[:120]
        if sess.get("cwd") and not ent.get("cwd"):
            ent["cwd"] = str(sess["cwd"])
        return None
    if t == "canonical_item":
        it = p.get("item") or {}
        kind = it.get("kind")
        if kind == "user-input":
            txt = _clean(_quark_text(it.get("input")))
            if txt.strip():
                ent["last_user"] = _clip(txt, 1200)
                ent["state"] = "running"
                ent["reason"] = ""
                ent["terminal"] = None
                ent["eval_key"] = ""
                ent["qk_err"] = None
                ent["qk_sig_ts"] = ts
        elif kind == "message" and it.get("role") == "assistant":
            txt = (it.get("text") or "").strip()
            if txt:
                ent["assistant"].append(_clip(txt))
                del ent["assistant"][:-MAX_ASSISTANT]
            ent["qk_err"] = None
            ent["qk_sig_ts"] = max(ent.get("qk_sig_ts") or 0, ts)
        elif kind == "tool-call":
            call = it.get("call") or {}
            name = str(call.get("name") or it.get("name") or "tool")[:40]
            inp = call.get("arguments") or call.get("input") or it.get("arguments") or {}
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp)
                except Exception:
                    inp = {}
            if isinstance(inp, dict):
                for k in ("file_path", "path", "notebook_path"):
                    if isinstance(inp.get(k), str):
                        _add_file(ent, inp[k])
                        break
            cid = str(it.get("callId") or call.get("id") or "")
            if cid:
                ent["pending"][cid] = name
                while len(ent["pending"]) > 5:
                    ent["pending"].pop(next(iter(ent["pending"])), None)
            ent["qk_err"] = None
            ent["qk_sig_ts"] = max(ent.get("qk_sig_ts") or 0, ts)
        elif kind == "tool-output":
            ent["pending"].pop(str(it.get("callId") or ""), None)
            ent["qk_err"] = None
            ent["qk_sig_ts"] = max(ent.get("qk_sig_ts") or 0, ts)
        return None
    if t == "turn_completed":
        status = str(p.get("status") or "")
        if status in ("error", "failed", "interrupted", "cancelled"):
            err = p.get("error") or {}
            code = str(err.get("uiErrorCode") or err.get("failureReason") or status)[:80]
            msg = str(err.get("providerStopReason") or err.get("failureReason") or err.get("message") or status)[:300]
            ent["qk_err"] = {"key": f"qk:{ts}:{code}",
                             "stop": "cancelled" if status == "cancelled" else "error",
                             "code": code, "msg": msg, "ts": ts}
        else:
            ent["qk_err"] = None
            ent["qk_sig_ts"] = max(ent.get("qk_sig_ts") or 0, ts)
    return None


def _quark_settle(ent, since, allow_auto):
    err = ent.get("qk_err")
    if not err:
        return False
    if (err.get("ts") or 0) < (ent.get("qk_sig_ts") or 0):
        ent["qk_err"] = None
        return False
    if err["key"] == ent.get("eval_key"):
        return False
    ent["terminal"] = err
    if (err.get("ts") or 0) >= since:
        _evaluate(ent, allow_auto)
    else:
        ent["eval_key"] = err["key"]
        ent["state"] = "candidate"
        ent["reason"] = err["code"] or err["stop"]
    return True


def _tail_meta_quark(path):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 256 * 1024))
            data = f.read()
    except OSError:
        return None
    lines = data.split(b"\n")
    title = cwd = stop = code = msg = ""
    ts = 0
    for raw in lines[1:] if size > 256 * 1024 else lines:
        raw = raw.strip()
        if not raw.startswith(b"{"):
            continue
        try:
            d = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            continue
        t = d.get("type")
        p = d.get("payload") or {}
        if t == "session_meta":
            sess = p.get("session") or {}
            if sess.get("title"):
                title = str(sess["title"])[:120]
            if sess.get("cwd") and not cwd:
                cwd = str(sess["cwd"])
        elif t == "turn_completed":
            st = str(p.get("status") or "")
            if st in ("error", "failed", "interrupted", "cancelled"):
                err = p.get("error") or {}
                stop = "cancelled" if st == "cancelled" else "error"
                code = str(err.get("uiErrorCode") or err.get("failureReason") or st)[:80]
                msg = str(err.get("providerStopReason") or err.get("failureReason") or err.get("message") or "")[:300]
            else:
                stop = code = msg = ""
        if d.get("timestamp"):
            ts = max(ts, _iso_ms(d.get("timestamp")))
    return {"session_id": os.path.basename(os.path.dirname(path)), "file": path,
            "title": title, "project": cwd, "stop": stop, "code": code, "msg": msg, "ts": ts}


def _scan_quark(st, since, allow_auto):
    found = _quark_paths()
    if not found:
        return False
    changed = False
    ignored = _ignored_refs(st)
    if not st.setdefault("history_done_sources", {}).get("quark"):
        hist = st.setdefault("history", [])
        have = {h.get("session_id") for h in hist}
        infos = []
        for p in found:
            try:
                infos.append((os.path.getmtime(p), p))
            except OSError:
                continue
        infos.sort(reverse=True)
        for _, p in infos[: HISTORY_LIMIT * 3]:
            m = _tail_meta_quark(p)
            if not m or m["stop"] not in ("error", "cancelled"):
                continue
            sid = m["session_id"]
            if sid in have or f"quark:{sid}" in st["files"]:
                continue
            if f"quark:{sid}" in ignored:
                continue
            hist.append({"session_id": sid, "agent": "quark", "file": p,
                         "title": m["title"], "project": m["project"], "stop": m["stop"],
                         "code": m["code"], "msg": m["msg"], "ts": m["ts"],
                         "reason": m["code"] or m["stop"], "handoff_id": None})
        changed = True
        st["history_done_sources"]["quark"] = True
    files = st["files"]
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        ent = files.get(key)
        try:
            stt = os.stat(p)
        except OSError:
            continue
        mtime = stt.st_mtime * 1000
        sid = os.path.basename(os.path.dirname(p))
        if ent is None:
            if f"quark:{sid}" in ignored:
                continue
            if mtime < since:
                continue
            ent = _new_entry(sid, p, "quark")
            files[key] = ent
            changed = True
        if stt.st_size < int(ent.get("offset") or 0):
            ent["offset"] = 0
            ent["terminal"] = None
            ent["qk_err"] = None
        if stt.st_size > int(ent.get("offset") or 0):
            recs, off = _read_from(p, int(ent.get("offset") or 0))
            ent["offset"] = off
            for d in recs:
                _fold_quark(ent, d)
            changed = True
        changed |= _quark_settle(ent, since, allow_auto)
    return changed


# --- Doubao Agent (豆包) session source (read-only, candidates only) ---
def _doubao_paths():
    import glob
    if not os.path.isdir(DOUBAO_ROOT):
        return []
    return sorted(glob.glob(
        os.path.join(DOUBAO_ROOT, "*", "agents", "*", "system", "trajectory.jsonl")
    ))


def _doubao_sid(path):
    parts = path.replace("\\", "/").split("/")
    conv = parts[-5] if len(parts) >= 5 else os.path.basename(os.path.dirname(path))
    agent_id = parts[-3] if len(parts) >= 3 else ""
    return f"{conv}_{agent_id}" if agent_id else conv


def _doubao_assignment(path):
    """Fallback user goal from the agent's assignment.md when the trajectory lacks a user record."""
    fp = os.path.join(os.path.dirname(path), "assignment.md")
    try:
        with open(fp, encoding="utf-8", errors="ignore") as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        body = "\n".join(x for x in lines[1:] if not x.startswith("## ")) if lines else ""
        return _clip(body.strip(), 1200)
    except OSError:
        return ""


def _doubao_err_code(text):
    m = DB_ERR_RE.search(text or "")
    if not m:
        return ""
    tok = m.group(0)
    low = tok.lower()
    if low in ("error", "failed", "exception"):
        return "doubao_tool_error"
    if low == "429" or any(k in low for k in ("rate", "usage", "quota", "credit", "insufficient")):
        return "429" if low == "429" else "quota_exceeded"
    return tok[:80]


def _fold_doubao(ent, d):
    """Fold one Doubao trajectory record; no explicit terminal state exists in the file.

    db_err only mirrors the *trailing* state: a later assistant turn or a successful
    tool result clears it, so failed commands from the middle of a run are not
    mistaken for an interrupted session.
    """
    role = d.get("role")
    if role == "user":
        txt = _msg_text(d, "user")
        if txt:
            if not ent.get("title"):
                ent["title"] = _one_line(txt, 60)
            ent["last_user"] = _clip(txt, 1200)
        ent["state"] = "running"
        ent["reason"] = ""
        ent["terminal"] = None
        ent["eval_key"] = ""
        ent["db_err"] = None
        ent["pending"] = {}
        return None
    if role == "assistant":
        txt = _msg_text(d, "assistant")
        if txt:
            ent["assistant"].append(_clip(txt))
            del ent["assistant"][:-MAX_ASSISTANT]
        calls = [c for c in (d.get("tool_calls") or []) if isinstance(c, dict)]
        ent["db_err"] = None
        ent["terminal"] = None
        ent["reason"] = ""
        for call in calls:
            fn = call.get("function") or {}
            name = str(fn.get("name") or call.get("name") or "tool")[:40]
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except Exception:
                    args = {}
            if isinstance(args, dict):
                for k in ("file_path", "path", "notebook_path"):
                    if isinstance(args.get(k), str):
                        _add_file(ent, args[k])
                        break
            cid = str(call.get("id") or "")
            if cid:
                ent["pending"][cid] = name
                while len(ent["pending"]) > 5:
                    ent["pending"].pop(next(iter(ent["pending"])), None)
        # A plain answer with no tool calls ends the turn normally.
        ent["state"] = "running" if calls or ent.get("pending") else "idle"
        return None
    if role == "tool":
        ent["pending"].pop(str(d.get("tool_call_id") or ""), None)
        txt = d.get("content")
        if isinstance(txt, list):
            txt = "\n".join(str(x.get("text") or "") for x in txt if isinstance(x, dict))
        txt = str(txt or "")
        code = _doubao_err_code(txt)
        if code:
            seq = int(ent.get("db_seq") or 0) + 1
            ent["db_seq"] = seq
            ent["db_err"] = {"key": f"db:{seq}:{code}", "stop": "error",
                             "code": code, "msg": _one_line(txt, 300), "ts": 0}
        else:
            ent["db_err"] = None
            if not ent.get("pending"):
                ent["state"] = "idle"
        return None
    return None


def _doubao_settle(ent, since, allow_auto=False):
    err = ent.get("db_err")
    if not err:
        if ent.get("state") == "candidate" and not ent.get("handoff_id"):
            ent["state"] = "idle"
            ent["reason"] = ""
            ent["terminal"] = None
            ent["eval_key"] = ""
            return True
        return False
    err = dict(err)
    err["ts"] = ent.get("last_ts") or _now()
    if err["key"] == ent.get("eval_key"):
        return False
    ent["terminal"] = err
    # 豆包没有显式终态字段，只列疑似中断候选，绝不自动导出
    if err["ts"] >= since:
        _evaluate(ent, False)
    else:
        ent["eval_key"] = err["key"]
        ent["state"] = "candidate"
        ent["reason"] = err["code"] or err["stop"]
    return True


def _doubao_title(goal):
    for line in (goal or "").splitlines():
        if line.strip():
            return _one_line(line.strip(), 60)
    return ""


def _tail_meta_doubao(path):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            data = f.read(min(size, 1024 * 1024))
        mtime = os.path.getmtime(path) * 1000
    except OSError:
        return None
    ent = _new_entry(_doubao_sid(path), path, "doubao")
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw.startswith(b"{"):
            continue
        try:
            d = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            continue
        if isinstance(d, dict):
            _fold_doubao(ent, d)
    if not ent.get("last_user"):
        goal = _doubao_assignment(path)
        if goal:
            ent["last_user"] = goal
            ent["title"] = ent.get("title") or _doubao_title(goal)
    stop = code = msg = ""
    if ent.get("db_err"):
        stop = "error"
        code = ent["db_err"]["code"]
        msg = ent["db_err"]["msg"]
    elif ent.get("pending"):
        stop = "cancelled"
        code = "doubao_incomplete"
        msg = "存在未返回结果的工具调用"
    return {"session_id": ent["session_id"], "file": path, "title": ent.get("title") or "",
            "project": ent.get("cwd") or "", "stop": stop, "code": code, "msg": msg, "ts": mtime}


def _scan_doubao(st, since, allow_auto):
    found = _doubao_paths()
    if not found:
        return False
    changed = False
    ignored = _ignored_refs(st)
    if not st.setdefault("history_done_sources", {}).get("doubao"):
        hist = st.setdefault("history", [])
        have = {h.get("session_id") for h in hist}
        infos = []
        for p in found:
            try:
                infos.append((os.path.getmtime(p), p))
            except OSError:
                continue
        infos.sort(reverse=True)
        for _, p in infos[: HISTORY_LIMIT * 3]:
            m = _tail_meta_doubao(p)
            if not m or not m["stop"]:
                continue
            sid = m["session_id"]
            if sid in have or f"doubao:{sid}" in st["files"]:
                continue
            if f"doubao:{sid}" in ignored:
                continue
            hist.append({"session_id": sid, "agent": "doubao", "file": p,
                         "title": m["title"], "project": m["project"], "stop": m["stop"],
                         "code": m["code"], "msg": m["msg"], "ts": m["ts"],
                         "reason": m["code"] or m["stop"], "handoff_id": None})
        changed = True
        st["history_done_sources"]["doubao"] = True
    files = st["files"]
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        ent = files.get(key)
        try:
            stt = os.stat(p)
        except OSError:
            continue
        mtime = stt.st_mtime * 1000
        sid = _doubao_sid(p)
        if ent is None:
            if f"doubao:{sid}" in ignored:
                continue
            if mtime < since:
                continue
            ent = _new_entry(sid, p, "doubao")
            ent["last_ts"] = mtime
            goal = _doubao_assignment(p)
            if goal:
                ent["last_user"] = goal
                ent["title"] = _doubao_title(goal)
            files[key] = ent
            changed = True
        if stt.st_size < int(ent.get("offset") or 0):
            ent["offset"] = 0
            ent["terminal"] = None
            ent["db_err"] = None
            ent["eval_key"] = ""
        if stt.st_size > int(ent.get("offset") or 0):
            recs, off = _read_from(p, int(ent.get("offset") or 0))
            ent["offset"] = off
            for d in recs:
                _fold_doubao(ent, d)
            ent["last_ts"] = max(int(ent.get("last_ts") or 0), mtime)
            changed = True
        changed |= _doubao_settle(ent, since, False)
    return changed


def _dsh_paths():
    root = os.path.join(DSH_ROOT, "sessions")
    if not os.path.isdir(root):
        return []
    out = []
    for dp, _, fns in os.walk(root):
        if "session.v4.jsonl.zstd" in fns:
            out.append(os.path.join(dp, "session.v4.jsonl.zstd"))
    return out


def _dsh_map(chunk):
    """Map dsh v4 jsonl events to _fold() records."""
    recs = []
    for line in chunk.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        t = d.get("type") or ""
        ts = int(d.get("time") or d.get("createdAt") or 0)
        data = d.get("data") or {}
        if t == "session":
            recs.append({"type": "session", "timestamp": ts, "cwd": d.get("cwd") or ""})
        elif t == "session/title":
            recs.append({"type": "ai-title", "timestamp": ts, "aiTitle": data.get("title") or ""})
        elif t == "user/message":
            src = data.get("source")
            if isinstance(src, dict) and src.get("kind") not in (None, "user"):
                continue
            recs.append({"type": "message", "role": "user", "timestamp": ts, "content": data.get("content")})
        elif t == "assistant/message":
            msg = data.get("message") or {}
            recs.append({"type": "message", "role": "assistant", "timestamp": ts,
                         "content": msg.get("content")})
        elif t == "tool/call":
            recs.append({"type": "function_call", "timestamp": ts, "name": data.get("name") or "",
                         "arguments": data.get("arguments"), "callId": data.get("callId")})
        elif t == "tool/result":
            msg = data.get("message") or {}
            recs.append({"type": "function_call_result", "timestamp": ts,
                         "callId": msg.get("toolCallId") or data.get("toolCallId"),
                         "status": "error" if msg.get("isError") else "completed"})
        elif t == "turn/end":
            reason = data.get("reason") or {}
            kind = reason.get("kind") or ""
            if kind == "completed":
                stop, code, msg = "end_turn", "", ""
            elif kind == "aborted":
                stop, code, msg = "cancelled", "cancelled", "用户中断"
            else:
                stop, code, msg = "error", kind or "dsh_error", str(reason)[:300]
            recs.append({"type": "acp-terminal-state", "timestamp": ts, "stopReason": stop,
                         "error": {"code": code, "message": msg} if code else {}})
    return recs


def _dsh_meta(raw, path):
    ent = _new_entry("", path, "dsh")
    _ingest(ent, _dsh_map(raw.decode("utf-8", "ignore")), since=0, allow_auto=False)
    term = ent.get("terminal") or {}
    return {"session_id": os.path.basename(os.path.dirname(path)), "file": path,
            "title": ent.get("title") or "", "project": ent.get("cwd") or "",
            "stop": term.get("stop") or "", "code": term.get("code") or "",
            "msg": term.get("msg") or "", "ts": term.get("ts") or ent.get("last_ts") or 0,
            "reason": term.get("code") or term.get("stop") or "", "handoff_id": None}


def _scan_dsh(st, since, allow_auto):
    if not _pyzstd:
        return False
    found = _dsh_paths()
    if not found:
        return False
    changed = False
    ignored = _ignored_refs(st)
    files = st["files"]
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        try:
            with open(p, "rb") as f:
                raw = _pyzstd.decompress(f.read())
            mtime = os.path.getmtime(p) * 1000
        except Exception:
            continue
        sid = os.path.basename(os.path.dirname(p))
        ent = files.get(key)
        if ent is None:
            if f"dsh:{sid}" in ignored:
                continue
            if mtime < since:
                continue
            ent = _new_entry(sid, p, "dsh")
            files[key] = ent
            changed = True
        off = int(ent.get("offset") or 0)
        if len(raw) < off:
            ent.update({"assistant": [], "files": [], "pending": {}, "incomplete": [],
                        "terminal": None, "eval_key": "", "last_user": "", "title": "",
                        "cwd": "", "last_ts": 0})
            off = 0
        chunk = raw[off:]
        cut = chunk.rfind(b"\n")
        if cut < 0:
            continue
        chunk = chunk[:cut + 1]
        ent["offset"] = off + len(chunk)
        _ingest(ent, _dsh_map(chunk.decode("utf-8", "ignore")), since, allow_auto)
        ent["last_ts"] = max(int(ent.get("last_ts") or 0), int(mtime))
        changed = True
    if not st.setdefault("history_done_sources", {}).get("dsh"):
        hist = st.setdefault("history", [])
        have = {h.get("session_id") for h in hist}
        infos = []
        for p in found:
            try:
                infos.append((os.path.getmtime(p), p))
            except OSError:
                continue
        infos.sort(reverse=True)
        for _, p in infos[:HISTORY_LIMIT * 3]:
            try:
                with open(p, "rb") as f:
                    raw = _pyzstd.decompress(f.read())
            except Exception:
                continue
            m = _dsh_meta(raw, p)
            if not m["stop"] or os.path.getmtime(p) * 1000 >= since or m["session_id"] in have:
                continue
            if f"dsh:{m['session_id']}" in ignored:
                continue
            hist.append({**m, "agent": "dsh"})
        st["history_done_sources"]["dsh"] = True
        changed = True
    return changed


def _write_excerpt(ent, reason, meta):
    os.makedirs(hub.EXPORT_DIR, exist_ok=True)
    sid = ent["session_id"]
    agent = ent.get("agent") or AGENT
    short = sid[8:16] if sid.startswith("session-") else sid[:8]
    path = os.path.join(hub.EXPORT_DIR, f"session-{agent}-{short}.md")
    lines = [
        f"# 会话摘录 · {ent.get('title') or short}",
        "",
        f"- 来源：{agent}",
        f"- 会话：{sid}",
        f"- 项目：{ent.get('cwd') or '-'}",
        f"- 中断原因：{reason}（{REASON_LABELS.get(reason, reason)}）",
        f"- 中断时间：{_fmt((ent.get('terminal') or {}).get('ts') or ent.get('last_ts'))}",
        f"- 导出时间：{_fmt(_now())}",
        "",
        "## 最后一条用户请求",
        "",
        ent.get("last_user") or "（无）",
        "",
        "## 最近助手输出",
        "",
    ]
    for a in ent.get("assistant") or []:
        lines += [a, ""]
    if not ent.get("assistant"):
        lines += ["（无）", ""]
    if ent.get("files"):
        lines += ["## 改动文件", ""] + [f"- {x}" for x in ent["files"]] + [""]
    if ent.get("pending"):
        lines += ["## 未返回结果的工具调用", ""] + [f"- {v}" for v in ent["pending"].values()] + [""]
    lines += ["## 会话元数据", "", "```json", json.dumps(meta, ensure_ascii=False, indent=1), "```", ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def _export(ent, actor="watcher", write_md=True):
    sid = ent["session_id"]
    agent = ent.get("agent") or AGENT
    term = ent.get("terminal") or {}
    reason = ent.get("reason") or term.get("code") or term.get("stop") or "interrupted"
    if not ent.get("cwd"):
        ent["cwd"] = _find_cwd(ent.get("file") or "")
    project = ent.get("cwd") or ""
    title = ent.get("title") or ""
    goal = _one_line(ent.get("last_user") or "") or title or "（会话未捕获到用户目标）"
    done = "\n".join(_clip(a, 400) for a in (ent.get("assistant") or [])[-2:]) or "（中断前没有已完成的输出）"
    pend = list(dict.fromkeys((ent.get("pending") or {}).values()))
    inc = list(dict.fromkeys(ent.get("incomplete") or []))
    if pend:
        nxt = "先补齐未返回结果的工具调用：" + "、".join(pend[:5]) + "；再按目标继续"
    elif inc:
        nxt = "检查未完成的工具调用：" + "、".join(inc[:5]) + "；再按目标继续"
    else:
        nxt = "从原会话中断处按目标继续"
    files = "\n".join(ent.get("files") or []) or "-"
    opened = f"原会话（{agent}）{sid[:8]} 于 {_fmt(term.get('ts') or ent.get('last_ts'))} 因 {reason}（{REASON_LABELS.get(reason, reason)}）中断"
    meta = {
        "source": agent,
        "session_id": sid, "session_file": ent.get("file") or "", "title": title,
        "reason": reason, "reason_message": term.get("msg") or "",
        "interrupted_at": term.get("ts") or ent.get("last_ts"),
        "pending_tools": pend, "incomplete_tools": inc,
    }
    try:
        r = hub.handoff_save(project=project or title or sid, goal=goal, done=done, next_steps=nxt,
                             decisions="", files=files, open_questions=opened, agent=agent,
                             source="auto", session_id=sid,
                             session_meta=json.dumps(meta, ensure_ascii=False))
    except Exception as e:
        ent["state"] = "candidate"
        ent["export_error"] = f"{type(e).__name__}: {e}"[:200]
        return None
    ent["handoff_id"] = r.get("handoff_id")
    ent["project_name"] = r.get("project") or ""
    ent["exported_at"] = _now()
    ent["state"] = "exported"
    ent["reason"] = reason
    if write_md:
        try:
            ent["export_path"] = _write_excerpt(ent, reason, meta)
        except OSError as e:
            ent["export_path"] = ""
            ent["export_error"] = f"excerpt: {e}"[:200]
    return ent["handoff_id"]


def _tail_meta(path):
    """Lightweight metadata for history listing: last terminal state, title, cwd."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 256 * 1024))
            data = f.read()
    except OSError:
        return None
    lines = data.split(b"\n")
    stop = code = msg = title = cwd = ""
    ts = 0
    for raw in lines[1:] if size > 256 * 1024 else lines:
        raw = raw.strip()
        if not raw.startswith(b"{"):
            continue
        try:
            d = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            continue
        if d.get("cwd") and not cwd:
            cwd = d["cwd"]
        if d.get("type") == "ai-title" and d.get("aiTitle"):
            title = str(d["aiTitle"])
        if d.get("type") == "acp-terminal-state":
            stop = d.get("stopReason") or ""
            err = d.get("error") or {}
            code = err.get("code") or ""
            msg = err.get("message") or ""
            ts = d.get("timestamp") or ts
        if d.get("timestamp"):
            ts = max(ts, d.get("timestamp") or 0)
    return {"session_id": os.path.splitext(os.path.basename(path))[0], "file": path,
            "title": title, "project": cwd, "stop": stop, "code": code, "msg": msg, "ts": ts}


def _scan_history(st, paths_found):
    infos = []
    for p in paths_found:
        try:
            infos.append((os.path.getmtime(p), p))
        except OSError:
            continue
    infos.sort(reverse=True)
    hist = []
    ignored = _ignored_refs(st)
    for _, p in infos[: HISTORY_LIMIT * 3]:
        m = _tail_meta(p)
        if not m:
            continue
        if f"workbuddy:{m['session_id']}" in ignored:
            continue
        if m["stop"] not in ("error", "cancelled"):
            continue
        m["state"] = "history"
        m["reason"] = m["code"] or m["stop"]
        m["agent"] = "workbuddy"
        m["handoff_id"] = None
        hist.append(m)
        if len(hist) >= HISTORY_LIMIT:
            break
    st["history"] = hist
    st["history_done"] = True


def _wb_paths():
    found = []
    try:
        for proj in os.scandir(WB_ROOT):
            if not proj.is_dir():
                continue
            try:
                for e in os.scandir(proj.path):
                    if e.is_file() and e.name.endswith(".jsonl") and not e.name.endswith(".rollback.ndjson"):
                        found.append(e.path)
            except OSError:
                continue
    except OSError:
        return []
    return found


def _scan_wb(st, found, since, allow_auto):
    changed = False
    files = st["files"]
    ignored = _ignored_refs(st)
    for p in found:
        key = os.path.normcase(os.path.abspath(p))
        ent = files.get(key)
        try:
            stt = os.stat(p)
        except OSError:
            continue
        mtime = stt.st_mtime * 1000
        if ent is None:
            sid = os.path.splitext(os.path.basename(p))[0]
            if f"workbuddy:{sid}" in ignored:
                continue
            if mtime < since:
                continue
            ent = _new_entry(sid, p, "workbuddy")
            files[key] = ent
            _parse_file(ent, since, allow_auto)
            changed = True
        else:
            if stt.st_size < int(ent.get("offset") or 0):
                ent["offset"] = 0
                ent["terminal"] = None
            if stt.st_size > int(ent.get("offset") or 0):
                recs, off = _read_from(p, int(ent.get("offset") or 0))
                ent["offset"] = off
                _ingest(ent, recs, since, allow_auto)
                changed = True
    return changed


def scan(allow_auto=False):
    """One polling pass over all configured session sources."""
    with _LOCK:
        st = _load_state()
        since = int(st.get("since") or 0)
        changed = False
        wb_found = _wb_paths()
        if wb_found:
            if not st.get("history_done"):
                _scan_history(st, wb_found)
                _save_state()
            changed |= _scan_wb(st, wb_found, since, allow_auto)
        if os.path.exists(OC_DB):
            changed |= _scan_oc(st, since, allow_auto)
        if os.path.isdir(CL_ROOT):
            changed |= _scan_cl(st, since, allow_auto)
        if os.path.isdir(QUARK_ROOT):
            changed |= _scan_quark(st, since, allow_auto)
        if os.path.isdir(DOUBAO_ROOT):
            changed |= _scan_doubao(st, since, allow_auto)
        changed |= _scan_dsh(st, since, allow_auto)
        now_ms = _now()
        for ent in st["files"].values():
            if ent.get("state") == "running" and not ent.get("terminal") and ent.get("last_ts") \
                    and now_ms - ent["last_ts"] > STALL_MS:
                ent["state"] = "candidate"
                ent["reason"] = "stalled"
                changed = True
        if changed:
            _save_state()
        return list_sessions()


def _public_live(ent):
    t = ent.get("terminal") or {}
    agent = ent.get("agent") or AGENT
    return {
        "session_id": f"{agent}:{ent.get('session_id') or ''}", "agent": agent, "history": False,
        "title": ent.get("title") or "", "project": ent.get("cwd") or "",
        "last_ts": ent.get("last_ts") or 0,
        "state": ent.get("state") or "running", "reason": ent.get("reason") or "",
        "reason_label": REASON_LABELS.get(ent.get("reason") or "", ent.get("reason") or ""),
        "handoff_id": ent.get("handoff_id"), "exported_at": ent.get("exported_at"),
        "export_path": ent.get("export_path") or "", "export_error": ent.get("export_error") or "",
        "terminal_ts": t.get("ts") or 0,
    }


def _public_history(h):
    agent = h.get("agent") or AGENT
    return {
        "session_id": f"{agent}:{h.get('session_id') or ''}", "agent": agent, "history": True,
        "title": h.get("title") or "", "project": h.get("project") or "",
        "last_ts": h.get("ts") or 0,
        "state": "exported" if h.get("handoff_id") else "history",
        "reason": h.get("reason") or "",
        "reason_label": REASON_LABELS.get(h.get("reason") or "", h.get("reason") or ""),
        "handoff_id": h.get("handoff_id"), "exported_at": h.get("exported_at"),
        "export_path": h.get("export_path") or "", "export_error": "",
        "terminal_ts": h.get("ts") or 0,
    }


def list_sessions():
    with _LOCK:
        st = _load_state()
        items, seen = [], set()
        for ent in st["files"].values():
            sid = ent.get("session_id")
            if not sid:
                continue
            seen.add(sid)
            items.append(_public_live(ent))
        for h in st.get("history") or []:
            sid = h.get("session_id")
            if not sid or sid in seen:
                continue
            items.append(_public_history(h))
        items.sort(key=lambda x: x.get("last_ts") or 0, reverse=True)
        return {"sessions": items[:300]}


_DELETE_AGENTS = ("workbuddy", "opencode", "claude", "quark", "doubao", "dsh")


def _split_ref(session_id):
    agent, sep, sid = str(session_id or "").partition(":")
    if not sep or agent not in _DELETE_AGENTS:
        return AGENT, str(session_id or "")
    return agent, sid


def _inside(path, root):
    try:
        base = os.path.normcase(os.path.abspath(root))
        target = os.path.normcase(os.path.abspath(path))
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _remove_path(path, root):
    """Permanently remove a session file/dir inside the agent's own root."""
    if not path:
        return {"removed": False, "missing": True, "path": ""}
    if not os.path.exists(path):
        return {"removed": False, "missing": True, "path": path}
    if not _inside(path, root):
        raise RuntimeError("拒绝删除来源目录之外的文件")
    if os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
    return {"removed": True, "missing": False, "path": path}


def _delete_opencode_session(sid):
    """Delete an OpenCode session and its messages/parts from opencode.db."""
    if not os.path.exists(OC_DB):
        return {"removed": False, "missing": True, "rows": 0}
    con = _oc_connect(ro=False)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("BEGIN IMMEDIATE")
        ids = [sid]
        try:
            ids += [r[0] for r in con.execute("SELECT id FROM session_v2 WHERE parent_id=?", (sid,)).fetchall()]
        except sqlite3.Error:
            pass
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        q = ",".join("?" * len(ids))
        removed = 0
        for t in tables:
            if t == "session_v2":
                continue
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
            for col in [c for c in ("session_id", "child_session_id") if c in cols]:
                cur = con.execute(f'DELETE FROM "{t}" WHERE "{col}" IN ({q})', ids)
                removed += max(0, cur.rowcount or 0)
        cur = con.execute(f"DELETE FROM session_v2 WHERE id IN ({q})", ids)
        removed += max(0, cur.rowcount or 0)
        con.commit()
        return {"removed": removed > 0, "missing": removed == 0, "rows": removed}
    except sqlite3.OperationalError as e:
        try:
            con.rollback()
        except Exception:
            pass
        raise RuntimeError(f"OpenCode 数据库删除失败（可能正被占用）：{e}")
    finally:
        con.close()


def _delete_source(agent, item):
    """Permanently delete one session's underlying record in its agent's storage."""
    if agent == "opencode":
        return _delete_opencode_session(item.get("session_id") or "")
    path = item.get("file") or ""
    if agent == "workbuddy":
        return _remove_path(path, WB_ROOT)
    if agent == "claude":
        return _remove_path(path, CL_ROOT)
    if agent == "quark":
        session_dir = os.path.dirname(path) if path else ""
        if session_dir and os.path.basename(path) != "thread-events.jsonl":
            raise RuntimeError("无法识别夸克会话目录")
        return _remove_path(session_dir, QUARK_ROOT)
    if agent == "doubao":
        if not path:
            return {"removed": False, "missing": True, "path": ""}
        norm = path.replace("\\", "/")
        if not norm.endswith("/system/trajectory.jsonl"):
            raise RuntimeError("无法识别豆包会话目录")
        # .../.sessions/<conv>/agents/<agent>/system/trajectory.jsonl -> remove the agent dir
        agent_dir = os.path.dirname(os.path.dirname(path))
        return _remove_path(agent_dir, DOUBAO_ROOT)
    if agent == "dsh":
        session_dir = os.path.dirname(path) if path else ""
        if not session_dir or os.path.basename(path) != "session.v4.jsonl.zstd":
            raise RuntimeError("无法识别 dsh 会话目录")
        return _remove_path(session_dir, DSH_ROOT)
    raise RuntimeError(f"不支持的会话来源：{agent}")


def delete_sessions(session_ids, mode="origin"):
    """Delete the selected sessions from Memory-Hub, optionally including source records.

    mode="local"  : only remove them from Memory-Hub (watcher state + ignore list) so they
                    stop showing up and are not re-scanned; the agents' own records stay.
    mode="origin" : also permanently delete the agents' own session records (default).
    File-based agents (WorkBuddy / Claude / Quark / Doubao / dsh): delete the session file or
    session directory. OpenCode: delete the session rows from opencode.db.
    """
    mode = str(mode or "origin").strip().lower()
    if mode not in ("local", "origin"):
        raise ValueError("mode 仅支持 local 或 origin")
    refs = [str(x) for x in (session_ids or []) if str(x).strip()]
    if not refs:
        raise ValueError("session_ids is required")
    with _LOCK:
        st = _load_state()
        results, failed = [], []
        changed = False
        for ref in dict.fromkeys(refs):
            agent, sid = _split_ref(ref)
            live_key, live = None, None
            for key, ent in st["files"].items():
                if ent.get("session_id") == sid and (ent.get("agent") or AGENT) == agent:
                    live_key, live = key, ent
                    break
            hist = None
            for h in st.get("history") or []:
                if h.get("session_id") == sid and (h.get("agent") or AGENT) == agent:
                    hist = h
                    break
            if live is None and hist is None:
                item = {"session_id": ref, "ok": False, "error": "会话不存在"}
                results.append(item)
                failed.append(item)
                continue
            if mode == "origin":
                try:
                    info = _delete_source(agent, live if live is not None else hist)
                except Exception as e:
                    item = {"session_id": ref, "ok": False, "error": str(e)}
                    results.append(item)
                    failed.append(item)
                    continue
            else:
                info = {"removed": False, "local_only": True}
            if live_key is not None:
                st["files"].pop(live_key, None)
                changed = True
            if hist is not None:
                try:
                    st["history"].remove(hist)
                except ValueError:
                    pass
                changed = True
            # 记进忽略名单：仅删软件内记录后，下次扫描不会把会话又收回来
            ref_canon = f"{agent}:{sid}"
            ignored = st.setdefault("ignored", [])
            if ref_canon not in ignored:
                ignored.append(ref_canon)
                changed = True
            results.append({"session_id": ref, "ok": True, **info})
        if changed:
            _save_state()
        return {"deleted": sum(1 for r in results if r.get("ok")), "failed": failed, "results": results}


def _find(session_id):
    agent, _, sid = session_id.partition(":")
    if not sid:
        agent, sid = "workbuddy", session_id
    if agent not in ("workbuddy", "opencode", "claude", "quark", "doubao", "dsh"):
        agent, sid = "workbuddy", session_id
    st = _load_state()
    for ent in st["files"].values():
        if ent.get("session_id") == sid and (ent.get("agent") or AGENT) == agent:
            return "live", ent
    for h in st.get("history") or []:
        if h.get("session_id") == sid and (h.get("agent") or AGENT) == agent:
            return "history", h
    raise ValueError(f"session not found: {session_id}")


def _export_history(agent, item, write_md=True):
    """Build a full accumulator for a history item and export it (manual only)."""
    sid = item["session_id"]
    ent = _new_entry(sid, item.get("file") or "", agent)
    ent["cwd"] = item.get("project") or ""
    ent["title"] = item.get("title") or ""
    if agent == "opencode":
        con = _oc_connect()
        try:
            _oc_ingest(con, ent, since=0, allow_auto=False)
        finally:
            con.close()
    elif agent == "claude":
        recs, _ = _read_from(item["file"], 0)
        for d in recs:
            _fold_cl(ent, d)
        _cl_settle(ent, since=0, allow_auto=False)
    elif agent == "quark":
        recs, _ = _read_from(item["file"], 0)
        for d in recs:
            _fold_quark(ent, d)
        _quark_settle(ent, since=0, allow_auto=False)
    elif agent == "doubao":
        recs, _ = _read_from(item["file"], 0)
        for d in recs:
            _fold_doubao(ent, d)
        if not ent.get("last_user"):
            goal = _doubao_assignment(item["file"])
            if goal:
                ent["last_user"] = goal
                ent["title"] = item.get("title") or _doubao_title(goal)
        ent["last_ts"] = item.get("ts") or _now()
        _doubao_settle(ent, since=0, allow_auto=False)
    elif agent == "dsh":
        if not _pyzstd:
            raise RuntimeError("缺少 pyzstd，无法解析 dsh 会话")
        try:
            with open(item["file"], "rb") as f:
                raw = _pyzstd.decompress(f.read())
        except OSError as e:
            raise RuntimeError(f"读取 dsh 会话失败：{e}")
        _ingest(ent, _dsh_map(raw.decode("utf-8", "ignore")), since=0, allow_auto=False)
    else:
        _parse_file(ent, since=0, allow_auto=False)
        ent["cwd"] = item.get("project") or ent.get("cwd")
        ent["title"] = item.get("title") or ent.get("title")
    ent["cwd"] = item.get("project") or ent.get("cwd") or ent.get("cwd")
    if not ent.get("terminal"):
        ent["terminal"] = {"key": f"history:{item.get('ts')}:{item.get('reason')}",
                           "stop": item.get("stop") or "error", "code": item.get("reason") or "interrupted",
                           "msg": item.get("msg") or "", "ts": item.get("ts") or _now()}
    ent["reason"] = item.get("reason") or "interrupted"
    hid = _export(ent, write_md=write_md)
    if not hid:
        raise RuntimeError(ent.get("export_error") or "export failed")
    return ent


def export_session(session_id, write_md=True):
    """Export a listed/candidate session into an auto handoff card text.

    write_md=False skips writing the session excerpt .md (panel copy-to-clipboard path).
    """
    with _LOCK:
        st = _load_state()
        kind, item = _find(session_id)
        if kind == "live":
            if item.get("handoff_id"):
                return {"ok": True, "handoff_id": item["handoff_id"], "existing": True,
                        "project": item.get("project_name") or item.get("cwd") or "",
                        "path": item.get("export_path") or hub.EXPORT_DIR}
            if not item.get("terminal"):
                item["terminal"] = {"key": f"manual:{_now()}", "stop": "manual", "code": "manual",
                                    "msg": "手动导出", "ts": item.get("last_ts") or _now()}
            item["reason"] = item.get("reason") or (item.get("terminal") or {}).get("code") or "manual"
            hid = _export(item, write_md=write_md)
            _save_state()
            if not hid:
                raise RuntimeError(item.get("export_error") or "export failed")
            return {"ok": True, "handoff_id": hid, "project": item.get("project_name") or item.get("cwd") or "",
                    "path": item.get("export_path") or hub.EXPORT_DIR}
        if item.get("handoff_id"):
            return {"ok": True, "handoff_id": item["handoff_id"], "existing": True,
                    "project": item.get("project") or "",
                    "path": item.get("export_path") or hub.EXPORT_DIR}
        agent = item.get("agent") or AGENT
        ent = _export_history(agent, item, write_md=write_md)
        hid = ent["handoff_id"]
        item["handoff_id"] = hid
        item["exported_at"] = ent.get("exported_at")
        item["export_path"] = ent.get("export_path") or ""
        _save_state()
        return {"ok": True, "handoff_id": hid,
                "project": ent.get("project_name") or ent.get("cwd") or "",
                "path": item["export_path"] or hub.EXPORT_DIR}


_JSON_RE = re.compile(r"\{.*\}", re.S)


def refine(handoff_id, spec=None):
    """Optionally condense a card with the configured LLM (manual panel action)."""
    h = hub.handoff_get(handoff_id)
    prompt = (
        "下面是另一个 Agent 因中断留下的交接卡与线索，请整理成更清晰的六段交接卡。\n"
        "只输出合法 JSON，字段固定为 goal / done / next_steps / decisions / files / open_questions，"
        "值为字符串；不要编造未出现的事实，信息不足的字段留空字符串。\n\n"
        f"已有交接卡：\n目标：{h['goal']}\n已完成：{h['done']}\n下一步：{h['next_steps']}\n"
        f"决策：{h['decisions']}\n文件：{h['files']}\n未决：{h['open_questions']}\n\n"
        f"会话元数据：{h.get('session_meta') or '（无）'}"
    )
    reply = llm.chat(prompt, system="你是任务交接整理助手，只输出合法 JSON。", spec=spec, timeout=90, max_tokens=2048)
    m = _JSON_RE.search(reply or "")
    if not m:
        raise RuntimeError("model did not return JSON")
    obj = json.loads(m.group(0))
    fields = {}
    for k in ("goal", "done", "next_steps", "decisions", "files", "open_questions"):
        v = str(obj.get(k) or "").strip()
        if v:
            fields[k] = v
    if not fields:
        raise RuntimeError("model returned empty fields")
    hub.handoff_update_fields(handoff_id, fields, actor="panel-ai", note=f"AI 完善自动交接卡 #{handoff_id}")
    return {"ok": True, "handoff_id": handoff_id, "fields": fields}
