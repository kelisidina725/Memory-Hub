"""Path resolution shared by source runs and PyInstaller one-file builds.

BASE: writable app dir (exe dir when frozen, source dir otherwise) -> config.json, logs, data, backups.
RES:  bundled read-only resources (panel.html) -> _MEIPASS when frozen.
"""
import os
import sys

FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    BASE = os.path.dirname(os.path.abspath(sys.executable))
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
    RES = BASE
