"""memory-hub core: SQLite store + merge / audit / handoff logic."""
import difflib
import hashlib
import json
import os
import re
import sqlite3
import time

from pathlib import Path

from paths import BASE, config_home, env_path  # noqa: E402

DATA_DIR = os.path.join(BASE, "data")
DB_PATH = os.path.join(DATA_DIR, "hub.db")

HIGH = 0.82   # auto-merge (duplicate)
MID = 0.55    # topic grouping / pending merge

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT UNIQUE,
  name TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS topics (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL,
  name TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  project_id INTEGER,
  status TEXT NOT NULL DEFAULT 'active',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  topic_id INTEGER NOT NULL,
  content TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',
  why TEXT NOT NULL DEFAULT '',
  source_agent TEXT NOT NULL DEFAULT '',
  source_session TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  archived_why TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'auto',
  topic_id INTEGER,
  item_id INTEGER,
  detail TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_merges (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  new_item_id INTEGER NOT NULL,
  target_item_id INTEGER NOT NULL,
  target_topic_id INTEGER NOT NULL,
  similarity REAL NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  created_at INTEGER NOT NULL,
  resolved_at INTEGER
);
CREATE TABLE IF NOT EXISTS handoffs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER,
  project_name TEXT NOT NULL DEFAULT '',
  agent_from TEXT NOT NULL DEFAULT '',
  goal TEXT NOT NULL DEFAULT '',
  done TEXT NOT NULL DEFAULT '',
  next_steps TEXT NOT NULL DEFAULT '',
  decisions TEXT NOT NULL DEFAULT '',
  files TEXT NOT NULL DEFAULT '',
  open_questions TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open',
  source TEXT NOT NULL DEFAULT 'manual',
  session_id TEXT NOT NULL DEFAULT '',
  session_meta TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  closed_at INTEGER
);
CREATE TABLE IF NOT EXISTS read_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL,
  query TEXT NOT NULL DEFAULT '',
  project TEXT NOT NULL DEFAULT '',
  returned TEXT NOT NULL DEFAULT '',
  returned_text TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tidy_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL,
  actor TEXT NOT NULL DEFAULT '',
  merged INTEGER NOT NULL DEFAULT 0,
  grouped INTEGER NOT NULL DEFAULT 0,
  topics INTEGER NOT NULL DEFAULT 0,
  pending INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  dream_merged INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  distilled INTEGER NOT NULL DEFAULT 0,
  distilled_sources INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS distill_sources (
  key TEXT PRIMARY KEY,
  kind TEXT NOT NULL DEFAULT 'session',
  agent TEXT NOT NULL DEFAULT '',
  ref TEXT NOT NULL DEFAULT '',
  project TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  added INTEGER NOT NULL DEFAULT 0,
  duplicates INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '',
  distilled_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tidy_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  action TEXT NOT NULL,
  new_item_id INTEGER,
  item_ids TEXT NOT NULL DEFAULT '[]',
  from_json TEXT NOT NULL DEFAULT '[]',
  text TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  why TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL,
  undone INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_items_topic ON items(topic_id, status);
CREATE INDEX IF NOT EXISTS idx_tidy_changes_at ON tidy_changes(at DESC);
CREATE INDEX IF NOT EXISTS idx_events_at ON events(at DESC);
CREATE INDEX IF NOT EXISTS idx_reads_at ON read_events(at DESC);
CREATE INDEX IF NOT EXISTS idx_tidy_runs_at ON tidy_runs(at DESC);
CREATE INDEX IF NOT EXISTS idx_handoffs_proj ON handoffs(project_id, status);
"""

HANDOFF_EXTRA_COLS = (
    ("source", "TEXT NOT NULL DEFAULT 'manual'"),
    ("session_id", "TEXT NOT NULL DEFAULT ''"),
    ("session_meta", "TEXT NOT NULL DEFAULT ''"),
)
EXPORT_DIR = os.path.join(BASE, "exports")


def now():
    return int(time.time() * 1000)


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _fts_available(con):
    try:
        con.execute("SELECT rowid FROM items_fts LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = connect()
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(handoffs)")}
    for name, decl in HANDOFF_EXTRA_COLS:
        if name not in cols:
            con.execute(f"ALTER TABLE handoffs ADD COLUMN {name} {decl}")
    rcols = {r[1] for r in con.execute("PRAGMA table_info(read_events)")}
    if "returned_text" not in rcols:
        con.execute("ALTER TABLE read_events ADD COLUMN returned_text TEXT NOT NULL DEFAULT ''")
    icols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    if "archived_why" not in icols:
        con.execute("ALTER TABLE items ADD COLUMN archived_why TEXT NOT NULL DEFAULT ''")
    tcols = {r[1] for r in con.execute("PRAGMA table_info(tidy_runs)")}
    if "dream_merged" not in tcols:
        con.execute("ALTER TABLE tidy_runs ADD COLUMN dream_merged INTEGER NOT NULL DEFAULT 0")
    if "archived" not in tcols:
        con.execute("ALTER TABLE tidy_runs ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
    if "distilled" not in tcols:
        con.execute("ALTER TABLE tidy_runs ADD COLUMN distilled INTEGER NOT NULL DEFAULT 0")
    if "distilled_sources" not in tcols:
        con.execute("ALTER TABLE tidy_runs ADD COLUMN distilled_sources INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS idx_handoffs_sess ON handoffs(session_id)")
    try:
        con.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5("
            "content, content='items', content_rowid='id', tokenize='trigram')"
        )
        con.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
              INSERT INTO items_fts(rowid, content) VALUES (new.id, new.content);
            END;
            CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
              INSERT INTO items_fts(items_fts, rowid, content) VALUES('delete', old.id, old.content);
            END;
            CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE OF content ON items BEGIN
              INSERT INTO items_fts(items_fts, rowid, content) VALUES('delete', old.id, old.content);
              INSERT INTO items_fts(rowid, content) VALUES (new.id, new.content);
            END;
            """
        )
    except sqlite3.OperationalError:
        pass  # FTS5/trigram unavailable: search falls back to Python scoring
    # backfill FTS for rows created before the virtual table existed
    if _fts_available(con):
        n = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        if n:
            con.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
    con.commit()
    con.close()


def norm(s):
    return re.sub(r"[\s，。；：、,.!?！？;:（）()\[\]【】\"'“”‘’《》<>…\-—_~`]+", "", (s or "").lower())


def _grams(s, n=3):
    return {s[i:i + n] for i in range(max(0, len(s) - n + 1))}


def sim(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ga, gb = _grams(a), _grams(b)
    j = (len(ga & gb) / len(ga | gb)) if (ga and gb) else 0.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    return max(j, r * 0.95)


def ensure_project(con, project):
    if not project:
        return None
    path = project.replace("\\", "/").rstrip("/")
    if path.startswith("project:"):
        path = path[len("project:"):]
    if path.startswith("dir:"):
        path = path[len("dir:"):]
    name = path.rstrip("/").split("/")[-1] or path
    row = con.execute("SELECT * FROM projects WHERE lower(path)=lower(?)", (path,)).fetchone()
    if not row and "/" not in path:
        # a bare project name: fall back to the most recent project registered under that name
        row = con.execute(
            "SELECT * FROM projects WHERE lower(name)=lower(?) ORDER BY updated_at DESC LIMIT 1", (name,)
        ).fetchone()
    if row:
        con.execute("UPDATE projects SET updated_at=? WHERE id=?", (now(), row["id"]))
        return row["id"]
    cur = con.execute(
        "INSERT INTO projects (path, name, created_at, updated_at) VALUES (?,?,?,?)",
        (path, name, now(), now()),
    )
    return cur.lastrowid


def _event(con, action, actor="auto", topic_id=None, item_id=None, detail=""):
    con.execute(
        "INSERT INTO events (action, actor, topic_id, item_id, detail, at) VALUES (?,?,?,?,?,?)",
        (action, actor or "auto", topic_id, item_id, detail, now()),
    )


def _log_read(con, agent, tool, query="", project="", returned=None, returned_items=None):
    texts = [str(x).strip() for x in (returned_items or []) if str(x).strip()]
    con.execute(
        "INSERT INTO read_events (agent, tool, query, project, returned, returned_text, at) VALUES (?,?,?,?,?,?,?)",
        (agent or "unknown", tool, query or "", project or "",
         ",".join(str(x) for x in (returned or [])),
         json.dumps(texts, ensure_ascii=False), now()),
    )


def _read_details(con, row):
    """Concrete contents returned by a read (snapshot first, then current item lookup)."""
    raw = row["returned_text"] if "returned_text" in row.keys() else ""
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                return [str(x) for x in arr if str(x).strip()]
        except (ValueError, TypeError):
            pass
    ids = [x.strip() for x in str(row["returned"] or "").split(",") if x.strip().isdigit()]
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    rows = con.execute(f"SELECT id, content FROM items WHERE id IN ({q})", ids).fetchall()
    m = {str(r["id"]): r["content"] for r in rows}
    return [m[i] for i in ids if i in m]


def record_tidy_run(actor="auto", merged=0, grouped=0, topics=0, pending=0, note="", at=None,
                    dream_merged=0, archived=0, distilled=0, distilled_sources=0):
    """One summary row per tidy run: when it ran and how many records were consolidated.

    total = duplicate merges + grouped items + LLM same-meaning merges + archived stale items
            + newly distilled memory items.
    """
    merged = int(merged or 0)
    grouped = int(grouped or 0)
    dream_merged = int(dream_merged or 0)
    archived = int(archived or 0)
    distilled = int(distilled or 0)
    distilled_sources = int(distilled_sources or 0)
    con = connect()
    try:
        cur = con.execute(
            "INSERT INTO tidy_runs (at, actor, merged, grouped, topics, pending, total, note, "
            "dream_merged, archived, distilled, distilled_sources) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(at or now()), str(actor or "auto"), merged, grouped, int(topics or 0),
             int(pending or 0), merged + grouped + dream_merged + archived + distilled, str(note or "")[:200],
             dream_merged, archived, distilled, distilled_sources),
        )
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def distill_sources():
    """All distillation bookkeeping rows keyed by source (agent:session or file key)."""
    con = connect()
    try:
        return {r["key"]: dict(r) for r in con.execute("SELECT * FROM distill_sources")}
    finally:
        con.close()


def record_distill_source(key, kind="session", agent="", ref="", project="", digest="",
                          added=0, duplicates=0, error=""):
    """Upsert one processed source; error rows are retried on the next run (digest not honored)."""
    con = connect()
    try:
        con.execute(
            "INSERT INTO distill_sources (key, kind, agent, ref, project, digest, added, duplicates, error, distilled_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, agent=excluded.agent, ref=excluded.ref, "
            "project=excluded.project, digest=excluded.digest, added=excluded.added, "
            "duplicates=excluded.duplicates, error=excluded.error, distilled_at=excluded.distilled_at",
            (str(key), str(kind or "session"), str(agent or ""), str(ref or ""), str(project or ""),
             str(digest or ""), int(added or 0), int(duplicates or 0), str(error or "")[:300], now()),
        )
        con.commit()
    finally:
        con.close()


def known_memory_lines(project=None, limit=40):
    """Existing active memory contents visible to a scope (global + that project), newest first."""
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        rows = con.execute(
            "SELECT i.content FROM items i JOIN topics t ON t.id=i.topic_id "
            "WHERE i.status='active' AND t.status='active' AND (t.project_id IS NULL OR t.project_id IS ?) "
            "ORDER BY i.updated_at DESC, i.id DESC LIMIT ?",
            (pid, int(limit)),
        ).fetchall()
        return [r["content"] for r in rows]
    finally:
        con.close()


def _topic_key_for(text, con):
    base = re.sub(r"[^\w\u4e00-\u9fff]+", "-", (text or "").strip().lower()).strip("-")[:16] or "topic"
    h = hashlib.md5((text + str(now())).encode("utf-8")).hexdigest()[:6]
    return f"auto-{base}-{h}"


def _candidate_rows(con, project_id):
    rows = con.execute(
        "SELECT i.*, t.key AS topic_key, t.name AS topic_name, t.project_id AS t_project "
        "FROM items i JOIN topics t ON t.id = i.topic_id "
        "WHERE i.status='active' AND t.status='active'"
    ).fetchall()
    out = []
    for r in rows:
        if r["t_project"] is None or (project_id is not None and r["t_project"] == project_id):
            out.append(r)
    return out


# ---------- 红线：涉及用户个人信息的记忆不参与任何整理 ----------
_PERSONAL_PATTERNS = [
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),                       # 手机号
    re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}"),                   # 邮箱
    re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"),     # 身份证号
    re.compile(r"(?<!\d)\d{16,19}(?!\d)"),                          # 银行卡 / 长账号
    re.compile(r"(?i)\b(?:sk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{12,}"),  # 常见密钥
]
_PERSONAL_WORDS_RE = re.compile(
    r"(密码|口令|验证码|私钥|"
    r"身份证|护照|驾驶证|社保|医保|银行卡|信用卡|"
    r"住址|家庭地址|收货地址|门牌号?|"
    r"手机号|手机号码|电话号码|联系电话|微信号|qq\s*号|"
    r"生日|出生年月|出生日期|血型|病史|病历|过敏|用药|服药|体检报告|"
    r"工资|薪资|月薪|年薪|存款|贷款|房贷|负债|"
    r"家庭成员|老公|老婆|丈夫|妻子|儿子|女儿|父亲|母亲|老爸|老妈|"
    r"真实姓名|我的名字|我叫)",
    re.I,
)


def is_personal_memory(text):
    """红线：判断一条记忆是否涉及用户个人信息。

    整理（写入查重、立刻整理、AI 归组、主题合并）一律不触碰这类记忆。
    判定故意偏宽松：误判只是少整理一条，漏判会破坏红线。
    """
    s = str(text or "")
    if not s.strip():
        return False
    if any(p.search(s) for p in _PERSONAL_PATTERNS):
        return True
    return bool(_PERSONAL_WORDS_RE.search(s))


def memory_save(text, project=None, topic_key=None, kind="fact", why="", agent="", session=""):
    text = (text or "").strip()
    if not text:
        raise ValueError("text is required")
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        personal = is_personal_memory(text)
        # 红线：个人信息类记忆不参与相似合并/待确认队列，也绝不作为合并目标
        cands = [] if personal else [
            r for r in _candidate_rows(con, pid) if not is_personal_memory(r["content"])]
        best_s, best_r = 0.0, None
        for r in cands:
            s = sim(text, r["content"])
            if s > best_s:
                best_s, best_r = s, r

        if best_r is not None and best_s >= HIGH and not topic_key:
            con.execute("UPDATE items SET updated_at=? WHERE id=?", (now(), best_r["id"]))
            _event(con, "merge_duplicate", actor=agent or "agent", topic_id=best_r["topic_id"],
                   item_id=best_r["id"], detail=f"重复未新增（{best_s:.2f}）：{text[:60]}")
            con.commit()
            return {"action": "merged_duplicate", "item_id": best_r["id"], "topic_id": best_r["topic_id"],
                    "topic_name": best_r["topic_name"], "similarity": round(best_s, 2),
                    "message": f"与现有 #{best_r['id']} 重复，未新增条目"}

        # locate or create topic
        topic = None
        if topic_key:
            topic = con.execute(
                "SELECT * FROM topics WHERE key=? AND status='active' AND project_id IS ?",
                (topic_key, pid),
            ).fetchone()
            if topic is None:
                cur = con.execute(
                    "INSERT INTO topics (key, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (topic_key, topic_key, pid, now(), now()),
                )
                topic = con.execute("SELECT * FROM topics WHERE id=?", (cur.lastrowid,)).fetchone()
                _event(con, "create_topic", actor=agent or "agent", topic_id=topic["id"], detail=f"新建主题 {topic_key}")
        else:
            if best_r is not None and best_s >= MID:
                topic = con.execute("SELECT * FROM topics WHERE id=?", (best_r["topic_id"],)).fetchone()
            else:
                cur = con.execute(
                    "INSERT INTO topics (key, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (_topic_key_for(text, con), text[:18], pid if pid is not None else None, now(), now()),
                )
                topic = con.execute("SELECT * FROM topics WHERE id=?", (cur.lastrowid,)).fetchone()
                _event(con, "create_topic", actor=agent or "agent", topic_id=topic["id"], detail=f"新建主题：{topic['name']}")

        cur = con.execute(
            "INSERT INTO items (topic_id, content, kind, why, source_agent, source_session, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (topic["id"], text, kind or "fact", why or "", agent or "", session or "", now(), now()),
        )
        item_id = cur.lastrowid
        con.execute("UPDATE topics SET updated_at=? WHERE id=?", (now(), topic["id"]))
        action = "add_item"
        extra = {}
        if best_r is not None and best_s >= MID and not topic_key:
            con.execute(
                "INSERT INTO pending_merges (new_item_id, target_item_id, target_topic_id, similarity, reason, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (item_id, best_r["id"], topic["id"], round(best_s, 2), f"与 #{best_r['id']} 相似度 {best_s:.2f}", now()),
            )
            action = "pending_merge"
            extra["pending_with"] = best_r["id"]
            _event(con, "pending_merge", actor=agent or "agent", topic_id=topic["id"], item_id=item_id,
                   detail=f"待确认合并：新条目 #{item_id} 与 #{best_r['id']} 相似度 {best_s:.2f}")
        elif best_r is not None and best_s >= MID and topic_key and best_r["topic_key"] == topic_key:
            pass  # same explicit topic: keep as its own item
        if action == "add_item":
            _event(con, "add_item", actor=agent or "agent", topic_id=topic["id"], item_id=item_id,
                   detail=f"+ {text[:60]}")
        con.commit()
        return {"action": action, "item_id": item_id, "topic_id": topic["id"], "topic_name": topic["name"],
                "topic_key": topic["key"], **extra}
    finally:
        con.close()


def _group_topics(con, rows):
    """Group joined item rows into topic cards."""
    topics = {}
    for r in rows:
        tid = r["topic_id"] if "topic_id" in r.keys() else r["id"]
        t = topics.setdefault(tid, {"topic_id": tid, "topic_key": r["topic_key"], "topic_name": r["topic_name"],
                                    "updated_at": r["t_updated"], "items": []})
        t["items"].append({"id": r["id"], "content": r["content"], "kind": r["kind"],
                           "why": r["why"], "similarity": round(r["score"], 2) if "score" in r.keys() else None})
    return list(topics.values())


def memory_search(query="", project=None, limit=10, agent="unknown"):
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        rows = con.execute(
            "SELECT i.id, i.topic_id, i.content, i.kind, i.why, t.key AS topic_key, t.name AS topic_name, "
            "t.updated_at AS t_updated, t.project_id AS t_project "
            "FROM items i JOIN topics t ON t.id=i.topic_id "
            "WHERE i.status='active' AND t.status='active'"
        ).fetchall()
        cands = [r for r in rows if r["t_project"] is None or (pid is not None and r["t_project"] == pid)]
        q = (query or "").strip()
        scored = []
        for r in cands:
            sc = 1.0 if not q else sim(q, r["content"])
            if not q or sc >= 0.12:
                d = dict(r)
                d["score"] = sc
                scored.append(d)
        scored.sort(key=lambda x: (-x["score"], -x["t_updated"]))
        top = scored[:limit]
        grouped = _group_topics(con, top)
        _log_read(con, agent, "memory_search", q, project or "", [r["id"] for r in top],
                  [r["content"] for r in top])
        con.commit()
        return {"query": q, "count": len(top), "topics": grouped}
    finally:
        con.close()


def memory_events(limit=30):
    con = connect()
    try:
        rows = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return {"events": [dict(r) for r in rows]}
    finally:
        con.close()


def memory_tidy(agent="auto", record=True):
    """Merge near-duplicate active items across topics; report pending merges left.

    红线：涉及个人信息的记忆不参与整理，也不作为合并目标。
    """
    con = connect()
    try:
        rows = con.execute(
            "SELECT i.id, i.topic_id, i.content FROM items i JOIN topics t ON t.id=i.topic_id "
            "WHERE i.status='active' AND t.status='active' ORDER BY i.id"
        ).fetchall()
        rows = [r for r in rows if not is_personal_memory(r["content"])]
        merged = 0
        merged_ids = set()
        for i in range(len(rows)):
            a = rows[i]
            if a["id"] in merged_ids:
                continue
            for j in range(i + 1, len(rows)):
                b = rows[j]
                if b["id"] in merged_ids:
                    continue
                s = sim(a["content"], b["content"])
                if s >= HIGH:
                    # keep the longer text as survivor
                    keep, drop = (a, b) if len(a["content"]) >= len(b["content"]) else (b, a)
                    con.execute("UPDATE items SET status='merged', updated_at=? WHERE id=?", (now(), drop["id"]))
                    merged_ids.add(drop["id"])
                    merged += 1
                    _event(con, "tidy_merge", actor=agent, topic_id=keep["topic_id"], item_id=keep["id"],
                           detail=f"整理合并：并入 #{keep['id']}（{s:.2f}），#{drop['id']} 标记 merged")
        # retire topics whose active items are gone
        con.execute("UPDATE topics SET status='merged', updated_at=? WHERE status='active' AND NOT EXISTS "
                    "(SELECT 1 FROM items i WHERE i.topic_id = topics.id AND i.status='active')", (now(),))
        pend = con.execute("SELECT COUNT(*) FROM pending_merges WHERE status='pending'").fetchone()[0]
        con.commit()
        if record:
            record_tidy_run(actor=agent, merged=merged, pending=pend)
        return {"merged": merged, "pending": pend}
    finally:
        con.close()


# ---------- 整理记忆（magpie dream 移植）：LLM 合并同义 + 归档过时，可撤销 ----------
_ITEM_JOIN_SQL = ("SELECT i.* FROM items i JOIN topics t ON t.id=i.topic_id "
                  "WHERE i.id=? AND i.status='active' AND t.status='active'")


def tidy_undo_info(con=None):
    """最近一次未撤销的整理改动（供面板显示「撤销上次整理」）。"""
    own = con is None
    if own:
        con = connect()
    try:
        row = con.execute("SELECT run_id FROM tidy_changes WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return {"count": 0, "at": 0, "run_id": ""}
        n, at = con.execute("SELECT COUNT(*), MAX(at) FROM tidy_changes WHERE run_id=? AND undone=0",
                            (row["run_id"],)).fetchone()
        return {"count": int(n or 0), "at": int(at or 0), "run_id": row["run_id"]}
    finally:
        if own:
            con.close()


def dream_apply(merges, archives, run_id="", expect_updated=None, actor="ai-tidy"):
    """应用 LLM 整理结果：merge 把同义多条合成一条新记忆（原条目标 merged），archive 把过时条目标 archived。

    红线：涉及个人信息的条目一律跳过；整理期间被改过（updated_at 不符）的也跳过。
    每次改动记入 tidy_changes，可用 dream_undo 撤销最近一次。
    """
    expect = {str(k): int(v) for k, v in (expect_updated or {}).items()}
    con = connect()
    try:
        ts = now()
        run_id = run_id or f"run-{ts}"
        stats = {"merged": 0, "archived": 0, "skipped": 0, "run_id": run_id}
        for m in merges or []:
            ids = []
            for x in (m or {}).get("ids") or []:
                try:
                    v = int(x)
                except (TypeError, ValueError):
                    continue
                if v not in ids:
                    ids.append(v)
            text = str((m or {}).get("text") or "").strip()
            if len(ids) < 2 or not text:
                stats["skipped"] += 1
                continue
            members = [con.execute(_ITEM_JOIN_SQL, (i,)).fetchone() for i in ids]
            if any(r is None for r in members):
                stats["skipped"] += 1
                continue
            if any(is_personal_memory(r["content"]) for r in members) or is_personal_memory(text):
                stats["skipped"] += 1
                continue
            if any(str(r["id"]) in expect and r["updated_at"] != expect[str(r["id"])] for r in members):
                stats["skipped"] += 1
                continue
            kind = str((m or {}).get("kind") or "fact").strip().lower()
            if kind not in HUB_KINDS:
                kind = "fact"
            host_topic = members[0]["topic_id"]
            why = ("整理合并自 " + "、".join(f"#{r['id']}" for r in members))[:200]
            cur = con.execute(
                "INSERT INTO items (topic_id, content, kind, why, source_agent, source_session, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,'active',?,?)",
                (host_topic, text, kind, why, actor, "", ts, ts),
            )
            new_id = cur.lastrowid
            for r in members:
                con.execute("UPDATE items SET status='merged', updated_at=? WHERE id=?", (ts, r["id"]))
            q = ",".join("?" * len(ids))
            con.execute(
                f"UPDATE pending_merges SET status='rejected', resolved_at=? WHERE status='pending' "
                f"AND (new_item_id IN ({q}) OR target_item_id IN ({q}))", [ts] + ids + ids)
            con.execute(
                "INSERT INTO tidy_changes (run_id, action, new_item_id, item_ids, from_json, text, kind, why, at) "
                "VALUES (?, 'merge', ?, ?, ?, ?, ?, ?, ?)",
                (run_id, new_id, json.dumps(ids),
                 json.dumps([{"id": r["id"], "status": r["status"]} for r in members]),
                 text, kind, why, ts),
            )
            _event(con, "ai_dream_merge", actor=actor, topic_id=host_topic, item_id=new_id,
                   detail=f"整理合并 {'、'.join('#%d' % i for i in ids)} → #{new_id}：{text[:60]}")
            stats["merged"] += 1
        for a in archives or []:
            try:
                i = int((a or {}).get("id"))
            except (TypeError, ValueError):
                continue
            r = con.execute(_ITEM_JOIN_SQL, (i,)).fetchone()
            if r is None or is_personal_memory(r["content"]):
                stats["skipped"] += 1
                continue
            if str(i) in expect and r["updated_at"] != expect[str(i)]:
                stats["skipped"] += 1
                continue
            reason = str((a or {}).get("why") or "").strip()[:300]
            con.execute("UPDATE items SET status='archived', archived_why=?, updated_at=? WHERE id=?",
                        (reason, ts, i))
            con.execute(
                "INSERT INTO tidy_changes (run_id, action, item_ids, from_json, why, at) "
                "VALUES (?, 'archive', ?, ?, ?, ?)",
                (run_id, json.dumps([i]),
                 json.dumps([{"id": i, "status": r["status"], "why": r["why"] or ""}]), reason, ts),
            )
            _event(con, "ai_dream_archive", actor=actor, topic_id=r["topic_id"], item_id=i,
                   detail=f"归档过时记忆 #{i}：{reason[:60]}")
            stats["archived"] += 1
        if stats["merged"] or stats["archived"]:
            con.execute(
                "UPDATE topics SET status='merged', updated_at=? WHERE status='active' AND NOT EXISTS "
                "(SELECT 1 FROM items i WHERE i.topic_id = topics.id AND i.status='active')", (ts,))
        con.commit()
        return stats
    finally:
        con.close()


def dream_undo(run_id=None, actor="panel"):
    """撤销最近一次整理：删除合并生成的新记忆、恢复被合并/归档的原条目。

    只撤销整理之后没人动过的条目；之后改过/恢复过的保持原样（计为 kept）。
    """
    con = connect()
    try:
        if not run_id:
            row = con.execute("SELECT run_id FROM tidy_changes WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                raise ValueError("没有可撤销的整理")
            run_id = row["run_id"]
        changes = con.execute(
            "SELECT * FROM tidy_changes WHERE run_id=? AND undone=0 ORDER BY id DESC", (run_id,)
        ).fetchall()
        if not changes:
            raise ValueError("没有可撤销的整理")
        ts = now()
        restored = removed = kept = 0
        topic_ids = set()
        for c in changes:
            if c["action"] == "archive":
                for x in json.loads(c["item_ids"] or "[]"):
                    try:
                        i = int(x)
                    except (TypeError, ValueError):
                        continue
                    r = con.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone()
                    if not r or r["status"] != "archived" or r["updated_at"] != c["at"]:
                        kept += 1
                        continue
                    con.execute("UPDATE items SET status='active', archived_why='', updated_at=? WHERE id=?",
                                (ts, i))
                    topic_ids.add(r["topic_id"])
                    restored += 1
                    _event(con, "ai_dream_undo", actor=actor, topic_id=r["topic_id"], item_id=i,
                           detail=f"撤销归档 #{i}")
            elif c["action"] == "merge":
                m = con.execute("SELECT * FROM items WHERE id=?", (c["new_item_id"],)).fetchone()
                ids = [int(x) for x in json.loads(c["item_ids"] or "[]")]
                members = [con.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone() for i in ids]
                untouched = (
                    m is not None and m["status"] == "active" and m["updated_at"] == c["at"]
                    and m["source_agent"] == "ai-tidy" and members
                    and all(x is not None and x["status"] == "merged" and x["updated_at"] == c["at"]
                            for x in members))
                if not untouched:
                    kept += 1
                    continue
                con.execute("DELETE FROM items WHERE id=?", (m["id"],))
                for x in members:
                    con.execute("UPDATE items SET status='active', updated_at=? WHERE id=?", (ts, x["id"]))
                    topic_ids.add(x["topic_id"])
                    restored += 1
                removed += 1
                _event(con, "ai_dream_undo", actor=actor, topic_id=m["topic_id"], item_id=m["id"],
                       detail=f"撤销合并：移除 #{m['id']}，恢复 " + "、".join(f"#{i}" for i in ids))
        for tid in topic_ids:
            con.execute("UPDATE topics SET status='active', updated_at=? WHERE id=? AND status='merged'",
                        (ts, tid))
        con.execute(
            "UPDATE topics SET status='merged', updated_at=? WHERE status='active' AND NOT EXISTS "
            "(SELECT 1 FROM items i WHERE i.topic_id = topics.id AND i.status='active')", (ts,))
        con.execute("UPDATE tidy_changes SET undone=1 WHERE run_id=?", (run_id,))
        con.commit()
        return {"run_id": run_id, "restored": restored, "removed": removed, "kept": kept}
    finally:
        con.close()


def memory_restore(ids, actor="panel"):
    """把已归档的记忆恢复为使用中（单条恢复；恢复后不再属于可撤销范围）。"""
    clean = []
    for x in ids or []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v not in clean:
            clean.append(v)
    if not clean:
        raise ValueError("ids is required")
    con = connect()
    try:
        q = ",".join("?" * len(clean))
        rows = con.execute(f"SELECT * FROM items WHERE id IN ({q}) AND status='archived'", clean).fetchall()
        if not rows:
            return {"restored": 0, "ids": []}
        ts = now()
        got = [r["id"] for r in rows]
        gq = ",".join("?" * len(got))
        con.execute(f"UPDATE items SET status='active', archived_why='', updated_at=? WHERE id IN ({gq})",
                    [ts] + got)
        for tid in {r["topic_id"] for r in rows}:
            con.execute("UPDATE topics SET status='active', updated_at=? WHERE id=? AND status='merged'",
                        (ts, tid))
        for r in rows:
            _event(con, "restore_item", actor=actor, topic_id=r["topic_id"], item_id=r["id"],
                   detail=f"恢复归档记忆 #{r['id']}：{r['content'][:60]}")
        con.commit()
        return {"restored": len(got), "ids": got}
    finally:
        con.close()


def memory_delete(ids, actor="panel"):
    """Soft-delete active memory items (marked deleted, excluded from search/panel)."""
    clean = []
    for x in ids or []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v not in clean:
            clean.append(v)
    if not clean:
        raise ValueError("ids is required")
    con = connect()
    try:
        q = ",".join("?" * len(clean))
        rows = con.execute(
            f"SELECT id, topic_id, content FROM items WHERE id IN ({q}) AND status='active'", clean
        ).fetchall()
        if not rows:
            return {"deleted": 0, "ids": []}
        ts = now()
        got = [r["id"] for r in rows]
        gq = ",".join("?" * len(got))
        con.execute(f"UPDATE items SET status='deleted', updated_at=? WHERE id IN ({gq})", [ts] + got)
        con.execute(
            f"UPDATE pending_merges SET status='rejected', resolved_at=? WHERE status='pending' "
            f"AND (new_item_id IN ({gq}) OR target_item_id IN ({gq}))", [ts] + got + got
        )
        for r in rows:
            _event(con, "delete_item", actor=actor, topic_id=r["topic_id"], item_id=r["id"],
                   detail=f"删除记忆 #{r['id']}：{r['content'][:60]}")
        con.execute(
            "UPDATE topics SET status='merged', updated_at=? WHERE status='active' AND NOT EXISTS "
            "(SELECT 1 FROM items i WHERE i.topic_id = topics.id AND i.status='active')", (ts,)
        )
        con.commit()
        return {"deleted": len(got), "ids": got}
    finally:
        con.close()


def handoff_set_status_many(ids, status, actor="panel"):
    """Batch-set handoff status (open/done/dropped); unknown ids are skipped."""
    if status not in ("open", "done", "dropped"):
        raise ValueError("status must be open/done/dropped")
    clean = []
    for x in ids or []:
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v not in clean:
            clean.append(v)
    if not clean:
        raise ValueError("ids is required")
    con = connect()
    try:
        q = ",".join("?" * len(clean))
        rows = con.execute(f"SELECT * FROM handoffs WHERE id IN ({q})", clean).fetchall()
        ts = now()
        updated = []
        for row in rows:
            if row["status"] == status:
                continue
            con.execute(
                "UPDATE handoffs SET status=?, updated_at=?, closed_at=? WHERE id=?",
                (status, ts, None if status == "open" else ts, row["id"]),
            )
            _event(con, "handoff_" + status, actor=actor,
                   detail=f"交接卡 #{row['id']}「{row['goal'][:30]}」→ {status}")
            updated.append(row["id"])
        con.commit()
        return {"updated": len(updated), "ids": updated, "status": status}
    finally:
        con.close()


def resolve_pending(pending_id, accept, actor="user"):
    con = connect()
    try:
        row = con.execute("SELECT * FROM pending_merges WHERE id=?", (pending_id,)).fetchone()
        if not row:
            raise ValueError("pending merge not found")
        if row["status"] != "pending":
            return {"ok": True, "already": row["status"]}
        tidy_pending = None
        if accept:
            tgt = con.execute("SELECT * FROM items WHERE id=?", (row["target_item_id"],)).fetchone()
            new = con.execute("SELECT * FROM items WHERE id=?", (row["new_item_id"],)).fetchone()
            # 红线：涉及个人信息的记忆不参与合并（旧队列里的待确认也拦下）
            if is_personal_memory((tgt["content"] if tgt else "") + " " + (new["content"] if new else "")):
                raise ValueError("红线：涉及个人信息的记忆不参与整理合并")
            if tgt and new and new["status"] == "active":
                merged_text = tgt["content"]
                if norm(new["content"]) not in norm(merged_text):
                    merged_text = merged_text.rstrip("。；; ") + "；" + new["content"]
                    con.execute("UPDATE items SET content=?, updated_at=? WHERE id=?", (merged_text, now(), tgt["id"]))
                con.execute("UPDATE items SET status='merged', updated_at=? WHERE id=?", (now(), new["id"]))
                _event(con, "confirm_merge", actor=actor, topic_id=tgt["topic_id"], item_id=tgt["id"],
                       detail=f"确认合并 #{new['id']} → #{tgt['id']}")
                pend_now = con.execute("SELECT COUNT(*) FROM pending_merges WHERE status='pending'").fetchone()[0]
            else:
                pend_now = None
            con.execute("UPDATE pending_merges SET status='accepted', resolved_at=? WHERE id=?", (now(), pending_id))
            tidy_pending = pend_now
        else:
            con.execute("UPDATE pending_merges SET status='rejected', resolved_at=? WHERE id=?", (now(), pending_id))
            _event(con, "reject_merge", actor=actor, topic_id=row["target_topic_id"], item_id=row["new_item_id"],
                   detail=f"拒绝合并 #{row['new_item_id']}")
        con.commit()
        con.close()
        # record_tidy_run opens its own connection: never call it while this transaction is open
        if tidy_pending is not None:
            record_tidy_run(actor=actor, merged=1, pending=tidy_pending, note="确认合并")
        return {"ok": True, "accepted": bool(accept)}
    finally:
        con.close()


def handoff_save(project, goal, done="", next_steps="", decisions="", files="", open_questions="",
                 agent="", status="open", source="manual", session_id="", session_meta=""):
    source = "auto" if source == "auto" else "manual"
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        name = project.replace("\\", "/").rstrip("/").split("/")[-1] if project else ""
        if pid is not None:
            prow = con.execute("SELECT name FROM projects WHERE id=?", (pid,)).fetchone()
            name = prow["name"] if prow else name
        if source == "auto" and session_id:
            row = con.execute(
                "SELECT * FROM handoffs WHERE session_id=? AND source='auto' AND status='open' "
                "ORDER BY id DESC LIMIT 1", (session_id,)
            ).fetchone()
            if row:
                con.execute(
                    "UPDATE handoffs SET goal=?, done=?, next_steps=?, decisions=?, files=?, open_questions=?, "
                    "session_meta=?, updated_at=? WHERE id=?",
                    (goal or "", done or "", next_steps or "", decisions or "", files or "",
                     open_questions or "", session_meta or "", now(), row["id"]),
                )
                _event(con, "handoff_update", actor=agent or "auto",
                       detail=f"自动更新交接卡 #{row['id']}（会话 {session_id[:8]}）：{(goal or '')[:60]}")
                con.commit()
                return {"ok": True, "handoff_id": row["id"], "project": name, "updated": True}
        if source == "manual":
            # a human card supersedes every open card of the project (manual and auto alike)
            con.execute("UPDATE handoffs SET status='superseded', closed_at=? WHERE project_id IS ? AND status='open'",
                        (now(), pid))
        # auto cards never supersede anything: they only add a source for the next agent
        cur = con.execute(
            "INSERT INTO handoffs (project_id, project_name, agent_from, goal, done, next_steps, decisions, files, "
            "open_questions, status, source, session_id, session_meta, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, name, agent or "", goal or "", done or "", next_steps or "", decisions or "", files or "",
             open_questions or "", status, source, session_id or "", session_meta or "", now(), now()),
        )
        hid = cur.lastrowid
        _event(con, "handoff_save", actor=agent or "agent",
               detail=f"交接卡 #{hid}（{'自动' if source == 'auto' else '人工'}）写入项目 {name}：{(goal or '')[:60]}")
        con.commit()
        return {"ok": True, "handoff_id": hid, "project": name}
    finally:
        con.close()


def handoff_load(project, agent="unknown", limit=3):
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        rows = con.execute(
            "SELECT * FROM handoffs WHERE project_id IS ? ORDER BY id DESC LIMIT ?", (pid, limit)
        ).fetchall()
        cur = next((r for r in rows if r["status"] == "open"), None)
        _log_read(con, agent, "handoff_load", "", project or "", [r["id"] for r in rows],
                  [r["goal"] for r in rows])
        con.commit()
        return {"project": project, "current": dict(cur) if cur else None,
                "recent": [dict(r) for r in rows]}
    finally:
        con.close()


def _fmt_ts(ms):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ms) / 1000))
    except Exception:
        return str(ms or "-")


def _fmt_one(h):
    label = "自动导出" if h["source"] == "auto" else "人工"
    return (
        f"交接卡 #{h['id']}（{h['project_name'] or '-'}，来自 {h['agent_from'] or '-'}，{label}，{_fmt_ts(h['updated_at'])}）\n"
        f"- 目标：{h['goal']}\n- 已完成：{h['done']}\n- 下一步：{h['next_steps']}\n"
        f"- 关键决策：{h['decisions']}\n- 改动文件：{h['files']}\n- 未决问题：{h['open_questions']}"
    )


def _fmt_handoff(h, auto=None):
    parts = []
    if h:
        parts.append(_fmt_one(h))
    if auto and (not h or auto["id"] != h["id"]):
        parts.append("（自动导出的中断交接卡，作为补充来源，不替代人工卡）\n" + _fmt_one(auto))
    return "\n\n".join(parts) if parts else "（无未完成交接卡）"


def handoff_get(handoff_id):
    con = connect()
    try:
        row = con.execute(
            "SELECT h.*, p.path AS project_path FROM handoffs h LEFT JOIN projects p ON p.id=h.project_id WHERE h.id=?",
            (handoff_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"handoff not found: {handoff_id}")
        return dict(row)
    finally:
        con.close()


def handoff_brief_text(handoff_id):
    """Ready-to-paste continuation prompt for one handoff card."""
    h = handoff_get(handoff_id)
    project = h.get("project_path") or h.get("project_name") or ""
    lines = [
        "【接续上一个 Agent 的任务】",
        f"项目：{project}",
        f"目标：{h['goal']}",
        f"已完成：{h['done'] or '-'}",
        f"下一步：{h['next_steps'] or '-'}",
        f"关键决策：{h['decisions'] or '-'}",
        f"改动文件：{h['files'] or '-'}",
        f"未决问题：{h['open_questions'] or '-'}",
    ]
    if h["source"] == "auto":
        lines.append(f"（本卡由会话监听自动导出，来源：{h['agent_from'] or '-'}，会话 {h['session_id'] or '-'}）")
    lines.append(f"请先核对以上状态，再继续未完成的步骤；如需更多背景，调用 memory-hub 的 context_brief(project=\"{project}\")。")
    return "\n".join(lines)


def handoff_update_fields(handoff_id, fields, actor="panel", note=""):
    allowed = ("goal", "done", "next_steps", "decisions", "files", "open_questions", "session_meta")
    sets, vals = [], []
    for k in allowed:
        if k in fields and fields[k] is not None:
            sets.append(f"{k}=?")
            vals.append(str(fields[k]))
    if not sets:
        raise ValueError("nothing to update")
    con = connect()
    try:
        row = con.execute("SELECT id FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
        if not row:
            raise ValueError("handoff not found")
        vals += [now(), handoff_id]
        con.execute(f"UPDATE handoffs SET {', '.join(sets)}, updated_at=? WHERE id=?", vals)
        _event(con, "handoff_update", actor=actor, detail=note or f"交接卡 #{handoff_id} 字段更新")
        con.commit()
        return {"ok": True, "handoff_id": handoff_id}
    finally:
        con.close()


def handoff_export_md(handoff_id):
    h = handoff_get(handoff_id)
    os.makedirs(EXPORT_DIR, exist_ok=True)
    path = os.path.join(EXPORT_DIR, f"handoff-{h['id']}.md")
    body = [
        f"# 交接卡 #{h['id']} · {h['project_name'] or '-'}",
        "",
        f"- 来源 Agent：{h['agent_from'] or '-'}",
        f"- 类型：{'自动导出' if h['source'] == 'auto' else '人工'}",
        f"- 会话：{h['session_id'] or '-'}",
        f"- 状态：{h['status']}",
        f"- 创建：{_fmt_ts(h['created_at'])}",
        f"- 更新：{_fmt_ts(h['updated_at'])}",
        "",
        handoff_brief_text(handoff_id),
        "",
    ]
    if h.get("session_meta"):
        body += ["## 会话摘录", "", "```json", h["session_meta"], "```", ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(body))
    return {"path": path, "text": handoff_brief_text(handoff_id)}


def items_export_md(topic=None, agent=None):
    """Export active memory items (optionally filtered) to exports/ as Markdown."""
    con = connect()
    try:
        where, args = ["i.status='active'", "t.status='active'"], []
        if topic:
            where.append("i.topic_id=?")
            args.append(int(topic))
        if agent:
            where.append("i.source_agent=?")
            args.append(str(agent))
        cond = " AND ".join(where)
        rows = con.execute(
            f"SELECT i.*, t.name AS topic_name FROM items i "
            f"JOIN topics t ON t.id=i.topic_id WHERE {cond} "
            f"ORDER BY t.name ASC, i.id DESC",
            args,
        ).fetchall()
    finally:
        con.close()
    os.makedirs(EXPORT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(EXPORT_DIR, f"memories-{stamp}.md")
    lines = [
        "# 记忆库导出",
        "",
        f"- 导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 筛选：主题 {'#' + str(topic) if topic else '全部'} · Agent {agent or '全部'}",
        f"- 共 {len(rows)} 条",
        "",
    ]
    cur_topic = None
    for r in rows:
        d = dict(r)
        if d.get("topic_name") != cur_topic:
            cur_topic = d.get("topic_name")
            lines += [f"## {cur_topic or '未归类'}", ""]
        lines.append(f"- #{d['id']} [{d.get('kind', 'fact')}] {d.get('content', '')}")
    lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return {"path": path, "count": len(rows)}


MAGPIE_KIND_MAP = {"profile": "persona", "preference": "preference", "rule": "decision",
                   "episode": "decision", "procedure": "pitfall", "reference": "fact", "fact": "fact"}
HUB_KINDS = {"fact", "preference", "decision", "pitfall", "persona"}


def _magpie_kind(kind):
    k = str(kind or "").strip().lower()
    if k in HUB_KINDS:
        return k
    return MAGPIE_KIND_MAP.get(k, "fact")


def _magpie_project(scope, project_path=None):
    if project_path:
        return str(project_path)
    s = str(scope or "")
    if s.startswith("project:"):
        p = s[len("project:"):]
        if p.startswith("dir:"):
            p = p[4:]
        return p or None
    return None


def _read_magpie_memories(db_path):
    """只读打开 magpie memorysql 的 memory.db，取 active 且未删除的记忆。"""
    con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        try:
            rows = con.execute(
                "SELECT m.content, m.kind, m.scope, m.why, m.source, m.agent_type, m.created_at, "
                "p.path AS project_path FROM memories m LEFT JOIN projects p ON p.id=m.project_id "
                "WHERE m.deleted=0 AND m.status='active' ORDER BY m.created_at, m.id"
            ).fetchall()
        except sqlite3.Error:
            rows = con.execute("SELECT content, kind FROM memories ORDER BY id").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        d = dict(r)
        out.append({
            "content": d.get("content") or "", "kind": d.get("kind"), "why": d.get("why") or "",
            "agent": d.get("agent_type") or d.get("source") or "magpie",
            "project": _magpie_project(d.get("scope"), d.get("project_path")),
        })
    return out


def _read_legacy_memories(index_path):
    """旧版 magpie 文件记忆库（memory/index.json）。"""
    with open(index_path, encoding="utf-8") as f:
        idx = json.load(f)
    mems = []
    for v in (idx.get("files") or {}).values():
        m = (v or {}).get("memory") or {}
        if m.get("status") != "active" or not str(m.get("text") or "").strip():
            continue
        agent = "magpie"
        srcs = m.get("sources") or []
        if srcs and isinstance(srcs[0], dict) and srcs[0].get("agent"):
            agent = srcs[0]["agent"]
        mems.append({
            "content": m.get("text") or "", "kind": m.get("kind"), "why": m.get("why") or "",
            "agent": agent, "project": _magpie_project(m.get("scope")), "created": m.get("created") or "",
        })
    mems.sort(key=lambda x: x["created"])
    return mems


def import_from_magpie(db_path=None, index_path=None):
    """把 magpie 记忆库导入本库：优先 memorysql 的 memory.db，其次旧版 memory/index.json。

    已删除/归档的记忆不导入；逐条走 memory_save，重复内容自动合并，可反复执行。
    """
    home = env_path("MAGPIE_HOME", default=os.path.join(config_home(), "magpie"))
    db_path = db_path or os.path.join(home, "memorysql", "memory.db")
    index_path = index_path or os.path.join(home, "memory", "index.json")
    if os.path.exists(db_path):
        rows, source = _read_magpie_memories(db_path), db_path
    elif os.path.exists(index_path):
        rows, source = _read_legacy_memories(index_path), index_path
    else:
        raise RuntimeError(f"未找到 magpie 记忆库：{db_path} / {index_path}")
    stats = {"source": source, "found": len(rows), "added": 0, "pending": 0, "skipped": 0}
    for r in rows:
        text = str(r.get("content") or "").strip()
        if not text:
            continue
        res = memory_save(text, project=r.get("project"), kind=_magpie_kind(r.get("kind")),
                          why=str(r.get("why") or ""), agent=str(r.get("agent") or "magpie"))
        action = res.get("action")
        if action == "add_item":
            stats["added"] += 1
        elif action == "pending_merge":
            stats["pending"] += 1
        else:
            stats["skipped"] += 1
    stats["imported"] = stats["added"] + stats["pending"]
    return stats


def context_brief(project, task="", agent="unknown"):
    con = connect()
    try:
        pid = ensure_project(con, project) if project else None
        pname = ""
        if pid is not None:
            prow = con.execute("SELECT name FROM projects WHERE id=?", (pid,)).fetchone()
            pname = prow["name"] if prow else ""
        h = con.execute(
            "SELECT * FROM handoffs WHERE project_id IS ? AND status='open' AND source!='auto' ORDER BY id DESC LIMIT 1",
            (pid,),
        ).fetchone()
        ha = con.execute(
            "SELECT * FROM handoffs WHERE project_id IS ? AND status='open' AND source='auto' ORDER BY id DESC LIMIT 1",
            (pid,),
        ).fetchone()
        primary = h or ha
        topics = con.execute(
            "SELECT * FROM topics WHERE status='active' AND (project_id IS ? OR project_id IS NULL) "
            "ORDER BY updated_at DESC LIMIT 20", (pid,)
        ).fetchall()
        topic_blocks = []
        returned = []
        returned_text = []
        for t in topics:
            its = con.execute(
                "SELECT id, content, kind FROM items WHERE topic_id=? AND status='active' ORDER BY id DESC LIMIT 5",
                (t["id"],),
            ).fetchall()
            if not its:
                continue
            topic_blocks.append({"topic_id": t["id"], "topic_name": t["name"], "topic_key": t["key"],
                                 "items": [{"id": r["id"], "content": r["content"], "kind": r["kind"]} for r in its]})
            returned += [r["id"] for r in its]
            returned_text += [r["content"] for r in its]
        evs = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT 8").fetchall()
        _log_read(con, agent, "context_brief", task or "", project or "", returned, returned_text)
        con.commit()
        receipt = f"context_brief@{project}话题{len(topic_blocks)}组/记忆{len(returned)}条"
        return {"receipt": receipt, "project": pname or project,
                "handoff": dict(primary) if primary else None,
                "handoff_auto": dict(ha) if ha else None,
                "handoff_text": _fmt_handoff(dict(h) if h else None, dict(ha) if ha else None),
                "topics": topic_blocks,
                "recent_events": [dict(e) for e in evs],
                "read_receipt_id": con.execute("SELECT MAX(id) FROM read_events").fetchone()[0]}
    finally:
        con.close()


def panel_summary():
    con = connect()
    try:
        def n(sql, *a):
            return con.execute(sql, a).fetchone()[0]
        pend = con.execute(
            "SELECT p.*, tgt.content AS target_content, new.content AS new_content, t.name AS topic_name "
            "FROM pending_merges p LEFT JOIN items tgt ON tgt.id=p.target_item_id "
            "LEFT JOIN items new ON new.id=p.new_item_id LEFT JOIN topics t ON t.id=p.target_topic_id "
            "WHERE p.status='pending' ORDER BY p.id DESC LIMIT 20"
        ).fetchall()
        recent = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT 15").fetchall()
        return {
            "counts": {"topics": n("SELECT COUNT(*) FROM topics WHERE status='active'"),
                       "items": n("SELECT COUNT(*) FROM items WHERE status='active'"),
                       "archived": n("SELECT COUNT(*) FROM items WHERE status='archived'"),
                       "handoffs_open": n("SELECT COUNT(*) FROM handoffs WHERE status='open'"),
                       "pending": n("SELECT COUNT(*) FROM pending_merges WHERE status='pending'"),
                       "events": n("SELECT COUNT(*) FROM events"),
                       "tidy_runs": n("SELECT COUNT(*) FROM tidy_runs"),
                       "reads": n("SELECT COUNT(*) FROM read_events")},
            "tidy_undo": tidy_undo_info(con),
            "pending": [dict(r) for r in pend],
            "recent_events": [dict(r) for r in recent],
        }
    finally:
        con.close()


def panel_list(kind, limit=50, topic=None, agent=None, offset=0, status=None):
    con = connect()
    try:
        if kind == "events":
            rows = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        elif kind == "reads":
            rows = con.execute("SELECT * FROM read_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return {"reads": [{**dict(r), "details": _read_details(con, r)} for r in rows]}
        elif kind == "tidy_runs":
            rows = con.execute("SELECT * FROM tidy_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return {"tidy_runs": [dict(r) for r in rows]}
        elif kind == "topics":
            rows = con.execute(
                "SELECT t.*, (SELECT COUNT(*) FROM items i WHERE i.topic_id=t.id AND i.status='active') AS n "
                "FROM topics t WHERE t.status='active' ORDER BY t.updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return {"topics": [dict(r) for r in rows]}
        elif kind == "handoffs":
            rows = con.execute("SELECT * FROM handoffs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return {"handoffs": [dict(r) for r in rows]}
        elif kind == "projects":
            rows = con.execute("SELECT * FROM projects ORDER BY id").fetchall()
            return {"projects": [dict(r) for r in rows]}
        elif kind == "items":
            if status == "archived":
                where, args = ["i.status='archived'"], []
            else:
                where, args = ["i.status='active'", "t.status='active'"], []
            if topic:
                where.append("i.topic_id=?")
                args.append(int(topic))
            if agent:
                where.append("i.source_agent=?")
                args.append(str(agent))
            cond = " AND ".join(where)
            total = con.execute(
                f"SELECT COUNT(*) FROM items i JOIN topics t ON t.id=i.topic_id WHERE {cond}", args
            ).fetchone()[0]
            rows = con.execute(
                f"SELECT i.*, t.name AS topic_name, t.key AS topic_key FROM items i "
                f"JOIN topics t ON t.id=i.topic_id WHERE {cond} "
                f"ORDER BY i.id DESC LIMIT ? OFFSET ?",
                args + [limit, offset],
            ).fetchall()
            return {"items": [dict(r) for r in rows], "total": total,
                    "offset": offset, "limit": limit}
        else:
            raise ValueError("unknown list kind")
        return {kind: [dict(r) for r in rows]}
    finally:
        con.close()


def panel_agents():
    """Per-agent read activity + whether it pulled context after the newest handoff of its project."""
    con = connect()
    try:
        latest_h = con.execute(
            "SELECT id, project_name, created_at FROM handoffs WHERE status='open' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        rows = con.execute(
            "SELECT agent, COUNT(*) AS reads, MAX(at) AS last_at FROM read_events "
            "WHERE agent != '' AND agent NOT LIKE 'panel%' GROUP BY agent ORDER BY last_at DESC"
        ).fetchall()
        out = []
        for r in rows:
            ag = r["agent"]
            last = con.execute(
                "SELECT tool, query, project, at, returned, returned_text FROM read_events "
                "WHERE agent=? ORDER BY id DESC LIMIT 1", (ag,)
            ).fetchone()
            brief = con.execute(
                "SELECT project, at FROM read_events WHERE agent=? AND tool='context_brief' ORDER BY id DESC LIMIT 1",
                (ag,),
            ).fetchone()
            proj = ""
            if brief and brief["project"]:
                proj = brief["project"].replace("\\", "/").rstrip("/").split("/")[-1]
            h = None
            if proj:
                h = con.execute(
                    "SELECT id, project_name, created_at FROM handoffs WHERE status='open' AND project_name=? "
                    "ORDER BY id DESC LIMIT 1", (proj,)
                ).fetchone()
            if h is None:
                h = latest_h
            out.append({
                "agent": ag, "reads": r["reads"], "last_at": r["last_at"],
                "last_tool": last["tool"] if last else "", "last_query": last["query"] if last else "",
                "last_details": _read_details(con, last) if last else [],
                "last_brief_at": brief["at"] if brief else None,
                "ref_handoff_id": h["id"] if h else None,
                "handoff_seen": bool(h and brief and brief["at"] >= h["created_at"]),
            })
        return {"agents": out, "latest_handoff": dict(latest_h) if latest_h else None}
    finally:
        con.close()


def handoff_set_status(handoff_id, status, actor="panel"):
    if status not in ("open", "done", "dropped"):
        raise ValueError("status must be open/done/dropped")
    con = connect()
    try:
        row = con.execute("SELECT * FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
        if not row:
            raise ValueError("handoff not found")
        con.execute(
            "UPDATE handoffs SET status=?, updated_at=?, closed_at=? WHERE id=?",
            (status, now(), None if status == "open" else now(), handoff_id),
        )
        _event(con, "handoff_" + status, actor=actor,
               detail=f"交接卡 #{handoff_id}「{row['goal'][:30]}」→ {status}")
        con.commit()
        return {"id": handoff_id, "status": status}
    finally:
        con.close()


def topic_detail(topic_id):
    con = connect()
    try:
        t = con.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        if not t:
            raise ValueError("topic not found")
        its = con.execute(
            "SELECT * FROM items WHERE topic_id=? AND status='active' ORDER BY id DESC", (topic_id,)
        ).fetchall()
        return {"topic": dict(t), "items": [dict(r) for r in its]}
    finally:
        con.close()
