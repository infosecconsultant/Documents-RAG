"""The local web site: one page and a small JSON API. Listens on localhost only."""
from __future__ import annotations

import json
import queue
import threading
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import config, folders, index, llm, rag, versions

app = FastAPI(title=config.APP_NAME)
STATIC = Path(__file__).parent / "static"


def _host_name(value: str) -> str:
    """'127.0.0.1:8767' -> '127.0.0.1', '[::1]:8767' -> '::1'."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class LocalOnly:
    """Refuse requests that reach this server under a name that is not its own.

    The server has no login because it only listens on this machine. A web
    page elsewhere can still get the browser to send requests here, either
    directly or by pointing its own domain name at 127.0.0.1. Both show: the
    Host header carries the foreign name, or the Origin header names the page.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            allowed = config.allowed_hosts()
            origin = headers.get("origin")
            if (_host_name(headers.get("host", "")) not in allowed
                    or (origin is not None and _host_name(urlsplit(origin).netloc) not in allowed)):
                response = JSONResponse({"error": "This address is not served."}, status_code=403)
                await response(scope, receive, send)
                return
        await self.inner(scope, receive, send)


app.add_middleware(LocalOnly)


class Turn(BaseModel):
    question: str
    answer: str = ""


class Ask(BaseModel):
    question: str
    doc: str | None = None
    k: int = config.TOP_K
    include_superseded: bool = False
    history: list[Turn] = []     # the conversation so far, oldest first, when this is a follow-up


class Folders(BaseModel):
    add: str = ""        # folder to add
    remove: str = ""     # folder to remove


class Model(BaseModel):
    name: str
    download: bool = False


def ndjson(events) -> StreamingResponse:
    return StreamingResponse((json.dumps(e) + "\n" for e in events), media_type="application/x-ndjson")


@app.get("/")
def home():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/icon.ico")
def icon():
    return FileResponse(STATIC / "icon.ico", media_type="image/x-icon")


@app.get("/api/stats")
def stats():
    return {**index.stats(), "chat_model": config.chat_model(), "embed_model": config.EMBED_MODEL,
            "app_name": config.APP_NAME}


@app.get("/api/documents")
def documents():
    """Every document with its one-sentence summary and the files indexed for it."""
    db = index.connect()
    summaries = {r["doc"]: dict(r) for r in db.execute("SELECT * FROM summaries")}
    folder_names = folders.labels()
    docs: dict[str, dict] = {}
    rows = db.execute(
        "SELECT f.id, f.doc, f.version, f.name, f.title, f.superseded, f.kind, f.source, "
        "COUNT(c.id) passages FROM files f JOIN chunks c ON c.file_id=f.id GROUP BY f.id ORDER BY f.doc")
    for r in rows:
        d = docs.setdefault(r["doc"], {
            "doc": r["doc"],
            "folder": folder_names.get(folders.id_of(r["source"]), ""),
            "summary": summaries.get(r["doc"], {}).get("summary", ""),
            "passages": 0, "files": []})
        d["passages"] += r["passages"]
        d["files"].append({"name": r["name"], "version": r["version"], "kind": r["kind"],
                           "superseded": r["superseded"], "passages": r["passages"],
                           "url": f"/api/file/{r['id']}"})
    db.close()
    out = sorted(docs.values(), key=lambda d: (d["folder"].lower(), d["doc"].lower()))
    for d in out:
        d["files"].sort(key=lambda f: (f["superseded"], [-n for n in versions.key(f["version"])],
                                       f["kind"] != "text", f["name"]))
        newest = [f["version"] for f in d["files"] if not f["superseded"] and f["version"]]
        d["versions"] = sorted(set(newest), key=versions.key, reverse=True)
        d["has_api"] = any(f["kind"] == "api" for f in d["files"])
    return out


@app.get("/api/file/{file_id}")
def open_file(file_id: int):
    """Open an indexed file from a citation. Serves nothing outside the configured folders."""
    db = index.connect()
    row = db.execute("SELECT source FROM files WHERE id=?", (file_id,)).fetchone()
    db.close()
    path = folders.resolve(row["source"]) if row else None
    if not path or not path.is_file():
        raise HTTPException(404, "That file is no longer in one of the folders")
    headers = {"X-Content-Type-Options": "nosniff"}
    if path.suffix.lower() != ".pdf":
        # An indexed HTML or XML file is somebody's document, not part of this
        # site. The sandbox stops its scripts from running and from calling the
        # API as if they were the page. (PDFs are left alone: browsers do not
        # show a sandboxed PDF.)
        headers["Content-Security-Policy"] = "sandbox"
    return FileResponse(path, filename=path.name, content_disposition_type="inline", headers=headers)


@app.post("/api/folders")
def update_folders(body: Folders):
    """Add or remove a folder (or neither, to re-scan) and update the index; streams progress."""
    try:
        if body.remove:
            folders.remove(body.remove)
        if body.add:
            folders.add(body.add)
    except ValueError as err:
        return JSONResponse({"error": str(err)}, status_code=400)

    lines: queue.Queue = queue.Queue()

    def work():
        try:
            index.build(log=lambda m: lines.put({"type": "log", "text": str(m)}))
            lines.put({"type": "done"})
        except Exception as err:
            lines.put({"type": "error", "error": str(err)})
        lines.put(None)

    threading.Thread(target=work, daemon=True).start()
    return ndjson(iter(lines.get, None))


@app.get("/api/models")
def models():
    """Installed answer models, plus suggestions for a machine with two 24 GB GPUs."""
    try:
        installed = {m["name"]: m for m in llm.installed()}
    except Exception as err:
        return JSONResponse({"error": f"Ollama is not reachable: {err}"}, status_code=503)
    out = [{**rec, "installed": rec["name"] in installed} for rec in llm.RECOMMENDED]
    listed = {m["name"] for m in out}
    for name, m in sorted(installed.items()):
        if name in listed or "embed" in name or name.startswith(("bge-", "nomic-", "mxbai-")):
            continue
        if "completion" in llm.capabilities(name):
            out.append({"name": name, "gb": round(m.get("size", 0) / 1e9),
                        "note": "Installed on this machine.", "installed": True})
    return {"current": config.chat_model(), "models": out}


@app.post("/api/model")
def set_model(body: Model):
    """Switch the answer model; streams progress.

    A model that is not installed is only fetched when the request says
    download=true, which the page sends from its Download button.
    """
    name = body.name.strip()

    def events():
        try:
            if not llm.has_model(name):
                if not body.download:
                    yield {"type": "error", "error": f"{name} is not installed. "
                           "Use the Download button to fetch it first."}
                    return
                for ev in llm.pull(name):
                    yield {"type": "progress", "status": ev.get("status", ""),
                           "completed": ev.get("completed"), "total": ev.get("total")}
            config.save_setting("chat_model", name)
            yield {"type": "done", "model": name}
        except Exception as err:
            yield {"type": "error", "error": str(err)}

    return ndjson(events())


@app.post("/api/ask")
def ask(body: Ask):
    """Streams one 'sources' event, then 'token' events, then 'done'.

    A follow-up question is first rewritten to stand on its own, and that is
    what is searched for; the 'sources' event says what it became.
    """
    history = rag.trim_history([t.model_dump() for t in body.history])
    try:
        query = rag.standalone_question(body.question, history)
        hits = rag.search(query, k=max(1, min(body.k, 20)), doc=body.doc or None,
                          include_superseded=body.include_superseded)
    except Exception as err:
        return JSONResponse({"error": str(err)}, status_code=500)

    def events():
        yield {"type": "sources", "model": config.chat_model(),
               "query": query if query != body.question else None, "sources": [
            {"n": i, "cite": rag.cite(h), "url": f"/api/file/{h['file_id']}", "page": h["page"],
             "text": h["text"], "kind": h["kind"], "superseded": bool(h["superseded"])}
            for i, h in enumerate(hits, 1)]}
        try:
            for piece in rag.answer(body.question, hits, history=history):
                yield {"type": "token", "text": piece}
        except Exception as err:
            yield {"type": "error", "error": str(err)}
        yield {"type": "done"}

    return ndjson(events())
