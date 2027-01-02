"""In-app updater: check GitHub Releases, download via mirror-first, apply via helper script.

Flow: check() -> downloads to updates/vX.Y.Z/ in a background thread -> apply() spawns a
detached PowerShell helper that waits for this process to exit, swaps both exes, deletes
the downloaded packages and old exe backups, then restarts memory-hub.exe.
"""
import hashlib
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import paths
import version

BASE = paths.BASE
UPDATE_DIR = os.path.join(BASE, "updates")
CFG_PATH = os.path.join(BASE, "config.json")
LOG_DIR = os.path.join(BASE, "logs")

REPO = "kelisidina725/Memory-Hub"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
ATOM_URL = f"https://github.com/{REPO}/releases.atom"
EXES = ("memory-hub.exe",)
SUMS_NAME = "SHA256SUMS.txt"
DEFAULT_MIRRORS = ["https://ghfast.top/", "https://gh-proxy.com/", "https://ghproxy.net/"]
CHECK_INTERVAL_HOURS = 24
CHUNK = 64 * 1024
USER_AGENT = f"memory-hub/{version.VERSION}"

logger = logging.getLogger("memory-hub.update")

CFG_LOCK = threading.Lock()
LOCK = threading.RLock()

STATE = {
    "status": "idle",  # idle | checking | update_available | downloading | ready | applying | up_to_date | error
    "current": version.VERSION,
    "latest": "",
    "notes": "",
    "url": "",
    "published_at": "",
    "assets": [],
    "progress": {"asset": "", "index": 0, "count": 0, "done": 0, "total": 0, "percent": 0, "speed": 0, "source": ""},
    "checked_at": 0,
    "downloaded_at": 0,
    "error": "",
}


# --- config.json "update" section -------------------------------------------------

def _load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cfg(cfg):
    os.makedirs(BASE, exist_ok=True)
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CFG_PATH)


def _norm_mirrors(items):
    out = []
    for m in items or []:
        s = str(m or "").strip()
        if s.startswith(("http://", "https://")) and s not in out:
            out.append(s)
    return out


def update_config():
    u = {"auto": True, "last_check": "", "mirrors": list(DEFAULT_MIRRORS)}
    raw = _load_cfg().get("update") or {}
    u.update(raw)
    u["auto"] = bool(u.get("auto", True))
    u["mirrors"] = _norm_mirrors(raw.get("mirrors")) or list(DEFAULT_MIRRORS)
    return u


def set_update_config(**kw):
    with CFG_LOCK:
        cfg = _load_cfg()
        u = update_config_from(cfg)
        if "auto" in kw:
            u["auto"] = bool(kw["auto"])
        if "last_check" in kw:
            u["last_check"] = str(kw["last_check"] or "")
        if "mirrors" in kw:
            ms = _norm_mirrors(kw["mirrors"])
            if ms:
                u["mirrors"] = ms
        cfg["update"] = u
        _save_cfg(cfg)
        return u


def update_config_from(cfg):
    u = {"auto": True, "last_check": "", "mirrors": list(DEFAULT_MIRRORS)}
    raw = (cfg or {}).get("update") or {}
    u.update(raw)
    u["auto"] = bool(u.get("auto", True))
    u["mirrors"] = _norm_mirrors(raw.get("mirrors")) or list(DEFAULT_MIRRORS)
    return u


# --- helpers ----------------------------------------------------------------------

def _now_ms():
    return int(time.time() * 1000)


def _iso_now():
    return datetime.now().isoformat(timespec="seconds")


def _sources(url, mirrors):
    out = []
    for m in mirrors:
        if "{url}" in m:
            out.append(m.replace("{url}", url))
        else:
            out.append(m.rstrip("/") + "/" + url)
    if url:
        out.append(url)
    return out


def _req(url):
    return urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json, */*",
    })


def _http_json(url, timeout=10):
    try:
        with urllib.request.urlopen(_req(url), timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError("仓库还没有发布任何版本") from e
        if e.code in (403, 429):
            raise RuntimeError("GitHub API 访问受限（可能触发限流），请稍后再试") from e
        raise RuntimeError(f"HTTP {e.code}") from e


def _fetch_sums(url, mirrors):
    """Fetch SHA256SUMS.txt, trying every source until one lists both exe checksums.

    A mirror may answer with a stale/empty body, so a readable response alone is not enough.
    """
    last = None
    for src in _sources(url, mirrors):
        try:
            with urllib.request.urlopen(_req(src), timeout=15) as r:
                sums = _parse_checksums(r.read(512 * 1024))
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        if all(len(sums.get(n, "")) == 64 for n in EXES):
            return sums
        last = RuntimeError(f"{SUMS_NAME} 缺少所需校验值")
    raise RuntimeError(str(last or f"{SUMS_NAME} 下载失败"))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _public():
    with LOCK:
        return json.loads(json.dumps(STATE))


def public_state():
    s = _public()
    s["current"] = version.VERSION
    s["frozen"] = bool(getattr(sys, "frozen", False))
    cfg = update_config()
    s["auto"] = cfg["auto"]
    s["last_check"] = cfg["last_check"]
    s["mirrors"] = cfg["mirrors"]
    return s


def _set(**kw):
    with LOCK:
        STATE.update(kw)


def _set_progress(**kw):
    with LOCK:
        STATE["progress"].update(kw)


# --- check ------------------------------------------------------------------------

def check_due(now=None):
    if STATE["status"] in ("checking", "downloading", "ready", "applying"):
        return False
    last = update_config().get("last_check") or ""
    if not last:
        return True
    try:
        dt = datetime.fromisoformat(last)
    except Exception:
        return True
    return (now or datetime.now()) - dt >= timedelta(hours=CHECK_INTERVAL_HOURS)


def start_check(auto_download=True):
    with LOCK:
        st = STATE["status"]
        if st in ("checking", "downloading", "applying"):
            return {"started": False, "status": st}
        if st == "ready":
            return {"started": False, "status": st}
        STATE.update({"status": "checking", "error": ""})
    threading.Thread(target=_check_job, args=(auto_download,), daemon=True).start()
    return {"started": True, "status": "checking"}


def _check_job(auto_download):
    tag = ""
    notes = ""
    url = ""
    published = ""
    assets = []
    api_err = ""
    try:
        rel = _http_json(API_LATEST)
        tag = str(rel.get("tag_name") or "").lstrip("vV")
        if not tag:
            raise RuntimeError("发布信息缺少版本号")
        notes = str(rel.get("body") or "")[:4000]
        url = str(rel.get("html_url") or "")
        published = str(rel.get("published_at") or "")
        if version.is_newer(tag, version.VERSION):
            assets = _resolve_assets(rel)
    except Exception as e:  # noqa: BLE001 - API may be rate limited; fall back to the atom feed
        api_err = str(e)
        logger.info("update api check failed (%s), trying release feed", api_err)
        try:
            feed = _latest_from_atom()
            tag = feed["tag"]
            notes = feed["notes"]
            url = feed["url"]
            published = feed["published_at"]
            assets = feed["assets"]
        except Exception as e2:  # noqa: BLE001
            if str(e2) == "仓库还没有发布任何版本":
                msg = str(e2)
            elif api_err == str(e2):
                msg = api_err
            else:
                msg = f"{api_err}；备用源：{e2}"
            _set(status="error", error=f"检测更新失败：{msg}")
            return
    _set(checked_at=_now_ms())
    try:
        set_update_config(last_check=_iso_now())
    except Exception:  # noqa: BLE001
        logger.exception("saving last_check failed")
    if not version.is_newer(tag, version.VERSION):
        _set(status="up_to_date", latest=tag, notes="", url="", published_at="",
             assets=[], error="", downloaded_at=0)
        return
    _set(status="update_available", latest=tag, notes=notes, url=url, published_at=published,
         assets=assets, error="", downloaded_at=0)
    if auto_download:
        _download_job(tag, assets)


def _latest_from_atom():
    """Release info without the GitHub API (avoids the 60/h unauthenticated rate limit).

    Mirrors may serve a stale or empty cached feed, so every source is consulted and the
    newest parseable entry wins; an empty feed only counts when no source has an entry.
    """
    mirrors = update_config()["mirrors"]
    ns = {"a": "http://www.w3.org/2005/Atom"}
    best = None  # (version tuple, info dict)
    last = None
    empty = False
    for src in _sources(ATOM_URL, mirrors):
        try:
            with urllib.request.urlopen(_req(src), timeout=15) as r:
                raw = r.read(2 * 1024 * 1024)
        except Exception as e:  # noqa: BLE001 - try next mirror
            last = e
            continue
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            last = RuntimeError(f"发布信息格式异常（{e}）")
            continue
        entry = root.find("a:entry", ns)
        if entry is None:
            empty = True
            continue
        tag = (entry.findtext("a:title", default="", namespaces=ns) or "").strip().lstrip("vV")
        parsed = version.parse(tag)
        if not tag or parsed is None:
            continue
        if best is not None and parsed <= best[0]:
            continue
        content = entry.findtext("a:content", default="", namespaces=ns) or ""
        best = (parsed, {
            "tag": tag,
            "notes": re.sub(r"<[^>]+>", "", html.unescape(content)).strip()[:4000],
            "url": f"https://github.com/{REPO}/releases/tag/v{tag}",
            "published_at": entry.findtext("a:updated", default="", namespaces=ns) or "",
        })
    if best is None:
        if empty:
            raise RuntimeError("仓库还没有发布任何版本")
        raise RuntimeError(f"无法访问发布信息（{last}）")
    info = best[1]
    tag = info["tag"]
    if not version.is_newer(tag, version.VERSION):
        info["assets"] = []
        return info
    sums = _fetch_sums(f"https://github.com/{REPO}/releases/download/v{tag}/{SUMS_NAME}", mirrors)
    assets = []
    for name in EXES:
        sha = sums.get(name, "")
        if len(sha) != 64:
            raise RuntimeError(f"发布缺少 {name} 的 SHA-256 校验值（digest 或 {SUMS_NAME}）")
        assets.append({"name": name, "size": 0, "sha256": sha,
                       "url": f"https://github.com/{REPO}/releases/download/v{tag}/{name}"})
    info["assets"] = assets
    return info


def _parse_checksums(raw):
    out = {}
    for line in raw.decode("utf-8", "ignore").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and len(parts[0]) == 64:
            out[parts[-1].lstrip("*")] = parts[0].lower()
    return out


def _resolve_assets(rel):
    by_name = {}
    for a in rel.get("assets") or []:
        name = str(a.get("name") or "")
        if name in EXES or name == SUMS_NAME:
            by_name[name] = a
    missing = [n for n in EXES if n not in by_name]
    if missing:
        raise RuntimeError("发布缺少文件：" + "、".join(missing))
    sums = {}
    if SUMS_NAME in by_name:
        try:
            sums = _fetch_sums(str(by_name[SUMS_NAME].get("browser_download_url") or ""),
                               update_config()["mirrors"])
        except Exception as e:  # noqa: BLE001
            logger.info("fetching %s failed: %s", SUMS_NAME, e)
    out = []
    for name in EXES:
        a = by_name[name]
        digest = str(a.get("digest") or "").strip().lower()
        sha = digest.split("sha256:", 1)[1] if digest.startswith("sha256:") else ""
        if len(sha) != 64:
            sha = sums.get(name, "")
        if len(sha) != 64:
            raise RuntimeError(f"发布缺少 {name} 的 SHA-256 校验值（digest 或 {SUMS_NAME}）")
        out.append({"name": name, "url": str(a.get("browser_download_url") or ""),
                    "size": int(a.get("size") or 0), "sha256": sha})
    return out


# --- download ---------------------------------------------------------------------

def start_download():
    with LOCK:
        st = STATE["status"]
        if st in ("downloading", "checking", "applying", "ready"):
            return {"started": False, "status": st}
        tag = STATE["latest"]
        assets = list(STATE["assets"])
    if not tag or not assets:
        return {"started": False, "status": st, "error": "请先检查更新"}
    _set(status="downloading", error="")
    threading.Thread(target=_download_job, args=(tag, assets), daemon=True).start()
    return {"started": True, "status": "downloading"}


def _download_job(tag, assets):
    _set(status="downloading", error="", downloaded_at=0)
    dest_dir = os.path.join(UPDATE_DIR, "v" + tag)
    total = sum(int(a.get("size") or 0) for a in assets)
    _set_progress(asset="", index=0, count=len(assets), done=0, total=total,
                  percent=0, speed=0, source="")
    try:
        if os.path.isdir(dest_dir):
            shutil.rmtree(dest_dir, ignore_errors=True)
        os.makedirs(dest_dir, exist_ok=True)
        try:
            free = shutil.disk_usage(dest_dir).free
            if total and free < total * 1.2:
                raise RuntimeError(f"磁盘空间不足（需要约 {total // (1024 * 1024) + 1} MB）")
        except OSError:
            pass
        mirrors = update_config()["mirrors"]
        used = []
        done_base = 0
        with LOCK:
            started_at = time.time()
        for idx, a in enumerate(assets):
            name = a["name"]
            errors = []
            ok = False
            for src in _sources(a.get("url") or "", mirrors):
                part = os.path.join(dest_dir, name + ".part")
                final = os.path.join(dest_dir, name)
                host = _host(src)
                _set_progress(asset=name, index=idx + 1, source=host, done=done_base)
                try:
                    _stream(src, part, a, done_base, started_at)
                    got = _sha256_file(part)
                    if got.lower() != str(a["sha256"]).lower():
                        raise RuntimeError("SHA-256 校验不一致")
                    os.replace(part, final)
                except Exception as e:  # noqa: BLE001 - try next mirror
                    errors.append(f"{host}: {e}")
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                    continue
                ok = True
                used.append({"name": name, "source": src, "size": int(a.get("size") or 0),
                             "sha256": a["sha256"], "url": a.get("url") or ""})
                break
            if not ok:
                raise RuntimeError(f"{name} 全部下载源均失败（{'; '.join(errors[-3:])}）")
            done_base += int(a.get("size") or 0)
        manifest = {
            "version": tag, "downloaded_at": _iso_now(),
            "notes": STATE.get("notes") or "", "url": STATE.get("url") or "",
            "published_at": STATE.get("published_at") or "",
            "assets": [{"name": u["name"], "sha256": u["sha256"], "size": u["size"],
                        "url": u["url"]} for u in used],
            "sources": {u["name"]: u["source"] for u in used},
        }
        tmp = os.path.join(dest_dir, "manifest.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        os.replace(tmp, os.path.join(dest_dir, "manifest.json"))
        _set_progress(percent=100, done=total or done_base, speed=0)
        _set(status="ready", downloaded_at=_now_ms(), error="",
             assets=[{"name": a["name"], "url": a.get("url") or "", "size": int(a.get("size") or 0),
                      "sha256": a["sha256"]} for a in assets])
        logger.info("update v%s downloaded to %s", tag, dest_dir)
    except Exception as e:  # noqa: BLE001
        logger.info("update download failed: %s", e)
        shutil.rmtree(dest_dir, ignore_errors=True)
        _set(status="error", error=f"下载更新失败：{e}", downloaded_at=0)


def _host(src):
    try:
        return (urllib.parse.urlsplit(src).hostname or src).replace("www.", "")
    except Exception:  # noqa: BLE001
        return src


def _stream(src, part, asset, done_base, started_at):
    expected = int(asset.get("size") or 0)
    with urllib.request.urlopen(_req(src), timeout=20) as r, open(part, "wb") as f:
        header_len = int(r.headers.get("Content-Length") or 0) or expected
        read = 0
        last = 0.0
        while True:
            chunk = r.read(CHUNK)
            if not chunk:
                break
            f.write(chunk)
            read += len(chunk)
            now = time.time()
            if now - last >= 0.2:
                last = now
                elapsed = max(now - started_at, 0.001)
                total = STATE["progress"].get("total") or 0
                if not total and header_len:
                    total = done_base + header_len
                done = done_base + read
                _set_progress(done=done, percent=min(99, int(done * 100 / total)) if total else 0,
                              speed=int(done / elapsed))
    if not read:
        raise RuntimeError("返回内容为空")
    if expected and read != expected:
        raise RuntimeError(f"文件大小不符（期望 {expected}，实际 {read}）")


# --- apply ------------------------------------------------------------------------

def _stage_dir(tag):
    return os.path.join(UPDATE_DIR, "v" + tag)


def _read_manifest(sdir):
    try:
        with open(os.path.join(sdir, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def apply():
    if not getattr(sys, "frozen", False):
        raise RuntimeError("源码运行模式不支持自动替换，请重新构建 exe 后再更新")
    with LOCK:
        if STATE["status"] == "applying":
            return {"started": False, "status": "applying"}
        if STATE["status"] != "ready":
            raise RuntimeError("尚未下载完成，无法应用更新")
        tag = STATE["latest"]
        STATE["status"] = "applying"
        STATE["error"] = ""
    try:
        sdir = _stage_dir(tag)
        man = _read_manifest(sdir)
        if not man or str(man.get("version") or "") != tag:
            raise RuntimeError("更新包清单缺失或损坏，请重新下载")
        names = []
        for a in man.get("assets") or []:
            p = os.path.join(sdir, a["name"])
            if a["name"] not in EXES or not os.path.isfile(p):
                raise RuntimeError(f"更新包缺少 {a.get('name')}")
            if _sha256_file(p).lower() != str(a.get("sha256") or "").lower():
                raise RuntimeError(f"更新包校验失败：{a['name']}，请重新下载")
            names.append(a["name"])
        if sorted(names) != sorted(EXES):
            raise RuntimeError("更新包文件不完整，请重新下载")
        ps1 = _write_helper(sdir, tag)
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden",
                              "-ExecutionPolicy", "Bypass", "-File", ps1],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags,
                             env=paths.clean_env())
        else:
            raise RuntimeError("自动更新目前仅支持 Windows")
        threading.Timer(2.0, lambda: os._exit(0)).start()
        logger.info("update helper spawned for v%s, exiting kernel", tag)
        return {"started": True, "status": "applying", "latest": tag}
    except Exception:
        with LOCK:
            if STATE["status"] == "applying":
                STATE["status"] = "ready"
        raise


def _ps_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


PS_TEMPLATE = r"""$ErrorActionPreference = 'SilentlyContinue'
$targetDir = __TARGET__
$staging = __STAGING__
$log = __LOG__
$pids = __PIDS__
$files = __FILES__
function Write-Log([string]$m) {
  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) -Encoding UTF8 } catch {}
}
Write-Log ("update helper start, target=" + $targetDir + " staging=" + $staging)
foreach ($p in $pids) {
  try {
    $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
    if ($proc) { [void]$proc.WaitForExit(15000) }
  } catch {}
}
Start-Sleep -Milliseconds 400
foreach ($name in @('memory-hub', 'memory-hub-mcp')) {
  for ($i = 0; $i -lt 30; $i++) {
    $ps = Get-Process -Name $name -ErrorAction SilentlyContinue
    if (-not $ps) { break }
    $ps | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300
  }
}
$failed = $false
foreach ($f in $files) {
  $dst = Join-Path $targetDir $f
  $src = Join-Path $staging $f
  $bak = $dst + '.old'
  if (-not (Test-Path -LiteralPath $src)) { Write-Log ("missing staged file: " + $f); $failed = $true; break }
  Remove-Item -LiteralPath $bak -Force -ErrorAction SilentlyContinue
  $moved = $false
  if (Test-Path -LiteralPath $dst) {
    for ($i = 0; $i -lt 30; $i++) {
      try { Move-Item -LiteralPath $dst -Destination $bak -Force -ErrorAction Stop; $moved = $true; break } catch { Start-Sleep -Milliseconds 300 }
    }
    if (-not $moved) { Write-Log ("locked, cannot move: " + $f); $failed = $true; break }
  }
  $ok = $false
  for ($i = 0; $i -lt 30; $i++) {
    try { Move-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop; $ok = $true; break } catch { Start-Sleep -Milliseconds 300 }
  }
  if (-not $ok) {
    Write-Log ("cannot install: " + $f)
    if ((Test-Path -LiteralPath $bak) -and (-not (Test-Path -LiteralPath $dst))) {
      Move-Item -LiteralPath $bak -Destination $dst -Force -ErrorAction SilentlyContinue
    }
    $failed = $true
    break
  }
  Write-Log ("installed: " + $f)
}
if ($failed) {
  foreach ($f in $files) {
    $dst = Join-Path $targetDir $f
    $bak = $dst + '.old'
    if (Test-Path -LiteralPath $bak) {
      Copy-Item -LiteralPath $bak -Destination $dst -Force -ErrorAction SilentlyContinue
      Remove-Item -LiteralPath $bak -Force -ErrorAction SilentlyContinue
      Write-Log ("rolled back: " + $f)
    }
  }
  Write-Log 'update failed'
} else {
  Remove-Item -LiteralPath $staging -Recurse -Force -ErrorAction SilentlyContinue
  foreach ($f in $files) {
    Remove-Item -LiteralPath (Join-Path $targetDir ($f + '.old')) -Force -ErrorAction SilentlyContinue
  }
  Write-Log 'update finished, old packages removed'
  Start-Process -FilePath (Join-Path $targetDir $files[0]) -WorkingDirectory $targetDir
}
Start-Sleep -Milliseconds 600
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""


def _helper_path():
    tmp = os.environ.get("TEMP") or os.environ.get("TMP") or BASE
    return os.path.join(tmp, f"memory-hub-update-{int(time.time())}.ps1")


def _write_helper(staging_dir, tag):
    path = _helper_path()
    script = (PS_TEMPLATE
              .replace("__TARGET__", _ps_quote(BASE))
              .replace("__STAGING__", _ps_quote(staging_dir))
              .replace("__LOG__", _ps_quote(os.path.join(LOG_DIR, "update.log")))
              .replace("__PIDS__", "@(" + ",".join(str(p) for p in {os.getpid()}) + ")")
              .replace("__FILES__", "@(" + ",".join(_ps_quote(n) for n in EXES) + ")"))
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(script)
    return path


# --- startup recovery -------------------------------------------------------------

def init():
    """Clean leftovers of a finished/failed update; keep a fully downloaded newer package ready."""
    try:
        _cleanup()
    except Exception:  # noqa: BLE001
        logger.exception("update cleanup failed")
    try:
        _restore_ready()
    except Exception:  # noqa: BLE001
        logger.exception("update state restore failed")


def _cleanup():
    for name in EXES:
        old = os.path.join(BASE, name + ".old")
        if os.path.exists(old) and os.path.exists(os.path.join(BASE, name)):
            try:
                os.remove(old)
            except OSError:
                pass
    if not os.path.isdir(UPDATE_DIR):
        return
    for entry in os.listdir(UPDATE_DIR):
        d = os.path.join(UPDATE_DIR, entry)
        if not os.path.isdir(d):
            continue
        man = _read_manifest(d)
        if not man or not version.is_newer(str(man.get("version") or ""), version.VERSION):
            shutil.rmtree(d, ignore_errors=True)


def _restore_ready():
    if not os.path.isdir(UPDATE_DIR):
        return
    best = None
    for entry in os.listdir(UPDATE_DIR):
        d = os.path.join(UPDATE_DIR, entry)
        man = _read_manifest(d) if os.path.isdir(d) else None
        if not man or not version.is_newer(str(man.get("version") or ""), version.VERSION):
            continue
        assets = man.get("assets") or []
        if sorted([a.get("name") for a in assets]) != sorted(EXES):
            continue
        if not all(os.path.isfile(os.path.join(d, a["name"])) for a in assets):
            continue
        v = version.parse(man.get("version")) or (0, 0, 0)
        if best is None or v > best[0]:
            best = (v, d, man)
    if not best:
        return
    _, d, man = best
    tag = str(man.get("version"))
    downloaded_at = 0
    try:
        downloaded_at = int(datetime.fromisoformat(str(man.get("downloaded_at") or "")).timestamp() * 1000)
    except Exception:  # noqa: BLE001
        pass
    with LOCK:
        STATE.update({
            "status": "ready", "latest": tag,
            "notes": str(man.get("notes") or ""), "url": str(man.get("url") or ""),
            "published_at": str(man.get("published_at") or ""),
            "assets": [{"name": a["name"], "url": a.get("url") or "", "size": int(a.get("size") or 0),
                        "sha256": a["sha256"]} for a in man.get("assets") or []],
            "downloaded_at": downloaded_at or _now_ms(), "checked_at": _now_ms(), "error": "",
        })
    logger.info("pending update v%s found in %s", tag, d)
