"""Tests for built-in stdlib base toolbox skills (pdf-reader and doc-reader)."""
from __future__ import annotations

import subprocess
import sys
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_tool(slug: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    script = ROOT / "toolbox" / slug / "scripts" / "run.py"
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_pdf_reader_stdlib_fallback_extracts_flate_stream(tmp_path: Path) -> None:
    stream = zlib.compress(b"BT /F1 12 Tf (Hello AgentOS PDF) Tj ET")
    pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(pdf)
    proc = _run_tool("pdf-reader", [str(pdf_path)])
    assert proc.returncode == 0
    assert "Hello AgentOS PDF" in proc.stdout

    bad = tmp_path / "not.pdf"
    bad.write_text("plain text", encoding="utf-8")
    assert _run_tool("pdf-reader", [str(bad)]).returncode == 1


def test_doc_reader_handles_docx_xlsx_and_csv(tmp_path: Path) -> None:
    docx = tmp_path / "brief.docx"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Quarterly Roadmap</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    p_docx = _run_tool("doc-reader", [str(docx)])
    assert p_docx.returncode == 0
    assert "Quarterly Roadmap" in p_docx.stdout

    xlsx = tmp_path / "metrics.xlsx"
    ss_xml = '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>SKU</t></si><si><t>Margin</t></si></sst>'
    sheet_xml = (
        '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>TILE-1</t></is></c><c r="B2"><v>42</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(xlsx, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    p_xlsx = _run_tool("doc-reader", [str(xlsx)])
    assert p_xlsx.returncode == 0
    assert "| SKU | Margin |" in p_xlsx.stdout
    assert "| TILE-1 | 42 |" in p_xlsx.stdout

    csv_path = tmp_path / "orders.csv"
    csv_path.write_text("id,total\n101,55.5\n", encoding="utf-8")
    p_csv = _run_tool("doc-reader", [str(csv_path)])
    assert p_csv.returncode == 0
    assert "| id | total |" in p_csv.stdout and "| 101 | 55.5 |" in p_csv.stdout
