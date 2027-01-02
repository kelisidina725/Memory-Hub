"""memory-hub entry point: GUI window/tray, kernel, MCP stdio thin client, or job runner.

Modes:
  memory-hub.exe                -> tray + native window (control panel)
  memory-hub.exe --tray         -> tray only (autostart); window hidden until opened
  memory-hub.exe --kernel       -> resident HTTP kernel (no window)
  memory-hub.exe --mcp          -> MCP stdio client
  memory-hub.exe --job <script> -> run ai_distill.py / ai_tidy.py / ai_merge_topics.py / ai_dream.py in-process
"""
import os
import sys
import threading
import time


def _run_job(script):
    out_path = os.environ.get("MEMORY_HUB_JOB_OUT")
    if out_path and sys.stdout is None:
        sys.stdout = sys.stderr = open(out_path, "w", encoding="utf-8")
    name = os.path.basename(script)
    if name == "ai_tidy.py":
        import ai_tidy
        ai_tidy.main()
    elif name == "ai_merge_topics.py":
        import ai_merge_topics
        ai_merge_topics.main()
    elif name == "ai_dream.py":
        import ai_dream
        ai_dream.main()
    elif name == "ai_distill.py":
        import ai_distill
        ai_distill.main()
    else:
        raise SystemExit(f"unknown job: {script}")


def _ensure_kernel():
    import mcp_stdio
    mcp_stdio.ensure_kernel()
    return mcp_stdio


def _make_tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(64, 96, 220, 255))
    d.rectangle((16, 20, 24, 46), fill=(255, 255, 255, 255))
    d.rectangle((29, 20, 35, 46), fill=(255, 255, 255, 255))
    d.rectangle((40, 20, 48, 46), fill=(255, 255, 255, 255))
    d.rectangle((16, 20, 48, 26), fill=(255, 255, 255, 255))
    return img


def _update_notify(icon, state):
    """Tray balloon when an update finished downloading while the panel window is hidden."""
    import json
    import urllib.request
    import mcp_stdio
    notified = ""
    base = f"http://127.0.0.1:{int(mcp_stdio.CFG['port'])}"
    while True:
        time.sleep(20)
        try:
            req = urllib.request.Request(base + "/api/update/state",
                                         headers={"x-hub-token": mcp_stdio.CFG["token"]})
            with urllib.request.urlopen(req, timeout=3) as r:
                st = json.load(r)
        except Exception:
            continue
        latest = str(st.get("latest") or "")
        if st.get("status") != "ready" or not latest or latest == notified:
            continue
        if state.get("visible"):
            continue  # panel shows its own modal prompt
        notified = latest
        try:
            icon.notify(f"新版本 v{latest} 已下载完成，打开面板点击「立即重启更新」即可生效。", "memory-hub 更新")
        except Exception:
            pass


def _gui(start_hidden):
    import autostart
    import mcp_stdio
    import webview
    import pystray

    mcp_stdio.ensure_kernel()
    url = f"http://127.0.0.1:{mcp_stdio.CFG['port']}/"
    state = {"quitting": False, "visible": not start_hidden}
    window = webview.create_window("memory-hub · 控制面板", url, width=1320, height=880,
                                   min_size=(960, 640), hidden=start_hidden)

    def show(_icon=None, _item=None):
        try:
            if window is not None:
                window.show()
                state["visible"] = True
        except Exception:
            pass

    def on_closing():
        if state["quitting"]:
            return True
        try:
            window.hide()
            state["visible"] = False
        except Exception:
            pass
        return False

    window.events.closing += on_closing

    def toggle_autostart(icon, item):
        autostart.set_enabled(not autostart.is_enabled())

    def quit_app(icon, item):
        state["quitting"] = True
        try:
            icon.stop()
        finally:
            try:
                window.destroy()
            except Exception:
                pass

    menu = pystray.Menu(
        pystray.MenuItem("显示面板", show, default=True),
        pystray.MenuItem("开机自启", toggle_autostart, checked=lambda item: autostart.is_enabled()),
        pystray.MenuItem("退出", quit_app),
    )
    icon = pystray.Icon("memory-hub", _make_tray_image(), "memory-hub", menu)
    threading.Thread(target=icon.run, daemon=True).start()
    threading.Thread(target=_update_notify, args=(icon, state), daemon=True).start()

    def on_loaded():
        if not start_hidden:
            show()

    window.events.loaded += on_loaded
    try:
        webview.start()
    finally:
        try:
            icon.stop()
        except Exception:
            pass


def main():
    argv = sys.argv[1:]
    if "--kernel" in argv:
        import kernel
        kernel.main()
        return
    if "--job" in argv:
        i = argv.index("--job")
        _run_job(argv[i + 1] if i + 1 < len(argv) else "")
        return
    if "--mcp" in argv:
        import mcp_stdio
        mcp_stdio.main()
        return
    start_hidden = "--tray" in argv
    _gui(start_hidden)


if __name__ == "__main__":
    main()
