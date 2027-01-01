"""memory-hub entry point: GUI window/tray, kernel, MCP stdio thin client, or job runner.

Modes:
  memory-hub.exe                -> tray + native window (control panel)
  memory-hub.exe --tray         -> tray only (autostart); window hidden until opened
  memory-hub.exe --kernel       -> resident HTTP kernel (no window)
  memory-hub.exe --mcp          -> MCP stdio client (console build: memory-hub-mcp.exe)
  memory-hub.exe --job <script> -> run ai_tidy.py / ai_merge_topics.py in-process
"""
import os
import sys
import threading
import time


def _run_job(script):
    name = os.path.basename(script)
    if name == "ai_tidy.py":
        import ai_tidy
        ai_tidy.main()
    elif name == "ai_merge_topics.py":
        import ai_merge_topics
        ai_merge_topics.main()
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


def _gui(start_hidden):
    import autostart
    import mcp_stdio
    import webview
    import pystray

    mcp_stdio.ensure_kernel()
    url = f"http://127.0.0.1:{mcp_stdio.CFG['port']}/"
    state = {"quitting": False}
    window = webview.create_window("memory-hub · 控制面板", url, width=1320, height=880,
                                   min_size=(960, 640), hidden=start_hidden)

    def show(_icon=None, _item=None):
        try:
            if window is not None:
                window.show()
        except Exception:
            pass

    def on_closing():
        if state["quitting"]:
            return True
        try:
            window.hide()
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
    exe_name = os.path.basename(sys.executable).lower()
    if "--kernel" in argv:
        import kernel
        kernel.main()
        return
    if "--job" in argv:
        i = argv.index("--job")
        _run_job(argv[i + 1] if i + 1 < len(argv) else "")
        return
    if "--mcp" in argv or "memory-hub-mcp" in exe_name:
        import mcp_stdio
        mcp_stdio.main()
        return
    start_hidden = "--tray" in argv
    _gui(start_hidden)


if __name__ == "__main__":
    main()
