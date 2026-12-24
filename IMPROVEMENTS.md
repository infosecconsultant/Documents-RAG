# Open questions and possible improvements

Work on this project was shelved in December 2026, after a review that fixed 20
bugs and added follow-up questions and heading-based sections for Markdown and
RST. This file records what was left undecided, what was never verified, and
the ideas that were not taken up. Nothing listed under "Improvements" is
implemented.

## Open questions

Decisions that were made one way during the review without being settled.
Each says what the code does now and what the alternative is.

1. **Which JSON files should be indexed?** Now: every `.json` file, alone or
   inside a zip, the same as every `.yaml` file. Alternative: only files that
   describe an API (OpenAPI or Swagger), with the rest listed as skipped. The
   current choice is consistent but will bloat the index in folders that hold
   large JSON data files.

2. **When is a PDF "partly read"?** Now: when two or more pages are pictures
   with no text layer, or one such page makes up a fifth of the file. A single
   picture page in a longer file is taken to be a cover and not mentioned. This
   flags a manual with a front and a back cover image. Is that too noisy, or
   should every picture-only page be reported, as the README used to promise?

3. **How short is too short for a passage?** Now: a section of fewer than three
   words is dropped as a stray fragment (it was 12, which lost slides and
   one-line answers). Three is a guess. Tiny passages cost little, but they can
   crowd a search result with headings that have no body.

4. **Where do PDF headers and footers end?** Now: text that repeats on 30% of
   pages is removed only if it sits in the top or bottom 12% of the page.
   Documents with tall letterheads or deep footers may need a wider margin;
   documents with content near the page edge may need a narrower one.

5. **Should an existing index be rebuilt automatically?** Now: yes. The index
   carries a version, and a change in how files are read or split makes the
   next update read and embed everything again, once. That is the only way the
   fixes reach files that are already indexed, but on a large collection it
   costs a full embedding run without asking.

6. **Follow-up questions: how much context, and when does it end?** Now: the
   last three turns are used, and the context ends only when "Start a new
   conversation" is pressed or the page is reloaded. Open: whether changing the
   "Search in" document should start a new conversation by itself, and whether
   a new topic asked as a follow-up gets bent towards the old one often enough
   to matter. That needs a real model to judge.

7. **Should the question box clear after an answer?** Now: yes, once an answer
   has arrived (it is kept if the request fails). Before the review it kept the
   last question. This suits follow-ups; it may not suit rephrasing a question.

8. **Is the page meant to be used from other machines?** Now: it answers only
   as `127.0.0.1` or `localhost` unless names are listed in
   `DOCS_RAG_ALLOWED_HOSTS`, and it has no login. If network use is wanted, a
   password (item 7 under Improvements) should come first.

9. **Should the launcher install Ollama at all?** Now: it asks, then runs the
   installer. The alternative is to open the download page and let the user
   install it, which removes the unsigned-download question (item 8 under
   Improvements) entirely.

10. **RST headings.** They were added together with the Markdown ones because
    the gap was the same, without being asked for. Keep, or limit to Markdown.

## Not yet verified

These are gaps in testing, not known faults. The review ran the indexing,
search and web API against sample documents with a stand-in for Ollama.

1. **Run once with the real models.** Nothing was checked against `bge-m3` and
   a real answer model, so the quality of answers, and of the rewritten
   follow-up questions, is unverified. It needs the models downloaded (about
   15 GB) and a GPU.
2. **The launcher window and the exe.** The launcher's logic (asking before
   Ollama is installed, removing a folder without Ollama) was tested through
   the `Controller` class, not by clicking through the window. The exe was not
   built.
3. **The page in a browser.** The JavaScript for follow-up questions was
   syntax-checked and the API behind it was tested, but the page itself was not
   opened in a browser.

## Improvements

4. **Tests.** There is no test suite. The checks from the review (about 80,
   covering scanning, version grouping, chunking, every parser, search scope,
   the web API and its host check, renaming and follow-up questions) were
   one-off scripts. Turn them into a suite that runs against a stand-in Ollama
   server, so it needs no GPU and no model downloads.

5. **OCR for scanned PDFs.** Scanned files and picture-only pages are reported
   but not read. PyMuPDF can hand pages to Tesseract; it would have to be an
   optional step, since it needs Tesseract installed and is slow.

6. **Save embeddings as it goes.** `embed_pending` commits every 50 batches of
   32, so an interrupted run repeats up to 1,600 passages. Committing after
   each batch would make an interruption cost one batch.

7. **A password option for network use.** `serve --host 0.0.0.0` has no login.
   Requests are refused unless they arrive under a name listed in
   `DOCS_RAG_ALLOWED_HOSTS`, but anyone on the network who uses that name can
   search and open every indexed file.

8. **Check the Ollama installer before running it.** The launcher downloads
   `OllamaSetup.exe` over HTTPS and runs it. It now asks first, but it does not
   check the file's Authenticode signature.

9. **Follow-up questions on the command line.** `docs-rag ask` answers a single
   question. An interactive `docs-rag chat` could use the same rewriting step
   as the web page.

10. **JSON files.** Any `.json` file is indexed, the same as any `.yaml` file,
    whether or not it is an OpenAPI description. Folders that hold large JSON
    data files will bloat the index. Indexing only JSON and YAML that describe
    an API, and reporting the rest as skipped, would avoid that.

11. **More of each file.** Not read today: headers, footers, footnotes and text
    boxes in Word files; speaker notes in PowerPoint; old `.doc` files; email
    (`.eml`, `.msg`).
