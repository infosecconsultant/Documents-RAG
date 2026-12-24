"""Paths, ports and tunables."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

APP_NAME = "Documents RAG"

# Packaged as an .exe, the data folder sits next to the executable.
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DOCS_RAG_DATA", ROOT / "data"))
DB = DATA / "index.sqlite"        # documents, passages, keyword index, embeddings, summaries
VECTORS = DATA / "vectors.npz"    # embeddings as one matrix, loaded at query time
SETTINGS = DATA / "settings.json"

OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
if not OLLAMA.startswith("http"):
    OLLAMA = "http://" + OLLAMA
EMBED_MODEL = os.environ.get("DOCS_RAG_EMBED_MODEL", "bge-m3")
DEFAULT_CHAT_MODEL = "gpt-oss:20b"
PORT = int(os.environ.get("DOCS_RAG_PORT", "8767"))

# The web page answers only when asked for by one of these names. A web site
# open in the same browser cannot get at the local server by pointing a name
# of its own at 127.0.0.1 (DNS rebinding). Add names with DOCS_RAG_ALLOWED_HOSTS
# (comma separated) when the page is deliberately served to other machines.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
EXTRA_HOSTS: set[str] = set()


def allowed_hosts() -> set[str]:
    named = {h.strip().lower() for h in os.environ.get("DOCS_RAG_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return LOCAL_HOSTS | EXTRA_HOSTS | named


# Chunking
CHUNK_WORDS = 320
CHUNK_OVERLAP = 50

# Retrieval
TOP_K = 8            # passages handed to the model
CANDIDATES = 40      # per retriever, before the two rankings are fused


def settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_setting(key: str, value) -> None:
    data = settings()
    data[key] = value
    DATA.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=1), encoding="utf-8")


def chat_model() -> str:
    """The answer model: environment variable, then the saved choice, then the default."""
    return (os.environ.get("DOCS_RAG_CHAT_MODEL")
            or settings().get("chat_model") or DEFAULT_CHAT_MODEL)
