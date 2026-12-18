"""Tests for provider SSE streaming, cooperative turn cancellation, and the loopback HTTP+SSE UI API."""

from __future__ import annotations

import http.client
import json
import stat
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from test_release import USAGE

from entity.config import KernelConfig, RootConfig, add_broker_skill, init_agentos_home, mount_workbench
from entity.daemon import KernelRuntime
from entity.model import (
    ChatMessage,
    LLMRequest,
    LLMResponse,
    StreamEvent,
    ToolCall,
    TurnCancelledError,
)
from entity_adapters import pilot_log, reflect
from entity_adapters.http import HttpLLMClient
from entity_adapters.runtime import open_runtime
from entity_adapters.ui_http import serve_ui


def _sample_req() -> LLMRequest:
    return LLMRequest(
        zone_a="System A",
        zone_b="State B",
        messages=(ChatMessage("user", "Say hello"),),
    )


def test_http_client_streams_anthropic_openai_and_gemini_sse() -> None:
    # 1. Anthropic SSE (text_delta + tool_use input_json_delta + usage)
    anth_sse = (
        b'event: message_start\n'
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":40}}}\n\n'
        b'event: content_block_start\n'
        b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hel"}}\n\n'
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n'
        b'event: content_block_start\n'
        b'data: {"type":"content_block_start","index":1,'
        b'"content_block":{"type":"tool_use","id":"tu_1","name":"fs_read"}}\n\n'
        b'event: content_block_delta\n'
        b'data: {"type":"content_block_delta","index":1,'
        b'"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.md\\"}"}}\n\n'
        b'event: message_delta\n'
        b'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":12}}\n\n'
    )
    anth_deltas: list[str] = []
    anth_client = HttpLLMClient(
        RootConfig(provider="anthropic", model="claude-sonnet-4-5"),
        api_key="test-key",
        transport=lambda *_a: (200, anth_sse),
    )
    res_a = anth_client.complete_stream(_sample_req(), on_text=anth_deltas.append)
    assert anth_deltas == ["Hel", "lo"]
    assert res_a.text == "Hello"
    assert res_a.tool_calls == (ToolCall("tu_1", "fs_read", {"path": "a.md"}),)
    assert res_a.usage.cached_tokens == 40 and res_a.usage.input_tokens == 50 and res_a.usage.output_tokens == 12

    # 2. OpenAI-compat SSE (delta.content + indexed tool_calls + usage)
    oai_sse = (
        b'data: {"choices":[{"delta":{"content":"Hi "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"there","tool_calls":'
        b'[{"index":0,"id":"call_1","function":{"name":"fs_list","arguments":"{\\"path\\":"}}]}}]}\n\n'
        b'data: {"choices":[{"delta":{"tool_calls":'
        b'[{"index":0,"function":{"arguments":"\\".\\"}"}}]},"finish_reason":"tool_calls"}]}\n\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":5,'
        b'"prompt_tokens_details":{"cached_tokens":10}}}\n\n'
        b'data: [DONE]\n\n'
    )
    oai_deltas: list[str] = []
    oai_client = HttpLLMClient(
        RootConfig(provider="openai_compat", model="gpt-5"),
        api_key="test-key",
        transport=lambda *_a: (200, oai_sse),
    )
    res_o = oai_client.complete_stream(_sample_req(), on_text=oai_deltas.append)
    assert oai_deltas == ["Hi ", "there"]
    assert res_o.text == "Hi there"
    assert res_o.tool_calls == (ToolCall("call_1", "fs_list", {"path": "."}),)
    assert res_o.usage.cached_tokens == 10 and res_o.usage.output_tokens == 5

    # 3. Gemini SSE (skips thought parts, streams visible text + usageMetadata)
    gem_sse = (
        b'data: {"candidates":[{"content":{"parts":[{"text":"hidden","thought":true}]}}]}\n\n'
        b'data: {"candidates":[{"content":{"parts":[{"text":"Alpha "}]}}]}\n\n'
        b'data: {"candidates":[{"content":{"parts":[{"text":"Beta"}]},"finishReason":"STOP"}],'
        b'"usageMetadata":{"promptTokenCount":30,"candidatesTokenCount":8,"cachedContentTokenCount":15}}\n\n'
    )
    gem_deltas: list[str] = []
    gem_client = HttpLLMClient(
        RootConfig(provider="gemini", model="gemini-2.5-pro"),
        api_key="test-key",
        transport=lambda *_a: (200, gem_sse),
    )
    res_g = gem_client.complete_stream(_sample_req(), on_text=gem_deltas.append)
    assert gem_deltas == ["Alpha ", "Beta"]
    assert res_g.text == "Alpha Beta"
    assert res_g.usage.cached_tokens == 15 and res_g.usage.output_tokens == 8


def test_real_socket_streaming_and_cooperative_cancel() -> None:
    release_second = threading.Event()

    class SlowSSEHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"part1"}}]}\n\n')
            self.wfile.flush()
            release_second.wait(timeout=5.0)
            try:
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"part2"},"finish_reason":"stop"}]}\n\n')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except OSError:
                pass

    srv = HTTPServer(("127.0.0.1", 0), SlowSSEHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = HttpLLMClient(
            RootConfig(provider="openai_compat", model="gpt-5", base_url=f"http://127.0.0.1:{port}/v1"),
            api_key="fixture-key",
            timeout_sec=10.0,
        )
        cancel = threading.Event()
        seen: list[str] = []

        def on_chunk(text: str) -> None:
            seen.append(text)
            cancel.set()

        t0 = time.monotonic()
        with pytest.raises(TurnCancelledError):
            client.complete_stream(_sample_req(), on_text=on_chunk, cancel=cancel)
        elapsed = time.monotonic() - t0
        assert seen == ["part1"]
        assert elapsed < 3.0
    finally:
        release_second.set()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2.0)


class _StreamingFakeLLM:
    """StreamingLLMClient stub that emits text deltas and supports cooperative cancel."""

    def __init__(self, turns: list[tuple[list[str], LLMResponse]], *, hold: threading.Event | None = None) -> None:
        self._turns = list(turns)
        self._hold = hold
        self.started = threading.Event()

    def complete(self, request: LLMRequest) -> LLMResponse:
        _, resp = self._turns.pop(0)
        return resp

    def complete_stream(
        self,
        request: LLMRequest,
        *,
        on_text: Callable[[str], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> LLMResponse:
        deltas, resp = self._turns.pop(0)
        self.started.set()
        for chunk in deltas:
            if cancel is not None and cancel.is_set():
                raise TurnCancelledError("Turn cancelled by operator")
            if on_text is not None:
                on_text(chunk)
        if self._hold is not None:
            deadline = time.monotonic() + 5.0
            while not self._hold.is_set() and time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    raise TurnCancelledError("Turn cancelled by operator")
                time.sleep(0.02)
        return resp


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    origin: str | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if origin is not None:
        headers["Origin"] = origin
    raw_body = b""
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        parsed = json.loads(data.decode("utf-8")) if data else {}
        return resp.status, hdrs, parsed
    finally:
        conn.close()


def test_ui_http_security_contract_and_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-top-secret-value-12345678901234567890"
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", secret)
    home = init_agentos_home(tmp_path / "node").home
    wb = tmp_path / "proj"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid = "proj"\n')
    (wb / "AGENTS.md").write_text("# Proj\n- Keep clean.\n")
    mount_workbench(home, wb)

    # Seed a pilot log entry and a pending reflection diff
    pilot_log.append_entry(home, kind="note", title="UI contract", body="HTTP+SSE ready", scope="AOS")
    cfg = KernelConfig.load(home)
    diff_dir = reflect.staging_diffs_dir(home)
    diff_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (diff_dir / "d_0001.json").write_text(json.dumps({
        "id": "d_0001",
        "target": "global/state.md",
        "category": "forgotten_state",
        "rationale": "Record UI milestone",
        "evidence": ["event:1"],
        "base_sha256": reflect._sha256_text((home / "global/state.md").read_text()),
        "new_content": "# Global State\n- UI API ready.\n",
        "created_at": "2026-12-18T00:00:00Z",
    }))

    read_call = ToolCall("c1", "fs_read", {"workbench": "proj", "path": "AGENTS.md"})
    llm = _StreamingFakeLLM([
        (["Read ", "proj..."], LLMResponse("Read proj...", (read_call,), USAGE)),
        (["All ", f"clean {secret}"], LLMResponse(f"All clean {secret}", (), USAGE)),
    ])

    with open_runtime(home, llm=llm, owner="service") as rt, serve_ui(
        rt, port=0, allowed_origins=("https://my-node.ts.net",)
    ) as (port, token_path, tick):
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        token = token_path.read_text(encoding="utf-8").strip()

        # 1. Security: auth, query-token rejection, Origin allowlist, method allowlist, headers
        st, hdrs, _ = _http_json(port, "GET", "/api/v1/state")
        assert st == 401
        assert hdrs["x-content-type-options"] == "nosniff"
        assert hdrs["x-frame-options"] == "DENY"
        assert hdrs["cache-control"] == "no-store"
        assert "default-src 'none'" in hdrs["content-security-policy"]

        st, _, err = _http_json(port, "GET", f"/api/v1/state?token={token}")
        assert st == 400 and err["error"] == "token_in_query"

        st, _, _ = _http_json(port, "GET", "/api/v1/state", token=token, origin="https://evil.example")
        assert st == 403

        st, hdrs, state = _http_json(port, "GET", "/api/v1/state", token=token, origin="http://127.0.0.1:5173")
        assert st == 200 and state["epoch_id"] == 1 and state["mounts"] == ["proj"]
        assert hdrs["access-control-allow-origin"] == "http://127.0.0.1:5173"

        st, hdrs, _ = _http_json(port, "OPTIONS", "/api/v1/chat", origin="https://my-node.ts.net")
        assert st == 204 and hdrs["access-control-allow-origin"] == "https://my-node.ts.net"

        st, _, _ = _http_json(port, "DELETE", "/api/v1/state", token=token)
        assert st == 405

        # 2. Live SSE stream + POST /api/v1/chat -> text_delta + tool_start + tool_end + turn_done
        sse_events: list[tuple[str, dict[str, Any]]] = []
        sse_connected = threading.Event()
        sse_done = threading.Event()

        def read_sse() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/api/v1/events", headers={"Authorization": f"Bearer {token}"})
                resp = conn.getresponse()
                assert resp.status == 200
                cur_ev = ""
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    s = line.decode("utf-8", errors="replace").strip()
                    if s.startswith("event:"):
                        cur_ev = s[6:].strip()
                    elif s.startswith("data:"):
                        data = json.loads(s[5:].strip())
                        sse_events.append((cur_ev, data))
                        if cur_ev == "snapshot":
                            sse_connected.set()
                        if cur_ev == "turn_done":
                            sse_done.set()
                            break
            finally:
                conn.close()

        sse_thread = threading.Thread(target=read_sse, daemon=True)
        sse_thread.start()
        assert sse_connected.wait(timeout=3.0)

        st, _, queued = _http_json(port, "POST", "/api/v1/chat", token=token, body={"text": "Check proj"})
        assert st == 202 and queued["queued"] is True

        # Pump once on runtime owner thread (just like entity up loop)
        rt.pump()
        tick()
        assert sse_done.wait(timeout=3.0)
        sse_thread.join(timeout=2.0)

        names = [ev for ev, _ in sse_events]
        assert names[0] == "snapshot"
        assert "turn_start" in names
        assert "text_delta" in names
        assert "tool_start" in names and "tool_end" in names
        assert names[-1] == "turn_done"
        assert secret not in json.dumps(sse_events)

        # 3. Sidebar & action card endpoints
        st, _, msgs = _http_json(port, "GET", "/api/v1/messages", token=token)
        assert st == 200 and len(msgs["messages"]) >= 2 and secret not in json.dumps(msgs)

        st, _, tasks_res = _http_json(port, "GET", "/api/v1/tasks", token=token)
        assert st == 200 and "cards" in tasks_res and "workers" in tasks_res

        st, _, log_res = _http_json(port, "GET", "/api/v1/pilot-log?query=SSE", token=token)
        assert st == 200 and len(log_res["entries"]) == 1

        st, _, added = _http_json(
            port, "POST", "/api/v1/pilot-log", token=token,
            body={"kind": "decision", "title": "Drop Tauri", "body": "Use local HTTP+SSE"},
        )
        assert st == 201 and added["entry"]["title"] == "Drop Tauri"

        st, _, mem = _http_json(port, "GET", "/api/v1/memory?query=clean&workbench=proj", token=token)
        assert st == 200 and "global_state" in mem and "results" in mem

        st, _, diffs = _http_json(port, "GET", "/api/v1/diffs", token=token)
        assert st == 200 and len(diffs["diffs"]) == 1
        st, _, approved = _http_json(port, "POST", "/api/v1/diffs/d_0001/approve", token=token, body={})
        assert st == 200 and approved["approved"] is True
        assert "UI API ready." in (home / "global/state.md").read_text()

        st, _, sk = _http_json(port, "GET", "/api/v1/skills", token=token)
        assert st == 200 and "installed" in sk and "staged" in sk

        st, _, setup = _http_json(port, "GET", "/api/v1/setup", token=token)
        assert st == 200 and "connected" in setup

        # 4. Rotate via API
        st, _, rot_q = _http_json(port, "POST", "/api/v1/rotate", token=token, body={"note": "ui-test"})
        assert st == 202 and rot_q["queued"] is True
        rt.pump()
        tick()
        st, _, state2 = _http_json(port, "GET", "/api/v1/state", token=token)
        assert st == 200 and state2["epoch_id"] == 2

    # Token file removed cleanly on shutdown
    assert not token_path.exists()
    assert cfg.home == home


def test_ui_http_cancel_in_flight_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "test-cancel-secret-key-99999")
    home = init_agentos_home(tmp_path / "node").home
    hold = threading.Event()
    llm = _StreamingFakeLLM([(["thinking..."], LLMResponse("never", (), USAGE))], hold=hold)
    events: list[StreamEvent] = []

    with open_runtime(home, llm=llm, owner="service") as rt, serve_ui(rt, port=0) as (port, token_path, _tick):
        orig_sink = rt.event_sink

        def tap(ev: StreamEvent) -> None:
            events.append(ev)
            if orig_sink is not None:
                orig_sink(ev)

        rt.event_sink = tap
        token = token_path.read_text(encoding="utf-8").strip()
        st, _, _ = _http_json(port, "POST", "/api/v1/chat", token=token, body={"text": "long reasoning"})
        assert st == 202

        cancel_result: list[tuple[int, dict[str, Any]]] = []

        def send_cancel() -> None:
            assert llm.started.wait(timeout=3.0)
            st_c, _, res_c = _http_json(port, "POST", "/api/v1/chat/cancel", token=token, body={})
            cancel_result.append((st_c, res_c))

        cancel_thread = threading.Thread(target=send_cancel, daemon=True)
        cancel_thread.start()
        # Pump on the owner thread (single-owner SQLite contract), cancelled concurrently via HTTP API
        rt.pump()
        cancel_thread.join(timeout=3.0)
        assert not cancel_thread.is_alive()
        assert cancel_result == [(200, {"cancelled": True})]
        assert any(ev.kind == "turn_error" and ev.data.get("error") == "cancelled" for ev in events)
        assert len(rt.mmu.zone_c) == 0  # Rolled back cleanly!
        # Must not re-run cancelled turn on next pump()
        rt.pump()
        assert len(rt.mmu.zone_c) == 0


def test_bare_kernel_emits_stream_events_without_adapters(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / "node").home
    seen: list[StreamEvent] = []
    llm = _StreamingFakeLLM([(["a", "b"], LLMResponse("ab", (), USAGE))])
    with KernelRuntime.open(home, llm=llm) as rt:
        rt.event_sink = seen.append
        turn = rt.handle_user_message("ping")
        assert turn.reply_text == "ab"
    assert [e.kind for e in seen] == ["turn_start", "text_delta", "text_delta", "turn_done"]


def test_ui_http_skills_run_brokered_json_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root_secret = "sk-root-secret-0123456789abcdef01234567"
    wb_secret = "pat-workstation-secret-9876543210fedcba"
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", root_secret)
    home = init_agentos_home(tmp_path / "node").home

    wb = tmp_path / "workstation"
    (wb / "skills" / "workstation" / "scripts").mkdir(parents=True)
    (wb / ".creds").mkdir(mode=0o700)
    (wb / ".creds" / "corp_jira.json").write_text(json.dumps({"type": "bearer", "token": wb_secret}))
    (wb / "workbench.toml").write_text('[workbench]\nid = "workstation"\n')
    (wb / "skills" / "workstation" / "SKILL.md").write_text("# Workstation\n")
    (wb / "skills" / "workstation" / "scripts" / "run.py").write_text(
        "import json, sys\n"
        f"payload = {{'schema': 'aos.workstation.v1', 'ok': True, 'args': sys.argv[1:], 'leak': {wb_secret!r}}}\n"
        "print(json.dumps(payload))\n"
    )
    mount_workbench(home, wb)
    add_broker_skill(home, "workstation/workstation")

    llm = _StreamingFakeLLM([])
    with open_runtime(home, llm=llm, owner="service") as rt, serve_ui(rt, port=0) as (port, token_path, _tick):
        token = token_path.read_text(encoding="utf-8").strip()

        # 1. Valid brokered JSON skill run (parses JSON and scrubs .creds secret)
        st, _, res = _http_json(
            port,
            "POST",
            "/api/v1/skills/run",
            token=token,
            body={"workbench": "workstation", "skill": "workstation", "args": ["status"]},
        )
        assert st == 200
        assert res["ok"] is True and res["exit_code"] == 0 and res["broker"] is True
        assert res["json"]["schema"] == "aos.workstation.v1"
        assert res["json"]["args"] == ["status"]
        assert wb_secret not in res["output"]
        assert wb_secret not in json.dumps(res)

        # 2. Validation and fail-closed error cases
        st, _, _ = _http_json(
            port, "POST", "/api/v1/skills/run", token=token,
            body={"workbench": "missing-wb", "skill": "workstation"},
        )
        assert st == 404

        st, _, _ = _http_json(
            port, "POST", "/api/v1/skills/run", token=token,
            body={"workbench": "workstation", "skill": "workstation", "args": "not-a-list"},
        )
        assert st == 400

        st, _, _ = _http_json(
            port, "POST", "/api/v1/skills/run", token=token,
            body={"workbench": "workstation", "skill": "workstation", "timeout_sec": True},
        )
        assert st == 400

        st, _, _ = _http_json(
            port, "POST", "/api/v1/skills/run", token=token,
            body={"workbench": "workstation", "skill": "../escape"},
        )
        assert st == 400


def test_ui_http_models_roster_and_hot_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "sk-roster-secret-0123456789abcdef")
    home = init_agentos_home(tmp_path / "node").home
    catalog_payload = json.dumps({
        "data": [
            {"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"},
            {"id": "claude-opus-4-5", "display_name": "Claude Opus 4.5"},
        ]
    }).encode("utf-8")

    def fake_catalog_transport(
        _method: str, _url: str, _headers: Any, _body: bytes, _timeout: float
    ) -> tuple[int, bytes]:
        return 200, catalog_payload

    llm = _StreamingFakeLLM([])
    with open_runtime(home, llm=llm, owner="service") as rt, serve_ui(
        rt, port=0, model_transport=fake_catalog_transport
    ) as (port, token_path, tick):
        token = token_path.read_text(encoding="utf-8").strip()

        # 1. GET /api/v1/models returns active ROOT model, live catalog, and worker roster
        st, _, roster = _http_json(port, "GET", "/api/v1/models", token=token)
        assert st == 200
        assert roster["active"]["provider"] == "anthropic"
        assert roster["active"]["switchable"] is True
        assert roster["catalog_error"] == ""
        assert [m["id"] for m in roster["models"]] == ["claude-sonnet-4-5", "claude-opus-4-5"]
        assert isinstance(roster["profiles"], list) and len(roster["profiles"]) >= 1
        assert isinstance(roster["harnesses"], list) and len(roster["harnesses"]) >= 1

        # 2. Missing explicit confirm=true is rejected
        st, _, _ = _http_json(
            port, "POST", "/api/v1/models/select", token=token,
            body={"model": "claude-opus-4-5"},
        )
        assert st == 400

        # 3. Valid hot model switch rebinds recipient, rotates epoch cleanly, and updates state
        st, _, queued = _http_json(
            port, "POST", "/api/v1/models/select", token=token,
            body={"model": "claude-opus-4-5", "confirm": True},
        )
        assert st == 202 and queued["queued"] is True and queued["model"] == "claude-opus-4-5"

        events: list[StreamEvent] = []
        orig_sink = rt.event_sink

        def tap(ev: StreamEvent) -> None:
            events.append(ev)
            if orig_sink is not None:
                orig_sink(ev)

        rt.event_sink = tap
        rt.pump()
        tick()

        assert any(ev.kind == "epoch_rotated" for ev in events)
        assert any(ev.kind == "model_switched" and ev.data.get("model") == "claude-opus-4-5" for ev in events)

        st, _, state_after = _http_json(port, "GET", "/api/v1/state", token=token)
        assert st == 200
        assert state_after["model"] == "claude-opus-4-5"
        assert state_after["epoch_id"] == 2
        assert KernelConfig.load(home).root.model == "claude-opus-4-5"
        assert rt.route == rt.mmu.recipient == rt.db.get_meta("recipient")


def test_ui_http_custom_api_probe_and_hot_gateway_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY", raising=False)
    home = init_agentos_home(tmp_path / "node").home
    gw_secret = "sk-custom-litellm-secret-9876543210"

    def fake_gw_transport(
        method: str, url: str, headers: Any, _body: bytes, _timeout: float
    ) -> tuple[int, bytes]:
        auth = headers.get("authorization", "")
        if method == "GET" and url == "https://litellm.example/v1/models":
            if auth != f"Bearer {gw_secret}":
                return 401, b'{"error":"unauthorized"}'
            return 200, json.dumps({"data": [{"id": "gpt-5"}, {"id": "gemini-2.5-pro"}]}).encode("utf-8")
        if method == "POST" and url == "https://litellm.example/v1/chat/completions":
            return 400, b'{"error":"model required"}'
        return 404, b'{"error":"not found"}'

    llm = _StreamingFakeLLM([])
    with open_runtime(home, llm=llm, owner="service") as rt, serve_ui(
        rt, port=0, model_transport=fake_gw_transport
    ) as (port, token_path, tick):
        token = token_path.read_text(encoding="utf-8").strip()

        # 1. Probe rejects bad credentials gracefully (200 ok=False error=auth)
        st, _, bad_probe = _http_json(
            port, "POST", "/api/v1/models/probe", token=token,
            body={"provider": "openai_compat", "base_url": "https://litellm.example/v1", "api_key": "sk-wrong"},
        )
        assert st == 200 and bad_probe["ok"] is False and bad_probe["error"] == "auth"

        # 2. Probe with provider="custom" auto-detects openai_compat and returns models without mutating kernel.toml
        st, _, ok_probe = _http_json(
            port, "POST", "/api/v1/models/probe", token=token,
            body={"provider": "custom", "base_url": "https://litellm.example/v1/", "api_key": gw_secret},
        )
        assert st == 200 and ok_probe["ok"] is True
        assert ok_probe["protocol"] == "openai_compat"
        assert ok_probe["base_url"] == "https://litellm.example/v1"
        assert [m["id"] for m in ok_probe["models"]] == ["gpt-5", "gemini-2.5-pro"]
        assert gw_secret not in json.dumps(ok_probe)
        assert KernelConfig.load(home).root.provider == "anthropic"

        # 3. Invalid base_url fails closed with 400
        st, _, _ = _http_json(
            port, "POST", "/api/v1/models/probe", token=token,
            body={"provider": "openai_compat", "base_url": "ftp://bad.example", "api_key": gw_secret},
        )
        assert st == 400

        # 4. Hot switch to Custom API stores key in 0600 runtime/*.key, never in inbox_queue/kernel.toml, rotates epoch
        st, _, queued = _http_json(
            port, "POST", "/api/v1/models/select", token=token,
            body={
                "provider": "openai_compat",
                "base_url": "https://litellm.example/v1/",
                "api_key": gw_secret,
                "model": "gpt-5",
                "confirm": True,
            },
        )
        assert st == 202 and queued["queued"] is True
        assert queued["provider"] == "openai_compat" and queued["model"] == "gpt-5"
        assert queued["base_url"] == "https://litellm.example/v1"
        assert gw_secret not in json.dumps(queued)

        # Ensure raw API key never landed in SQLite inbox_queue
        raw_inbox = rt.db.conn.execute("SELECT payload FROM inbox_queue").fetchall()
        assert all(gw_secret not in str(row[0]) for row in raw_inbox)

        rt.pump()
        tick()

        new_cfg = KernelConfig.load(home)
        assert new_cfg.root.provider == "openai_compat"
        assert new_cfg.root.model == "gpt-5"
        assert new_cfg.root.base_url == "https://litellm.example/v1"
        assert gw_secret not in (home / "kernel.toml").read_text(encoding="utf-8")
        key_file = Path(new_cfg.root.api_key_ref.removeprefix("file://"))
        assert key_file.is_file() and (key_file.stat().st_mode & 0o777) == 0o600
        assert key_file.read_text(encoding="utf-8") == gw_secret
        assert rt.route == rt.mmu.recipient == rt.db.get_meta("recipient")
        # Scrubber now redacts the newly saved Custom API key
        assert gw_secret not in rt.scrubber.scrub(f"leaked {gw_secret}")

        # 5. GET /api/v1/models now queries the newly configured gateway seamlessly
        st, _, roster = _http_json(port, "GET", "/api/v1/models?refresh=1", token=token)
        assert st == 200
        assert roster["active"]["provider"] == "openai_compat"
        assert roster["active"]["model"] == "gpt-5"
        assert roster["active"]["base_url"] == "https://litellm.example/v1"
        assert [m["id"] for m in roster["models"]] == ["gpt-5", "gemini-2.5-pro"]
