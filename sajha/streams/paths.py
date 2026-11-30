"""
SAJHA MCP Server — the small path language of stream configs (``$.a.b``, ``$.items[0].id``, ``$``).
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com
"""

from __future__ import annotations

import re
from typing import Any, List

MISSING = object()
_TOKEN = re.compile(r'\.([^.\[\]]+)|\[(\d+)\]|\[[\'"]([^\'"]+)[\'"]\]')


def parse(path: str) -> List[Any]:
    p = (path or '$').strip()
    if p.startswith('$'):
        p = p[1:]
    elif p and not p.startswith(('.', '[')):
        p = '.' + p                      # "a.b" is accepted as "$.a.b"
    out: List[Any] = []
    pos = 0
    while pos < len(p):
        m = _TOKEN.match(p, pos)
        if not m:
            raise ValueError(f'unsupported path {path!r} (use $.a.b or $.a[0])')
        out.append(int(m.group(2)) if m.group(2) is not None else (m.group(1) or m.group(3)))
        pos = m.end()
    return out


def get(obj: Any, path: str, default: Any = MISSING) -> Any:
    cur = obj
    for part in parse(path):
        if isinstance(part, int):
            if isinstance(cur, list) and -len(cur) <= part < len(cur):
                cur = cur[part]
                continue
            return default
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
            continue
        return default
    return cur
