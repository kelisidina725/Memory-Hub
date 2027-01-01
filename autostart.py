"""Windows autostart toggle (HKCU Run) for memory-hub."""
import os
import sys
import time

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "memory-hub"
STARTUP_VBS = os.path.join(
    os.path.expanduser("~"), r"AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup",
    "memory-hub.vbs")


def target_command():
    if getattr(sys, "frozen", False):
        exe = sys.executable
        gui = os.path.join(os.path.dirname(exe), "memory-hub.exe")
        if os.path.exists(gui):
            exe = gui
        return f'"{exe}" --tray'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.exists(pyw) else sys.executable
    app = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")
    return f'"{exe}" "{app}" --tray'


def is_enabled():
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, APP_NAME)
        return bool(val)
    except FileNotFoundError:
        return False


def legacy_vbs_present():
    return os.path.exists(STARTUP_VBS)


def set_enabled(enabled):
    if os.name != "nt":
        raise RuntimeError("autostart is only supported on Windows")
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, target_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass
    # the old Startup-folder launcher is superseded by the Run value; drop it either way
    if os.path.exists(STARTUP_VBS):
        try:
            os.remove(STARTUP_VBS)
        except OSError:
            pass
    return is_enabled()


def info():
    return {"autostart": is_enabled(), "target": target_command(),
            "legacy_vbs": legacy_vbs_present(), "frozen": bool(getattr(sys, "frozen", False)),
            "time": int(time.time())}
