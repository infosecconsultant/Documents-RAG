"""Command line: docs-rag folders | update | ask | search | stats | models | serve"""
from __future__ import annotations

import sys

import httpx
import typer
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown

from . import config

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Ask questions about your own folders of documents, on your own machine.")
con = Console()
log = lambda msg: con.print(msg, markup=False, highlight=False)

DOC = typer.Option(None, "--doc", help="Search one document only (its name as shown by `stats` or the web page).")
OLD = typer.Option(False, "--include-superseded", help="Also search older versions of documents.")


@app.command()
def folders(add: list[str] = typer.Option(None, "--add", help="Folder to index (repeat for several)."),
            remove: list[str] = typer.Option(None, "--remove", help="Folder to stop indexing."),
            clear: bool = typer.Option(False, "--clear", help="Stop indexing every folder."),
            no_update: bool = typer.Option(False, "--no-update", help="Change the list without re-indexing.")):
    """List, add or remove folders, then update the index from them."""
    from . import folders as fo
    try:
        if clear:
            fo.clear()
        for path in remove or []:
            if not fo.remove(path):
                log(f"Not in the list: {path}")
        for path in add or []:
            log(f"Added {fo.add(path)}")
    except ValueError as err:
        log(str(err))
        raise typer.Exit(1)
    current = fo.current()
    if not current:
        log("No folders yet. Add one with:  docs-rag folders --add <folder>")
    for p in current:
        log(f"  {p}")
    if not no_update and (current or clear or remove):
        update()


@app.command()
def update():
    """Re-scan the folders and index anything new or changed."""
    from . import index
    index.build(log=log)
    stats()


@app.command()
def stats():
    """Show what is in the index and which files were skipped."""
    from . import index
    s = index.stats()
    log(f"{s['documents']} documents in {s['files']} files ({s['superseded_files']} superseded), "
        f"{s['passages']} passages, {s['summaries']} summaries")
    for folder in s["folders"]:
        log(f"Folder: {folder}")
    for r in s["skipped"]:
        log(f"  {'PARTLY READ' if r['partial'] else 'SKIPPED'}  {r['file']}: {r['reason']}")


@app.command()
def search(question: str, doc: str = DOC, include_superseded: bool = OLD,
           k: int = typer.Option(config.TOP_K, help="Number of passages.")):
    """Show the most relevant passages without writing an answer."""
    from . import rag
    for i, h in enumerate(rag.search(question, k=k, doc=doc, include_superseded=include_superseded), 1):
        con.print(f"\n[bold cyan][{i}] {rag.cite(h)}[/]", highlight=False)
        con.print(h["text"], markup=False, highlight=False)


@app.command()
def ask(question: str, doc: str = DOC, include_superseded: bool = OLD,
        k: int = typer.Option(config.TOP_K, help="Number of passages given to the model."),
        model: str = typer.Option(None, help="Ollama model for this question only.")):
    """Answer a question from the documents, with citations."""
    from . import rag
    hits = rag.search(question, k=k, doc=doc, include_superseded=include_superseded)
    text = ""
    with Live(console=con, refresh_per_second=8) as live:
        for piece in rag.answer(question, hits, model=model):
            text += piece
            live.update(Markdown(text))
    if hits:
        con.print("\n[bold]Sources[/]")
        for i, h in enumerate(hits, 1):
            con.print(f"  [cyan][{i}][/] {rag.cite(h)}", highlight=False)


@app.command()
def models(use: str = typer.Option(None, help="Switch the answer model (downloads it if needed).")):
    """List answer models, or switch with --use NAME."""
    from . import llm
    if use:
        if not llm.has_model(use):
            last = ""
            for ev in llm.pull(use):
                status = ev.get("status", "")
                if ev.get("total"):
                    status += f" {100 * ev.get('completed', 0) // ev['total']}%"
                if status != last:
                    log(f"  {status}")
                    last = status
        config.save_setting("chat_model", use)
        log(f"Answer model is now {use}")
        return
    have = {m["name"] for m in llm.installed()}
    log(f"Current answer model: {config.chat_model()}")
    for m in llm.RECOMMENDED:
        log(f"  {m['name']:<22} {m['gb']:>3} GB  {'installed' if m['name'] in have else 'not installed':<14} {m['note']}")


@app.command()
def serve(port: int = config.PORT, host: str = "127.0.0.1"):
    """Start the web page without the launcher window."""
    import uvicorn
    if host not in config.LOCAL_HOSTS:
        log(f"Listening on {host}: the page has no login, so anyone who can reach this machine "
            "on the network can search and open the indexed files.")
        if host in ("0.0.0.0", "::"):
            log("Other machines are only answered under names listed in DOCS_RAG_ALLOWED_HOSTS "
                "(this machine's name or address, comma separated).")
        else:
            config.EXTRA_HOSTS.add(host.lower())
    log(f"{config.APP_NAME} running at http://{host}:{port}")
    uvicorn.run("docs_rag.server:app", host=host, port=port, log_level="warning")


def main():
    """Run the command line, turning the expected failures into one line instead of a traceback."""
    try:
        app()
    except httpx.HTTPStatusError as err:
        log(f"Ollama refused the request: {err}")
        raise SystemExit(1)
    except httpx.HTTPError as err:
        log(f"Ollama did not answer at {config.OLLAMA} ({err.__class__.__name__}). "
            "Start it with `ollama serve`, or open the Ollama app, and try again.")
        raise SystemExit(1)
    except RuntimeError as err:
        # Raised on purpose with a message for the user: nothing indexed yet,
        # an update already running, an error reported by Ollama.
        from . import index
        if type(err) not in (RuntimeError, index.Busy):
            raise
        log(str(err))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
