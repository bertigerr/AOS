"""Honest bounded ranges, including the first byte past a read window."""
import re
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM

from agentos.config import init_agentos_home
from agentos.daemon import KernelRuntime
from agentos.llm import ToolCall
from agentos.sandbox import MAX_OUTPUT_CHARS, MAX_READ_FILE_BYTES, SecretScrubber, safe_read_file


def cursor(output: str) -> str:
    match = re.search(r"cursor=([0-9a-f:]+)", output)
    assert match, output[:240]
    return match[1]


def test_line_55001_is_reachable_and_window_is_bounded(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    with KernelRuntime.open(home, llm=_ScriptedLLM([])) as rt:
        root = home / "runtime/scratch"
        root.mkdir(exist_ok=True)
        (root / "long").write_text("abcd\n" * 55000 + "end-of-document\n")
        call = ToolCall("1", "fs_read", {"path": "long", "start_line": 55001})
        first, _ = rt._execute_syscall(call, reply_channel="cli", closing_text="")
        assert not first.is_error and "truncated" in first.output and "empty" not in first.output
        call.arguments["cursor"] = cursor(first.output)
        end, _ = rt._execute_syscall(call, reply_channel="cli", closing_text="")
        assert not end.is_error and "55001: end-of-document" in end.output
        assert "EOF" in end.output and "lines=55001..55001" in end.output
        assert "cursor=" not in end.output


def test_empty_eof_stale_token_and_line_limit(tmp_path: Path) -> None:
    doc = tmp_path / "doc"
    doc.touch()
    scrub = SecretScrubber()

    def view(start: int = 1, token: str = "") -> str:
        return safe_read_file(tmp_path, "doc", scrubber=scrub, start_line=start, max_lines=1, cursor=token)

    assert "empty file" in view()
    doc.write_bytes("первая\r\nвторая".encode())
    first = view()
    assert "1: первая" in first and "вторая" not in first
    assert "2: вторая" in view(token=cursor(first))
    assert "EOF" in view(3) and "empty file" not in view(3)
    with pytest.raises(ValueError):
        view(token="5:10:0:bad")
    doc.write_text("changed")
    with pytest.raises(ValueError, match="cursor"):
        view(token=cursor(first))


def test_long_line_paging_redacts_before_slicing(tmp_path: Path) -> None:
    doc = tmp_path / "doc"
    protected = "sensitive-private-value"
    doc.write_text("a" * (MAX_OUTPUT_CHARS - 260) + protected + "b" * 3000 + "\nlast")
    page = safe_read_file(tmp_path, "doc", scrubber=SecretScrubber([protected]))
    page2 = safe_read_file(tmp_path, "doc", scrubber=SecretScrubber([protected]), cursor=cursor(page))
    assert len(page) <= MAX_OUTPUT_CHARS and "2: last" in page2
    assert "sensitive" not in page + page2 and "private-value" not in page + page2
    doc.write_bytes(b"x" * (MAX_READ_FILE_BYTES + 2))
    with pytest.raises(ValueError, match="line"):
        safe_read_file(tmp_path, "doc", scrubber=SecretScrubber())
