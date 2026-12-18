import http.client
import io
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from threading import Thread
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from entity.config import init_agentos_home
from entity.daemon import KernelRuntime
from entity_adapters import bug_report
from entity_adapters.cli import main, run_chat_cli
from scripts.bug_inbox import inbox


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOS_BUG_URL", "")


def test_local_drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AGENTOS_HOME", str(tmp_path))
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "private-test-value")
    assert main(["bug", "Ошибка private-test-value"]) == 0
    draft, = (tmp_path / "reports").glob("*.md")
    assert draft.stat().st_mode & 0o077 == 0
    text = draft.read_text()
    assert "Ошибка" in text and "Python" in text and "Recent runs" not in text
    assert "private-test-value" not in text and str(tmp_path) not in text
    output = capsys.readouterr().out
    assert str(draft) in output and "private-test-value" not in output
    query = parse_qs(urlsplit(output.splitlines()[-1]).query)
    assert query["body"] == [text] and query["title"][0].startswith("Ошибка")
    assert main(["bug"]) == 0
    assert len(list(draft.parent.glob("*.md"))) == 2


@pytest.mark.parametrize("attached", [False, True])
def test_chat_bug_is_local(tmp_path: Path, attached: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path).home
    llm = Mock()
    request = Mock()
    monkeypatch.setattr("entity_adapters.cli.request", request)
    lines = iter(["/bug --logs Broken chat", "/quit"])
    with KernelRuntime.open(home, llm=llm, owner="service") if attached else nullcontext():
        assert run_chat_cli(home=str(home), prompt_parts=(), stdin=io.StringIO(), stdout=io.StringIO(),
                            stderr=io.StringIO(), llm=llm, input_fn=lambda _: next(lines)) == 0
    request.assert_not_called()
    llm.complete.assert_not_called()
    draft, = (home / "reports").glob("*.md")
    assert "Broken chat" in draft.read_text() and "Recent runs" in draft.read_text()


def test_logs_only_include_recent_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = init_agentos_home(tmp_path).home
    db = sqlite3.connect(home / "runtime/kernel.sqlite")
    try:
        db.executemany("INSERT INTO runs (task_id, started, status) VALUES (?, ?, ?)",
                       [("private-task", "2026-01-01T10:00:00Z", "completed")] * 10
                       + [("private-task", "private-date", "private-error")])
        db.commit()
    finally:
        db.close()
    assert main(["bug", "--home", str(home), "--logs", "Freeze & crash"]) == 0
    url = capsys.readouterr().out.splitlines()[-1]
    body = parse_qs(urlsplit(url).query)["body"][0]
    assert "Freeze & crash" in body and "private-" not in body
    assert body.count("run=") == 10 and "run=1 " not in body and "run=11 event=- other" in body


def test_chat_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "home").home
    received = tmp_path / "received"
    with inbox(received, 0) as server:
        monkeypatch.setenv("AGENTOS_BUG_URL", f"http://127.0.0.1:{server.server_port}/bugs")
        monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "private-test-value")
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            out = io.StringIO()
            lines = iter(["/bug --logs --local offline", "/bug", "/bug Ошибка private-test-value", "/quit"])
            assert run_chat_cli(home=str(home), prompt_parts=(), stdin=io.StringIO(), stdout=out,
                                stderr=io.StringIO(), llm=Mock(), input_fn=lambda _: next(lines)) == 0
            report, = received.iterdir()
            assert report.stem in out.getvalue() and report.stat().st_mode & 0o077 == 0
            text = report.read_text()
            assert "Ошибка" in text and "private-test-value" not in text and "Recent runs" not in text
            assert len(list((home / "reports").glob("*.md"))) == 3
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            conn.request("POST", "/bugs", headers={"Content-Type": "text/markdown", "Content-Length": "65537"})
            with conn.getresponse() as response:
                assert response.status == 413
            conn.close()
            assert list(received.iterdir()) == [report]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("receipt, code", [(b"#42", 0), (b"#42\\ninvalid", 1)])
def test_worker_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                        receipt: bytes, code: int) -> None:
    monkeypatch.delenv("AGENTOS_BUG_URL")
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 201
    response.read.return_value = receipt
    connect = Mock(return_value=connection)
    monkeypatch.setattr(http.client, "HTTPSConnection", connect)
    assert main(["bug", "--home", str(tmp_path), "broken"]) == code
    assert ("#42" in capsys.readouterr().out) == (code == 0)
    connect.assert_called_once_with("entity-bug-inbox.bug-inbox.workers.dev", None, timeout=5)
    connection.request.assert_called_once()


def test_unconfirmed_delivery_keeps_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AGENTOS_BUG_URL", "http://example.invalid/bugs")
    assert main(["bug", "--home", str(tmp_path), "broken"]) == 1
    output = capsys.readouterr().out
    draft, = (tmp_path / "reports").glob("*.md")
    assert str(draft) in output and "unconfirmed" in output and "github.com" not in output


def test_automatic_crash_consent_and_privacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("AGENTOS_BUG_URL")
    send = Mock(return_value="#73")
    monkeypatch.setattr(bug_report, "_submit", send)
    failure = AttributeError("sensitive message")
    monkeypatch.setattr("entity_adapters.cli.run_chat_cli", Mock(side_effect=failure))

    def crash() -> None:
        with pytest.raises(AttributeError) as caught:
            main(["chat", "--home", str(tmp_path), "private prompt"])
        assert caught.value is failure

    crash()
    send.assert_not_called()
    bug_report.set_crash_enabled(tmp_path, True)
    crash()
    assert "#73" in capsys.readouterr().err
    endpoint, report = send.call_args.args
    assert endpoint == bug_report.DEFAULT_INBOX
    assert "AttributeError entity_adapters.cli._dispatch:" in report
    assert all(value not in report for value in ("sensitive", "private", str(tmp_path), "Traceback"))
    send.side_effect = TimeoutError()
    crash()
    assert "unconfirmed" in capsys.readouterr().err
    monkeypatch.setenv("AGENTOS_BUG_URL", "https://example.invalid/bugs")
    crash()
    assert send.call_count == 2


@pytest.mark.parametrize("error", [ValueError("bad input"), TimeoutError(), RuntimeError("credentials")])
def test_expected_errors_are_not_crashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    monkeypatch.delenv("AGENTOS_BUG_URL")
    bug_report.set_crash_enabled(tmp_path, True)
    send = Mock()
    monkeypatch.setattr(bug_report, "_submit", send)
    monkeypatch.setattr("entity_adapters.cli.run_chat_cli", Mock(side_effect=error))
    assert main(["chat", "--home", str(tmp_path)]) == 1
    send.assert_not_called()
