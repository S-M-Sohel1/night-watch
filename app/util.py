from __future__ import annotations

import re
from datetime import datetime
from typing import Any


class _Missing:
    """Sentinel for a fact that is absent (distinct from JSON null)."""

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING = _Missing()

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")


def parse_ts(s: Any) -> datetime | None:
    """Parse YYYY-MM-DDTHH:MM:SS+06:00; None if malformed."""
    if not isinstance(s, str) or not TS_RE.match(s):
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def get_path(obj: Any, path: str, public_only: bool = False) -> Any:
    """Dotted-path lookup; MISSING if any step is absent or null.

    Internal keys (leading underscore) are hidden when public_only is set.
    """
    cur = obj
    for part in path.split("."):
        if public_only and part.startswith("_"):
            return MISSING
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
        if cur is None:
            return MISSING
    return cur


def minutes_between(t_earlier: float, t_later: float) -> int:
    return int((t_later - t_earlier) // 60)


def json_safe(v: Any) -> Any:
    return None if v is MISSING else v
