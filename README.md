# Documents RAG

Point this at one or more folders of documents and ask questions about them. Answers come back
with citations you can click to see the passage they were taken from.

It all runs on your own machine. The models are served by [Ollama](https://ollama.com), the index
is a SQLite file and a NumPy matrix, and the documents are read where they sit. Nothing is uploaded.

I built it for a Windows box with two 24 GB GPUs. It will run on less, just with a smaller model.

## Getting started

Double-click `Documents-RAG.exe`.

1. Press **Add folder…** and pick a folder. Do that again for every folder you want included.
   Each one is indexed as soon as you add it.
2. Press **Start**. Your browser opens at http://127.0.0.1:8767.
3. Ask something.

The first Start does a bit of setup if it needs to. It asks before each download: Ollama itself
when it isn't installed (about 1 GB), the embedding model (`bge-m3`, 1.2 GB) and the answer model
(`gpt-oss:20b` by default, 14 GB). After that, starting takes a couple of seconds.

**Stop**, or closing the window, shuts the site down and unloads the models from the GPU.

If there is no exe in the folder yet, build it with `.\build_exe.ps1` (see the end of this file).

## Follow-up questions

The page remembers the conversation, so the next question can build on the last answer:
"What does the manual say about the warranty?" and then "And how do I claim on it?".

A follow-up is not searched for as typed, because "it" means nothing to a search. The answer
model first rewrites it into a question that stands on its own, and that is what gets searched.
The line under your question shows what it became ("follow-up, searched as ..."), so you can see
when the rewrite went wrong. The answer is then written from the new passages, with the last
three questions and answers as context.

This costs one extra, short call to the answer model per follow-up. The first question of a
conversation is searched exactly as typed.

**Start a new conversation** drops the context. Do that when you change subject: a new topic asked
as a follow-up can be bent towards the old one. The conversation lives in the page only. It is not
saved anywhere, and reloading the page clears it.

The command line's `ask` answers one question at a time, without follow-ups.

## Keeping it up to date

The index does not watch the folders. When you add, edit or delete files, press
**Update from folders** in the launcher, or the same button on the web page's Documents tab.
Only what changed is re-read, so this is quick unless you've dropped in a lot of new material.

To stop indexing a folder, select it and press **Remove selected**. Your files are left alone;
only the index entries go. This works without Ollama running.

One folder can't sit inside another that's already listed. Add the parent or the child, not both.

## What it can read

| Type | Notes |
| --- | --- |
| PDF | Text and tables, with page numbers in the citations. |
| Word (`.docx`) | Split by heading. |
| PowerPoint (`.pptx`), Excel (`.xlsx`), CSV | Slide text; spreadsheet rows as "column: value". CSV can be separated by commas, semicolons, tabs or bars. |
| HTML, Markdown, plain text, RST | HTML, Markdown and RST are split by their headings, so a citation names the section. |
| ASN.1, WSDL, XSD, OpenAPI (YAML or JSON) | Split per definition, so you can ask what a message or endpoint looks like. |
| ZIP | Anything above, found inside. |

Sub-folders are included. Hidden folders, meaning those whose name starts with a dot such as
`.git`, are not.

Some files can't be indexed. Those are listed in the launcher log and on the Documents tab, each
with the reason, and they stay listed until you fix them and update again:

- Scanned PDFs with no text layer. Run OCR on them first.
- Password-protected PDFs.
- Old Word files (`.doc`). Save them as `.docx` or PDF.
- File types not in the table above.

Some files are indexed only in part, and are listed with a note saying what was left out:

- A PDF where some pages are pictures with no text layer, which is what a scan looks like. The
  note says how many pages. A single such page in a longer file is taken to be a cover and is
  not mentioned.
- A spreadsheet or CSV with more than 20,000 rows on a sheet. Only the first 20,000 are read.

Pictures and diagrams inside documents are not read, only the text. In a PDF, text that repeats
in the top or bottom margin of most pages is treated as a running header or footer and left out.

## How documents are named and grouped

A document is named after its file, and listed under the folder it came from.

Version numbers in file names are understood. `Handbook v1.0.pdf` and `Handbook v2.1.pdf` are
treated as two releases of the same document. Searches use the newest one; the older one is kept
and marked "superseded". Tick **Include superseded versions** if you want both searched. This only
looks for a `v` followed by a number, so `Report 2024.pdf` and `Report 2025.pdf` are simply two
different documents.

Two files with the same name in different places (a `readme.md` in each folder, say) are kept
apart and labelled with where they live. The same release saved in two formats side by side,
`Handbook v2.1.pdf` next to `Handbook v2.1.docx`, counts as one document.

## Choosing a model

The answer model is the one that writes the reply from the passages the search found. You can
change it from the dropdown at the top of the web page or in the launcher. Switching doesn't touch
the index and takes effect on the next question.

The list shows which models are already installed. Picking one that isn't installed does nothing
until you press its **Download** button, and the size is shown before you commit to it.

The suggestions in the list were chosen for 48 GB of GPU memory. Roughly:

- up to about 20 GB (`gpt-oss:20b`, `qwen3.8:27b`, `gemma4:31b`) fits on one card and is fast
- 23 to 34 GB spreads across both cards
- the 43 GB models (`llama3.3:70b`, `deepseek-r1:70b`) fill both and are noticeably slower
- `gpt-oss:120b` is bigger than the GPU memory and spills onto the CPU, so expect it to crawl

Bigger is not automatically better for this job. The model only has to read eight passages and
answer from them, and a mid-sized model usually does that well. If answers look sloppy, try the
next size up before assuming the search is at fault.

The embedding model (`bge-m3`) is what decides which passages get found. Changing it means
re-embedding everything, so leave it alone unless you have a reason.

## Command line

Everything the launcher does is also available from a terminal:

```powershell
uv run docs-rag folders --add "D:\Docs\Manuals" --add "D:\Docs\Contracts"
uv run docs-rag folders                     # list the folders and re-scan them
uv run docs-rag folders --remove "D:\Docs\Contracts"
uv run docs-rag ask "What is the notice period in the Acme contract?"
uv run docs-rag ask "How do I reset it?" --doc "Espresso Manual"
uv run docs-rag search "fault code E47"     # show matching passages, no answer
uv run docs-rag stats                       # what's indexed, what was skipped and why
uv run docs-rag models --use qwen3.8:27b    # switch the answer model
uv run docs-rag serve                       # the web page without the launcher window
```

Ollama needs to be running for these (`ollama serve`, or the Ollama tray app), except for
listing and removing folders and for `stats`.

## How it works

Each file is split into passages of around 320 words, following the document's own sections where
it has them. Every passage is turned into a vector by the embedding model and also added to a
keyword index.

A question is searched both ways at once: by meaning, using the vectors, and by keyword, using
BM25. The two rankings are merged, which matters more than it sounds. Meaning-based search is good
at "how do I descale it" and bad at exact strings like part numbers and error codes; keyword search
is the reverse.

The top eight passages go to the answer model with an instruction to answer only from them and to
cite each claim. When you search all documents, the first picks are spread out: no more than three
from any one file, so that one long file cannot crowd out the rest. If that leaves places free,
the next best passages fill them, whichever file they come from. If the passages don't contain the answer, it is told to say so rather than guess.
That mostly works. It is still a language model, so for anything that matters, click the citation
and read the source.

The code is small enough to read in a sitting:

| File | Job |
| --- | --- |
| `docs_rag/folders.py` | The list of folders and the scan of what's in them |
| `docs_rag/parse.py`, `parse_extra.py` | Getting text out of each file type |
| `docs_rag/index.py` | Splitting, embedding, the keyword index, summaries |
| `docs_rag/rag.py` | Search and the prompt |
| `docs_rag/llm.py` | Talking to Ollama |
| `docs_rag/server.py`, `static/index.html` | The web page |
| `docs_rag/launcher.py` | The launcher window |
| `docs_rag/cli.py` | The command line |

## Where things are kept

Everything the program writes goes in a `data` folder next to the exe (or next to the code, when
run with `uv`):

- `index.sqlite` holds the passages, keyword index and summaries
- `vectors.npz` holds the embeddings
- `settings.json` holds your folders and model choice
- `launcher.log` is the launcher's log

Delete `data` to start over. An index built by an older version that read files differently is
rebuilt by itself on the next update, which means embedding everything once more. Move the exe somewhere else without it and you get a fresh, empty
index there.

A few things can be overridden with environment variables: `DOCS_RAG_DATA` (the data folder),
`DOCS_RAG_PORT` (default 8767), `DOCS_RAG_CHAT_MODEL`, `DOCS_RAG_EMBED_MODEL` and `OLLAMA_HOST`.

The launcher and the web page follow the Windows light or dark setting. To pin the launcher to
one, set `DOCS_RAG_THEME` to `light` or `dark`.

The site only listens on 127.0.0.1, so it isn't reachable from other machines. It also answers
only when it is addressed as `127.0.0.1` or `localhost`, which stops a web page open in the same
browser from reaching it under a name of its own. A file opened from a citation is shown in a
sandbox, so a script inside an indexed HTML file cannot use the page's access.

If you do want the page on your network, `uv run docs-rag serve --host 0.0.0.0` listens on every
interface. There is no login, so anyone who can reach the machine can search and open the indexed
files. List the names or addresses other machines will use in `DOCS_RAG_ALLOWED_HOSTS`
(comma separated); requests under any other name are refused.

## Building the exe

You need [uv](https://docs.astral.sh/uv/). Then:

```powershell
.\build_exe.ps1
```

That produces `Documents-RAG.exe` in this folder, about 105 MB, with Python and all the libraries
inside it. It takes a minute or so.

## Known limits

- Windows only as it stands. The search and the web page would run anywhere; the launcher and the
  build script assume Windows.
- No OCR. Scanned documents are flagged, not read.
- Indexing time is dominated by embedding. As a guide, about 100,000 passages took around
  15 minutes on two RTX 4090s.
- Very large folders work but the whole vector matrix is held in memory: about 4 MB per thousand
  passages.
