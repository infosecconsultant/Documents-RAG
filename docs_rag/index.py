"""Builds and updates the index.

Two files hold everything:
  data/index.sqlite  documents, passages, an FTS5 keyword index, raw embeddings,
                     one-sentence summaries, and the list of files that were skipped
  data/vectors.npz   the embeddings as one normalised float32 matrix, rewritten
                     after each update and loaded into memory at query time
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np

from . import config, folders, llm, parse, versions

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE,           -- "<folder id>|relative|path", plus "/member" for a file inside a zip
    source TEXT,               -- key of the file on disk this row came from (itself, or its zip)
    name TEXT,                 -- path shown to the user
    doc TEXT,                  -- the document this file belongs to (file name without version)
    version TEXT,
    title TEXT,
    kind TEXT DEFAULT 'text',  -- text | api (interface definitions) | table (spreadsheets)
    superseded INTEGER DEFAULT 0,
    stamp TEXT);               -- mtime:size, to notice edits
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id), section TEXT,
    page INTEGER, text TEXT, emb BLOB);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, section, doc, content='', tokenize="unicode61 tokenchars '+'");
CREATE TABLE IF NOT EXISTS summaries(doc TEXT PRIMARY KEY, title TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS skipped(
    file TEXT, reason TEXT,
    partial INTEGER DEFAULT 0,  -- 1 = indexed, but part of it could not be read
    source TEXT);               -- key of the file it belongs to; NULL = unsupported file type
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


# Raise this when files are read or split differently, so that an index built
# by an older version is read again in full on the next update. Without it the
# old passages would stay until each file happened to change.
INDEX_VERSION = 3


def connect() -> sqlite3.Connection:
    config.DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(config.DB, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


# ---------------------------------------------------------------- chunking

MIN_WORDS = 3       # a section shorter than this is a stray fragment, not content


def chunk_blocks(blocks: list[parse.Block]) -> list[dict]:
    """Pack consecutive blocks of one section into passages of about CHUNK_WORDS words."""
    chunks: list[dict] = []
    words: list[str] = []
    section, page = "", None
    fresh = 0           # words added since the last passage was cut
    carried = False     # the passage opens with words repeated from the one before

    def flush(carry: bool):
        nonlocal words, fresh, carried
        real = sum(1 for w in words if w != "\n")
        # A passage needs something new in it: the words carried over from the
        # previous one do not make a passage on their own. A short section (a
        # slide, a one-line answer in an FAQ) is content and is kept.
        if fresh and (carried or real >= MIN_WORDS or not chunks):
            chunks.append({"section": section, "page": page, "text": " ".join(words)})
        words = words[-config.CHUNK_OVERLAP:] if carry else []
        fresh, carried = 0, carry

    for b in blocks:
        if b.section != section:
            flush(carry=False)
            section, page = b.section, b.page
        if not words:
            page = b.page
        for w in b.text.split():
            words.append(w if len(w) <= 200 else w[:200])   # hex dumps, base64
            fresh += 1
            if len(words) >= config.CHUNK_WORDS:
                flush(carry=True)
                page = b.page
        words.append("\n")
    flush(carry=False)
    for c in chunks:
        c["text"] = re.sub(r" ?\n ?", "\n", c["text"]).strip()
    return [c for c in chunks if c["text"]]


def chunk_api(blocks: list[parse.Block], limit: int = 450) -> list[dict]:
    """One passage per definition, formatting intact; only very long ones are split."""
    chunks = []
    for b in blocks:
        part, count = [], 0
        for line in b.text.split("\n"):
            n = len(line.split())
            if part and count + n > limit:
                chunks.append({"section": b.section, "page": None, "text": "\n".join(part)})
                part, count = [], 0
            part.append(line[:2000])
            count += n
        if part and "".join(part).strip():
            chunks.append({"section": b.section, "page": None, "text": "\n".join(part)})
    return chunks


def identifier_words(text: str) -> str:
    """'CreateOrderRequest' -> 'Create Order Request'.

    Added to the keyword index so a search for "create order" finds a
    definition whose file only contains the joined-up identifier.
    """
    out = []
    for ident in set(re.findall(r"[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*", text)):
        parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", ident)
        if len(parts) > 1:
            out.append(" ".join(parts))
    return " ".join(sorted(out))


def _fts_text(text: str, section: str, kind: str) -> str:
    return text + "\n" + identifier_words(section + " " + text) if kind == "api" else text


# ---------------------------------------------------------------- embeddings

def embed(texts: list[str], client: httpx.Client | None = None) -> np.ndarray:
    own = client is None
    client = client or httpx.Client(timeout=600)
    try:
        r = client.post(f"{config.OLLAMA}/api/embed",
                        json={"model": config.EMBED_MODEL, "input": texts, "truncate": True})
        r.raise_for_status()
        vecs = np.asarray(r.json()["embeddings"], dtype=np.float32)
    finally:
        if own:
            client.close()
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-12
    return vecs


# ---------------------------------------------------------------- skipped files

def skipped_files(db: sqlite3.Connection | None = None) -> list[dict]:
    own = db is None
    db = db or connect()
    rows = [dict(r) for r in db.execute("SELECT file, reason, partial FROM skipped ORDER BY partial, file")]
    if own:
        db.close()
    return rows


def report_skipped(db: sqlite3.Connection, log) -> None:
    """Say on every update which files were left out, and why."""
    rows = skipped_files(db)
    whole = [r for r in rows if not r["partial"]]
    if whole:
        log(f"Skipped {len(whole)} file{'' if len(whole) == 1 else 's'} that could not be indexed:")
        for r in whole:
            log(f"  SKIPPED  {r['file']}: {r['reason']}")
    for r in rows:
        if r["partial"]:
            log(f"  PARTLY READ  {r['file']}: {r['reason']}")


# ---------------------------------------------------------------- update

def remove_file(db: sqlite3.Connection, source: str) -> None:
    """Drop everything that came from one file on disk, including its keyword-index rows."""
    base = db.execute("SELECT doc, title FROM files WHERE key=?", (source,)).fetchone()
    if not base:
        return
    for f in db.execute("SELECT id, kind FROM files WHERE source=?", (source,)).fetchall():
        for c in db.execute("SELECT id, section, text FROM chunks WHERE file_id=?", (f["id"],)).fetchall():
            # The keyword index keeps no copy of the text, so a delete has to
            # present exactly what was inserted.
            db.execute("INSERT INTO chunks_fts(chunks_fts,rowid,text,section,doc) VALUES('delete',?,?,?,?)",
                       (c["id"], _fts_text(c["text"], c["section"], f["kind"]), c["section"],
                        f"{base['doc']} {base['title']}"))
        db.execute("DELETE FROM chunks WHERE file_id=?", (f["id"],))
    db.execute("DELETE FROM files WHERE source=?", (source,))
    db.execute("DELETE FROM skipped WHERE source=?", (source,))
    db.execute("DELETE FROM summaries WHERE doc=?", (base["doc"],))     # rewritten on the next pass


def rename_doc(db: sqlite3.Connection, source: str, doc: str) -> None:
    """Give a file a new document name without reading or embedding it again.

    The keyword index stores the document name with every passage, so each
    row is taken out under the old name and put back under the new one.
    """
    base = db.execute("SELECT doc, title FROM files WHERE key=?", (source,)).fetchone()
    if not base or base["doc"] == doc:
        return
    old, new = f"{base['doc']} {base['title']}", f"{doc} {base['title']}"
    for f in db.execute("SELECT id, kind FROM files WHERE source=?", (source,)).fetchall():
        for c in db.execute("SELECT id, section, text FROM chunks WHERE file_id=?", (f["id"],)).fetchall():
            text = _fts_text(c["text"], c["section"], f["kind"])
            db.execute("INSERT INTO chunks_fts(chunks_fts,rowid,text,section,doc) VALUES('delete',?,?,?,?)",
                       (c["id"], text, c["section"], old))
            db.execute("INSERT INTO chunks_fts(rowid,text,section,doc) VALUES(?,?,?,?)",
                       (c["id"], text, c["section"], new))
    db.execute("UPDATE files SET doc=? WHERE source=?", (doc, source))
    db.execute("DELETE FROM summaries WHERE doc IN (?,?)", (base["doc"], doc))    # rewritten on the next pass


def ingest(log=print) -> int:
    """Bring the files table in line with the folders: drop stale files, read new ones."""
    db = connect()
    signature = "SELECT GROUP_CONCAT(id || ':' || superseded) FROM (SELECT id, superseded FROM files ORDER BY id)"
    before = db.execute(signature).fetchone()[0]

    stored = db.execute("SELECT value FROM meta WHERE key='index_version'").fetchone()
    if (stored["value"] if stored else "1") != str(INDEX_VERSION):
        if db.execute("SELECT 1 FROM files LIMIT 1").fetchone():
            log("This version reads files differently from the one that built the index. "
                "Every file is read again, once.")
            for table in ("chunks", "files", "summaries", "skipped"):
                db.execute(f"DELETE FROM {table}")
            db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('delete-all')")
        db.execute("INSERT OR REPLACE INTO meta VALUES('index_version',?)", (str(INDEX_VERSION),))
        db.commit()

    entries, unsupported = folders.scan(log)
    db.execute("DELETE FROM skipped WHERE source IS NULL")       # recomputed on every scan
    db.executemany("INSERT INTO skipped(file,reason) VALUES(?,?)", unsupported)

    # Files that were edited, moved or deleted leave the index first.
    by_key = {e["key"]: e for e in entries}
    gone = 0
    for row in db.execute("SELECT key, stamp, doc, name FROM files WHERE key=source").fetchall():
        e = by_key.get(row["key"])
        if e is None or e["stamp"] != row["stamp"]:
            remove_file(db, row["key"])
            gone += 1
            continue
        # An unchanged file can still be shown differently than before: a
        # namesake turned up in another folder, or a second folder was added.
        if row["doc"] != e["doc"]:
            rename_doc(db, row["key"], e["doc"])
        if row["name"] != e["file"]:
            for table, column in (("files", "name"), ("skipped", "file")):
                db.execute(f"UPDATE {table} SET {column} = ? || substr({column}, ?) WHERE source=?",
                           (e["file"], len(row["name"]) + 1, row["key"]))
    db.commit()
    if gone:
        log(f"{gone} changed or removed file{'' if gone == 1 else 's'} dropped from the index")

    known = {r["key"] for r in db.execute("SELECT key FROM files")}
    insert = ("INSERT INTO files(key,source,name,doc,version,title,kind,superseded,stamp) "
              "VALUES(?,?,?,?,?,?,?,?,?)")
    added = 0
    for e in entries:
        if e["key"] in known:
            continue
        path = Path(e["path"])
        try:
            parsed = parse.parse_file(path)
        except Exception as err:
            parsed = [parse.ParsedDoc(path.name, [], "text", parse.unreadable(err))]
        tail = (int(e["superseded"]), e["stamp"])
        # The file is recorded even when nothing could be read, so it is not retried every time.
        own_kind = parsed[0].kind if parsed and parsed[0].name == path.name else "text"
        cur = db.execute(insert, (e["key"], e["key"], e["file"], e["doc"], e["version"], e["title"],
                                  own_kind, *tail))
        base_id, total = cur.lastrowid, 0
        for pd in parsed:
            member = pd.name.split("/", 1)[-1] if pd.name != path.name else ""     # file inside a zip
            if pd.problem:
                db.execute("INSERT INTO skipped(file,reason,partial,source) VALUES(?,?,?,?)",
                           (e["file"] + (f" > {member}" if member else ""), pd.problem,
                            int(bool(pd.blocks)), e["key"]))
            if not pd.blocks:
                continue
            file_id = base_id
            if member:
                cur = db.execute(insert, (f"{e['key']}/{member}", e["key"], f"{e['file']} > {member}",
                                          e["doc"], e["version"],
                                          f"{e['title']} ({member.rsplit('/', 1)[-1]})", pd.kind, *tail))
                file_id = cur.lastrowid
            for c in (chunk_api(pd.blocks) if pd.kind == "api" else chunk_blocks(pd.blocks)):
                cur = db.execute("INSERT INTO chunks(file_id,section,page,text) VALUES(?,?,?,?)",
                                 (file_id, c["section"], c["page"], c["text"]))
                db.execute("INSERT INTO chunks_fts(rowid,text,section,doc) VALUES(?,?,?,?)",
                           (cur.lastrowid, _fts_text(c["text"], c["section"], pd.kind), c["section"],
                            f"{e['doc']} {e['title']}"))
                total += 1
        db.commit()
        added += 1
        log(f"  {total:>5} passages  {e['file']}" + ("  (superseded)" if e["superseded"] else ""))

    # A file that was the newest release last time may have been superseded since.
    db.execute("UPDATE files SET superseded=1")
    db.executemany("UPDATE files SET superseded=0 WHERE source=?",
                   [(e["key"],) for e in entries if not e["superseded"]])
    db.commit()
    after = db.execute(signature).fetchone()[0]
    report_skipped(db, log)
    db.close()
    if before != after:
        config.VECTORS.unlink(missing_ok=True)      # forces the matrix to be rewritten
    return added


def embed_pending(log=print, batch: int = 32, workers: int = 4) -> int:
    db = connect()
    stored = db.execute("SELECT value FROM meta WHERE key='embed_model'").fetchone()
    if stored and stored["value"] != config.EMBED_MODEL:
        log(f"Embedding model changed ({stored['value']} -> {config.EMBED_MODEL}); re-embedding everything")
        db.execute("UPDATE chunks SET emb=NULL")
    db.execute("INSERT OR REPLACE INTO meta VALUES('embed_model',?)", (config.EMBED_MODEL,))
    db.commit()

    rows = db.execute(
        "SELECT c.id, c.section, c.text, f.title FROM chunks c "
        "JOIN files f ON f.id=c.file_id WHERE c.emb IS NULL ORDER BY c.id").fetchall()
    if not rows:
        db.close()
        return 0
    log(f"Embedding {len(rows)} passages with {config.EMBED_MODEL}")
    batches = [rows[i:i + batch] for i in range(0, len(rows), batch)]
    client = httpx.Client(timeout=600)

    def work(rs):
        # The document and section names go in with the text, so a passage that
        # never mentions its own subject can still be found.
        texts = [r["title"] + (f" - {r['section']}" if r["section"] else "") + f"\n{r['text'][:6000]}"
                 for r in rs]
        return [r["id"] for r in rs], embed(texts, client)

    done = 0
    with ThreadPoolExecutor(workers) as pool:
        for n, (ids, vecs) in enumerate(pool.map(work, batches), 1):
            db.executemany("UPDATE chunks SET emb=? WHERE id=?",
                           [(v.astype(np.float16).tobytes(), i) for i, v in zip(ids, vecs)])
            done += len(ids)
            if n % 50 == 0:
                db.commit()
                log(f"  embedded {done}/{len(rows)}")
    db.commit()
    client.close()
    db.close()
    return done


def write_matrix(log=print) -> int:
    db = connect()
    ids, vecs, current = [], [], []
    for r in db.execute("SELECT c.id, c.emb, f.superseded FROM chunks c JOIN files f ON f.id=c.file_id "
                        "WHERE c.emb IS NOT NULL ORDER BY c.id"):
        ids.append(r["id"])
        vecs.append(np.frombuffer(r["emb"], dtype=np.float16))
        current.append(not r["superseded"])
    db.close()
    if not ids:
        config.VECTORS.unlink(missing_ok=True)
        return 0
    mat = np.vstack(vecs).astype(np.float32)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True) + 1e-12
    # Written under a temporary name and swapped in, so a running server never sees half a file.
    tmp = config.VECTORS.with_name("vectors.tmp.npz")
    np.savez(tmp, vectors=mat, ids=np.asarray(ids, dtype=np.int64),
             current=np.asarray(current, dtype=bool))
    os.replace(tmp, config.VECTORS)
    log(f"Index holds {mat.shape[0]:,} passages")
    return len(ids)


# ---------------------------------------------------------------- summaries

SUMMARY_SYSTEM = ("You write catalogue entries for documents. Reply with exactly one plain sentence of "
                  "at most 30 words saying what the document covers. Do not start with 'This document' "
                  "and do not mention version numbers or dates.")


def clean_title(title: str) -> str:
    """'Handbook v2.1' -> 'Handbook'."""
    return re.sub(r"\s{2,}", " ", versions.strip(title)).strip(" -_:.,")


def summarize(log=print) -> int:
    """One sentence per document, written by the answer model from the opening pages."""
    db = connect()
    todo = [r["doc"] for r in db.execute(
        "SELECT DISTINCT f.doc FROM files f JOIN chunks c ON c.file_id=f.id "
        "WHERE f.doc NOT IN (SELECT doc FROM summaries) ORDER BY f.doc")]
    if todo:
        log(f"Writing one-sentence summaries for {len(todo)} documents with {config.chat_model()}")
    done = 0
    for doc in todo:
        # Summarise the newest release, preferring prose over spreadsheets and schemas.
        main = db.execute(
            "SELECT f.id, f.title, COUNT(c.id) n FROM files f JOIN chunks c ON c.file_id=f.id "
            "WHERE f.doc=? GROUP BY f.id ORDER BY f.superseded, f.kind!='text', n DESC LIMIT 1",
            (doc,)).fetchone()
        rows = db.execute("SELECT section, text FROM chunks WHERE file_id=? ORDER BY id LIMIT 14",
                          (main["id"],)).fetchall()
        body = [r for r in rows if r["section"]] or rows      # skip a cover page when there is more
        excerpt = "\n\n".join(f"{r['section']}\n{r['text']}" for r in body)[:6000]
        title = clean_title(main["title"])
        try:
            text = llm.chat([{"role": "system", "content": SUMMARY_SYSTEM},
                             {"role": "user", "content": f"Title: {title}\n\nOpening pages:\n{excerpt}"}])
        except Exception as err:
            log(f"  summaries stopped at {doc}: {err}")
            break
        text = " ".join(text.split()).strip('"')
        if text:
            db.execute("INSERT OR REPLACE INTO summaries VALUES(?,?,?)", (doc, title, text))
            db.commit()
            done += 1
            if done % 25 == 0:
                log(f"  {done}/{len(todo)}")
    db.close()
    return done


# ---------------------------------------------------------------- entry points

_lock = threading.Lock()


class Busy(RuntimeError):
    """Another update is already running."""


def build(log=print, models: bool = True):
    """Bring the index up to date with the folders.

    models=False leaves out the steps that need Ollama (embedding new passages
    and writing summaries). That is enough to take a removed folder out of the
    index; anything new is picked up by the next full update.
    """
    if not _lock.acquire(blocking=False):
        raise Busy("An update is already running. Wait for it to finish.")
    try:
        log("Checking the folders for new or changed files")
        added = ingest(log)
        log(f"{added} new file{'' if added == 1 else 's'} read")
        embedded = embed_pending(log) if models else 0
        if added or embedded or not models or not config.VECTORS.exists():
            write_matrix(log)
        if models:
            summarize(log)
    finally:
        _lock.release()


def stats() -> dict:
    db = connect()
    one = lambda q: db.execute(q).fetchone()[0]
    has_text = "EXISTS (SELECT 1 FROM chunks c WHERE c.file_id=files.id)"
    out = {
        "documents": one(f"SELECT COUNT(DISTINCT doc) FROM files WHERE {has_text}"),
        "files": one(f"SELECT COUNT(DISTINCT source) FROM files WHERE {has_text}"),
        "superseded_files": one(f"SELECT COUNT(DISTINCT source) FROM files WHERE superseded=1 AND {has_text}"),
        "passages": one("SELECT COUNT(*) FROM chunks"),
        "embedded": one("SELECT COUNT(*) FROM chunks WHERE emb IS NOT NULL"),
        "summaries": one("SELECT COUNT(*) FROM summaries"),
        "folders": [str(p) for p in folders.current()],
        "skipped": skipped_files(db),
    }
    db.close()
    return out
