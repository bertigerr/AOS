"""Bounded local PDF text extractor (pdftotext primary, pure-stdlib FlateDecode fallback)."""
from __future__ import annotations

import argparse
import contextlib
import re
import shutil
import subprocess
import sys
import zlib
from pathlib import Path

_MAX_PDF_BYTES = 25 * 1024 * 1024
_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_TEXT_LIT_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")
_TJ_BLOCK_RE = re.compile(rb"(\((?:\\.|[^\\()])*\)\s*Tj|\[.*?\]\s*TJ)", re.DOTALL)


def _parse_page_range(raw: str) -> tuple[int | None, int | None]:
    clean = raw.strip()
    if not clean:
        return None, None
    if "-" in clean:
        left, _, right = clean.partition("-")
        start = int(left) if left.strip() else 1
        end = int(right) if right.strip() else None
        if start < 1 or (end is not None and end < start):
            raise ValueError(f"Invalid --pages range: {raw!r}")
        return start, end
    page = int(clean)
    if page < 1:
        raise ValueError(f"Invalid --pages value: {raw!r}")
    return page, page


def _unescape_pdf_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(raw):
        b = raw[i]
        if b == 0x5C and i + 1 < len(raw):  # backslash
            nxt = raw[i + 1]
            mapping = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
                continue
            if 0x30 <= nxt <= 0x37:  # octal
                oct_digits = raw[i + 1 : i + 4]
                take = 0
                for ch in oct_digits:
                    if 0x30 <= ch <= 0x37:
                        take += 1
                    else:
                        break
                out.append(int(oct_digits[:take], 8) & 0xFF)
                i += 1 + take
                continue
        out.append(b)
        i += 1
    return out.decode("latin-1", errors="replace")


def _extract_stdlib(data: bytes) -> str:
    chunks: list[str] = []
    for match in _STREAM_RE.finditer(data):
        stream = match.group(1)
        payload = stream
        with contextlib.suppress(zlib.error):
            payload = zlib.decompress(stream)
        if b"Tj" not in payload and b"TJ" not in payload:
            continue
        lines: list[str] = []
        for blk in _TJ_BLOCK_RE.finditer(payload):
            parts = [_unescape_pdf_string(m.group(0)[1:-1]) for m in _TEXT_LIT_RE.finditer(blk.group(0))]
            joined = "".join(parts).strip()
            if joined:
                lines.append(joined)
        if lines:
            chunks.append("\n".join(lines))
    return "\n\n".join(chunks).strip()


def _extract_pdftotext(path: Path, start: int | None, end: int | None) -> str | None:
    binary = shutil.which("pdftotext")
    if not binary:
        return None
    cmd = [binary, "-layout"]
    if start is not None:
        cmd.extend(["-f", str(start)])
    if end is not None:
        cmd.extend(["-l", str(end)])
    cmd.extend([str(path), "-"])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pdf-reader", description="Extract bounded text from a local PDF")
    parser.add_argument("path", help="Path to local PDF file")
    parser.add_argument("--pages", default="", help="Optional page or range, e.g. 1-5")
    parser.add_argument("--max-chars", type=int, default=12_000, help="Maximum output characters (<= 15000)")
    args = parser.parse_args(argv)

    target = Path(args.path).expanduser().resolve()
    if not target.is_file() or target.is_symlink():
        print(f"Error: PDF file not found: {args.path}", file=sys.stderr)
        return 1
    size = target.stat().st_size
    if size > _MAX_PDF_BYTES:
        print(f"Error: PDF exceeds 25 MB limit ({size} bytes)", file=sys.stderr)
        return 1
    raw = target.read_bytes()
    if not raw.startswith(b"%PDF-"):
        print("Error: file does not have a valid %PDF- header", file=sys.stderr)
        return 1

    start, end = _parse_page_range(args.pages)
    max_chars = max(256, min(int(args.max_chars), 15_000))
    text = _extract_pdftotext(target, start, end)
    engine = "pdftotext"
    if text is None:
        text = _extract_stdlib(raw)
        engine = "stdlib-fallback"
    if not text:
        print(f"[pdf-reader engine={engine}] No extractable text layer found (possibly scanned image PDF).")
        return 0
    truncated = len(text) > max_chars
    body = text[:max_chars]
    header = f"[pdf-reader file={target.name} engine={engine} chars={len(body)}/{len(text)} truncated={truncated}]"
    print(f"{header}\n{body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
