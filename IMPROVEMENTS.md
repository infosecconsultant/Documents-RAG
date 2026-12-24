# Possible improvements

Ideas noted during the December 2026 review. None of these is implemented.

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
