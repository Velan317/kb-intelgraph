# Long-manual test (NIST SP 800-82r3)

50 questions over one long public document, to test the service on text nobody on this project wrote. The document is
NIST Special Publication 800-82 Revision 3, *Guide to Operational Technology (OT) Security* (September 2023).

**Licence:** a work of the U.S. federal government, not subject to copyright in the United States (17 U.S.C. 105), per
the publication's own notice. Details and the checksum of the copy used: `SOURCE.md`.

## What is here

| File | What it is |
|---|---|
| `questions.json` | 50 requests in the scorer's format: 20 direct, 15 reworded (other words than the manual's), 5 that need two sections, 10 the manual does not answer (`expect: refuse`). `pages` lists the section(s) that hold the answer |
| `answers.json` | The expected answer for each, with the supporting quote and its PDF page. For reading a failure; the scorer does not use it |
| `fetch.sh` | Downloads the PDF and rebuilds `pages.json` (235 sections, one page each) |
| `tools/build_pages.py` | Splits the PDF by its outline into sections |
| `tools/build_questions.py` | Rewrites both question files and re-checks every quote against the sections and the PDF text. Not needed to score |

The PDF and `pages.json` are not committed (`.gitignore`). The PDF is treated as untrusted data: `fetch.sh` puts it in its
own folder, checks its SHA-256 against the copy the questions were written for, and runs Python isolated (`-I`).

## How to run

Needs `curl`, `pdftotext` and `pdfinfo` (poppler), and a Python with `pypdf` (`PYTHON=<that python>`; not a service
dependency, so install it in a separate environment).

```sh
PYTHON=<python with pypdf> eval/manual/fetch.sh                      # writes ~/.cache/kb-eval-manual/pages.json
PATH=/usr/bin:/bin .venv/kb/bin/python eval/requests/score.py --reranker standin --map-only \
  --pages ~/.cache/kb-eval-manual/pages.json --requests eval/manual/questions.json
```

`--reranker standin` needs no model and prints `fetch_recall` (the expected section among the sections read).
`--reranker llm --answer` sends the manual's text and these questions to your own hosted model; see
`eval/requests/README.md`. Results by question style: the `style` field of each request.

## Limits

One document, in one style, with questions written by one person after reading it. Section-level splitting is
mechanical; a few sections were merged or split by size (`tools/build_pages.py`). A score here says how the service
handles a long, dense manual; it says nothing about another knowledge base.
