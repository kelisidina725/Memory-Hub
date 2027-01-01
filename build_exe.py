"""Build memory-hub.exe (GUI window/tray) and memory-hub-mcp.exe (console MCP stdio) with PyInstaller."""
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

COMMON = [
    "--noconfirm", "--clean", "--onefile", "--paths", BASE,
    "--add-data", "panel.html;.",
    "--hidden-import", "ai_tidy",
    "--hidden-import", "ai_merge_topics",
    "--hidden-import", "llm",
    "--hidden-import", "watcher",
]


def run(extra):
    cmd = [sys.executable, "-m", "PyInstaller"] + COMMON + extra
    print(">>", " ".join(cmd[:6]), "...", extra[-3:])
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise SystemExit(f"PyInstaller failed ({r.returncode})")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "gui"):
        run(["--windowed", "--name", "memory-hub", "--icon", os.path.join(BASE, "memory-hub.ico"),
             "--hidden-import", "pystray._win32", "--hidden-import", "clr",
             os.path.join(BASE, "app.py")])
    if which in ("all", "mcp"):
        run(["--console", "--name", "memory-hub-mcp",
             "--exclude-module", "webview", "--exclude-module", "pystray",
             "--exclude-module", "PIL", "--exclude-module", "clr", "--exclude-module", "pythonnet",
             os.path.join(BASE, "app.py")])
    print("done")
