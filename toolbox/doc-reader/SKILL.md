---
name: doc-reader
description: Extract bounded Markdown/text from local DOCX, XLSX, CSV, TSV, JSON, or text files (pure stdlib).
---

# doc-reader

Zero-dependency stdlib document extractor for office spreadsheets, documents, and tabular files.

## Usage
`skill_run(workbench="<wb>", skill="doc-reader", args=["<path>", "--sheet", "1", "--max-rows", "100", "--max-chars", "12000"])`

## Supported formats
- `.docx` (paragraphs & tables via OOXML)
- `.xlsx` (sheets & sharedStrings via OOXML)
- `.csv`, `.tsv` (Markdown table preview)
- `.json`, `.jsonl`, `.md`, `.txt`
