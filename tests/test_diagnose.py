"""Local pilot checks, including a live owner with no external transport."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM

from entity.config import init_agentos_home
from entity.daemon import KernelRuntime
from entity_adapters.cli import main
from entity_adapters.http import HttpLLMClient


def test_diagnose_is_local_and_never_takes_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "node"
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    assert main(["diagnose"]) == 1
    assert json.loads(capsys.readouterr().out)["blockers"]
    assert not home.exists()
    init_agentos_home(home)
    assert main(["diagnose"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["owner"] == "not started" and not report["api_key_present"]
    assert report["context"] == "first start" and report["profiles"]["text_only"] == "built-in"
    assert not (home / "runtime/active_epoch.json").exists()
    secret = "sensitive-local-test-key"
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", secret)
    model = _ScriptedLLM([])
    with KernelRuntime.open(home, llm=model) as rt:
        rt.enqueue_user_message("still waiting")
        assert main(["diagnose"]) == 0
        text = capsys.readouterr().out
        assert secret not in text and rt.route not in text
        assert json.loads(text)["owner"] == "running" and not model.requests
        assert rt.db.conn.execute("SELECT status FROM inbox_queue").fetchone()[0] == "PENDING"
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "different-local-key")
    assert main(["diagnose"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["context"] == "held" and report["owner"] == "stopped"
    config = home / "kernel.toml"
    config.write_text('broken = "' + secret)
    assert main(["diagnose"]) == 1
    assert secret not in capsys.readouterr().out


def test_first_chat_without_key_does_not_pin_empty_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    home = init_agentos_home(tmp_path / "node").home
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert main(["chat", "--home", str(home), "hello"]) == 1
    assert "chatgpt login" in capsys.readouterr().err
    assert not (home / "runtime/active_epoch.json").exists()
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "configured-later")
    assert main(["diagnose", "--home", str(home)]) == 0
    assert json.loads(capsys.readouterr().out)["context"] == "first start"


def test_service_reports_http_status_not_provider_body(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    with KernelRuntime.open(home) as rt:
        rt.llm = HttpLLMClient(rt.config.root, api_key="fixture", transport=lambda *_: (401, b"private details"))
        rt.enqueue_user_message("hello")
        rt.pump()
        message = rt.db.conn.execute("SELECT body FROM deliveries").fetchone()[0]
        assert "401" in message and "diagnose" in message and "private details" not in message
