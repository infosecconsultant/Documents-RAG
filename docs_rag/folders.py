"""The folders being indexed.

Files are read where they are and never copied. Every update re-scans the
folders: new files are added, edited files are re-indexed, deleted files are
dropped from the index.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from . import config, versions

SUPPORTED = (".pdf", ".docx", ".zip", ".xlsx", ".csv", ".pptx", ".txt", ".md", ".rst",
             ".html", ".htm", ".asn", ".asn1", ".wsdl", ".xsd", ".yaml", ".yml", ".json")
# Not readable, but passed to the parser so it can say exactly why.
REPORTED = (".doc",)


def current() -> list[Path]:
    """The configured folders, in the order they were added."""
    return [Path(v) for v in config.settings().get("folders") or [] if str(v).strip()]


def _save(paths: list[Path]) -> None:
    config.save_setting("folders", [str(p) for p in paths])


def add(path: str) -> Path:
    """Add a folder. Raises ValueError if it is not a folder or overlaps one already added."""
    p = Path((path or "").strip().strip('"')).expanduser()
    if not str(p).strip() or not p.is_dir():
        raise ValueError(f"Not a folder: {path}")
    p = p.resolve()
    existing = current()
    for other in existing:
        o = other.resolve() if other.exists() else other
        if o == p:
            return p
        if o in p.parents:
            raise ValueError(f"{p} is already covered by {o}")
        if p in o.parents:
            raise ValueError(f"{p} contains {o}, which is already added. Remove that one first.")
    _save(existing + [p])
    return p


def remove(path: str) -> bool:
    target = str(Path((path or "").strip().strip('"'))).lower().rstrip("\\/")
    existing = current()
    keep = [p for p in existing if str(p).lower().rstrip("\\/") != target]
    _save(keep)
    return len(keep) != len(existing)


def clear() -> None:
    _save([])


def folder_id(root: Path) -> str:
    """Short stable id for a folder, used in index keys so two folders never collide."""
    return hashlib.sha1(str(root).lower().encode()).hexdigest()[:8]


def display_names(roots: list[Path]) -> dict[Path, str]:
    """A short name per folder: its own name, or enough of its path to tell two apart.

    D:/x/Docs and E:/y/Docs become "x/Docs" and "y/Docs".
    """
    def tail(root: Path, depth: int) -> str:
        return "/".join(root.parts[-depth:]) if root.name else str(root)

    out: dict[Path, str] = {}
    for root in roots:
        depth = 1
        while depth < len(root.parts) and any(
                other != root and tail(other, depth).lower() == tail(root, depth).lower() for other in roots):
            depth += 1
        out[root] = tail(root, depth)
    return out


def labels() -> dict[str, str]:
    """Display name per folder id (see display_names)."""
    return {folder_id(r): name for r, name in display_names(current()).items()}


def id_of(key: str) -> str:
    """The folder id inside an index key ("<folder id>|relative|path")."""
    m = re.match(r"([0-9a-f]{8})\|", key or "")
    return m.group(1) if m else ""


def resolve(key: str) -> Path | None:
    """The file behind an index key, provided its folder is still configured."""
    m = re.fullmatch(r"([0-9a-f]{8})\|(.+)", key or "")
    if not m:
        return None
    for root in current():
        if folder_id(root) == m.group(1):
            path = (root / m.group(2).replace("|", "/")).resolve()
            return path if root.resolve() in path.parents else None
    return None


def _doc_name(stem: str) -> str:
    """What a document is called: its file name without the version."""
    name = re.sub(r"[_\-.]+", " ", versions.strip(stem))
    return re.sub(r"\s{2,}", " ", name).strip()[:70] or stem[:70]


def _walk(root: Path):
    """Every file under root. Hidden folders (.git, .venv) are not entered."""
    for here, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__MACOSX")
        for name in sorted(files):
            yield Path(here) / name


def scan(log=print) -> tuple[list[dict], list[tuple[str, str]]]:
    """List every indexable file, plus (file, reason) for types that cannot be indexed."""
    entries, unsupported = [], []
    roots = current()
    shown = display_names(roots)
    for root in roots:
        if not root.is_dir():
            log(f"Folder not found, skipping it: {root}")
            continue
        fid, count = folder_id(root), 0
        prefix = f"{shown[root]}/" if len(roots) > 1 else ""
        for path in _walk(root):
            if not path.is_file() or path.name.startswith(("~$", ".")):
                continue
            rel = path.relative_to(root).as_posix()
            if path.suffix.lower() not in SUPPORTED + REPORTED:
                kind = path.suffix.lower() or "without an extension"
                unsupported.append((prefix + rel, f"File type {kind} is not supported."))
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            entries.append({
                "key": f"{fid}|" + rel.replace("/", "|"),     # "/" is reserved for archive members
                "path": str(path),
                "stamp": f"{st.st_mtime_ns}:{st.st_size}",    # changes when the file is edited
                "doc": _doc_name(path.stem),
                "version": versions.version(path.stem),
                "title": path.stem,
                "file": prefix + rel,
                # the folder it sits in, as shown to the user
                "where": (Path(prefix + rel).parent.as_posix() if "/" in prefix + rel else shown[root]),
            })
            count += 1
        log(f"Folder {root}: {count} files")

    # "manual v1" and "Manual v2" are one document: use one spelling for both.
    spelling: dict[str, str] = {}
    for e in entries:
        e["doc"] = spelling.setdefault(e["doc"].lower(), e["doc"])

    # Unrelated files that happen to share a name ("readme" in two folders) are
    # separate documents: tell them apart by where they live. A name counts as
    # shared when the same version of it turns up in more than one folder. One
    # release saved in two formats side by side (v2.1 as .pdf and .docx) does
    # not, and neither do files that differ only by version: those are releases
    # of one document and stay together, also once the name carries its folder.
    places: dict[tuple, set[str]] = {}
    for e in entries:
        places.setdefault((e["doc"].lower(), e["version"]), set()).add(e["where"])
    shared = {name for (name, _version), where in places.items() if len(where) > 1}
    for e in entries:
        if e["doc"].lower() in shared:
            e["doc"] = f"{e['doc']} ({e['where']})"[:90]
    versions.mark_superseded(entries)
    return entries, unsupported
