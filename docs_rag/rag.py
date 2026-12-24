"""Search (meaning + keywords, fused) and answer generation with a local model."""
from __future__ import annotations

import re
from collections.abc import Iterator

import numpy as np

from . import config, index, llm

SYSTEM = """You answer questions about the user's own documents, using only the numbered excerpts provided.

Rules:
- Base every statement on the excerpts and cite them inline like [1] or [2][5].
- Quote wording, identifiers, names, field names and values exactly as written.
- Some excerpts are interface definitions (ASN.1, WSDL, XSD, OpenAPI). Read them as the authoritative \
definition of the message or type, and show the relevant lines in a code block when asked about structure.
- Excerpts marked SUPERSEDED come from an older version of a document: say so whenever you rely on one.
- If the excerpts do not contain the answer, say so plainly and mention what they do cover. Never fill gaps from memory.
- Earlier turns of the conversation are only there so you know what the user is referring to. The excerpts they \
were answered from are gone: answer from, and cite, the excerpts given with the current question.
- Be concise. Use short paragraphs or bullet lists, never tables. Do not add a list of sources at the end."""

CONDENSE_SYSTEM = """You rewrite a follow-up question so that it can be understood without the conversation before it.

Use the conversation only to fill in what the follow-up leaves out: what "it", "that" or "the second one" \
refers to, or the subject of a question such as "and the warranty?". Keep the user's own wording and language \
otherwise. If the question already stands on its own, repeat it unchanged. Reply with the question only: no \
explanation and no quotation marks."""

# How much of a conversation is carried into the next question.
MAX_TURNS = 3
MAX_QUESTION_CHARS = 600
MAX_ANSWER_CHARS = 1500

# With no document chosen, the first passages picked come from different files:
# at most this many from any one, so a single long file cannot crowd out
# everything else. If that leaves places unfilled, the best of the rest take them.
MAX_PER_FILE = 3

STOP = set("a an and are as at be by for from how in is it of on or that the to what when which who "
           "why with does do can should must may shall will i me my we our about between into than "
           "vs versus if not any all there this these those".split())

_cache: dict = {}


def _matrix() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The embeddings, loaded into memory and reloaded when an update replaced the file.

    Read in full rather than memory-mapped: Windows will not let an update
    replace a file that a running server has mapped.
    """
    if not config.VECTORS.exists():
        raise RuntimeError("Nothing is indexed yet. Add a folder first.")
    stamp = config.VECTORS.stat().st_mtime_ns
    if _cache.get("stamp") != stamp:
        with np.load(config.VECTORS) as z:
            _cache.update(stamp=stamp, mat=z["vectors"], ids=z["ids"], current=z["current"])
    return _cache["mat"], _cache["ids"], _cache["current"]


def _keyword_query(question: str) -> str:
    terms = []
    # \w covers letters of every script: "Kündigungsfrist" must stay one word.
    for t in re.findall(r"[^\W_][\w+]*", question):
        if t.lower() in STOP or (len(t) < 2 and not t.isdigit()) or t in terms:
            continue
        terms.append(t)
    # Longer words also match as prefixes: "invoice" finds "invoices", and
    # "CreateOrder" finds "CreateOrderRequest".
    return " OR ".join(f'"{t}"*' if len(t) >= 5 else f'"{t}"' for t in terms[:40])


def search(question: str, k: int = config.TOP_K, doc: str | None = None,
           include_superseded: bool = False) -> list[dict]:
    """Return the k best passages.

    doc                 restrict the search to one document
    include_superseded  also search older versions (skipped by default)
    """
    db = index.connect()
    mat, ids, current = _matrix()

    mask = np.ones(len(ids), dtype=bool) if include_superseded else current.copy()
    if doc:
        wanted = {r[0] for r in db.execute(
            "SELECT c.id FROM chunks c JOIN files f ON f.id=c.file_id WHERE f.doc=?", (doc,))}
        mask &= np.isin(ids, np.fromiter(wanted, dtype=np.int64, count=len(wanted)))
    allowed = set(ids[mask].tolist())
    if not allowed:
        db.close()
        return []

    # by meaning
    q = index.embed([question])[0]
    scores = np.where(mask, np.asarray(mat @ q), -1.0)
    n = min(config.CANDIDATES, len(allowed))
    top = np.argpartition(-scores, n - 1)[:n]
    dense = [int(ids[i]) for i in top[np.argsort(-scores[top])]]

    # by keyword. The scope is part of the query: applied afterwards, a document
    # whose matches rank below the cut-off would never be considered at all.
    keyword: list[int] = []
    fts = _keyword_query(question)
    if fts:
        scope, args = [], []
        if doc:
            scope.append("f.doc=?")
            args.append(doc)
        if not include_superseded:
            scope.append("f.superseded=0")
        within = (" AND rowid IN (SELECT c.id FROM chunks c JOIN files f ON f.id=c.file_id WHERE "
                  + " AND ".join(scope) + ")") if scope else ""
        rows = db.execute(
            f"SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?{within} "
            "ORDER BY bm25(chunks_fts, 1.0, 2.0, 4.0) LIMIT ?", (fts, *args, config.CANDIDATES * 8))
        keyword = [r[0] for r in rows if r[0] in allowed][:config.CANDIDATES]

    # reciprocal rank fusion of the two rankings
    fused: dict[int, float] = {}
    for ranking in (dense, keyword):
        for rank, cid in enumerate(ranking):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (60 + rank)

    marks = ",".join("?" * len(fused))
    rows = {r["id"]: dict(r) for r in db.execute(
        f"SELECT c.id, c.file_id, c.section, c.page, c.text, f.doc, f.version, f.title, f.name, "
        f"f.superseded, f.kind FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.id IN ({marks})",
        list(fused))}
    db.close()

    ranked = sorted(fused, key=fused.get, reverse=True)
    best, held_back, per_file = [], [], {}
    for cid in ranked:
        row = rows[cid]
        if not doc and per_file.get(row["file_id"], 0) >= MAX_PER_FILE:
            held_back.append(cid)
            continue
        per_file[row["file_id"]] = per_file.get(row["file_id"], 0) + 1
        best.append(cid)
        if len(best) == k:
            break
    # With only a file or two in the index the limit would leave places empty.
    best += held_back[:k - len(best)]
    best.sort(key=fused.get, reverse=True)
    return [{**rows[c], "score": round(fused[c], 5)} for c in best]


def trim_history(history: list[dict] | None) -> list[dict]:
    """The last few turns, cut to size, with the citation marks taken out.

    The marks point at excerpts of an earlier question; left in, the model
    copies them into the new answer, where they point at something else.
    """
    turns = []
    for turn in (history or [])[-MAX_TURNS:]:
        question = " ".join(str(turn.get("question") or "").split())[:MAX_QUESTION_CHARS]
        reply = re.sub(r"\s*(?:\[\d{1,2}\]|【\d{1,2}[^】]*】)", "", str(turn.get("answer") or ""))
        if question:
            turns.append({"question": question, "answer": reply.strip()[:MAX_ANSWER_CHARS]})
    return turns


def standalone_question(question: str, history: list[dict] | None, model: str | None = None) -> str:
    """Turn a follow-up ("and how long does it last?") into a question that can be searched for.

    The search knows nothing of the conversation, so the answer model is asked
    to spell out what the follow-up refers to. Without earlier turns, or if
    the model cannot be reached, the question is used as it is.
    """
    history = trim_history(history)
    if not history:
        return question
    talk = "\n\n".join(f"User: {t['question']}\nAssistant: {t['answer'][:600]}" for t in history)
    try:
        text = llm.chat([{"role": "system", "content": CONDENSE_SYSTEM},
                         {"role": "user", "content": f"Conversation so far:\n\n{talk}\n\n"
                                                     f"Follow-up question: {question}\n\nRewritten question:"}], model)
    except Exception:
        return question
    text = " ".join(text.split()).strip("\"'“” ")
    return text if 0 < len(text) <= MAX_QUESTION_CHARS else question


def cite(hit: dict) -> str:
    """'Manuals/Espresso Manual v2.0.docx, § 2 Fault codes, p. 4'"""
    parts = [hit["name"]]
    if hit["section"]:
        parts.append(hit["section"] if hit["kind"] == "api" else f"§ {hit['section']}")
    if hit["page"]:
        parts.append(f"p. {hit['page']}")
    text = ", ".join(parts)
    return text + " (superseded)" if hit["superseded"] else text


def build_prompt(question: str, hits: list[dict]) -> str:
    def excerpt(i: int, h: dict) -> str:
        flag = " SUPERSEDED" if h["superseded"] else ""
        body = f"```\n{h['text']}\n```" if h["kind"] == "api" else h["text"]
        return f"[{i}]{flag} {cite(h)}\n{body}"
    excerpts = "\n\n".join(excerpt(i, h) for i, h in enumerate(hits, 1))
    return f"Excerpts:\n\n{excerpts}\n\nQuestion: {question}"


def answer(question: str, hits: list[dict], model: str | None = None,
           history: list[dict] | None = None) -> Iterator[str]:
    """Stream the answer text from the local model.

    history is the conversation so far, [{"question", "answer"}, ...], oldest
    first. It lets the model understand a follow-up; the facts still have to
    come from the excerpts.
    """
    if not hits:
        yield "Nothing relevant was found in the indexed documents."
        return
    messages = [{"role": "system", "content": SYSTEM}]
    for turn in trim_history(history):
        messages.append({"role": "user", "content": turn["question"]})
        messages.append({"role": "assistant", "content": turn["answer"]})
    messages.append({"role": "user", "content": build_prompt(question, hits)})
    yield from llm.chat_stream(messages, model)
