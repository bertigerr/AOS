"""Regression cases for supervisor ownership, review and delivery."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM, _setup_worker_node

from entity.config import init_agentos_home, mount_workbench
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.model import LLMError, LLMRequest, LLMResponse, ToolCall, UsageStats

USAGE = UsageStats.compute(input_tokens=10, cached_tokens=0, output_tokens=5, context_window_tokens=10000)


class Offline:
    def complete(self, request: LLMRequest) -> LLMResponse:
        raise LLMError("offline")


def test_only_owner_recovers_and_never_replays_dispatched_tools(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    with KernelRuntime.open(home, llm=Offline()) as rt:
        event = rt.db.enqueue_inbox(priority=2, event_type="summary", source="test", payload="preserve")
        with pytest.raises(LLMError):
            rt.process_next_turn()
        claimed = rt.db.claim_pending_inbox()[0]
        assert claimed.id == event and claimed.payload == "preserve"
        with KernelDB(rt.db.db_path) as db:
            assert db.claim_pending_inbox() == []
        interrupted = rt.enqueue_user_message("do once")
        rt._mark_dispatch(interrupted)
    with KernelRuntime.open(home, llm=Offline()) as rt:
        assert rt.db.claim_pending_inbox()[0].id == event
        row = rt.db.conn.execute("SELECT * FROM deliveries").fetchone()
        assert row["event_id"] == interrupted and "No replay" in row["body"]


def test_root_escalation_stops_only_its_batch(tmp_path: Path) -> None:
    home, wb, _ = _setup_worker_node(tmp_path)
    original = (wb / "state.md").read_text()
    write = ToolCall("w", "state_update", {"workbench": "acme-corp", "new_state_md": "invalid"})
    ask = ToolCall("e", "escalate", {"kind": "approval", "message": "Change it?"})
    model = _ScriptedLLM([LLMResponse("done", (write, ask), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        assert "Change it?" in rt.handle_user_message("review").reply_text
        assert len(model.requests) == 1
        assert (wb / "state.md").read_text() == original
        assert not rt.db.get_meta("approval_hold")
        rt.db.set_meta("approval_hold", "legacy hold")
    with KernelRuntime.open(home, llm=Offline()) as rt:
        out, _ = rt._execute_syscall(write, reply_channel="cli", closing_text="")
        assert not out.is_error
        assert (wb / "state.md").read_text().strip() == "invalid"
        with pytest.raises(ValueError, match="Unknown"):
            rt.procmgr.kill("task_9999")


def test_worker_approval_is_local_and_single_use(tmp_path: Path) -> None:
    home, _, harness = _setup_worker_node(tmp_path)
    harness.write_text(harness.read_text().replace("--question", "--approval"))
    with KernelRuntime.open(home, llm=Offline()) as rt:
        pm = rt.procmgr
        pid = pm.spawn(workbench_id="acme-corp", brief_text="NEED_CLARIFICATION", parent_epoch=1)
        assert pm.wait(pid)
        with pytest.raises(ValueError, match="operator"):
            pm.control(pid, "resume", "yes")
        assert pm.control(pid, "review", operator=True) == json.loads(pm.control(pid, "status"))["blocked_reason"]
        with pytest.raises(ValueError, match="operator"):
            pm.control(pid, "approve")
        with pytest.raises(ValueError, match="operator"):
            pm.control(pid, "resume", "yes", operator=True)
        with rt.db.conn:
            rt.db.conn.execute("UPDATE proc_table SET deadline_at='2000-01-01T00:00:00+00:00'")
        assert "Resumed" in pm.control(pid, "approve", operator=True)
        assert pm.wait(pid)
        with pytest.raises(ValueError):
            pm.control(pid, "approve", operator=True)
        assert "Verifier passed" in pm.control(pid, "result")
        with pytest.raises(ValueError):
            pm.kill(pid)
        assert json.loads(pm.control(pid, "status"))["state"] == "DONE"


def test_no_implicit_local_worker_or_model_verifier(tmp_path: Path) -> None:
    home, _, _ = _setup_worker_node(tmp_path)
    cfg = home / "kernel.toml"
    cfg.write_text(cfg.read_text().replace('trusted_local_workers = ["acme-corp"]', "trusted_local_workers = []"))
    with KernelRuntime.open(home, llm=Offline()) as rt:
        with pytest.raises(PermissionError):
            rt.procmgr.spawn(workbench_id="acme-corp", brief_text="go", parent_epoch=1)
        call = ToolCall("x", "proc_spawn", {"workbench": "acme-corp", "brief": "go", "verifier_cmd": "true"})
        result, _ = rt._execute_syscall(call, reply_channel="cli", closing_text="")
        assert result.is_error and "manifest" in result.output


def test_linux_worker_namespaces_and_readonly_verifier(tmp_path: Path) -> None:
    binary = shutil.which("bwrap")
    if not binary or subprocess.run([binary, "--ro-bind", "/", "/", "--unshare-all", "true"]).returncode:
        pytest.skip("Linux bubblewrap and user namespaces required")
    home = init_agentos_home(tmp_path / "home").home
    wb = tmp_path / "wb"
    (wb / "verifiers").mkdir(parents=True)
    (wb / ".creds").mkdir()
    (wb / ".creds/key").write_text("private-key")
    (wb / ".env").write_text("hidden")
    (wb / "AGENTS.md").write_text("immutable")
    (wb / "link").symlink_to(home)
    (wb / "workbench.toml").write_text(
        '[workbench]\nid="project"\ndefault_profile="offline"\n[verification]\n'
        'verifier_cmd="/usr/bin/python3 -I verifiers/check.py"\n'
    )
    (wb / "verifiers/check.py").write_text("from pathlib import Path\nassert Path('answer').read_text()=='42'")
    (wb / "check.py").write_text(f"""
from pathlib import Path
import socket, subprocess
for path in [{str(home)!r}, {str(wb)!r}, '.env', '.creds', 'link']:
    assert not Path(path).exists(), path
for name in ['AGENTS.md', 'verifiers/check.py']:
    try:
        Path(name).write_text('tamper')
    except OSError:
        continue
    raise RuntimeError(name)
assert not any(name != 'lo' for _, name in socket.if_nameindex())
denied = subprocess.run(['entity-ctl','run-skill','sample'], capture_output=True)
assert b'not authorized' in denied.stderr, denied.stderr
Path('answer').write_text('42')
print("isolated")
""")
    mount_workbench(home, wb)
    with (home / "kernel.toml").open("a") as cfg:
        cfg.write('\n[harnesses.test]\ncmd=["/usr/bin/python3","-I","check.py"]\n[profiles.offline]\nharness="test"\n')
    with KernelRuntime.open(home, llm=Offline()) as rt:
        pid = rt.procmgr.spawn(workbench_id="project", brief_text="answer", parent_epoch=1)
        assert rt.procmgr.wait(pid)
        result = rt.procmgr.control(pid, "result")
        assert "Verifier passed" in result, result
        assert not (wb / "answer").exists()


def test_migration_preserves_pre_release_history_and_is_idempotent(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    path = home / "runtime/kernel.sqlite"
    with KernelDB(path) as old:
        old.append_ui_log(sender="user", channel="cli", epoch_id=1, content="retain me")
        old.conn.executescript(
            "ALTER TABLE proc_table DROP COLUMN result_body; ALTER TABLE proc_table DROP COLUMN target;"
            "DROP TABLE deliveries; DROP TABLE watches;"
        )
        old.set_meta("telegram_update_offset", "413")
    for _ in range(2):
        with KernelRuntime.open(home, llm=Offline()) as rt:
            assert rt.db.recent_ui_log()[0].content == "retain me"
            assert rt.db.get_meta("telegram_update_offset") == "413"
            assert rt.db.conn.execute("SELECT target,result_body FROM proc_table").fetchall() == []
            rt.pump()


def test_refuse_implicit_verifier_replay_and_enforce_budgets(tmp_path: Path) -> None:
    home, wb, harness = _setup_worker_node(tmp_path, allow_resume=False)
    harness.write_text(
        "from pathlib import Path\n"
        "with Path('count').open('a') as f: f.write('x')\n"
        "print('draft')\n"
    )
    with KernelRuntime.open(home, llm=Offline()) as rt:
        pm = rt.procmgr
        pid = pm.spawn(workbench_id="acme-corp", brief_text="test", parent_epoch=1)
        assert pm.wait(pid)
        assert "Verifier failed (1x)" in pm.control(pid, "result")
        assert (home / "runtime/tasks" / pid / "work/count").read_text() == "x"
        harness.write_text("print('{\"tokens_used\": 31, \"result\": \"draft\"}')")
        pid = pm.spawn(workbench_id="acme-corp", brief_text="test", parent_epoch=1, max_tokens=30)
        assert pm.wait(pid)
        assert "budget_exceeded" in pm.control(pid, "result")
        assert not (wb / "count").exists()


def test_deadline_kills_a_worker_that_never_writes_stdout(tmp_path: Path) -> None:
    home, _, harness = _setup_worker_node(tmp_path)
    cfg = home / "kernel.toml"
    cfg.write_text(cfg.read_text().replace("timeout_sec = 30", "timeout_sec = 1"))
    harness.write_text("import time\ntime.sleep(30)\n")
    with KernelRuntime.open(home, llm=Offline()) as rt:
        pid = rt.procmgr.spawn(workbench_id="acme-corp", brief_text="test", parent_epoch=1)
        assert rt.procmgr.wait(pid, timeout=5)
        assert "deadline_exceeded" in rt.procmgr.control(pid, "result")


def test_retry_rejects_link_in_place_of_protected_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from entity.sandbox import SandboxViolationError, worker_command

    work = tmp_path / "work"
    work.mkdir()
    (work / "state.md").symlink_to(tmp_path / "other")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/bwrap")
    with pytest.raises(SandboxViolationError, match="symlink"):
        worker_command(["test"], work, {}, socket=tmp_path / "broker.sock")


def test_starter_text_worker_uses_only_brief_and_injected_transport(tmp_path: Path) -> None:
    from collections.abc import Mapping

    from entity.config import KernelConfig
    from entity_adapters.http import HttpLLMClient

    home = init_agentos_home(tmp_path / "home").home
    wb = tmp_path / "demo"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid="demo"\ndefault_profile="text_only"\n')
    (wb / "AGENTS.md").write_text("private workbench notes")
    mount_workbench(home, wb)
    requests: list[bytes] = []

    def transport(method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        requests.append(body)
        return 200, b'{"content":[{"type":"text","text":"review complete"}]}'

    client = HttpLLMClient(KernelConfig.load(home).root, transport=transport, api_key="fixture")
    with KernelRuntime.open(home, llm=client) as rt:
        pid = rt.procmgr.spawn(workbench_id="demo", brief_text="standalone brief", parent_epoch=1)
        assert rt.procmgr.wait(pid)
        assert rt.procmgr.control(pid, "result") == "review complete"
        assert not list((home / "runtime/tasks" / pid / "work").iterdir())
        assert len(requests) == 1
        assert json.loads(requests[0])["messages"][0]["content"][0]["text"] == "standalone brief"
        assert b"private workbench notes" not in requests[0]


def test_release_candidate_agrees_with_lock_metadata_and_console() -> None:
    import tomllib

    from entity import __version__

    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    packages = tomllib.loads((root / "uv.lock").read_text())["package"]
    assert __version__ == project["version"]
    assert [p["version"] for p in packages if p["name"] == "agentos"] == [__version__]
    assert (root / "README.md").read_text().splitlines()[0] == f"# AgentOS (`entity`) — {__version__}"


def test_malformed_escalate_returns_tool_error_to_the_model(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    broken = ToolCall('e1', 'escalate', {'kind': 'question', 'message': '   '})
    model = _ScriptedLLM([LLMResponse('', (broken,), USAGE), LLMResponse('fixed answer', (), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        turn = rt.handle_user_message('создай верстак')
    assert turn.status == 'completed'
    assert turn.reply_text == 'fixed answer'
    assert len(model.requests) == 2
    tool_results = [m.tool_results for m in model.requests[1].messages if getattr(m, 'tool_results', ())]
    assert any('escalate requires kind' in tr.output for trs in tool_results for tr in trs)
    with KernelRuntime.open(home, llm=Offline()) as rt:
        assert all('escalate requires' not in m.content for m in rt.db.recent_ui_log(10))


def test_unauthorized_and_hard_oom_tool_calls_are_blocked_fail_closed(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "home").home
    wb = tmp_path / "proj"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid = "proj"\n')
    (wb / "state.md").write_text("original state\n")
    mount_workbench(home, wb)

    # 1. Disabled tool (`bash` with bash_mode="off") must be rejected before _execute_syscall
    unauth = ToolCall("u1", "bash", {"cmd": "echo pwned"})
    model1 = _ScriptedLLM([LLMResponse("", (unauth,), USAGE), LLMResponse("ok", (), USAGE)])
    with KernelRuntime.open(home, llm=model1) as rt:
        turn = rt.handle_user_message("run bash")
        assert turn.status == "completed"
        tr = model1.requests[1].messages[-1].tool_results[0]
        assert tr.is_error and tr.error_kind == "UnauthorizedTool"
        assert "not authorized" in tr.output
        ops = rt.db.conn.execute("SELECT kind, status FROM operations WHERE kind='unauthorized'").fetchall()
        assert [(r["kind"], r["status"]) for r in ops] == [("unauthorized", "failed")]

    # 2. During hard_oom_active, only session_rotate is offered; calling state_update must NOT mutate state.md
    bad_update = ToolCall("o1", "state_update", {"workbench": "proj", "new_state_md": "mutated\n"})
    rotate = ToolCall("r1", "session_rotate", {"new_global_state_md": "# State\n- rotated\n"})
    model2 = _ScriptedLLM([
        LLMResponse("", (bad_update,), USAGE),
        LLMResponse("rotated", (rotate,), USAGE),
    ])
    with KernelRuntime.open(home, llm=model2) as rt:
        rt.mmu.last_ctx_pct = 99.0
        assert rt.mmu.hard_oom_active
        turn2 = rt.handle_user_message("force rotate")
        assert turn2.rotated_to_epoch == 2
        assert (wb / "state.md").read_text() == "original state\n"
        oom_tr = model2.requests[1].messages[-1].tool_results[0]
        assert oom_tr.is_error and oom_tr.error_kind == "UnauthorizedTool"
