"""Version numbers in file names.

"Handbook v1.0.pdf" and "Handbook v2.1.pdf" are treated as two releases of one
document. Only the newest is searched by default; the older one stays in the
index, marked superseded.
"""
from __future__ import annotations

import re

# "v2", "V2.1", "version 3.0.1", "v2_1"
VERSION_RE = re.compile(r"(?<![A-Za-z0-9])[vV](?:ersion)?[\s._-]?(\d{1,3}(?:[._]\d{1,3}){0,3})")


def version(text: str) -> str | None:
    m = VERSION_RE.search(text)
    return m.group(1).replace("_", ".") if m else None


def key(v: str | None) -> tuple[int, ...]:
    """Sort key: "2.10" sorts after "2.9"; no version sorts first."""
    return tuple(int(p) for p in v.split(".")) if v else (0,)


def strip(text: str) -> str:
    """The name with its version removed: 'Handbook v2.1' -> 'Handbook'."""
    return VERSION_RE.sub("", text)


def mark_superseded(entries: list[dict]) -> None:
    """Set entry["superseded"] on every entry whose document has a newer release."""
    newest: dict[str, tuple[int, ...]] = {}
    for e in entries:
        k = key(e["version"])
        if k > newest.get(e["doc"], (-1,)):
            newest[e["doc"]] = k
    for e in entries:
        e["superseded"] = key(e["version"]) != newest[e["doc"]]
