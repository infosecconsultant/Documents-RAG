"""The folders being indexed.

Files are read where they are and never copied. Every update re-scans the
folders: new files are added, edited files are re-indexed, deleted files are
dropped from the index.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import config, versions

SUPPORTED = (".pdf", ".docx", ".zip", ".xlsx", ".csv", ".pptx", ".txt", ".md", ".rst",
             ".html", ".htm", ".asn", ".asn1", ".wsdl", ".xsd", ".yaml", ".yml")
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


def labels() -> dict[str, str]:
    """Display name per folder id: the folder's name, or its full path when two share a name."""
    roots = current()
    names = [r.name or str(r) for r in roots]
    return {folder_id(r): (n if names.count(n) == 1 else str(r)) for r, n in zip(roots, names)}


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


def scan(log=print) -> tuple[list[dict], list[tuple[str, str]]]:
    """List every indexable file, plus (file, reason) for types that cannot be indexed."""
    entries, unsupported = [], []
    roots = current()
    for root in roots:
        if not root.is_dir():
            log(f"Folder not found, skipping it: {root}")
            continue
        fid, count = folder_id(root), 0
        prefix = f"{root.name}/" if len(roots) > 1 else ""
        for path in sorted(root.rglob("*")):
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
            })
            count += 1
        log(f"Folder {root}: {count} files")

    # Unrelated files that happen to share a name ("readme" in two folders) are
    # separate documents: tell them apart by where they live. Files that differ
    # only by version are releases of one document and stay together.
    same: dict[tuple, list[dict]] = {}
    for e in entries:
        same.setdefault((e["doc"].lower(), e["version"]), []).append(e)
    for group in same.values():
        if len(group) > 1:
            for e in group:
                where = Path(e["file"]).parent.as_posix()
                if where in (".", ""):
                    where = Path(e["path"]).parent.name
                e["doc"] = f"{e['doc']} ({where})"[:90]
    versions.mark_superseded(entries)
    return entries, unsupported
