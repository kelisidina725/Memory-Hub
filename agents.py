#!/usr/bin/env python3
"""memory-hub agent onboarding: inject MCP entry + managed instruction block into each agent's config.

Usage:
  python agents.py status [--agent id]
  python agents.py sync   [--agent id]
  python agents.py remove [--agent id]
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
if not getattr(sys, "frozen", False):
    sys.path.insert(0, BASE)
import paths  # noqa: E402
from paths import BASE as _DATA_BASE  # noqa: E402

BASE = _DATA_BASE
CFG_PATH = os.path.join(BASE, "agents.json")
BACKUP_DIR = os.path.join(BASE, "backups")
SERVER_NAME = "memory-hub"
BEGIN = "<!-- memory-hub:begin · 由 memory-hub 托管，sync 会覆盖 -->"
END = "<!-- memory-hub:end -->"

BLOCK = (
    BEGIN + "\n"
    "## 共享记忆与任务交接（memory-hub）\n\n"
    "- 开工、接手任务或用户说「继续上次」：先调用 memory-hub MCP 的 `context_brief`"
    "（project = 当前项目目录或名称），按返回的交接卡与主题记忆接续。\n"
    "- 任务收尾、额度将尽或要接力给别的 Agent：调用 `handoff_save` 写六段式交接卡"
    "（目标 / 已完成 / 下一步 / 关键决策 / 改动文件 / 未决问题）。\n"
    "- 用户给出长期有效的偏好、规则、事实：用 `memory_save` 保存；不确定旧信息时用 `memory_search` 查。\n"
    "- 红线：涉及用户个人信息的敏感内容（证件号、手机号、住址、账号密码、健康、财务、家庭等）不要写入共享记忆；这类记忆也一律不参与整理。\n"
    "- 只在有实质结论时写交接卡，不写过程流水账。\n"
    + END
)


def default_config():
    home = os.path.expanduser("~")
    appdata = paths.env_path("APPDATA", default=os.path.join(home, "AppData", "Roaming"))
    localappdata = paths.env_path("LOCALAPPDATA", default=os.path.join(home, "AppData", "Local"))
    wb_root = paths.env_path("WORKBUDDY_HOME", default=os.path.join(home, ".workbuddy"))
    oc_root = paths.env_path("OPENCODE_CONFIG_DIR",
                             default=os.path.join(paths.config_home(), "opencode"))
    oc_cfg = paths.env_path("OPENCODE_CONFIG", default=os.path.join(oc_root, "opencode.json"))
    claude_cfg = paths.env_path("CLAUDE_DESKTOP_CONFIG",
                                default=os.path.join(appdata, "Claude", "claude_desktop_config.json"))
    quark_root = paths.env_path("QUARK_AGENT_HOME",
                                default=os.path.join(localappdata, "Quark", "User Data", "quark-agent"))
    dsh_home = paths.env_path("DSH_HOME", default=os.path.join(home, ".dsh"))
    quark_mcp = ""
    if os.path.isdir(quark_root):
        for name in sorted(os.listdir(quark_root)):
            d = os.path.join(quark_root, name)
            if not os.path.isdir(d):
                continue
            if any(os.path.isfile(os.path.join(d, f)) for f in ("mcp.json", "preferences.json", "projects.json")):
                quark_mcp = os.path.join(d, "mcp.json")
                break
    if not quark_mcp:
        quark_mcp = os.path.join(quark_root, "<account>", "mcp.json")
    return {
        "python": sys.executable,
        "mcp_script": os.path.join(BASE, "mcp_stdio.py"),
        "mcp_exe": os.path.join(BASE, "memory-hub.exe"),
        "agents": [
            {
                "id": "workbuddy", "name": "WorkBuddy", "enabled": True,
                "detect": wb_root,
                "mcp": {"kind": "mcpServers", "path": os.path.join(wb_root, "mcp.json")},
                "instructions": {
                    "kind": "customPrompt",
                    "path": os.path.join(wb_root, "app", "app-config.json"),
                    "legacy": ["# memory-hub 记忆与交接（WorkBuddy）"],
                },
            },
            {
                "id": "opencode", "name": "OpenCode", "enabled": True,
                "detect": os.path.dirname(oc_cfg),
                "mcp": {"kind": "opencode", "path": oc_cfg},
                "instructions": {
                    "kind": "markdown-block",
                    "path": os.path.join(os.path.dirname(oc_cfg), "AGENTS.md"),
                    "legacy_instructions": ["memory-hub-rules.md"],
                },
            },
            {
                "id": "claude-desktop", "name": "Claude Desktop", "enabled": True,
                "detect": claude_cfg,
                "mcp": {"kind": "mcpServers", "path": claude_cfg},
                "instructions": {"kind": "none", "note": "经 MCP initialize instructions 下发"},
            },
            {
                "id": "quark", "name": "夸克 Agent", "enabled": True,
                "detect": quark_root,
                "mcp": {
                    "kind": "quark-mcp",
                    "path": quark_mcp,
                    "mirror_paths": [os.path.join(home, ".quark-agent", "mcp.json")],
                },
                "instructions": {"kind": "none", "note": "经 MCP initialize instructions 下发"},
            },
            {
                "id": "dsh", "name": "DeepSeek Harness", "enabled": True,
                "detect": dsh_home,
                "mcp": {
                    "kind": "dsh-patch",
                    "path": os.path.join(dsh_home, "profiles", "desktop", "cordis.patch.yml"),
                    "mirror_paths": [os.path.join(dsh_home, "profiles", "web", "cordis.patch.yml")],
                },
                "instructions": {"kind": "none", "note": "经 MCP initialize instructions 下发"},
            },
        ],
    }


_PATH_KEYS = {"python", "mcp_script", "mcp_exe", "detect", "path", "mirror_paths"}


def _expand_paths(obj, key=None):
    if isinstance(obj, dict):
        return {k: _expand_paths(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_paths(v, key) for v in obj]
    if isinstance(obj, str) and key in _PATH_KEYS:
        return paths.resolve_path(obj)
    return obj


def load_config():
    if os.path.exists(CFG_PATH):
        with open(CFG_PATH, encoding="utf-8") as f:
            cfg = _expand_paths(json.load(f))
        defaults = default_config()
        for k in ("python", "mcp_script", "mcp_exe"):
            if k not in cfg:
                cfg[k] = defaults[k]
        # migrate legacy split-exe config to the unified exe
        if os.path.basename(str(cfg.get("mcp_exe") or "")).lower() == "memory-hub-mcp.exe":
            cfg["mcp_exe"] = defaults["mcp_exe"]
        # resolve legacy <account> placeholder in quark MCP path
        default_quark = next((a.get("mcp", {}).get("path", "") for a in defaults["agents"]
                              if a.get("id") == "quark"), "")
        if default_quark and "<account>" not in default_quark:
            for a in cfg.get("agents", []):
                mp = a.get("mcp")
                if a.get("id") == "quark" and isinstance(mp, dict) and "<account>" in str(mp.get("path", "")):
                    mp["path"] = default_quark
        known = {a.get("id") for a in cfg.get("agents", [])}
        for a in defaults["agents"]:
            if a["id"] not in known:
                cfg.setdefault("agents", []).append(a)
        return cfg
    cfg = default_config()
    save_config(cfg)
    return cfg


def save_config(cfg):
    _atomic_write(CFG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))


def _backup(path):
    if not os.path.exists(path):
        return None
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(BACKUP_DIR, f"{os.path.basename(path)}.bak-{ts}")
    i = 1
    while os.path.exists(dst):
        dst = os.path.join(BACKUP_DIR, f"{os.path.basename(path)}.bak-{ts}-{i}")
        i += 1
    shutil.copy2(path, dst)
    return dst


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp-memhub"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _read_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_json(path, data):
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


def _canon_path(p):
    """Normalize Windows drive letter casing so source and frozen builds agree."""
    if os.name == "nt" and len(p) >= 2 and p[1] == ":":
        return p[0].upper() + p[1:]
    return p


def _mcp_entry(agent, cfg):
    aid = agent["id"]
    kind = agent["mcp"]["kind"]
    exe = _canon_path(cfg.get("mcp_exe") or "")
    py, script = _canon_path(cfg["python"]), _canon_path(cfg["mcp_script"])
    if kind in ("quark-mcp", "dsh-patch"):
        # quark-agent reads {"mcpServers": {name: {"command","args","env"}}} from mcp.json;
        # dsh-mcp-client reads the same stdio fields from a cordis.patch.yml insert entry
        if exe and os.path.exists(exe):
            return {"command": exe, "args": ["--mcp"], "env": {"MEMORY_HUB_AGENT": aid}}
        return {"command": py, "args": [script],
                "env": {"MEMORY_HUB_AGENT": aid}}
    if exe and os.path.exists(exe):
        if kind == "opencode":
            return {"type": "local", "command": [exe, "--mcp"],
                    "environment": {"MEMORY_HUB_AGENT": aid}, "enabled": True}
        return {"type": "stdio", "command": exe, "args": ["--mcp"],
                "env": {"MEMORY_HUB_AGENT": aid}}
    if kind == "opencode":
        return {"type": "local", "command": [py, script],
                "environment": {"MEMORY_HUB_AGENT": aid}, "enabled": True}
    return {"type": "stdio", "command": py, "args": [script], "env": {"MEMORY_HUB_AGENT": aid}}


def _mcp_paths(agent):
    """Primary plus mirror config files maintained for one agent."""
    return [agent["mcp"]["path"]] + list((agent["mcp"].get("mirror_paths") or []))


def _mcp_container(data, kind):
    return data.setdefault("mcp", {}) if kind == "opencode" else data.setdefault("mcpServers", {})


DSH_PATCH_ID = "mcp-memory-hub"


def _dsh_patch_block(text, patch_id=DSH_PATCH_ID):
    """Return (start, end) of the top-level YAML array item containing `- id: <patch_id>`."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, l in enumerate(lines) if re.match(r"^-\s", l)]
    for idx, i in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
        chunk = "".join(lines[i:end])
        if re.search(r"^\s+-\s+id:\s*" + re.escape(patch_id) + r"\s*(?:#.*)?$", chunk, re.M):
            return sum(len(l) for l in lines[:i]), sum(len(l) for l in lines[:end])
    return None


def _dsh_patch_render(entry, patch_id=DSH_PATCH_ID):
    lines = ["- insert:", f"  - id: {patch_id}",
             "    name: '@deepseek-ai/dsh-mcp-client'",
             "    config:", f"      serverName: {SERVER_NAME}",
             "      transport: stdio", f"      command: {json.dumps(entry['command'])}",
             f"      args: {json.dumps(entry.get('args') or [])}"]
    env = entry.get("env") or {}
    if env:
        lines.append("      env:")
        for k, v in env.items():
            lines.append(f"        {k}: {json.dumps(str(v))}")
    return "\n".join(lines)


def _dsh_patch_get(text, patch_id=DSH_PATCH_ID):
    span = _dsh_patch_block(text, patch_id)
    return text[span[0]:span[1]].rstrip() if span else ""


def _dsh_patch_set(text, entry, patch_id=DSH_PATCH_ID):
    block = _dsh_patch_render(entry, patch_id)
    if _dsh_patch_get(text, patch_id) == block:
        return text
    span = _dsh_patch_block(text, patch_id)
    if span:
        return text[:span[0]] + block + "\n" + text[span[1]:]
    sep = "\n" if text and not text.endswith("\n") else ""
    return text + sep + block + "\n"


def _dsh_patch_remove(text, patch_id=DSH_PATCH_ID):
    span = _dsh_patch_block(text, patch_id)
    return text[:span[0]] + text[span[1]:] if span else text


def _upsert_block(text):
    """Replace the managed block if present, else append it."""
    if BEGIN in text and END in text:
        head = text[:text.index(BEGIN)]
        tail = text[text.index(END) + len(END):]
        return (head + BLOCK + tail).strip() + "\n"
    text = text.rstrip()
    sep = "\n\n" if text else ""
    return text + sep + BLOCK + "\n"


def _has_block(text):
    return BEGIN in text and END in text


def _block_digest(text):
    return BLOCK in text


def _is_detected(agent):
    return os.path.exists(agent["detect"])


def status_agent(agent, cfg):
    st = {"id": agent["id"], "name": agent["name"], "enabled": bool(agent.get("enabled", True)),
          "detected": _is_detected(agent), "mcp": False, "instructions": False,
          "legacy": False, "note": ""}
    if not st["detected"]:
        st["note"] = "未检测到"
        return st
    # MCP
    try:
        entry = _mcp_entry(agent, cfg)
        expected = _dsh_patch_render(entry) if agent["mcp"]["kind"] == "dsh-patch" else None
        paths = _mcp_paths(agent)
        st["mcp"] = False
        for mp in paths:
            if not os.path.exists(mp):
                continue
            if expected is not None:
                if _dsh_patch_get(open(mp, encoding="utf-8").read()) == expected:
                    st["mcp"] = True
                continue
            data = _read_json(mp)
            box = (data.get("mcp") if agent["mcp"]["kind"] == "opencode" else data.get("mcpServers")) or {}
            if box.get(SERVER_NAME) == entry:
                st["mcp"] = True
    except Exception as e:
        st["note"] = f"读配置失败: {e}"
    # instructions
    ins = agent.get("instructions") or {"kind": "none"}
    kind = ins.get("kind")
    try:
        if kind == "markdown-block":
            p = ins["path"]
            text = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
            st["instructions"] = _block_digest(text)
            for name in ins.get("legacy_instructions", []):
                if name in text:
                    st["legacy"] = True
            # legacy standalone rule file referenced from opencode.json instructions
            rules = (os.path.join(os.path.dirname(agent["mcp"]["path"]), n) for n in ins.get("legacy_instructions", []))
            if any(os.path.exists(r) for r in rules):
                st["legacy"] = True
        elif kind == "customPrompt":
            cp = (_read_json(ins["path"]).get("personalization") or {}).get("customPrompt", "") or ""
            st["instructions"] = _block_digest(cp)
            if any(m in cp for m in ins.get("legacy", [])):
                st["legacy"] = True
        else:
            st["instructions"] = True
            st["note"] = ins.get("note", "")
    except Exception as e:
        st["note"] = f"读指令失败: {e}"
    return st


def status_all():
    cfg = load_config()
    out = [status_agent(a, cfg) for a in cfg.get("agents", [])]
    return {"agents": out}


def sync_agent(agent, cfg):
    res = {"id": agent["id"], "name": agent["name"], "detected": _is_detected(agent),
           "actions": [], "errors": [], "ok": True}
    if not agent.get("enabled", True):
        res["actions"].append("skipped: disabled")
        return res
    if not res["detected"]:
        res["actions"].append("skipped: 未检测到")
        return res
    mp = agent["mcp"]["path"]
    # 1) MCP entry (primary + mirrors)
    entry = _mcp_entry(agent, cfg)
    if agent["mcp"]["kind"] == "dsh-patch":
        for mcp_path in _mcp_paths(agent):
            try:
                if not os.path.exists(os.path.dirname(mcp_path)):
                    os.makedirs(os.path.dirname(mcp_path), exist_ok=True)
                old = open(mcp_path, encoding="utf-8").read() if os.path.exists(mcp_path) else ""
                new = _dsh_patch_set(old, entry)
                if new == old:
                    res["actions"].append("mcp: 已最新")
                else:
                    _backup(mcp_path)
                    _atomic_write(mcp_path, new)
                    res["actions"].append("mcp: " + ("已更新" if _dsh_patch_get(old) else "已写入"))
            except Exception as e:
                res["ok"] = False
                res["errors"].append(f"mcp({os.path.basename(mcp_path)}): {e}")
    else:
        for mcp_path in _mcp_paths(agent):
            try:
                if mcp_path != mp and not os.path.exists(os.path.dirname(mcp_path)):
                    os.makedirs(os.path.dirname(mcp_path), exist_ok=True)
                data = _read_json(mcp_path)
                box = _mcp_container(data, agent["mcp"]["kind"])
                if box.get(SERVER_NAME) == entry:
                    res["actions"].append("mcp: 已最新")
                else:
                    existed = SERVER_NAME in box
                    _backup(mcp_path)
                    box[SERVER_NAME] = entry
                    _write_json(mcp_path, data)
                    res["actions"].append("mcp: " + ("已更新" if existed else "已写入"))
            except Exception as e:
                res["ok"] = False
                res["errors"].append(f"mcp({os.path.basename(mcp_path)}): {e}")
    # 2) instructions
    ins = agent.get("instructions") or {"kind": "none"}
    kind = ins.get("kind")
    try:
        if kind == "markdown-block":
            p = ins["path"]
            old = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
            new = _upsert_block(old)
            if new == old:
                res["actions"].append("指令块: 已最新")
            else:
                _backup(p)
                _atomic_write(p, new)
                res["actions"].append("指令块: " + ("已更新" if _has_block(old) else "已注入"))
            # drop legacy standalone rule files + their references
            for name in ins.get("legacy_instructions", []):
                rules_path = os.path.join(os.path.dirname(p), name)
                if os.path.exists(rules_path):
                    os.makedirs(BACKUP_DIR, exist_ok=True)
                    shutil.move(rules_path, os.path.join(BACKUP_DIR, f"{name}.removed-{time.strftime('%Y%m%d-%H%M%S')}"))
                    res["actions"].append(f"旧规则文件: 已移走 {name}")
                if os.path.exists(mp):
                    data = _read_json(mp)
                    lst = data.get("instructions") or []
                    kept = [x for x in lst if os.path.basename(str(x).replace("\\", "/")) != name]
                    if len(kept) != len(lst):
                        _backup(mp)
                        data["instructions"] = kept
                        _write_json(mp, data)
                        res["actions"].append(f"opencode instructions: 已移除 {name}")
        elif kind == "customPrompt":
            p = ins["path"]
            data = _read_json(p)
            pers = data.setdefault("personalization", {})
            cur = pers.get("customPrompt", "") or ""
            new = cur
            for marker in ins.get("legacy", []):
                idx = new.find(marker)
                if idx >= 0:
                    new = new[:idx].rstrip() + "\n"
            new = _upsert_block(new)
            if new == cur:
                res["actions"].append("指令块: 已最新")
            else:
                _backup(p)
                pers["customPrompt"] = new
                _write_json(p, data)
                res["actions"].append("指令块: " + ("已更新" if _has_block(cur) else "已注入"))
        else:
            res["actions"].append("指令: 由 MCP initialize 下发")
    except Exception as e:
        res["ok"] = False
        res["errors"].append(f"instructions: {e}")
    return res


def sync_all(agent_id=None):
    cfg = load_config()
    out = []
    for a in cfg.get("agents", []):
        if agent_id and a["id"] != agent_id:
            continue
        out.append(sync_agent(a, cfg))
    return {"ok": all(r["ok"] for r in out), "results": out}


def remove_agent(agent, cfg):
    res = {"id": agent["id"], "name": agent["name"], "actions": [], "errors": [], "ok": True}
    mp = agent["mcp"]["path"]
    if not _is_detected(agent):
        res["actions"].append("skipped: 未检测到")
        return res
    try:
        if agent["mcp"]["kind"] == "dsh-patch":
            for mcp_path in _mcp_paths(agent):
                if os.path.exists(mcp_path):
                    old = open(mcp_path, encoding="utf-8").read()
                    new = _dsh_patch_remove(old)
                    if new != old:
                        _backup(mcp_path)
                        _atomic_write(mcp_path, new)
                        res["actions"].append("mcp: 已移除")
        else:
            for mcp_path in _mcp_paths(agent):
                if os.path.exists(mcp_path):
                    data = _read_json(mcp_path)
                    box = (data.get("mcp") if agent["mcp"]["kind"] == "opencode" else data.get("mcpServers")) or {}
                    if SERVER_NAME in box:
                        _backup(mcp_path)
                        box.pop(SERVER_NAME)
                        _write_json(mcp_path, data)
                        res["actions"].append("mcp: 已移除")
    except Exception as e:
        res["ok"] = False
        res["errors"].append(f"mcp: {e}")
    ins = agent.get("instructions") or {"kind": "none"}
    kind = ins.get("kind")
    try:
        if kind == "markdown-block":
            p = ins["path"]
            if os.path.exists(p):
                text = open(p, encoding="utf-8").read()
                if BEGIN in text and END in text:
                    head = text[:text.index(BEGIN)].rstrip()
                    tail = text[text.index(END) + len(END):].strip()
                    _backup(p)
                    _atomic_write(p, (head + ("\n\n" + tail if tail else "")).strip() + "\n")
                    res["actions"].append("指令块: 已移除")
        elif kind == "customPrompt":
            p = ins["path"]
            data = _read_json(p)
            pers = data.get("personalization") or {}
            cur = pers.get("customPrompt", "") or ""
            if BEGIN in cur and END in cur:
                _backup(p)
                head = cur[:cur.index(BEGIN)].rstrip()
                tail = cur[cur.index(END) + len(END):].strip()
                pers["customPrompt"] = (head + ("\n\n" + tail if tail else "")).strip() + ("\n" if (head or tail) else "")
                _write_json(p, data)
                res["actions"].append("指令块: 已移除")
    except Exception as e:
        res["ok"] = False
        res["errors"].append(f"instructions: {e}")
    return res


def remove_all(agent_id=None):
    cfg = load_config()
    out = []
    for a in cfg.get("agents", []):
        if agent_id and a["id"] != agent_id:
            continue
        out.append(remove_agent(a, cfg))
    return {"ok": all(r["ok"] for r in out), "results": out}


def set_enabled(agent_id, enabled):
    """Persist per-agent opt-in flag; returns the updated status row."""
    cfg = load_config()
    hit = None
    for a in cfg.get("agents", []):
        if a["id"] == agent_id:
            a["enabled"] = bool(enabled)
            hit = a
            break
    if hit is None:
        raise ValueError(f"unknown agent: {agent_id}")
    save_config(cfg)
    return status_agent(hit, cfg)


# --- agent app icons: borrow the desktop/start-menu shortcut icons of installed clients ---
ICON_DIR = os.path.join(BASE, "data", "icons")
_ICON_KEYS = {
    "workbuddy": ("workbuddy",),
    "opencode": ("opencode",),
    "claude-desktop": ("claude",),
    "quark": ("夸克", "quark"),
    "doubao": ("豆包", "doubao"),
    "dsh": ("deepseek harness", "dsh"),
}
_ICON_PATH_RE = re.compile(r"(?:[A-Za-z]:|%USERPROFILE%)[\\/][^\"<>\r\n\x00]{1,220}?\.(?:exe|ico)", re.I)
_PS_ICON_SCRIPT = r"""
param([string]$MapFile, [string]$OutDir)
Add-Type -AssemblyName System.Drawing
$m = Get-Content -Raw -Encoding UTF8 $MapFile | ConvertFrom-Json
foreach ($p in $m.PSObject.Properties) {
  try {
    $src = $p.Value
    if ($src.ToLower().EndsWith('.ico')) { $ic = New-Object System.Drawing.Icon($src) }
    else { $ic = [System.Drawing.Icon]::ExtractAssociatedIcon($src) }
    if ($ic) {
      $bmp = $ic.ToBitmap()
      $out = Join-Path $OutDir ('agent-' + $p.Name + '.png')
      $bmp.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
      $bmp.Dispose(); $ic.Dispose()
    }
  } catch { }
}
"""


def _icon_dirs():
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, "Desktop")]
    pub = os.environ.get("PUBLIC")
    if pub:
        dirs.append(os.path.join(pub, "Desktop"))
    appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    dirs.append(os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs"))
    return [d for d in dirs if os.path.isdir(d)]


def _lnk_paths(path):
    """Extract existing file paths embedded in a .lnk shortcut (UTF-16 and ANSI)."""
    try:
        with open(path, "rb") as f:
            blob = f.read(512 * 1024)
    except OSError:
        return []
    out = []
    for enc in ("utf-16-le", "latin1"):
        text = blob.decode(enc, "ignore")
        for m in _ICON_PATH_RE.finditer(text):
            p = os.path.expandvars(m.group(0).strip())
            if p not in out and os.path.exists(p):
                out.append(p)
    return out


def _pick_icon_source(cands):
    exes = [c for c in cands if c.lower().endswith(".exe") and os.path.basename(c).lower() != "explorer.exe"]
    icos = [c for c in cands if c.lower().endswith(".ico")]
    return (exes + icos or [None])[0]


def _registry_icon_sources():
    if os.name != "nt":
        return {}
    try:
        import winreg
    except ImportError:
        return {}
    out = {}
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            root = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        i = 0
        while True:
            try:
                name = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                key = winreg.OpenKey(root, name)
            except OSError:
                continue

            def _val(vname):
                try:
                    return str(winreg.QueryValueEx(key, vname)[0])
                except OSError:
                    return ""

            dn = _val("DisplayName")
            di = _val("DisplayIcon").strip().strip('"')
            if not dn or not di:
                continue
            low = dn.lower()
            aid = None
            if "workbuddy" in low:
                aid = "workbuddy"
            elif "opencode" in low:
                aid = "opencode"
            elif "claude" in low:
                aid = "claude-desktop"
            elif dn == "夸克" or ("夸克" in dn and "kbot" not in low):
                aid = "quark"
            elif dn == "豆包" or (low == "doubao"):
                aid = "doubao"
            elif "deepseek harness" in low or low == "dsh":
                aid = "dsh"
            if not aid or aid in out:
                continue
            src = di.split(",")[0].strip().strip('"')
            if src and os.path.exists(src):
                out[aid] = src
    return out


def _find_icon_sources():
    """Map agent id -> installed app exe/ico, preferring desktop shortcuts."""
    found = {}
    for d in _icon_dirs():
        for dp, _dn, fn in os.walk(d):
            for f in fn:
                if not f.lower().endswith(".lnk"):
                    continue
                low = f.lower()
                aid = next((a for a, ks in _ICON_KEYS.items()
                            if any(k in low for k in ks) and a not in found), None)
                if not aid:
                    continue
                pick = _pick_icon_source(_lnk_paths(os.path.join(dp, f)))
                if pick:
                    found[aid] = pick
    for aid, src in _registry_icon_sources().items():
        found.setdefault(aid, src)
    return found


def _extract_icons(sources, outdir):
    if os.name != "nt" or not sources:
        return
    os.makedirs(outdir, exist_ok=True)
    mapf = os.path.join(outdir, "_map.json")
    psf = os.path.join(outdir, "_extract.ps1")
    try:
        with open(mapf, "w", encoding="utf-8") as f:
            json.dump(sources, f, ensure_ascii=False)
        with open(psf, "w", encoding="utf-8") as f:
            f.write(_PS_ICON_SCRIPT)
        exe = shutil.which("powershell") or "powershell"
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        subprocess.run([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", psf, mapf, outdir],
                       capture_output=True, timeout=45, creationflags=flags)
    except Exception:
        pass
    finally:
        for p in (mapf, psf):
            try:
                os.remove(p)
            except OSError:
                pass


def agent_icons_public(force=False):
    """Return {agent_id: data-uri PNG} using cached icons extracted from installed apps."""
    os.makedirs(ICON_DIR, exist_ok=True)
    src_file = os.path.join(ICON_DIR, "sources.json")
    prev = {}
    if os.path.isfile(src_file):
        try:
            with open(src_file, encoding="utf-8") as f:
                prev = json.load(f)
        except Exception:
            prev = {}
    sources = _find_icon_sources()
    found, todo = {}, {}
    for aid, src in sources.items():
        png = os.path.join(ICON_DIR, f"agent-{aid}.png")
        if not force and prev.get(aid) == src and os.path.isfile(png) and os.path.getsize(png) > 0:
            found[aid] = png
        else:
            todo[aid] = src
    if todo:
        _extract_icons(todo, ICON_DIR)
        for aid, src in todo.items():
            png = os.path.join(ICON_DIR, f"agent-{aid}.png")
            if os.path.isfile(png) and os.path.getsize(png) > 0:
                found[aid] = png
                prev[aid] = src
        try:
            with open(src_file, "w", encoding="utf-8") as f:
                json.dump(prev, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
    out = {}
    for aid, png in found.items():
        try:
            with open(png, "rb") as f:
                data = f.read()
        except OSError:
            continue
        out[aid] = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    return out


def _print_status(st):
    yn = lambda b: "✓" if b else "✗"  # noqa: E731
    for a in st["agents"]:
        flag = "" if a["enabled"] else " (停用)"
        print(f"- {a['name']} [{a['id']}]{flag}: 检测 {yn(a['detected'])} | MCP {yn(a['mcp'])} | "
              f"指令 {yn(a['instructions'])}" + (f" | 旧内容待接管" if a["legacy"] else "") +
              (f" | {a['note']}" if a["note"] else ""))


def main():
    ap = argparse.ArgumentParser(description="memory-hub agent onboarding")
    ap.add_argument("cmd", choices=["status", "sync", "remove"])
    ap.add_argument("--agent", default=None)
    args = ap.parse_args()
    if args.cmd == "status":
        _print_status(status_all())
        return
    if args.cmd == "sync":
        r = sync_all(args.agent)
    else:
        r = remove_all(args.agent)
    for x in r["results"]:
        print(f"- {x['name']} [{x['id']}]: " + "; ".join(x["actions"] + [f"ERROR {e}" for e in x["errors"]]))
    raise SystemExit(0 if r["ok"] else 1)


if __name__ == "__main__":
    main()
