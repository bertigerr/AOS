"""Stage 1.1 tests: templates, kernel.toml parser, SQLite WAL+FTS5 schema, and idempotent `entity init`."""

from __future__ import annotations

import json
import shlex
import sqlite3
import sys
import tomllib
from pathlib import Path

import pytest

from entity.config import KernelConfig, init_agentos_home, resolve_agentos_home, resolve_secret_ref
from entity.db import KernelDB
from entity_adapters.cli import main as cli_main


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_templates_exist_and_parse_cleanly() -> None:
    templates_dir = _repo_root() / "templates"
    soul = (templates_dir / "SOUL.example.md").read_text(encoding="utf-8")
    pilot = (templates_dir / "PILOT.example.md").read_text(encoding="utf-8")
    kernel_toml = tomllib.loads((templates_dir / "kernel.example.toml").read_text(encoding="utf-8"))
    wb_toml = tomllib.loads((templates_dir / "workbench.example.toml").read_text(encoding="utf-8"))

    assert 1 <= len(soul.splitlines()) < 35, "SOUL.example.md must stay under 35 lines per Section 8.2"
    assert "Pushback" in soul
    assert "PILOT" in pilot
    assert kernel_toml["root"]["provider"] == "anthropic"
    assert set(kernel_toml["harnesses"]) >= {"pi", "claude_code", "codex", "agy"}
    assert wb_toml["security"]["secrets_dir"] == ".creds"


def test_agentos_init_is_idempotent_and_creates_contour2_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "agent-home"
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    assert resolve_agentos_home() == home.resolve()

    rc1 = cli_main(["init"])
    out1 = capsys.readouterr().out
    assert rc1 == 0
    assert "Initialized AgentOS home" in out1

    expected_paths = (
        home / "kernel.toml",
        home / "index.md",
        home / "identity" / "SOUL.md",
        home / "identity" / "USER.md",
        home / "global" / "state.md",
        home / "runtime" / "kernel.sqlite",
        home / "runtime" / "sockets",
        home / "runtime" / "staging" / "skills",
        home / "runtime" / "tasks",
        home / "logs" / "epochs",
    )
    for path in expected_paths:
        assert path.exists(), f"Missing initialized path: {path}"

    # Customize SOUL.md and ensure a second `entity init` preserves operator edits
    custom_soul = "# Custom SOUL\nStrict peer review.\n"
    (home / "identity" / "SOUL.md").write_text(custom_soul, encoding="utf-8")
    report2 = init_agentos_home(home)
    assert report2.created_files == ()
    assert (home / "identity" / "SOUL.md").read_text(encoding="utf-8") == custom_soul

    cfg = KernelConfig.load(home)
    assert cfg.root.provider == "anthropic"
    assert cfg.root.rotate_soft_pct == 65
    assert cfg.root.rotate_hard_oom_pct == 90
    assert "agy" in cfg.harnesses


def test_first_start_guides_api_and_optional_clients_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "new node"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "private-test-value")
    for name in ("pi", "codex", "claude", "agy", "gemini"):
        tool = tmp_path / name
        tool.write_text('#!/bin/sh\n: > "$0.started"\n')
        tool.chmod(0o700)
    args = ["init", "--home", str(home)]
    assert cli_main(args) == 0
    welcome = capsys.readouterr().out
    for hint in ("aistudio.google.com", "platform.claude.com", "platform.openai.com", "custom base_url",
                 "plan not checked", "Pi:", "/login", "codex login status", "claude auth status", "agy usage",
                 "Gemini CLI", f"entity diagnose --home '{home}'"):
        assert hint in welcome
    assert "private-test-value" not in welcome and not list(tmp_path.glob("*.started"))
    assert not (home / "runtime/active_epoch.json").exists()
    assert cli_main(args) == 0
    assert "Before your first chat" not in capsys.readouterr().out

    monkeypatch.setenv("PATH", str(home))
    assert cli_main(["init", "--home", str(tmp_path / "no-tools")]) == 0
    minimal = capsys.readouterr().out
    assert "No extra tools are needed" in minimal and "/login" not in minimal


def test_interactive_setup_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "my assistant's home"
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    answers = iter(["", "2", "example-model", "/quit", "/quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: "local-test-value")
    assert cli_main([]) == 0
    assert not list((home / "runtime").glob("*.key"))
    assert not (home / "runtime/active_epoch.json").exists()
    assert cli_main([]) == 0
    root = KernelConfig.load(home).root
    assert (root.provider, root.model, root.base_url) == ("openai_compat", "example-model", "")
    assert resolve_secret_ref(root.api_key_ref) == "local-test-value"
    assert Path(root.api_key_ref.removeprefix("file://")).stat().st_mode & 0o777 == 0o600
    assert "local-test-value" not in (home / "kernel.toml").read_text()
    assert "local-test-value" not in capsys.readouterr().out
    assert cli_main([]) == 0
    assert "Welcome to Entity" not in capsys.readouterr().out
    assert cli_main(["init"]) == 0
    assert f"entity chat --home {shlex.quote(str(home))}" in capsys.readouterr().out


def test_setup_model_presets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                             capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "preset-node"
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    # Pick 3 (Anthropic), press Enter for default preset, then /quit in chat.
    answers = iter(["3", "", "/quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: "sk-ant-test-local")
    assert cli_main([]) == 0
    out = capsys.readouterr().out
    assert "Welcome to Entity" in out
    assert "https://platform.claude.com/settings/keys" in out
    assert "sk-ant-test-local" not in out
    root = KernelConfig.load(home).root
    assert (root.provider, root.model) == ("anthropic", "claude-sonnet-4-5")

    # Re-run setup and choose numbered preset "2" for Gemini.
    answers = iter(["4", "2", "/quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt: "gem-test-local")
    assert cli_main(["setup", "--home", str(home)]) == 0
    root = KernelConfig.load(home).root
    assert (root.provider, root.model) == ("gemini", "gemini-2.5-flash")


def test_setup_requires_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli_main(["setup", "--home", str(tmp_path / "new")]) == 1
    assert not (tmp_path / "new").exists()


def test_setup_custom_api_gateway_and_model_set_key_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from entity_adapters import http as http_mod

    home = tmp_path / "custom-gw"
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    calls: list[tuple[str, str]] = []

    def fake_transport(
        method: str, url: str, headers: dict[str, str], _body: bytes, _timeout: float = 20.0
    ) -> tuple[int, bytes]:
        calls.append((method, url))
        if url == "https://litellm.example/v1/models" and headers.get("authorization") == "Bearer sk-gw-secret":
            return 200, json.dumps({"data": [{"id": "gpt-5"}, {"id": "claude-sonnet-4-5"}]}).encode("utf-8")
        return 404, b'{"error":"not found"}'

    monkeypatch.setattr(http_mod, "stdlib_http_transport", fake_transport)

    # 1. Option 5 (Custom API) with live /models discovery and --no-chat
    answers = iter(["5", "https://litellm.example/v1/", "", "2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "sk-gw-secret")
    assert cli_main(["setup", "--home", str(home), "--no-chat"]) == 0
    out = capsys.readouterr().out
    assert "Custom API" in out and "claude-sonnet-4-5" in out
    assert "sk-gw-secret" not in out
    assert calls == [("GET", "https://litellm.example/v1/models")]

    root = KernelConfig.load(home).root
    assert (root.provider, root.model, root.base_url) == (
        "openai_compat",
        "claude-sonnet-4-5",
        "https://litellm.example/v1",
    )
    assert resolve_secret_ref(root.api_key_ref) == "sk-gw-secret"
    assert Path(root.api_key_ref.removeprefix("file://")).stat().st_mode & 0o777 == 0o600

    # 2. Fallback to manual model ID when gateway returns 404 on /models
    answers_fb = iter(["5", "https://no-models.example/v1", "1", "custom-model-v2"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers_fb))
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "sk-gw-secret-2")
    assert cli_main(["setup", "--home", str(home), "--no-chat"]) == 0
    out_fb = capsys.readouterr().out
    assert "did not expose a /models endpoint" in out_fb
    assert "sk-gw-secret-2" not in out_fb
    root2 = KernelConfig.load(home).root
    assert (root2.provider, root2.model, root2.base_url) == (
        "openai_compat",
        "custom-model-v2",
        "https://no-models.example/v1",
    )

    # 3. Non-interactive `entity model set` supports --api-key-ref + --base-url + --provider
    alt_key = home / "runtime" / "manual.key"
    alt_key.write_text("sk-manual-key", encoding="utf-8")
    assert (
        cli_main([
            "model", "set", "gpt-5-mini",
            "--provider", "openai_compat",
            "--base-url", "https://litellm.example/v1/",
            "--api-key-ref", f"file://{alt_key}",
            "--home", str(home),
        ])
        == 0
    )
    root3 = KernelConfig.load(home).root
    assert (root3.provider, root3.model, root3.base_url) == (
        "openai_compat",
        "gpt-5-mini",
        "https://litellm.example/v1",
    )
    assert resolve_secret_ref(root3.api_key_ref) == "sk-manual-key"


def test_secret_ref_resolution_blocks_raw_literals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_AOS_KEY", "unit-test-token-value")
    assert resolve_secret_ref("env://TEST_AOS_KEY") == "unit-test-token-value"

    secret_file = tmp_path / "key.txt"
    secret_file.write_text("  from-file-credential \n", encoding="utf-8")
    assert resolve_secret_ref(f"file://{secret_file}") == "from-file-credential"

    with pytest.raises(ValueError, match="env://"):
        resolve_secret_ref("raw-plaintext-credential")

    monkeypatch.delenv("TEST_AOS_KEY", raising=False)
    with pytest.raises(ValueError, match="unset or empty"):
        resolve_secret_ref("env://TEST_AOS_KEY", required=True)
    assert resolve_secret_ref("env://TEST_AOS_KEY", required=False) == ""


def test_sqlite_wal_fts5_ui_log_and_inbox_priority_order(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime" / "kernel.sqlite"
    jsonl_path = tmp_path / "logs" / "ui_log.jsonl"

    with KernelDB(db_path, ui_log_jsonl_path=jsonl_path) as db:
        assert db.journal_mode() == "wal"
        assert db.current_epoch_id() == 1

        # Verify all 5 Section 3 tables exist
        conn = sqlite3.connect(str(db_path))
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
        }
        conn.close()
        assert {"ui_log", "inbox_queue", "proc_table", "memory_chunks", "memory_fts"} <= tables

        # Verify FTS5 external-content trigger synchronization
        db.conn.execute(
            "INSERT INTO memory_chunks(workbench, source_path, line_start, line_end, content, valid_from) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("global", "global/state.md", 1, 5, "zero dependency kernel architecture", "2026-12-11T00:00:00+00:00"),
        )
        db.conn.commit()
        fts_hits = db.conn.execute(
            "SELECT rowid, workbench FROM memory_fts WHERE memory_fts MATCH ?",
            ("dependency",),
        ).fetchall()
        assert len(fts_hits) == 1
        assert fts_hits[0]["workbench"] == "global"

        # Verify ui_log + JSONL mirror + tail ordering
        for idx in range(10):
            db.append_ui_log(
                sender="user" if idx % 2 == 0 else "assistant",
                channel="cli",
                epoch_id=1,
                content=f"msg-{idx}",
            )
        tail = db.recent_ui_log(limit=8)
        assert [e.content for e in tail] == [f"msg-{idx}" for idx in range(2, 10)]
        jsonl_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(jsonl_lines) == 10
        assert json.loads(jsonl_lines[0])["content"] == "msg-0"

        # Verify priority ordering in inbox_queue (0:Interrupt < 1:UserMsg < 2:WorkerIPC < 3:Cron)
        id_cron = db.enqueue_inbox(priority=3, source="cron:digest", event_type="trigger", payload="{}")
        id_user = db.enqueue_inbox(priority=1, source="user", event_type="message", payload='{"text":"hi"}')
        id_p0 = db.enqueue_inbox(priority=0, source="cli", event_type="kill", payload='{"pid":"task_1"}')

        p0_batch = db.claim_pending_inbox(min_priority=0, max_priority=0)
        assert [ev.id for ev in p0_batch] == [id_p0]
        db.complete_inbox([id_p0])

        normal_batch = db.claim_pending_inbox(min_priority=1, max_priority=3)
        assert [ev.id for ev in normal_batch] == [id_user, id_cron]
        db.complete_inbox([ev.id for ev in normal_batch])
        assert db.claim_pending_inbox() == []
