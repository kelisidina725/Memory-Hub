"""memory-hub resident kernel: local HTTP API + panel."""
import json
import logging
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
if not getattr(sys, "frozen", False):
    sys.path.insert(0, BASE)
import paths  # noqa: E402
import hub  # noqa: E402
import agents  # noqa: E402
import autostart  # noqa: E402
import llm  # noqa: E402
import updater  # noqa: E402
import version  # noqa: E402
import watcher  # noqa: E402
import sessions  # noqa: E402
import ai_distill  # noqa: E402

BASE = paths.BASE
RES = paths.RES
CONFIG_PATH = os.path.join(BASE, "config.json")
LOG_DIR = os.path.join(BASE, "logs")
DEFAULT_PORT = 47811

logger = logging.getLogger("memory-hub")
os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    filename=os.path.join(LOG_DIR, "kernel.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def load_config():
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {}
    changed = False
    if not cfg.get("token"):
        cfg["token"] = secrets.token_hex(32)
        changed = True
    if not cfg.get("port"):
        cfg["port"] = DEFAULT_PORT
        changed = True
    if changed:
        os.makedirs(BASE, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    return cfg


# --- scheduled AI tidy settings (config.json "tidy") ---
TIDY_DEFAULTS = {"on": False, "model": "", "every_hours": 24.0, "hour": 3, "since": "", "last": "", "last_try": "",
                 "last_result": "", "last_error": "", "last_model": ""}
CFG_LOCK = threading.Lock()


def tidy_of(cfg):
    t = dict(TIDY_DEFAULTS)
    t.update(cfg.get("tidy") or {})
    return t


def update_tidy(**kw):
    with CFG_LOCK:
        cfg = load_config()
        t = tidy_of(cfg)
        t.update(kw)
        cfg["tidy"] = t
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CONFIG_PATH)
        return t


def _parse_dt(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def tidy_due(tcfg, now=None):
    """True when the configured interval has elapsed since the last run (or since it was enabled)."""
    if not tcfg.get("on"):
        return False
    now = now or datetime.now()
    try:
        hours = float(tcfg.get("every_hours") or 24)
    except (TypeError, ValueError):
        hours = 24.0
    hours = max(0.1, min(hours, 720.0))
    last = _parse_dt(tcfg.get("last") or "")
    since = _parse_dt(tcfg.get("since") or "")
    base = last or since
    if base is not None and now < base + timedelta(hours=hours):
        return False
    last_try = _parse_dt(tcfg.get("last_try") or "")
    cooldown = timedelta(seconds=min(max(hours * 1800, 60), 1800))
    if last_try and now - last_try < cooldown:
        return False
    return True


def tidy_public():
    t = tidy_of(load_config())
    try:
        every = float(t.get("every_hours") or 24)
    except (TypeError, ValueError):
        every = 24.0
    return {"on": bool(t["on"]), "model": t.get("model") or "", "every_hours": every,
            "last": t.get("last") or "", "last_try": t.get("last_try") or "",
            "last_result": t.get("last_result") or "", "last_error": t.get("last_error") or "",
            "last_model": t.get("last_model") or "", "models": llm.available_models(),
            "providers": llm.available_providers(), "catalog": llm.catalog_info(),
            "custom": llm.custom_providers_public()}


def prune_tidy_model():
    """If the selected model disappeared (custom provider edited/deleted), fall back to auto."""
    spec = (tidy_of(load_config()).get("model") or "").strip()
    if spec and spec not in {m["id"] for m in llm.available_models()}:
        update_tidy(model="")


def open_in_folder(path=""):
    """Open an exported file/folder inside memory-hub's dir in Explorer (or the exports dir)."""
    base = os.path.normcase(os.path.abspath(BASE))
    raw = str(path or "").strip()
    if not raw:
        os.makedirs(hub.EXPORT_DIR, exist_ok=True)
        p = os.path.abspath(hub.EXPORT_DIR)
    else:
        p = os.path.abspath(raw)
        try:
            inside = os.path.commonpath([base, os.path.normcase(p)]) == base
        except ValueError:
            inside = False
        if not inside:
            raise ValueError("只能打开 memory-hub 目录内的位置")
    if os.path.isfile(p):
        if os.name == "nt":
            subprocess.Popen(f'explorer /select,"{p}"')
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(p)])
        return {"opened": p}
    if os.path.isdir(p):
        if hasattr(os, "startfile"):
            os.startfile(p)
        else:
            subprocess.Popen(["xdg-open", p])
        return {"opened": p}
    if not os.path.isdir(os.path.dirname(p)):
        raise ValueError(f"目录不存在：{os.path.dirname(p)}")
    os.makedirs(hub.EXPORT_DIR, exist_ok=True)
    return open_in_folder("")


# --- session watcher settings (config.json "watch") ---
WATCH_DEFAULTS = {"on": True, "auto_handoff": False, "interval": 30}


def watch_of(cfg):
    w = dict(WATCH_DEFAULTS)
    w.update(cfg.get("watch") or {})
    return w


def update_watch(**kw):
    with CFG_LOCK:
        cfg = load_config()
        w = watch_of(cfg)
        w.update(kw)
        cfg["watch"] = w
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CONFIG_PATH)
        return w


def watch_public():
    w = watch_of(load_config())
    st_since = ""
    try:
        st = watcher._load_state()
        st_since = datetime.fromtimestamp(int(st.get("since") or 0) / 1000).isoformat(timespec="seconds")
    except Exception:
        pass
    return {"on": bool(w["on"]), "auto_handoff": bool(w["auto_handoff"]),
            "interval": int(w["interval"]), "since": st_since}


def dispatch_tool(name, a):
    a = a or {}
    if name == "context_brief":
        return hub.context_brief(a.get("project") or "", task=a.get("task", ""), agent=a.get("agent", ""))
    if name == "handoff_save":
        return hub.handoff_save(
            a.get("project") or "", goal=a.get("goal") or "", done=a.get("done", ""),
            next_steps=a.get("next_steps", ""), decisions=a.get("decisions", ""),
            files=a.get("files", ""), open_questions=a.get("open_questions", ""),
            agent=a.get("agent", ""), status=a.get("status", "open"))
    if name == "handoff_load":
        return hub.handoff_load(a.get("project") or "", agent=a.get("agent", ""), limit=int(a.get("limit") or 3))
    if name == "memory_search":
        return hub.memory_search(query=a.get("query", ""), project=a.get("project"),
                                 limit=min(int(a.get("limit") or 10), 50), agent=a.get("agent", ""))
    if name == "memory_save":
        return hub.memory_save(
            a.get("text") or "", project=a.get("project"), topic_key=a.get("topic_key"),
            kind=a.get("kind") or "fact", why=a.get("why") or "", agent=a.get("agent", ""),
            session=a.get("session") or "")
    if name == "memory_events":
        return hub.memory_events(limit=min(int(a.get("limit") or 30), 200))
    if name == "memory_tidy":
        return hub.memory_tidy(agent=a.get("agent") or "auto")
    raise ValueError(f"unknown tool: {name}")


# --- manual AI tidy pipeline (runs in a background thread, state polled by panel) ---
STARTED_AT = time.time()
AI_LOCK = threading.Lock()
AI_STATE = {"running": False, "started_at": None, "finished_at": None,
            "ok": None, "steps": [], "output": "", "error": "", "model": "",
            "days": 7, "cancelled": False, "cancel_requested": False,
            "cancel_message": "", "estimate": None, "run_id": 0}
_PROC_REF = {"proc": None}


def _tidy_snapshot_path():
    return hub.DB_PATH + ".tidy-snap"


def _make_tidy_snapshot():
    """Back up the whole DB before a tidy run so an interrupt can roll it back."""
    path = _tidy_snapshot_path()
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src = hub.connect()
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp, path)


def _restore_tidy_snapshot():
    path = _tidy_snapshot_path()
    if not os.path.exists(path):
        return False
    last_err = None
    for attempt in range(4):
        src = dst = None
        try:
            src = sqlite3.connect(path)
            dst = sqlite3.connect(hub.DB_PATH, timeout=15)
            dst.execute("PRAGMA busy_timeout=15000")
            src.backup(dst)
            try:
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            break
        except sqlite3.OperationalError as e:
            last_err = e
            time.sleep(0.3 * (attempt + 1))
        finally:
            if dst is not None:
                dst.close()
            if src is not None:
                src.close()
    else:
        raise last_err
    try:
        os.remove(path)
    except OSError:
        pass
    return True


def _discard_tidy_snapshot():
    path = _tidy_snapshot_path()
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _kill_proc_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=0x08000000, timeout=10)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _compute_tidy_estimate(days, run_id):
    """Estimate workload (sessions / files / memories) and duration for the running tidy."""
    est = {"ready": False}
    try:
        existing = {}
        try:
            existing = hub.distill_sources()
        except Exception:
            pass
        try:
            docs = sessions.collect_sessions(days=days)
        except Exception:
            docs = []
        todo_s = 0
        for d in docs:
            prev = existing.get(d["key"])
            if prev and not prev.get("error") and prev.get("digest") == d.get("digest"):
                continue
            todo_s += 1
        try:
            fdocs = sessions.collect_memory_sources()
        except Exception:
            fdocs = []
        todo_f = 0
        for d in fdocs:
            prev = existing.get(d["key"])
            if prev and not prev.get("error") and prev.get("digest") == d.get("digest"):
                continue
            todo_f += 1
        memories = 0
        scopes = 0
        projects = 0
        con = hub.connect()
        try:
            rows = con.execute(
                "SELECT i.content, i.topic_id, t.project_id FROM items i JOIN topics t ON t.id=i.topic_id "
                "WHERE i.status='active' AND t.status='active'").fetchall()
            personal_topics = {r["topic_id"] for r in rows if hub.is_personal_memory(r["content"])}
            kept = [r for r in rows if r["topic_id"] not in personal_topics]
            memories = len(kept)
            scopes = len({r["project_id"] for r in kept})
            projects = con.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
        finally:
            con.close()
        sched_s = min(todo_s, ai_distill.MAX_SESSIONS_PER_RUN)
        sched_f = min(todo_f, ai_distill.MAX_FILES_PER_RUN)
        workers = max(1, int(getattr(ai_distill, "MAX_WORKERS", 3)))
        batches = (sched_s + sched_f + workers - 1) // workers
        secs = (15 + batches * 35 + min(scopes, 8) * 7
                + min(projects, 6) * 7 + min(memories, 840) * 0.08)
        est = {"ready": True, "sessions": sched_s, "files": sched_f,
               "total_sessions": todo_s, "total_files": todo_f,
               "memories": memories, "seconds": int(round(max(15, secs) / 5.0) * 5)}
        with AI_LOCK:
            if AI_STATE.get("running") and AI_STATE.get("run_id") == run_id:
                AI_STATE["estimate"] = est
    except Exception:
        logger.exception("tidy estimate failed")
        with AI_LOCK:
            if AI_STATE.get("running") and AI_STATE.get("run_id") == run_id:
                AI_STATE["estimate"] = est


def _run_ai_pipeline(model, trigger="panel-ai", days=7, run_id=0):
    global AI_STATE
    steps = []
    out = ""
    ok = True
    err = ""
    cancelled = False
    env = paths.clean_env()
    env["MEMORY_HUB_MODEL"] = model or ""
    env["MEMORY_HUB_DISTILL_DAYS"] = str(int(days or 0))
    tag = "all" if not int(days or 0) else f"{int(days)}d"
    logger.info("ai pipeline start: trigger=%s days=%s model=%r", trigger, tag, model or "")

    def _is_cancelled():
        return bool(AI_STATE.get("cancel_requested"))

    local = None
    try:
        if not _is_cancelled():
            try:
                local = hub.memory_tidy(agent=trigger, record=False)
                out += json.dumps(local, ensure_ascii=False) + "\n"
            except Exception:
                logger.exception("local tidy failed")
        for script in ("ai_distill.py", "ai_tidy.py", "ai_merge_topics.py", "ai_dream.py"):
            if _is_cancelled():
                cancelled = True
                break
            steps.append(script)
            AI_STATE["steps"] = list(steps)
            kw = {}
            job_out = os.path.join(LOG_DIR, f"job-{os.getpid()}-{script}.out")
            env["MEMORY_HUB_JOB_OUT"] = job_out
            if getattr(sys, "frozen", False):
                # windowed single exe has no stdout pipe; --job writes to MEMORY_HUB_JOB_OUT
                cmd = [sys.executable, "--job", script]
                if os.name == "nt":
                    kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
            else:
                cmd = [sys.executable, os.path.join(BASE, script)]
            script_timeout = 3600 if script == "ai_distill.py" else 240
            proc = None
            so = se = ""
            timed_out = False
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, cwd=BASE, env=env, **kw)
                _PROC_REF["proc"] = proc
                deadline = time.time() + script_timeout
                while proc.poll() is None:
                    if _is_cancelled():
                        cancelled = True
                        break
                    if time.time() > deadline:
                        timed_out = True
                        break
                    time.sleep(0.2)
                if (cancelled or timed_out) and proc.poll() is None:
                    _kill_proc_tree(proc)
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        pass
                try:
                    so, se = proc.communicate(timeout=10)
                except Exception:
                    pass
                out += so or ""
                if os.path.exists(job_out):
                    with open(job_out, encoding="utf-8", errors="replace") as f:
                        out += f.read()
            except Exception as e:
                ok = False
                err = f"{type(e).__name__}: {e}"
            finally:
                _PROC_REF["proc"] = None
                if os.path.exists(job_out):
                    try:
                        os.remove(job_out)
                    except OSError:
                        pass
            if cancelled:
                break
            if not ok:
                break
            if timed_out:
                ok = False
                err = f"{script} 超时（{script_timeout} 秒）"
                break
            if proc is None or proc.returncode != 0:
                ok = False
                err = (se or so or "").strip()[-400:]
                break
    except Exception as e:
        ok = False
        err = f"{type(e).__name__}: {e}"

    if cancelled or _is_cancelled():
        restore_err = ""
        restored = False
        try:
            restored = _restore_tidy_snapshot()
        except Exception as e:
            logger.exception("tidy rollback failed")
            restore_err = f"{type(e).__name__}: {e}"
        done_at = datetime.now().isoformat(timespec="seconds")
        try:
            update_tidy(last_try=done_at, last_result="cancelled", last_error="")
        except Exception:
            logger.exception("recording tidy cancellation failed")
        if restore_err:
            msg = f"已中断，但回滚失败：{restore_err}"
        elif restored:
            msg = "已中断，改动已自动回滚"
        else:
            msg = "已中断"
        logger.info("ai pipeline cancelled: %s", msg)
        with AI_LOCK:
            AI_STATE.update({"running": False, "finished_at": hub.now(), "ok": False,
                             "cancelled": True, "cancel_requested": False,
                             "output": out.strip()[-1200:], "error": restore_err,
                             "cancel_message": msg})
            AI_STATE["last_result"] = "cancelled"
        return

    _discard_tidy_snapshot()
    if ok:
        used = model or ""
        for line in out.splitlines():
            if line.startswith("model:"):
                used = line.split(":", 1)[1].strip()
                break
    else:
        used = model or ""
    done_at = datetime.now().isoformat(timespec="seconds")
    stats = {}
    for line in out.splitlines():
        if line.startswith("stats:"):
            try:
                part = json.loads(line.split(":", 1)[1])
            except Exception:
                continue
            for k in ("grouped", "topics", "dream_merged", "archived", "personal_skipped",
                      "distilled_added", "distilled_sessions", "distilled_files"):
                stats[k] = int(stats.get(k) or 0) + int(part.get(k) or 0)
    try:
        if ok:
            update_tidy(last=done_at, last_try=done_at, last_result="ok", last_error="", last_model=used)
        else:
            update_tidy(last_try=done_at, last_result="failed", last_error=err[:300], last_model=used)
        if ok or (local or {}).get("merged") or stats.get("distilled_added"):
            try:
                hub.record_tidy_run(actor=trigger, merged=(local or {}).get("merged") or 0,
                                    grouped=stats.get("grouped") or 0, topics=stats.get("topics") or 0,
                                    pending=(local or {}).get("pending") or 0, note=used,
                                    dream_merged=stats.get("dream_merged") or 0,
                                    archived=stats.get("archived") or 0,
                                    distilled=stats.get("distilled_added") or 0,
                                    distilled_sources=(stats.get("distilled_sessions") or 0) +
                                                       (stats.get("distilled_files") or 0))
            except Exception:
                logger.exception("recording tidy run failed")
    except Exception:
        logger.exception("recording tidy result failed")
    with AI_LOCK:
        AI_STATE.update({"running": False, "finished_at": hub.now(), "ok": ok,
                         "cancelled": False, "cancel_requested": False, "cancel_message": "",
                         "output": out.strip()[-1200:], "error": err})
        AI_STATE["last_result"] = "ok" if ok else "failed"


def start_ai_pipeline(model=None, trigger="panel-ai", days=7):
    if model is None:
        model = tidy_of(load_config()).get("model") or ""
    try:
        days = max(0, int(days)) if days not in (None, "") else 7
    except (TypeError, ValueError):
        days = 7
    with AI_LOCK:
        if AI_STATE["running"]:
            return {"started": False, "running": True}
        try:
            _discard_tidy_snapshot()
            _make_tidy_snapshot()
        except Exception as e:
            logger.exception("tidy snapshot failed")
            return {"started": False, "running": False, "error": f"无法建立回滚快照：{e}"}
        run_id = int(AI_STATE.get("run_id") or 0) + 1
        AI_STATE.update({"running": True, "started_at": hub.now(), "finished_at": None,
                         "ok": None, "steps": [], "output": "", "error": "", "model": model,
                         "days": days, "cancelled": False, "cancel_requested": False,
                         "cancel_message": "", "estimate": {"ready": False}, "run_id": run_id})
    threading.Thread(target=_compute_tidy_estimate, args=(days, run_id), daemon=True).start()
    threading.Thread(target=_run_ai_pipeline, args=(model, trigger, days, run_id), daemon=True).start()
    return {"started": True, "running": True, "model": model, "days": days}


def cancel_ai_pipeline():
    """Request interruption of the running tidy; the pipeline rolls back its DB snapshot."""
    with AI_LOCK:
        if not AI_STATE.get("running"):
            return {"cancelled": False, "running": False}
        AI_STATE["cancel_requested"] = True
    return {"cancelled": True, "cancelling": True}


def update_settings_public():
    u = updater.update_config()
    return {"auto": u["auto"], "last_check": u["last_check"], "mirrors": u["mirrors"]}


def _scheduler_loop():
    """Tick once a minute; run the AI tidy when the daily due time has passed (magpie-style)."""
    time.sleep(60)
    while True:
        try:
            t = tidy_of(load_config())
            if tidy_due(t) and not AI_STATE["running"]:
                logger.info("scheduled tidy due; starting model=%r", t.get("model") or "")
                start_ai_pipeline(t.get("model") or "", trigger="scheduled-ai")
        except Exception:
            logger.exception("scheduler tick failed")
        time.sleep(60)


def _watch_loop():
    """Poll WorkBuddy transcripts; auto-export interruption handoff cards when enabled."""
    time.sleep(20)
    while True:
        w = watch_of(load_config())
        if w.get("on"):
            try:
                watcher.scan(allow_auto=bool(w.get("auto_handoff", False)))
            except Exception:
                logger.exception("session watcher tick failed")
        time.sleep(max(10, int(w.get("interval") or 30)))


def _update_loop():
    """Auto-check GitHub Releases after startup and then daily; downloads in the background."""
    time.sleep(60)
    while True:
        try:
            if updater.update_config().get("auto", True) and updater.check_due():
                updater.start_check(auto_download=True)
        except Exception:
            logger.exception("update check tick failed")
        time.sleep(900)


class Handler(BaseHTTPRequestHandler):
    server_version = f"memory-hub/{version.VERSION}"

    def log_message(self, fmt, *args):
        logger.info("%s %s", self.address_string(), fmt % args)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _authorized(self):
        token = self.headers.get("x-hub-token", "")
        return token and secrets.compare_digest(token, self.server.token)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(RES, "panel.html"), encoding="utf-8") as f:
                    html = f.read()
                meta = f'<meta name="hub-token" content="{self.server.token}">'
                html = html.replace("</head>", meta + "\n</head>", 1)
            except OSError:
                self._send(500, "panel.html missing", "text/plain; charset=utf-8")
                return
            self._send(200, html, "text/html; charset=utf-8")
            return
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            if path == "/api/status":
                self._json(200, {"ok": True, "version": version.VERSION, "pid": os.getpid(),
                                 "port": self.server.server_port,
                                 "started_at": int(STARTED_AT),
                                 "uptime_sec": int(time.time() - STARTED_AT),
                                 "ai_tidy": AI_STATE,
                                 "counts": hub.panel_summary()["counts"]})
                return
            if path == "/api/update/state":
                self._json(200, {"ok": True, **updater.public_state()})
                return
            if path == "/api/panel/summary":
                self._json(200, {"ok": True, **hub.panel_summary()})
                return
            if path == "/api/panel/agents":
                self._json(200, {"ok": True, **hub.panel_agents()})
                return
            if path == "/api/panel/agents_config":
                self._json(200, {"ok": True, **agents.status_all()})
                return
            if path == "/api/panel/agent_icons":
                force = (qs.get("refresh") or ["0"])[0] == "1"
                self._json(200, {"ok": True, "icons": agents.agent_icons_public(force=force)})
                return
            if path == "/api/panel/list":
                kind = (qs.get("kind") or ["events"])[0]
                limit = min(int((qs.get("limit") or ["50"])[0]), 500)
                offset = max(int((qs.get("offset") or ["0"])[0] or 0), 0)
                topic = (qs.get("topic") or [""])[0]
                agent = (qs.get("agent") or [""])[0]
                status = (qs.get("status") or [""])[0]
                self._json(200, {"ok": True, **hub.panel_list(
                    kind, limit, topic=topic or None, agent=agent or None, offset=offset,
                    status=status or None)})
                return
            if path == "/api/settings":
                self._json(200, {"ok": True, **autostart.info(), "tidy": tidy_public(),
                                 "watch": watch_public(), "update": update_settings_public()})
                return
            if path == "/api/sessions":
                self._json(200, {"ok": True, **watcher.list_sessions()})
                return
            if path == "/api/handoff_brief":
                hid = int((qs.get("id") or ["0"])[0])
                self._json(200, {"ok": True, "handoff_id": hid, "text": hub.handoff_brief_text(hid)})
                return
            if path == "/api/topic":
                tid = int((qs.get("id") or ["0"])[0])
                self._json(200, {"ok": True, **hub.topic_detail(tid)})
                return
            self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            logger.exception("GET %s", path)
            self._json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        if not self._authorized():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            body = self._body()
            if path.startswith("/api/tool/"):
                name = path[len("/api/tool/"):]
                result = dispatch_tool(name, body)
                self._json(200, {"ok": True, "result": result})
                return
            if path == "/api/panel/resolve":
                r = hub.resolve_pending(int(body.get("id") or 0), bool(body.get("accept")))
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/tidy":
                r = hub.memory_tidy(agent=body.get("agent") or "panel")
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/ai_tidy":
                days = body.get("days")
                if days is None and str(body.get("range") or "") == "all":
                    days = 0
                self._json(200, {"ok": True, **start_ai_pipeline(body.get("model"), days=7 if days is None else days)})
                return
            if path == "/api/panel/ai_tidy_cancel":
                self._json(200, {"ok": True, **cancel_ai_pipeline()})
                return
            if path == "/api/panel/handoff_status":
                r = hub.handoff_set_status(int(body.get("id") or 0),
                                           str(body.get("status") or ""), actor="panel")
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/handoff_status_many":
                r = hub.handoff_set_status_many(body.get("ids") or [],
                                                str(body.get("status") or "done"), actor="panel")
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/items_delete":
                r = hub.memory_delete(body.get("ids") or [], actor="panel")
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/items_restore":
                r = hub.memory_restore(body.get("ids") or [], actor="panel")
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/undo_tidy":
                r = hub.dream_undo()
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/sessions/scan":
                self._json(200, {"ok": True, **watcher.scan(allow_auto=bool(watch_of(load_config()).get("auto_handoff", False)))})
                return
            if path == "/api/sessions/export":
                r = watcher.export_session(str(body.get("session_id") or ""),
                                           write_md=not bool(body.get("no_md")))
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/sessions/delete":
                r = watcher.delete_sessions(body.get("session_ids") or [],
                                            mode=str(body.get("mode") or "origin"))
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/sessions/ai":
                hid = int(body.get("handoff_id") or 0)
                r = watcher.refine(hid, spec=(body.get("model") or tidy_of(load_config()).get("model") or ""))
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/handoff_export_md":
                r = hub.handoff_export_md(int(body.get("id") or 0))
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/panel/export_items":
                topic = str(body.get("topic") or "").strip()
                agent = str(body.get("agent") or "").strip()
                r = hub.items_export_md(topic=topic or None, agent=agent or None)
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/open_folder":
                self._json(200, {"ok": True, **open_in_folder(body.get("path") or "")})
                return
            if path == "/api/settings/watch":
                kw = {}
                if "on" in body:
                    kw["on"] = bool(body.get("on"))
                if "auto_handoff" in body:
                    kw["auto_handoff"] = bool(body.get("auto_handoff"))
                if kw:
                    update_watch(**kw)
                self._json(200, {"ok": True, "watch": watch_public()})
                return
            if path == "/api/settings/autostart":
                enabled = bool(body.get("enabled"))
                autostart.set_enabled(enabled)
                self._json(200, {"ok": True, **autostart.info()})
                return
            if path == "/api/update/check":
                self._json(200, {"ok": True, **updater.start_check(auto_download=True)})
                return
            if path == "/api/update/download":
                self._json(200, {"ok": True, **updater.start_download()})
                return
            if path == "/api/update/apply":
                r = updater.apply()
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/settings/update":
                kw = {}
                if "auto" in body:
                    kw["auto"] = bool(body.get("auto"))
                if "mirrors" in body:
                    kw["mirrors"] = body.get("mirrors")
                if kw:
                    updater.set_update_config(**kw)
                self._json(200, {"ok": True, "update": update_settings_public()})
                return
            if path == "/api/settings/tidy":
                kw = {}
                if "on" in body:
                    kw["on"] = bool(body.get("on"))
                    if kw["on"] and not tidy_of(load_config()).get("on"):
                        kw["since"] = datetime.now().isoformat(timespec="seconds")
                if "every_hours" in body:
                    try:
                        every = float(body.get("every_hours"))
                    except (TypeError, ValueError):
                        raise ValueError("every_hours must be a number")
                    if not 0.1 <= every <= 720:
                        raise ValueError("every_hours must be 0.1-720")
                    kw["every_hours"] = round(every, 3)
                if "model" in body:
                    spec = str(body.get("model") or "").strip()
                    ids = {m["id"] for m in llm.available_models()}
                    if spec and spec not in ids:
                        raise ValueError(f"model not available: {spec}")
                    kw["model"] = spec
                if kw:
                    update_tidy(**kw)
                self._json(200, {"ok": True, "tidy": tidy_public()})
                return
            if path == "/api/settings/models_import":
                r = llm.import_from_magpie()
                self._json(200, {"ok": True, **r, "tidy": tidy_public()})
                return
            if path == "/api/panel/import_magpie":
                r = hub.import_from_magpie()
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/settings/providers/fetch_models":
                pid = str(body.get("id") or "").strip()
                key = str(body.get("key") or "").strip()
                if pid and not key:
                    key = llm.custom_secret_key(pid)
                r = llm.fetch_models(body.get("api"), body.get("base_url"), key)
                self._json(200, {"ok": True, **r})
                return
            if path == "/api/settings/providers/save":
                r = llm.save_custom_provider(body)
                prune_tidy_model()
                self._json(200, {"ok": True, "provider": r, "tidy": tidy_public()})
                return
            if path == "/api/settings/providers/delete":
                r = llm.delete_custom_provider(body.get("id"))
                prune_tidy_model()
                self._json(200, {"ok": True, **r, "tidy": tidy_public()})
                return
            if path == "/api/panel/agents_toggle":
                aid = str(body.get("agent") or "")
                enabled = bool(body.get("enabled"))
                st = agents.set_enabled(aid, enabled)
                r = agents.sync_all(aid) if enabled else agents.remove_all(aid)
                self._json(200, {"ok": True, "agent": st, **r, **agents.status_all()})
                return
            if path == "/api/panel/agents_sync":
                act = str(body.get("action") or "sync")
                aid = body.get("agent") or None
                if act == "remove":
                    r = agents.remove_all(aid)
                else:
                    r = agents.sync_all(aid)
                self._json(200, {"ok": True, **r})
                return
            self._json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            logger.exception("POST %s", path)
            self._json(500, {"ok": False, "error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, token):
        super().__init__(addr, Handler)
        self.token = token


_INSTANCE_LOCK = None


def _acquire_instance_lock(port):
    """Only one kernel per port may run; False means another one is alive."""
    global _INSTANCE_LOCK
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            h = k32.CreateMutexW(None, False, f"Local\\memory-hub-kernel-{int(port)}")
            err = ctypes.get_last_error()
            if not h:
                logger.warning("CreateMutex failed (err=%s); continuing without instance lock", err)
                return True
            if err == 183:  # ERROR_ALREADY_EXISTS
                k32.CloseHandle(h)
                return False
            _INSTANCE_LOCK = h
            return True
        except Exception:
            logger.exception("instance lock failed; continuing without it")
            return True
    try:
        import fcntl
        os.makedirs(hub.DATA_DIR, exist_ok=True)
        f = open(os.path.join(hub.DATA_DIR, f"kernel-{int(port)}.lock"), "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _INSTANCE_LOCK = f
        return True
    except OSError:
        return False
    except Exception:
        return True


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    cfg = load_config()
    port = int(cfg["port"])
    if not _acquire_instance_lock(port):
        logger.info("another kernel is already running on port %s; exiting", port)
        return
    hub.init_db()
    if os.path.exists(_tidy_snapshot_path()):
        try:
            _restore_tidy_snapshot()
            hub.init_db()
            logger.info("restored tidy snapshot left by an interrupted run")
        except Exception:
            logger.exception("restoring leftover tidy snapshot failed")
    try:
        srv = Server(("127.0.0.1", port), cfg["token"])
    except OSError as e:
        logger.info("port %s unavailable (%s); exiting", port, e)
        return
    logger.info("memory-hub kernel started on 127.0.0.1:%s pid=%s", port, os.getpid())
    updater.init()
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    threading.Thread(target=_watch_loop, daemon=True).start()
    threading.Thread(target=_update_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        logger.info("memory-hub kernel stopped")


if __name__ == "__main__":
    main()
