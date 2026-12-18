---
name: pdf-reader
description: Extract bounded text from a local PDF file (pdftotext when available, stdlib fallback otherwise).
---

# pdf-reader

Read-only PDF text extractor for local documents.

## Usage
`skill_run(workbench="<wb>", skill="pdf-reader", args=["<relative-or-scratch-path>", "--pages", "1-5", "--max-chars", "12000"])`

## Notes
- Rejects files larger than 25 MB or non-PDF inputs.
- Output is strictly bounded to `--max-chars` (default `12000`).
