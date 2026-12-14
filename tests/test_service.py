"""Cross-process and channel acceptance tests for the first release."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM, _setup_worker_node
from test_release import USAGE, Offline

from agentos.config import TelegramConfig, init_agentos_home, mount_workbench
from agentos.daemon import KernelRuntime
from agentos.llm import LLMRequest, LLMResponse, ToolCall
from agentos.telegram import TelegramError, TelegramPoller


def service_home(tmp_path: Path) -> Path:
    home = init_agentos_home(tmp_path / "home").home
    wb = tmp_path / "wb"
    wb.mkdir()
    (wb / "workbench.toml").write_text(
        '[workbench]\nid="local"\ndefault_profile="test"\n[security]\nsandbox="local"\n'
    )
    harness = tmp_path / "harness.py"
    harness.write_text(
        "import sys,time\nfrom pathlib import Path\n"
        "with Path(__file__).with_suffix('.calls').open('a') as f: f.write('started\\n')\n"
        "time.sleep(1.5 if 'SLOW' in sys.argv[-1] else 0.3)\n"
        "if 'SLOW' in sys.argv[-1]: Path(__file__).with_suffix('.orphan').touch()\n"
        "print('A\\nB\\nC\\nLimitation: sample only')\n"
    )
    mount_workbench(home, wb)
    cfg = home / "kernel.toml"
    cfg.write_text(cfg.read_text().replace("[security]", '[security]\ntrusted_local_workers=["local"]')
                   + f'\n[harnesses.test]\ncmd=["{sys.executable}","{harness}","{{prompt}}"]\n'
                     '[profiles.test]\nharness="test"\ntimeout_sec=10\n')
    return home


def test_cli_service_survives_disconnect_kill_and_crash(tmp_path: Path) -> None:
    home = service_home(tmp_path)
    env = {**os.environ, "AGENTOS_HOME": str(home)}
    args = [sys.executable, "-m", "agentos"]
    calls = tmp_path / "harness.calls"

    def cli(*command: str, ok: bool = True) -> str:
        result = subprocess.run([*args, *command], env=env, text=True, capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=10)
        assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
        return result.stdout + result.stderr

    def start() -> subprocess.Popen[str]:
        proc = subprocess.Popen([*args, "up"], env=env, text=True, stdout=subprocess.PIPE)
        assert proc.stdout and "AgentOS up" in proc.stdout.readline()
        return proc

    def wait_for(needle: str, cmd: str = "inbox") -> None:
        for _ in range(35):
            if needle in cli(cmd):
                return
            time.sleep(0.1)
        pytest.fail(cli(cmd))

    assert "Start agentos up" in cli("submit", "local", "no service", ok=False)
    daemon = start()
    try:
        assert "task_0001" in cli("submit", "local", "test")
        wait_for("Limitation: sample only")
        assert "Limitation: sample only" in cli("result", "task_0001")
        assert "delivered" in cli("ps")
        assert "inactive" in cli("kill", "task_0001", ok=False)
        assert "task_0002" in cli("submit", "local", "SLOW")
        assert "Killed task_0002" in cli("kill", "task_0002")
        wait_for("task_0002 KILLED")
        assert "task_0003" in cli("submit", "local", "SLOW")
        assert "RUNNING" in cli("ps")
        before = calls.read_text()
        daemon.kill()
        daemon.wait(timeout=5)
        daemon = start()
        wait_for("task_0003 INTERRUPTED")
        time.sleep(1.6)
        assert before == calls.read_text()
        assert not calls.with_suffix(".orphan").exists()
        assert cli("inbox").count("task_0001 DONE") == 1
        assert cli("ps").count("INTERRUPTED") == 1
    finally:
        if daemon.poll() is None:
            daemon.send_signal(signal.SIGTERM)
            assert daemon.wait(timeout=5) == 0


def test_ten_completions_without_prompt_even_with_model_offline(tmp_path: Path) -> None:
    home = service_home(tmp_path)
    with KernelRuntime.open(home, llm=Offline()) as rt:
        for i in range(2):
            pids = [rt.procmgr.spawn(workbench_id="local", brief_text=str(i), parent_epoch=1) for _ in range(5)]
            assert all(rt.procmgr.wait(pid) for pid in pids)
        for _ in range(12):
            rt.pump()
        rows = rt.db.conn.execute("SELECT body FROM deliveries").fetchall()
        assert len(rows) == len({row[0] for row in rows}) == 10
        assert all("Limitation: sample only" in row[0] and "(unverified)" in row[0] for row in rows)


def test_telegram_idle_delivery_no_repeated_spawn_or_recipient_change(tmp_path: Path) -> None:
    home, _, _ = _setup_worker_node(tmp_path)
    spawn = ToolCall("spawn", "proc_spawn", {"workbench": "acme-corp", "brief": "Check result"})
    model = _ScriptedLLM([LLMResponse("", (spawn,), USAGE), LLMResponse("Accepted", (), USAGE)])
    sent: list[str] = []
    failed = False

    def tx(method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        nonlocal failed
        data = json.loads(body)
        if url.endswith("/getUpdates"):
            update = {"update_id": 41, "message": {"chat": {"id": 42}, "from": {"id": 42}, "text": "Test"}}
            # Deliberately replay an old update after successful delivery.
            return 200, json.dumps({"ok": True, "result": [update]}).encode()
        assert data["chat_id"] == 42
        if "DONE" in data["text"] and not failed:
            failed = True
            return 503, b'{"ok": false}'
        sent.append(data["text"])
        return 200, b'{"ok":true,"result":{}}'

    def poller(uid: int) -> TelegramPoller:
        return TelegramPoller(TelegramConfig(True, allowed_user_id=uid), bot_credential="test-bot", transport=tx)

    with KernelRuntime.open(home, llm=model) as rt:
        assert poller(42).poll_once(rt) == 1
        assert rt.procmgr.wait("task_0001")
        with pytest.raises(TelegramError, match="503"):
            poller(42).poll_once(rt)
    with KernelRuntime.open(home, llm=Offline()) as rt:
        with pytest.raises(TelegramError, match="owner"):
            poller(43).poll_once(rt)
        from agentos_adapters.telegram import decide, held

        with pytest.raises(TelegramError, match="held"):
            poller(42).poll_once(rt)
        pending = held(rt.db)[0]
        decide(rt.db, 42, pending["event"], pending["proof"], "retry", risk=True)
        assert poller(42).poll_once(rt) == 1
        assert poller(42).poll_once(rt) == 0
        assert rt.db.conn.execute("SELECT count(*) FROM proc_table").fetchone()[0] == 1
    assert len(model.requests) == 2
    assert len(sent) == 2 and sent[0] == "Accepted"
    assert "Verifier passed" in sent[1] and "Fixed on resume" in sent[1]


def test_llm_failure_after_dispatch_returns_notice_without_replay(tmp_path: Path) -> None:
    home = service_home(tmp_path)

    class FailAfterTool(Offline):
        calls = 0

        def complete(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            if self.calls > 1:
                return super().complete(request)
            spawn = ToolCall("id", "proc_spawn", {"workbench": "local", "brief": "Run once"})
            return LLMResponse("", (spawn,), USAGE)

    with KernelRuntime.open(home, llm=FailAfterTool()) as rt:
        rt.enqueue_user_message("do it")
        rt.pump()
        assert rt.procmgr.wait("task_0001")
    with KernelRuntime.open(home, llm=Offline()) as rt:
        rt.pump()
        reports = [r[0] for r in rt.db.conn.execute("SELECT body FROM deliveries")]
        assert len(reports) == 2
        assert "No replay" in reports[0] and "DONE" in reports[1]
        assert (tmp_path / "harness.calls").read_text() == "started\n"


def test_attached_chat_uses_existing_owner_and_cli_request_id(tmp_path: Path) -> None:
    home = service_home(tmp_path)
    model = _ScriptedLLM([LLMResponse("local answer", (), USAGE)])
    with KernelRuntime.open(home, llm=model, owner="service") as rt:
        with subprocess.Popen(
            [sys.executable, "-m", "agentos", "chat", "--home", str(home), "connected"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        ) as client:
            for _ in range(100):
                rt.pump()
                if client.poll() is not None:
                    break
                time.sleep(0.05)
            if client.poll() is None:
                client.kill()
            assert client.communicate(timeout=5)[0].strip() == "local answer"
            assert client.returncode == 0
        assert len(model.requests) == 1
        assert "connected" in model.requests[0].messages[-1].content
        receipt = rt.db.conn.execute("SELECT delivered_at FROM deliveries").fetchone()
        assert receipt[0]
