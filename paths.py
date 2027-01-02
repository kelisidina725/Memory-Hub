"""Path resolution shared by source runs and PyInstaller one-file builds.

BASE: writable app dir (exe dir when frozen, source dir otherwise) -> config.json, logs, data, backups.
RES:  bundled read-only resources (panel.html) -> _MEIPASS when frozen.
"""
import os
import re
import sys

FROZEN = bool(getattr(sys, "frozen", False))

if FROZEN:
    BASE = os.path.dirname(os.path.abspath(sys.executable))
    RES = getattr(sys, "_MEIPASS", BASE)
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
    RES = BASE

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|%([A-Za-z_][A-Za-z0-9_]*)%")


def resolve_path(value):
    """Expand ~ and $VAR / ${VAR} / %VAR% in a configured path."""
    if not isinstance(value, str) or not value:
        return value

    def _sub(m):
        name = m.group(1) or m.group(2) or m.group(3)
        return os.environ.get(name, m.group(0))

    return os.path.expanduser(_VAR_RE.sub(_sub, value))


def env_path(*names, default=""):
    """First non-empty env var (resolved as a path), else default."""
    for name in names:
        val = os.environ.get(name)
        if val and val.strip():
            return resolve_path(val.strip())
    return resolve_path(default)


def config_home():
    """Config root honouring XDG_CONFIG_HOME, else ~/.config."""
    return env_path("XDG_CONFIG_HOME", default=os.path.join(os.path.expanduser("~"), ".config"))

