"""Zero-dependency stdlib reader for DOCX, XLSX, CSV/TSV, and text documents."""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree

_MAX_FILE_BYTES = 25 * 1024 * 1024
_MAX_XML_BYTES = 10 * 1024 * 1024


class _NoDTDBuilder(ElementTree.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("Unexpected DTD in XML archive")


def _safe_xml(raw: bytes) -> ElementTree.Element:
    if len(raw) > _MAX_XML_BYTES:
        raise ValueError("XML member exceeds 10 MB safety limit")
    parser = ElementTree.XMLParser(target=_NoDTDBuilder())  # noqa: S314
    parser.feed(raw)
    return parser.close()


def _read_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid DOCX: missing word/document.xml")
        root = _safe_xml(zf.read("word/document.xml"))
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []
    body = root.find(f"{ns}body")
    if body is None:
        return ""
    for child in body:
        if child.tag == f"{ns}p":
            txt = "".join(t.text or "" for t in child.iter(f"{ns}t")).strip()
            if txt:
                lines.append(txt)
        elif child.tag == f"{ns}tbl":
            for r_idx, row in enumerate(child.findall(f"{ns}tr")):
                cells = [
                    " ".join("".join(t.text or "" for t in tc.iter(f"{ns}t")).split())
                    for tc in row.findall(f"{ns}tc")
                ]
                lines.append("| " + " | ".join(cells) + " |")
                if r_idx == 0 and cells:
                    lines.append("| " + " | ".join("---" for _ in cells) + " |")
    return "\n".join(lines)


def _read_xlsx(path: Path, *, sheet_index: int, max_rows: int) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _safe_xml(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    shared.append("".join(el.text or "" for el in si.iter() if el.tag.endswith("}t") or el.tag == "t"))
        sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheets:
            raise ValueError("Invalid XLSX: no worksheets found")
        chosen = sheets[max(0, min(sheet_index - 1, len(sheets) - 1))]
        s_root = _safe_xml(zf.read(chosen))
    rows_out: list[list[str]] = []
    for row in s_root.iter():
        if not (row.tag.endswith("}row") or row.tag == "row"):
            continue
        vals: list[str] = []
        for cell in row:
            if not (cell.tag.endswith("}c") or cell.tag == "c"):
                continue
            ctype = cell.attrib.get("t", "")
            val = ""
            if ctype == "inlineStr":
                val = "".join(el.text or "" for el in cell.iter() if el.tag.endswith("}t") or el.tag == "t")
            else:
                v_el = next((el for el in cell if el.tag.endswith("}v") or el.tag == "v"), None)
                if v_el is not None and v_el.text is not None:
                    raw_v = v_el.text
                    val = (
                        shared[int(raw_v)]
                        if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared)
                        else raw_v
                    )
            vals.append(" ".join(val.split()))
        if any(vals):
            rows_out.append(vals)
            if len(rows_out) >= max_rows:
                break
    return _format_table(rows_out, header_note=f"sheet={chosen} rows={len(rows_out)}")


def _format_table(rows: list[list[str]], *, header_note: str = "") -> str:
    if not rows:
        return f"({header_note}: empty)" if header_note else "(empty)"
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]
    lines = [f"<!-- {header_note} -->"] if header_note else []
    lines.append("| " + " | ".join(padded[0]) + " |")
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _read_delimited(path: Path, *, delimiter: str, max_rows: int) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        rows.append([" ".join(cell.split()) for cell in row])
        if len(rows) >= max_rows:
            break
    return _format_table(rows, header_note=f"rows={len(rows)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="doc-reader", description="Read DOCX/XLSX/CSV/TSV/JSON/text safely")
    parser.add_argument("path", help="Local file path")
    parser.add_argument("--sheet", type=int, default=1, help="1-based sheet index for XLSX (default: 1)")
    parser.add_argument("--max-rows", type=int, default=100, help="Max rows for XLSX/CSV/TSV (default: 100)")
    parser.add_argument("--max-chars", type=int, default=12_000, help="Max output characters (<= 15000)")
    args = parser.parse_args(argv)

    target = Path(args.path).expanduser().resolve()
    if not target.is_file() or target.is_symlink():
        print(f"Error: file not found: {args.path}", file=sys.stderr)
        return 1
    size = target.stat().st_size
    if size > _MAX_FILE_BYTES:
        print(f"Error: file exceeds 25 MB limit ({size} bytes)", file=sys.stderr)
        return 1

    ext = target.suffix.lower()
    max_rows = max(1, min(int(args.max_rows), 500))
    max_chars = max(256, min(int(args.max_chars), 15_000))
    try:
        if ext == ".docx":
            text = _read_docx(target)
        elif ext == ".xlsx":
            text = _read_xlsx(target, sheet_index=args.sheet, max_rows=max_rows)
        elif ext == ".csv":
            text = _read_delimited(target, delimiter=",", max_rows=max_rows)
        elif ext == ".tsv":
            text = _read_delimited(target, delimiter="\t", max_rows=max_rows)
        elif ext == ".json":
            obj = json.loads(target.read_text(encoding="utf-8", errors="replace"))
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"Error: failed reading {target.name}: {exc}", file=sys.stderr)
        return 1

    truncated = len(text) > max_chars
    body = text[:max_chars]
    header = f"[doc-reader file={target.name} ext={ext or 'txt'} chars={len(body)}/{len(text)} truncated={truncated}]"
    print(f"{header}\n{body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
