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


def clean_env(base=None):
    """Environment for launching our own exe (kernel / job / update restart).

    PyInstaller onefile exports _PYI_* markers so a nested launch would reuse the parent's
    _MEI temp dir; the child then locks files the parent tries to delete on exit, which
    leaves a "Failed to remove temporary directory" box and stale _MEI folders.
    """
    env = dict(os.environ if base is None else base)
    for k in list(env):
        if k.startswith("_PYI_") or k in ("_MEIPASS", "_MEIPASS2", "PYINSTALLER_RESET_ENVIRONMENT"):
            env.pop(k, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env

