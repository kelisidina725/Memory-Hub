"""Single source of app version; used by /api/status, MCP serverInfo and the updater."""
import re

VERSION = "0.4.0"


def parse(v):
    """'v0.2.0' / '0.2.0-beta.1' -> (0, 2, 0). Non-numeric suffixes are ignored; invalid -> None."""
    if not isinstance(v, str):
        return None
    m = re.match(r"^[vV]?(\d+(?:\.\d+)*)", v.strip())
    if not m:
        return None
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def is_newer(candidate, current=None):
    a = parse(candidate)
    b = parse(current if current is not None else VERSION)
    if a is None or b is None:
        return False
    return a > b
