"""Build memory-hub.exe (GUI window/tray) and memory-hub-mcp.exe (console MCP stdio) with PyInstaller."""
import hashlib
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)

COMMON = [
    "--noconfirm", "--clean", "--onefile", "--paths", BASE,
    "--workpath", os.path.join(BASE, "build"),
    "--specpath", os.path.join(BASE, "build", "spec"),
    "--add-data", os.path.join(BASE, "panel.html") + ";.",
    "--hidden-import", "ai_tidy",
    "--hidden-import", "ai_merge_topics",
    "--hidden-import", "llm",
    "--hidden-import", "updater",
    "--hidden-import", "version",
    "--hidden-import", "watcher",
]


def run(extra):
    cmd = [sys.executable, "-m", "PyInstaller"] + COMMON + extra
    print(">>", " ".join(cmd[:6]), "...", extra[-3:])
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise SystemExit(f"PyInstaller failed ({r.returncode})")


def write_checksums():
    dist = os.path.join(BASE, "dist")
    lines = []
    for name in ("memory-hub.exe", "memory-hub-mcp.exe"):
        p = os.path.join(dist, name)
        if not os.path.exists(p):
            continue
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        lines.append(f"{h.hexdigest()}  {name}")
    if not lines:
        return
    with open(os.path.join(dist, "SHA256SUMS.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    import version
    print("checksums -> dist/SHA256SUMS.txt")
    print(f"release: gh release create v{version.VERSION} dist/memory-hub.exe dist/memory-hub-mcp.exe dist/SHA256SUMS.txt "
          f"--title v{version.VERSION} --notes \"<更新说明>\"")


if __name__ == "__main__":
    os.makedirs(os.path.join(BASE, "build", "spec"), exist_ok=True)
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
    write_checksums()
    print("done")
