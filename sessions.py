"""Read finished conversations and existing memory files for memory distillation.

Sessions come from the same six agent stores the watcher tracks (read-only):
WorkBuddy / Claude / OpenCode / 夸克 / 豆包 / DeepSeek Harness. Existing memory files are the
markdown files the agents already maintain (WorkBuddy user profile memory, per-workspace
.workbuddy/memory/*.md, Claude CLAUDE.md / memory, OpenCode AGENTS.md / memory).

collect_sessions() / collect_memory_sources() return ready-to-distill documents with a
content digest so repeated runs only re-read sources that changed.
"""
import glob
import hashlib
import json
import os
import re
import time

import paths  # noqa: E402
import watcher as W  # noqa: E402

QUIET_MINUTES = 30
MAX_DOC_CHARS = 16000
SESSION_MAX_CHARS = 24000


def _sha(text):
    return hashlib.sha1(str(text or "").encode("utf-8", "ignore")).hexdigest()[:16]


def _norm_key(path):
    return os.path.normcase(os.path.abspath(path)).replace("\\", "/")


def _iso_ms(v):
    if isinstance(v, (int, float)):
        return int(v)
    return W._iso_ms(v) if v else 0


def _mtime_ms(path):
    try:
        return int(os.stat(path).st_mtime * 1000)
    except OSError:
        return 0


# --------------------------------------------------------------------------- transcript

def _finalize(agent, sid, project, title, last_ts, pairs, extra=None):
    clean_pairs = []
    prev = None
    for role, text in pairs:
        t = (text or "").strip()
        if not t:
            continue
        if role not in ("user", "assistant"):
            continue
        # skip adjacent duplicate assistant chunks (streaming re-emits the same turn)
        if clean_pairs and clean_pairs[-1][0] == role and clean_pairs[-1][1] == t:
            continue
        clean_pairs.append((role, t))
    lines, user_chunks, turns = [], [], 0
    for role, t in clean_pairs:
        if role == "user":
            turns += 1
            user_chunks.append(t)
            lines.append("User: " + t[:4000])
        else:
            lines.append("Assistant: " + t[:1200])
    text = "\n\n".join(lines)
    if len(text) > SESSION_MAX_CHARS:
        text = text[:8000] + "\n\n[…]\n\n" + text[-16000:]
    user_text = "\n".join(user_chunks)
    if not text.strip():
        return None
    project = (project or "").strip()
    title = (title or "").strip() or (next((u for u in user_chunks if u), "")[:60] or sid[:8])
    doc = {
        "key": f"{agent}:{sid}", "kind": "session", "agent": agent, "ref": sid,
        "project": project, "title": title, "last_ts": int(last_ts or 0),
        "text": text, "user_text": user_text, "turns": turns, "count": len(clean_pairs),
        "digest": _sha(f"{len(clean_pairs)}|{last_ts}|{text}"),
    }
    if extra:
        doc.update(extra)
    return doc


def _parse_wb(path):
    recs, _ = W._read_from(path, 0)
    pairs, title, cwd, last = [], "", "", 0
    for d in recs:
        t = d.get("type")
        ts = _iso_ms(d.get("timestamp"))
        if ts > last:
            last = ts
        if d.get("cwd") and not cwd:
            cwd = d["cwd"]
        if t == "ai-title":
            if d.get("aiTitle"):
                title = str(d["aiTitle"])[:120]
        elif t == "message":
            role = d.get("role")
            if role == "user":
                if (d.get("providerData") or {}).get("isMeta"):
                    continue
                txt = W._msg_text(d, "user")
                if txt:
                    pairs.append(("user", W._clean(txt)))
            elif role == "assistant":
                if d.get("status") not in (None, "completed"):
                    continue
                txt = W._msg_text(d, "assistant")
                if txt and not re.match(r"^\s*(429|5\d\d)\b", txt):
                    pairs.append(("assistant", txt))
    sid = os.path.splitext(os.path.basename(path))[0]
    return _finalize("workbuddy", sid, cwd, title, last or _mtime_ms(path), pairs)


def _parse_cl(path):
    recs, _ = W._read_from(path, 0)
    pairs, title, cwd, last = [], "", "", 0
    for d in recs:
        if d.get("isSidechain"):
            continue
        t = d.get("type")
        ts = _iso_ms(d.get("timestamp"))
        if ts > last:
            last = ts
        if d.get("cwd") and not cwd:
            cwd = d["cwd"]
        if t == "custom-title":
            if d.get("customTitle"):
                title = str(d["customTitle"])[:120]
        elif t == "user":
            if d.get("isMeta"):
                continue
            for c in W._cl_items(d.get("message")):
                if c.get("type") == "text":
                    txt = c.get("text") or ""
                    if "[Request interrupted by user]" in txt:
                        continue
                    clean = W._clean(txt)
                    if clean.strip():
                        pairs.append(("user", clean))
        elif t == "assistant":
            m = d.get("message") or {}
            if d.get("isApiErrorMessage") or m.get("model") == "<synthetic>":
                continue
            for c in W._cl_items(m):
                if c.get("type") == "text" and (c.get("text") or "").strip():
                    pairs.append(("assistant", c["text"]))
    sid = os.path.splitext(os.path.basename(path))[0]
    return _finalize("claude", sid, cwd, title, last or _mtime_ms(path), pairs)


def _parse_oc(con, row):
    sid = row["id"]
    pairs = []
    try:
        msgs = con.execute(
            "SELECT id, type, data FROM session_message WHERE session_id=? ORDER BY time_created, seq, id",
            (sid,),
        ).fetchall()
        parts = con.execute(
            "SELECT message_id, ordinal, type, data FROM session_part WHERE session_id=? ORDER BY message_id, ordinal",
            (sid,),
        ).fetchall()
    except Exception:
        return None
    by_msg = {}
    for p in parts:
        if p["type"] != "text":
            continue
        try:
            pd = json.loads(p["data"])
        except Exception:
            continue
        txt = str(pd.get("text") or "").strip()
        if txt:
            by_msg.setdefault(p["message_id"], []).append(txt)
    for m in msgs:
        try:
            d = json.loads(m["data"])
        except Exception:
            continue
        if m["type"] == "user":
            txt = str(d.get("text") or "").strip()
            if txt:
                pairs.append(("user", W._clean(txt)))
        elif m["type"] == "assistant":
            for txt in by_msg.get(m["id"], []):
                pairs.append(("assistant", txt))
    last = _iso_ms(row["time_updated"]) or _mtime_ms(W.OC_DB)
    return _finalize("opencode", sid, row["directory"] or "", row["title"] or "", last, pairs)


def _parse_quark(path):
    recs, _ = W._read_from(path, 0)
    pairs, title, cwd, last = [], "", "", 0
    for d in recs:
        t = d.get("type")
        ts = _iso_ms(d.get("timestamp"))
        if ts > last:
            last = ts
        p = d.get("payload") or {}
        if t == "session_meta":
            sess = p.get("session") or {}
            if sess.get("title") and not title:
                title = str(sess["title"])[:120]
            if sess.get("cwd") and not cwd:
                cwd = str(sess["cwd"])
            continue
        if t != "canonical_item":
            continue
        it = p.get("item") or {}
        kind = it.get("kind")
        if kind == "user-input":
            txt = W._clean(W._quark_text(it.get("input")))
            if txt.strip():
                pairs.append(("user", txt))
        elif kind == "message" and it.get("role") == "assistant":
            txt = (it.get("text") or "").strip()
            if txt:
                pairs.append(("assistant", txt))
    sid = os.path.basename(os.path.dirname(path))
    return _finalize("quark", sid, cwd, title, last or _mtime_ms(path), pairs)


def _parse_doubao(path):
    recs, _ = W._read_from(path, 0)
    pairs = []
    for d in recs:
        role = d.get("role")
        if role == "user":
            txt = W._msg_text(d, "user")
            if txt:
                pairs.append(("user", W._clean(txt)))
        elif role == "assistant":
            txt = W._msg_text(d, "assistant")
            if txt:
                pairs.append(("assistant", txt))
    return _finalize("doubao", W._doubao_sid(path), "", "", _mtime_ms(path), pairs)


def _parse_dsh(path):
    if not getattr(W, "_pyzstd", None):
        return None
    try:
        with open(path, "rb") as f:
            raw = W._pyzstd.decompress(f.read())
    except Exception:
        return None
    recs = W._dsh_map(raw.decode("utf-8", "ignore"))
    pairs, title, cwd, last = [], "", "", 0
    for d in recs:
        t = d.get("type")
        ts = _iso_ms(d.get("timestamp"))
        if ts > last:
            last = ts
        if t == "session" and d.get("cwd") and not cwd:
            cwd = d["cwd"]
        elif t == "ai-title" and d.get("aiTitle"):
            title = str(d["aiTitle"])[:120]
        elif t == "message":
            role = d.get("role")
            txt = W._msg_text(d, role)
            if role == "user":
                txt = W._clean(txt)
            if txt and (role == "user" or not re.match(r"^\s*(429|5\d\d)\b", txt)):
                pairs.append((role, txt))
    sid = os.path.basename(os.path.dirname(path))
    return _finalize("dsh", sid, cwd, title, last or _mtime_ms(path), pairs)


# --------------------------------------------------------------------------- discovery

def _iter_source_paths():
    """Yield (agent, kind, path_or_row) candidates across all six stores."""
    try:
        for p in W._wb_paths():
            yield "workbuddy", p
    except Exception:
        pass
    if os.path.isdir(W.CL_ROOT):
        for p in glob.glob(os.path.join(W.CL_ROOT, "*", "*.jsonl")):
            yield "claude", p
    try:
        for p in W._quark_paths():
            yield "quark", p
    except Exception:
        pass
    try:
        for p in W._doubao_paths():
            yield "doubao", p
    except Exception:
        pass
    try:
        for p in W._dsh_paths():
            yield "dsh", p
    except Exception:
        pass


def collect_sessions(days=7, quiet_minutes=QUIET_MINUTES, limit=None, now_ms=None):
    """Parse finished sessions updated within `days` (0 = all history).

    A session counts as finished when its last activity is older than `quiet_minutes`.
    Returns documents sorted oldest-first (so a capped run handles the earliest backlog first).
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    quiet_before = now_ms - int(quiet_minutes or 0) * 60 * 1000
    since = now_ms - int(days) * 86400 * 1000 if days and int(days) > 0 else 0
    docs = []

    def _recent(path):
        return _mtime_ms(path) >= since if since else True

    for agent, path in _iter_source_paths():
        if not _recent(path):
            continue
        try:
            if agent == "workbuddy":
                doc = _parse_wb(path)
            elif agent == "claude":
                doc = _parse_cl(path)
            elif agent == "quark":
                doc = _parse_quark(path)
            elif agent == "doubao":
                doc = _parse_doubao(path)
            elif agent == "dsh":
                doc = _parse_dsh(path)
            else:
                doc = None
        except Exception:
            continue
        if doc and doc["last_ts"] and doc["last_ts"] <= quiet_before:
            docs.append(doc)

    # OpenCode lives in one sqlite database
    if os.path.exists(W.OC_DB):
        try:
            con = W._oc_connect()
        except Exception:
            con = None
        if con is not None:
            try:
                sql = ("SELECT id, title, directory, time_updated FROM session_v2 "
                       "WHERE parent_id IS NULL")
                params = []
                if since:
                    sql += " AND time_updated >= ?"
                    params.append(since)
                sql += " ORDER BY time_updated"
                for row in con.execute(sql, params).fetchall():
                    try:
                        doc = _parse_oc(con, row)
                    except Exception:
                        doc = None
                    if doc and doc["last_ts"] and doc["last_ts"] <= quiet_before:
                        docs.append(doc)
            except Exception:
                pass
            finally:
                con.close()

    docs = [d for d in docs if d.get("turns", 0) >= 1]
    docs.sort(key=lambda d: (d.get("last_ts") or 0, d["key"]))
    return docs[:limit] if limit else docs


# --------------------------------------------------------------------------- memory files

def _read_text(path, cap=MAX_DOC_CHARS):
    try:
        if os.path.getsize(path) > 400 * 1024:
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            s = f.read()
    except OSError:
        return ""
    s = s.strip()
    return s[:cap]


def _memory_block(text):
    """Extract the human-readable part of a WorkBuddy *_memory.md (skip the RAW_JSON trailer)."""
    m = re.search(r"##\s*Memory Block\s*\n(.*?)(?:\n---|\n<!--\s*RAW_JSON_START|\Z)", text, re.S)
    body = (m.group(1) if m else text).strip()
    return body


def _wb_home_memory_dir():
    return os.path.join(os.path.dirname(os.path.abspath(W.WB_ROOT)), "memory")


def _wb_workspace_dirs():
    seen, out = set(), []
    roots = []
    ws = paths.env_path("WORKBUDDY_WORKSPACES_DIR", default="")
    if ws:
        roots.append(ws)
    else:
        roots.append(os.path.join(os.path.expanduser("~"), "WorkBuddy"))
    roots.append(os.path.dirname(os.path.abspath(paths.BASE)))
    for root in roots:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if not e.is_dir():
                continue
            d = os.path.join(e.path, ".workbuddy", "memory")
            if os.path.isdir(d) and _norm_key(d) not in seen:
                seen.add(_norm_key(d))
                out.append((e.path, d))
    return out


def _doc_from_files(key, agent, project, label, files, cap=MAX_DOC_CHARS, transform=None):
    chunks, used, names = [], 0, []
    for path in files:
        txt = _read_text(path, cap=max(2000, cap - used))
        if transform:
            txt = transform(txt)
        if not txt.strip():
            continue
        head = f"### {os.path.basename(path)}\n{txt.strip()}\n"
        if used + len(head) > cap and chunks:
            break
        chunks.append(head)
        names.append(path)
        used += len(head)
    if not chunks:
        return None
    body = "\n".join(chunks)
    return {
        "key": key, "kind": "file", "agent": agent, "ref": ";".join(names), "project": project or "",
        "title": label, "text": body, "digest": _sha(f"{agent}|{project}|{body}"),
    }


def collect_memory_sources():
    """Existing markdown memory / instruction files grouped into distilling documents."""
    docs = []

    # 1) WorkBuddy user profile memory (global, merge all non-empty blocks into one doc)
    home_mem = _wb_home_memory_dir()
    files = sorted(glob.glob(os.path.join(home_mem, "*_memory.md")))
    files += sorted(glob.glob(os.path.join(home_mem, "platform", "personal", "*_memory.md")))
    doc = _doc_from_files("file:workbuddy:user-memory", "workbuddy", "", "WorkBuddy 用户记忆画像", files,
                          transform=_memory_block)
    if doc:
        docs.append(doc)

    # 2) WorkBuddy per-workspace memory folders (.workbuddy/memory/*.md: MEMORY.md + daily logs)
    for ws_dir, mem_dir in _wb_workspace_dirs():
        files = sorted(glob.glob(os.path.join(mem_dir, "*.md")))
        if not files:
            continue
        # newest first so a capped doc prefers recent memory
        files.sort(key=lambda p: (_mtime_ms(p), os.path.basename(p)), reverse=True)
        doc = _doc_from_files("file:wbmem:" + _norm_key(ws_dir), "workbuddy", ws_dir,
                              f"WorkBuddy 工作区记忆（{os.path.basename(ws_dir)}）", files)
        if doc:
            docs.append(doc)

    # 3) Claude instruction / memory markdown
    home = os.path.expanduser("~")
    claude_files = [os.path.join(home, ".claude", "CLAUDE.md")]
    claude_files += sorted(glob.glob(os.path.join(home, ".claude", "memory", "*.md")))
    claude_files += sorted(glob.glob(os.path.join(home, ".claude", "projects", "*", "memory", "*.md")))
    doc = _doc_from_files("file:claude:instructions", "claude", "", "Claude 指令与记忆文件", claude_files)
    if doc:
        docs.append(doc)

    # 4) OpenCode instruction / memory markdown
    oc_dir = paths.env_path("OPENCODE_CONFIG_DIR", default=os.path.join(home, ".config", "opencode"))
    oc_files = [os.path.join(oc_dir, "AGENTS.md")]
    oc_files += sorted(glob.glob(os.path.join(oc_dir, "memory", "*.md")))
    doc = _doc_from_files("file:opencode:instructions", "opencode", "", "OpenCode 指令与记忆文件", oc_files)
    if doc:
        docs.append(doc)

    return [d for d in docs if d and len(d["text"].strip()) >= 20]
