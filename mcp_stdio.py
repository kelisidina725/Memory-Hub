"""memory-hub MCP stdio thin client: forwards tool calls to the local kernel."""
import json
import os
import subprocess
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
if not getattr(sys, "frozen", False):
    sys.path.insert(0, BASE)
from paths import BASE as _DATA_BASE  # noqa: E402
from paths import clean_env  # noqa: E402
import version  # noqa: E402

BASE = _DATA_BASE
CONFIG_PATH = os.path.join(BASE, "config.json")
AGENT = os.environ.get("MEMORY_HUB_AGENT", "unknown")


def load_cfg():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


CFG = load_cfg()
BASE_URL = f"http://127.0.0.1:{int(CFG['port'])}"
TOKEN = CFG["token"]


def _get(path, timeout=3):
    req = urllib.request.Request(BASE_URL + path, headers={"x-hub-token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _post(path, body, timeout=30):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + path, data=data,
        headers={"x-hub-token": TOKEN, "content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def ensure_kernel():
    try:
        _get("/api/status")
        return
    except Exception:
        pass
    if getattr(sys, "frozen", False):
        exe = sys.executable
        argv = [exe, "--kernel"]
    else:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        argv = [exe, os.path.join(BASE, "kernel.py")]
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, env=clean_env(), **kwargs)
    for _ in range(40):
        time.sleep(0.25)
        try:
            _get("/api/status", timeout=1)
            return
        except Exception:
            continue
    raise RuntimeError("memory-hub kernel failed to start")


TOOLS = [
    {
        "name": "context_brief",
        "description": "接手任务前调用：一次返回该项目未完成的交接卡、核心记忆（按主题分组）与最近活动，并留下读取回执。开工/接手/换 Agent 时先调用它。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "项目目录路径或名称（如 C:/Projects/xxx 或项目名）"},
                "task": {"type": "string", "description": "本轮任务简述（可选）"},
            },
            "required": ["project"],
        },
    },
    {
        "name": "handoff_save",
        "description": "任务收尾或需要交接时调用：把当前进展写成六段式交接卡（目标/已完成/下一步/关键决策/改动文件/未决问题），供下一个 Agent 接续。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "goal": {"type": "string", "description": "任务目标"},
                "done": {"type": "string", "description": "已完成事项"},
                "next_steps": {"type": "string", "description": "下一步"},
                "decisions": {"type": "string", "description": "关键决策"},
                "files": {"type": "string", "description": "改动文件"},
                "open_questions": {"type": "string", "description": "未决问题"},
            },
            "required": ["project", "goal"],
        },
    },
    {
        "name": "handoff_load",
        "description": "读取某项目当前未关闭的交接卡及最近几张历史交接卡。",
        "inputSchema": {
            "type": "object",
            "properties": {"project": {"type": "string"}, "limit": {"type": "integer", "default": 3}},
            "required": ["project"],
        },
    },
    {
        "name": "memory_search",
        "description": "按关键词或问题检索长期记忆，结果按主题卡成组返回（含条目 id、相似度）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要查的关键词或问题"},
                "project": {"type": "string", "description": "项目路径或名称（可选，限定在该项目+全局范围）"},
                "limit": {"type": "integer", "description": "最多返回条数，默认 10"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_save",
        "description": "保存一条长期记忆（偏好/规则/事实/踩坑等）。写入时自动查重：高相似会并入已有条目不新增，中相似会进待确认队列。涉及用户个人信息的敏感内容不要写入（红线）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要记住的一句话事实或规则，自包含"},
                "project": {"type": "string", "description": "项目路径或名称（可选；不填为全局）"},
                "topic_key": {"type": "string", "description": "主题键（可选；同主题条目归到同一张主题卡）"},
                "kind": {"type": "string", "enum": ["persona", "preference", "decision", "pitfall", "fact"]},
                "why": {"type": "string", "description": "为什么值得记 / 用户原话"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "memory_events",
        "description": "查看最近的整合/合并/归档事件记录（谁在何时触发了什么自动整合）。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 30}},
        },
    },
    {
        "name": "memory_tidy",
        "description": "手动触发一次记忆整理：合并高相似条目、归档空主题，返回合并与待确认数量。涉及用户个人信息的记忆不会参与整理。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

INSTRUCTIONS = (
    "memory-hub 提供跨 Agent 的共享记忆与任务交接。工作约定："
    "1) 开工/接手/用户说继续上次时，先调用 context_brief(project=当前项目目录) 并按其返回的交接卡与记忆接续；"
    "2) 任务收尾或需要交给别的 Agent 时，调用 handoff_save 写六段式交接卡；"
    "3) 用户给了值得长期记住的偏好/规则/事实，用 memory_save 保存；回答前用 memory_search 查已有记忆；"
    "4) 红线：涉及用户个人信息的敏感内容（证件号、手机号、住址、账号密码、健康、财务、家庭等）不要写入共享记忆，这类记忆也不会被整理。"
)


def send(msg):
    sys.stdout.buffer.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def handle_tool_call(msg_id, params):
    name = params.get("name")
    args = dict(params.get("arguments") or {})
    args.setdefault("agent", AGENT)
    try:
        ensure_kernel()
        data = _post(f"/api/tool/{name}", args)
        if not data.get("ok"):
            raise RuntimeError(data.get("error") or "tool failed")
        text = json.dumps(data.get("result"), ensure_ascii=False, indent=1)
        send({"jsonrpc": "2.0", "id": msg_id,
              "result": {"content": [{"type": "text", "text": text}], "isError": False}})
    except Exception as e:
        send({"jsonrpc": "2.0", "id": msg_id,
              "result": {"content": [{"type": "text", "text": f"memory-hub error: {e}"}], "isError": True}})


def main():
    global AGENT
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "ignore").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            ci = ((params.get("clientInfo") or {}).get("name") or "").strip().lower()
            if not os.environ.get("MEMORY_HUB_AGENT") and ci and AGENT == "unknown":
                AGENT = ci.replace(" ", "-")[:40]
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "memory-hub", "version": version.VERSION},
                "instructions": INSTRUCTIONS,
            }})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            handle_tool_call(mid, params)
        elif method == "resources/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"resources": []}})
        elif method == "prompts/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"Method not found: {method}"}})


if __name__ == "__main__":
    main()
