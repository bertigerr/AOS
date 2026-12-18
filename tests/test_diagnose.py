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


def test_model_cli_show_list_set_and_authorize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from entity.config import KernelConfig

    home = init_agentos_home(tmp_path / "node-model").home
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "test-model-key")
    with KernelRuntime.open(home, llm=_ScriptedLLM([])) as rt:
        assert rt.mmu.epoch_id == 1

    assert main(["model", "show", "--home", str(home)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["provider"] == "anthropic" and shown["context"] == "authorized"

    monkeypatch.setattr(
        "entity_adapters.setup_flow.list_models",
        lambda provider, base_url, api_key, *, transport: [
            {"id": "claude-sonnet-4-5", "label": "Claude Sonnet"},
            {"id": "gemini-4-hydrogen", "label": "Gemini Hydrogen"},
        ],
    )
    assert main(["model", "list", "--home", str(home)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert "gemini-4-hydrogen" in listed["models"]

    assert (
        main(
            [
                "model",
                "set",
                "gemini-4-hydrogen",
                "--provider",
                "gemini",
                "--window",
                "1000000",
                "--max-output",
                "32768",
                "--authorize",
                "--home",
                str(home),
            ]
        )
        == 0
    )
    switched = json.loads(capsys.readouterr().out)
    assert switched["model"] == "gemini-4-hydrogen"
    assert switched["provider"] == "gemini"
    assert switched["context_window_tokens"] == 1_000_000
    assert switched["authorized"] is True
    assert switched["epoch"] == 2
    assert KernelConfig.load(home).root.model == "gemini-4-hydrogen"
    assert KernelConfig.load(home).root.max_output_tokens == 32_768


def test_bwrap_binds_user_local_harness_and_copies_git_ro_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from entity.sandbox import copy_workspace, diagnose_harness_binary, worker_command

    fake_home_bin = tmp_path / "user-local" / "bin"
    fake_home_bin.mkdir(parents=True)
    fake_codex = fake_home_bin / "codex"
    fake_codex.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_codex.chmod(0o755)

    orig_which = shutil.which
    monkeypatch.setattr(
        "entity.sandbox.shutil.which",
        lambda name, *a, **k: (
            str(fake_codex)
            if name == "codex"
            else ("/usr/bin/bwrap" if name == "bwrap" else orig_which(name, *a, **k))
        ),
    )
    assert diagnose_harness_binary("codex") == "available (bwrap-ready)"

    src_wb = tmp_path / "src_wb"
    (src_wb / ".git" / "hooks").mkdir(parents=True)
    (src_wb / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (src_wb / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
    (src_wb / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://alice:s3cr3t@git.example.invalid/org/repo.git\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    copy_workspace(src_wb, work, set(), include_git_ro=True)
    assert (work / ".git" / "HEAD").is_file()
    assert not (work / ".git" / "hooks").exists()
    assert "s3cr3t" not in (work / ".git" / "config").read_text(encoding="utf-8")

    env: dict[str, str] = {}
    argv = worker_command(["codex", "exec"], work, env, socket=None)
    assert "/opt/bin/codex" in argv
    assert str(fake_codex.resolve()) in argv
    assert "/work/.git" in argv
    assert "/opt/bin" in env["PATH"]
