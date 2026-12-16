"""Real owner, local HTTP/SSE and Unix endpoints. No external models or network."""
from __future__ import annotations

import hashlib
import http.client
import json
import queue
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from test_continuity import node as node
from test_forge_runner import isolated as isolated
from test_memory import ready as ready
from test_procmgr import _ScriptedLLM
from test_release import USAGE
from test_vault import store as store
from test_vault import vault as vault

from entity.config import KernelConfig
from entity.ctl import rpc_call
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.llm import LLMResponse, UsageStats
from scripts.vault import Vault
from toolbox import control
from toolbox.mission import Panel, Server, serve, trigger_path


class Browser:
    def __init__(self, port: int, token: str) -> None:
        self.port = port
        self.auth = {"Content-Type": "application/json", "Authorization": "Bearer " + token}

    @contextmanager
    def connect(self, path: str, data: dict[str, Any] | None = None,
                **headers: str) -> Iterator[http.client.HTTPResponse]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=6)
        try:
            if data is not None:
                conn.request("POST", path, json.dumps(data), self.auth | headers)
            else:
                conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                yield response
        finally:
            conn.close()

    def post(self, action: str, status: int = 200, **data: Any) -> Any:
        with self.connect("/api", {"action": action, **data}) as response:
            result = json.loads(response.read())
            assert response.status == status, result
            return result


@contextmanager
def owner(home: Path, model: _ScriptedLLM, *, remember: bool = False) -> Iterator[Browser]:
    cfg = home / "kernel.toml"
    cfg.write_text(cfg.read_text().replace("127.0.0.1:7700", "127.0.0.1:0"))
    stop = threading.Event()
    started: queue.Queue[int] = queue.Queue()

    class TestServer(Server):
        def serve_forever(self, poll_interval: float = 0.1) -> None:
            started.put(self.server_port)
            super().serve_forever(poll_interval)

    def launch() -> None:
        with KernelRuntime.open(home, llm=model, owner="service") as rt, serve(rt, remember=remember) as tick:
            while not stop.wait(0.01):
                tick()
                rt.pump()

    path = home / "runtime/mission.token"
    with pytest.MonkeyPatch.context() as monkey:
        monkey.setattr("toolbox.mission.Server", TestServer)
        runner = threading.Thread(target=launch, daemon=True)
        runner.start()
        try:
            port = started.get(timeout=5)
            assert path.stat().st_mode & 0o077 == 0
            yield Browser(port, path.read_text())
        finally:
            stop.set()
            runner.join(timeout=8)
        assert not path.exists() and not trigger_path(home).exists() and not runner.is_alive()


def test_reconcile_one_delivery_on_live_owner(node: Path) -> None:
    import subprocess
    import sys

    model = _ScriptedLLM([])
    with KernelRuntime.open(node, llm=model) as rt:
        rt.db.set_meta("telegram_owner", "55")
        for uid in (41, 42):
            eid = rt.db.enqueue_inbox(priority=1, source=f"tg:55:{uid}", event_type="message", payload="{}")
            rt.db.queue_delivery(eid, "held:telegram:55", "pending")
    with owner(node, model):
        args = [sys.executable, "-m", "entity", "reconcile", "--home", str(node)]
        first, second = json.loads(subprocess.check_output(args, timeout=10))
        decision = [*args, "--owner", "55", "--event", str(second["event"]), "--proof", second["proof"],
                    "--decision", "cancel"]
        assert b"cancel" in subprocess.check_output(decision, timeout=10)
        stale = subprocess.run(decision, timeout=10, capture_output=True, check=False)
        assert stale.returncode == 1 and b"Stale" in stale.stdout
        assert json.loads(subprocess.check_output(args, timeout=10)) == [first]
        assert not model.requests


def test_loopback_auth_stream_and_live_chat(node: Path) -> None:
    model = _ScriptedLLM([LLMResponse("local only", (), USAGE)])
    with owner(node, model) as page:
        for path in ("/", "/console.css", "/console.js"):
            with page.connect(path) as response:
                file = path[1:] or "index.html"
                source = Path(__file__).resolve().parents[1] / "toolbox/web" / file
                assert response.status == 200 and response.read() == source.read_bytes()
                assert "frame-ancestors 'none'" in response.getheader("Content-Security-Policy", "")
        for headers in ({"Origin": "https://foreign.invalid"}, {"Authorization": ""}, {"Host": "foreign.invalid"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Content-Type": "text/plain"}):
            with page.connect("/api", {"action": "state"}, **headers) as response:
                assert response.status == 403
        path = "/events/" + page.post("stream")
        with page.connect(path) as events:
            assert events.getheader("Content-Type") == "text/event-stream"
            assert events.readline() == b"data: refresh\n" and events.readline() == b"\n"
            with page.connect(path) as replay:
                assert replay.status == 403
            assert page.post("message", text="test") > 0
            assert events.readline() == b"data: refresh\n"
        state = page.post("state")
        assert state["messages"][-1]["content"] == "local only" and len(model.requests) == 1
        assert "auth_token" not in json.dumps(state)
        page.post("prune", status=400)
        page.post("probe", status=400)
        assert len(model.requests) == 1


def test_p3_accepts_names_only_and_is_local(node: Path) -> None:
    trigger = node / "triggers.toml"
    trigger.write_text('[triggers]\nsummary = "Review current status"\n')
    trigger.chmod(0o600)
    model = _ScriptedLLM([LLMResponse("status ok", (), USAGE)])
    with owner(node, model):
        sock = trigger_path(node)
        assert sock.stat().st_mode & 0o077 == 0
        for request in ({"name": "other"}, {"name": "summary", "priority": 0}, {"name": "summary", "text": "kill"}):
            assert not rpc_call(sock, request)["ok"]
        eid = rpc_call(sock, {"name": "summary"})["id"]
        with KernelDB(node / "runtime/kernel.sqlite", initialize=False) as db:
            for _ in range(80):
                row = db.conn.execute("SELECT * FROM inbox_queue WHERE id=?", (eid,)).fetchone()
                if row["status"] == "DONE":
                    break
                time.sleep(0.03)
            assert row["priority"] == 3 and row["source"] == "cron:summary" and row["status"] == "DONE"
        assert len(model.requests) == 1 and "Review current status" in model.requests[0].messages[-1].content


def test_identity_edits_preserve_prefix_and_check_revision(node: Path) -> None:
    def active() -> dict[str, Any]:
        return dict(json.loads((node / "runtime/active_epoch.json").read_bytes()))
    before = active()
    with owner(node, _ScriptedLLM([])) as page:
        rev = page.post("state")["identity"]["SOUL"]["revision"]
        next_rev = page.post("identity", name="SOUL", text="new voice", revision=rev)
        assert before == active()
        page.post("identity", name="SOUL", text="stale", revision=rev, status=400)
        page.post("identity", name="SOUL", text="line\n"*35, revision=next_rev, status=400)
        page.post("identity", name="SOUL", text="new voice", revision=next_rev, rotate=True)
        assert active()["epoch_id"] == before["epoch_id"] + 1 and "new voice" in active()["zone_a"]
        assert "+new voice" in page.post("history", name="SOUL")
        assert len(list((node / "identity/history").glob("*.md"))) == 2


def test_cache_probe_and_mixed_totals_preserve_unknown(node: Path) -> None:
    unknown = UsageStats.compute(input_tokens=100, cached_tokens=None, output_tokens=4, context_window_tokens=10000)
    with owner(node, _ScriptedLLM([LLMResponse("ok", (), USAGE), LLMResponse("ok", (), unknown)])) as page:
        before = page.post("state")["hit"]
        assert page.post("probe", confirmed=True) == {"first": 0.0, "second": None, "cached_tokens": None}
        state = page.post("state")
        assert state["hit"] == before
        assert state["totals"]["probe"]["cached"] is None


def test_engine_key_and_cache_probe(node: Path) -> None:
    model = _ScriptedLLM([LLMResponse("OK", (), USAGE)]*2)
    with owner(node, model) as page:
        before = page.post("state")["engine"]
        settings = dict(provider="gemini", base_url="https://test.invalid", model="test", revision=before["revision"])
        page.post("engine", **settings, status=400)
        page.post("engine", **settings, key="new-test-secret")
        assert not model.requests
        assert "new-test-secret" not in json.dumps(page.post("state")) + (node / "kernel.toml").read_text()
        cfg = KernelConfig.load(node)
        key = Path(cfg.root.api_key_ref.removeprefix("file://"))
        assert key.read_text() == "new-test-secret" and key.stat().st_mode & 0o077 == 0
        assert page.post("probe", confirmed=True)["cached_tokens"] == 0
        assert len(model.requests) == 2 and model.requests[0] == model.requests[1] and not model.requests[0].tools
        assert "<soul>" not in model.requests[0].zone_a


def test_dashboard_live_capsule_and_private_memory(ready: Path, store: dict[str, bytes]) -> None:
    with owner(ready, _ScriptedLLM([]), remember=True) as page:
        page.post("focus", scope="red", epoch=2)
        uid = page.post("episode", scope="red", episode={"events": [1], "case": "seen",
                                                       "context": "sky", "outcome": "blue"})
        assert page.post("state")["history"][0]["id"] == uid
        assert page.post("backup", pin="first")[0]["integrity"]
        assert page.post("drill", target="disk")["restored"]
        with page.connect("/api", {"action": "export"}) as response:
            assert response.status == 200
            sealed = response.read()
            assert b"history-v1" not in sealed
            assert response.getheader("X-Capsule-SHA256") == hashlib.sha256(sealed).hexdigest()
        assert page.post("state")["vault"]["targets"]["disk"]["restored"]
        assert Vault(ready).rows[-3]["pin"] == "first"


def test_reject_nonlocal_console_and_read_only_quarantine(node: Path, tmp_path: Path) -> None:
    stage = node / "runtime/staging/skills"
    (stage / "sample").mkdir()
    (stage / "sample/SKILL.md").write_text("do not run\n")
    (tmp_path / "SKILL.md").write_text("outside")
    (stage / "link").symlink_to(tmp_path)
    with KernelRuntime.open(node) as rt:
        assert len(control.quarantine(rt.config, rt.scrubber)) == 1
        assert "do not run" in json.dumps(Panel(rt).state()["skills"])
    cfg = node / "kernel.toml"
    cfg.write_text(cfg.read_text().replace("127.0.0.1:7700", "0.0.0.0:7700"))
    with KernelRuntime.open(node) as rt, pytest.raises(ValueError, match="loopback"), serve(rt):
        pytest.fail("unreachable")


@pytest.mark.usefixtures("isolated")
def test_pause_reaches_real_worker_across_bwrap_session(node: Path, tmp_path: Path) -> None:
    from entity.config import mount_workbench

    work = tmp_path / "bench"
    work.mkdir()
    (work / "workbench.toml").write_text('[workbench]\nid="sample"\ndefault_profile="test"\n')
    (work / "worker.py").write_text(
        'import time\nfor i in range(120):\n open("counter","a").write(".")\n time.sleep(.025)\nprint("done")'
    )
    mount_workbench(node, work)
    with (node / "kernel.toml").open("a") as stream:
        stream.write('\n[harnesses.test]\ncmd=["/usr/bin/python3","-I","worker.py"]\n[profiles.test]\nharness="test"\n')
    with KernelRuntime.open(node) as rt:
        pm = rt.procmgr
        pid = pm.spawn(workbench_id="sample", brief_text="go", parent_epoch=1)
        counter = node / "runtime/tasks" / pid / "work/counter"
        for _ in range(100):
            if counter.exists():
                break
            time.sleep(.02)
        assert counter.exists()
        with pytest.raises(ValueError):
            pm.control(pid, "pause")
        pm.control(pid, "pause", operator=True)
        assert pid in pm.paused()
        size = counter.stat().st_size
        time.sleep(.2)
        assert counter.stat().st_size == size
        pm.control(pid, "continue", operator=True)
        time.sleep(.2)
        assert counter.stat().st_size > size
        pm.control(pid, "pause", operator=True)
        pm.kill(pid)
        assert pm.wait(pid, timeout=3)
        assert pid not in pm.paused()


def test_source_cli_selects_matching_userland_and_cleans_up(tmp_path: Path, node: Path) -> None:
    import os
    import subprocess
    import sys

    cfg = node / "kernel.toml"
    cfg.write_text(cfg.read_text().replace("127.0.0.1:7700", "127.0.0.1:0"))
    (tmp_path / "toolbox.py").write_text("raise RuntimeError('untrusted cwd')")
    env = {"HOME": str(tmp_path), "PATH": os.defpath, "AGENTOS_HOME": str(node),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    command = [sys.executable, "-P", "-m", "entity"]
    with subprocess.Popen([*command, "up", "--mission"], cwd=tmp_path, env=env, stdout=subprocess.PIPE,
                          text=True) as service:
        try:
            assert service.stdout
            line = service.stdout.readline()
            assert "Mission Control" in line
            assert "AgentOS up" in service.stdout.readline()
            port = int(line.split()[2].rsplit(":", 1)[1])
            token = (node / "runtime/mission.token").read_text()
            assert Browser(port, token).post("state")["epoch"] == 2
            result = subprocess.run([*command, "trigger", "unconfigured"], env=env, cwd=tmp_path,
                                    capture_output=True, timeout=5)
            assert result.returncode == 1 and not json.loads(result.stdout)["ok"]
        finally:
            service.terminate()
            assert service.wait(timeout=6) == 0
    assert not trigger_path(node).exists() and not (node / "runtime/mission.token").exists()


@pytest.mark.usefixtures("isolated")
def test_idle_owner_reflects_and_rebuilds_without_a_turn(node: Path, tmp_path: Path) -> None:
    from test_self_memory import choice

    from entity.config import mount_workbench

    wb = tmp_path / "red"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid="red"')
    mount_workbench(node, wb)
    with KernelRuntime.open(node) as rt:
        choice(rt, "one")
        choice(rt, "two")
    model = _ScriptedLLM([])
    with owner(node, model, remember=True) as page:
        for _ in range(60):
            state = page.post("state")
            if state["maintenance"].get("memory") == "Index up to date":
                break
            time.sleep(.1)
        assert not model.requests and state["pending"] == 0
        assert state["questions"][0]["status"] == "invite"
        assert any(row.get("status") == "active" for row in state["history"])
        with KernelDB(node / "runtime/kernel.sqlite", initialize=False) as db:
            assert db.conn.execute("SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH 'Personality'").fetchone()[0]


@pytest.mark.usefixtures("isolated")
def test_real_sandbox_can_search_only_its_shared_documents(ready: Path, tmp_path: Path) -> None:
    from test_memory import episode

    from toolbox.memory import Ledger

    root = tmp_path / "red"
    (root / "worker.py").write_text("""
import subprocess
from pathlib import Path
assert not Path("memory").exists()
def search(text):
    return subprocess.check_output(["entity-ctl", "mem-search", text], text=True)
found = search("navigation")
assert "red navigation" in found and "blue" not in found and "Private" not in found
assert search("telescope").strip() == "[]"
print("only public documents")
""")
    with (ready / "kernel.toml").open("a") as out:
        out.write('\n[harnesses.test]\ncmd=["/usr/bin/python3","-I","worker.py"]\n[profiles.test]\nharness="test"\n')
    with KernelRuntime.open(ready) as rt:
        ledger = Ledger(rt.config, rt.db)
        ledger.episode("red", episode(1))
        ledger.focus("red")
        ledger.reindex()
        pm = rt.procmgr
        pid = pm.spawn(workbench_id="red", brief_text="search", parent_epoch=2, profile_name="test")
        assert pm.wait(pid)
        result = pm.control(pid, "result")
        assert result == "only public documents", result


def test_pilot_recall_consent_cannot_follow_rotation_or_leak_into_a_new_prefix(ready: Path) -> None:
    from test_memory import episode

    from entity.llm import ToolCall

    recall = ToolCall("find", "mem_search", {"workbench": "red", "query": "telescope"})
    model = _ScriptedLLM([LLMResponse("", (recall,), USAGE), LLMResponse("remembered telescope", (), USAGE)])
    with KernelRuntime.open(ready, llm=model) as rt:
        rt.mmu.authorize(f"{rt.mmu.epoch_id}:{rt.route}")
    with owner(ready, model) as page:
        epoch = page.post("state")["epoch"]
        initial = (ready / "runtime/active_epoch.json").read_bytes()
        page.post("episode", scope="red", episode=episode(1))
        page.post("focus", scope="red", status=400)
        page.post("focus", scope="red", epoch=epoch-1, status=400)
        page.post("focus", scope="red", epoch=epoch)
        assert page.post("state")["focus"] == "red"
        page.post("revoke", epoch=epoch)
        assert not page.post("state")["focus"]
        assert (ready / "runtime/active_epoch.json").read_bytes() == initial
        page.post("focus", scope="red", epoch=epoch)
        page.post("message", text="look it up")
        for _ in range(50):
            state = page.post("state")
            if not state["pending"]:
                break
            time.sleep(.04)
        assert state["private"] and state["messages"][-1]["content"] == "remembered telescope"
        assert "Private navigation" in model.requests[-1].messages[-1].tool_results[0].output
        page.post("revoke", epoch=epoch, status=400)
        page.post("rotate", epoch=epoch, status=400)
        assert page.post("rotate", epoch=epoch, confirmed=True) == epoch + 1
        page.post("focus", scope="red", epoch=epoch, status=400)
        page.post("rotate", epoch=epoch, confirmed=True, status=400)
        fresh = page.post("state")
        assert fresh["epoch"] == epoch + 1 and not fresh["private"] and not fresh["focus"]
        assert "telescope" not in (ready / "runtime/active_epoch.json").read_text()
        assert len(model.requests) == 2
