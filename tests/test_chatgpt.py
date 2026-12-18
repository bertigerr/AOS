"""Local ChatGPT plan protocol checks. No account, external request or real key required."""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import stat
import subprocess
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from entity.config import KernelConfig, atomic_write_text, init_agentos_home
from entity.daemon import ContextDenied, KernelRuntime
from entity.model import LLMError, LLMRequest
from entity_adapters import cli
from entity_adapters import http as plan
from entity_adapters.cli import main
from entity_adapters.http import HttpLLMClient
from entity_adapters.operator import diagnose


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def event(kind: str, **fields: Any) -> bytes:
    return f"event: {kind}\r\ndata: {json.dumps(dict(type=kind, **fields))}\r\n\r\n".encode()


def completed(*items: dict[str, Any]) -> bytes:
    usage = {"input_tokens": 60, "input_tokens_details": {"cached_tokens": 30}, "output_tokens": 7}
    return event("response.completed", response=dict(output=items, status="completed", usage=usage))


def test_loopback_state_pkce_and_code_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    launch: Queue[str] = Queue()
    monkeypatch.setattr(cli, "print", lambda text, **kw: launch.put(text), raising=False)
    with ThreadPoolExecutor() as pool:
        auth = pool.submit(cli._authorize, "urn:uuid:demo", {})
        target = urlsplit(launch.get(timeout=5).split()[-1])
        assert target.hostname == "127.0.0.1"
        conn = http.client.HTTPConnection(target.netloc, timeout=5)
        conn.request("GET", target.path)
        with conn.getresponse() as result:
            assert result.status == 302
            url = urlsplit(str(result.getheader("Location")))
            args = parse_qs(url.query)
            assert url.hostname == "auth.openai.com" and args["client_id"] == ["dynamic_agent_client"]
            assert args["agent_name_hint"] == ["AgentOS"] and args["code_challenge_method"] == ["S256"]
        callback = urlsplit(args["redirect_uri"][0])
        assert callback.netloc == target.netloc and callback.path == "/auth/callback"
        for state, expected in [("wrong", 400), (args["state"][0], 200)]:
            conn.request("GET", callback.path + "?" + urlencode(dict(state=state, client_id="issued", code="ok")))
            with conn.getresponse() as result:
                assert result.status == expected
        conn.close()
        client, nonce, grant = auth.result(timeout=5)
        assert client == "issued" and nonce == args["nonce"][0] and grant["code"] == "ok"
        assert grant["redirect_uri"] == callback.geturl()
        assert b64(hashlib.sha256(grant["code_verifier"].encode()).digest()) == args["code_challenge"][0]


class Provider:
    def __init__(self, path: Path) -> None:
        self.key = path / "issuer.pem"
        self.exe = plan.openssl()
        subprocess.run([self.exe, "genrsa", "-out", str(self.key), "2048"], check=True, capture_output=True)
        result = subprocess.check_output([self.exe, "rsa", "-in", str(self.key), "-modulus", "-noout"])
        self.modulus = b64(bytes.fromhex(result.decode().split("=")[1]))
        self.claims: dict[str, Any] = dict(iss=plan.ISSUER, sub="operator", nonce="attempt", aud="issued",
                                           exp=int(time.time()) + 600)
        self.scope = f"openid offline_access resource.invoke {plan.DIRECT}"
        self.calls: list[dict[str, Any]] = []
        self.responses: list[tuple[int, bytes]] = []
        self.refreshes = 0
        self.bad_signature = False
        self.revoked = False

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes,
                 timeout: float) -> tuple[int, bytes]:
        if url == plan.ISSUER + "/.well-known/jwks.json":
            key = dict(kid="test", kty="RSA", alg="RS256", n=self.modulus, e="AQAB")
            return 200, json.dumps({"keys": [key]}).encode()
        if url == plan.TOKEN:
            grant = parse_qs(body.decode())
            assert method == "POST" and grant["client_id"] == [self.claims["aud"]]
            assert grant["resource"] == [plan.RESOURCE]
            if grant["grant_type"] == ["refresh_token"]:
                self.refreshes += 1
                assert grant["refresh_token"] == ["renew-session-0"] and "scope" not in grant
            head = b64(json.dumps(dict(kid="test", alg="RS256")).encode())
            msg = head + "." + b64(json.dumps(self.claims).encode())
            sig = subprocess.check_output([self.exe, "dgst", "-sha256", "-sign", str(self.key)], input=msg.encode())
            result = {"token_type": "Bearer", "expires_in": 3600, "scope": self.scope,
                      "access_token": f"access-session-{self.refreshes}",
                      "refresh_token": f"renew-session-{self.refreshes}",
                      "id_token": msg + "." + b64(b"invalid" if self.bad_signature else sig)}
            return 200, json.dumps(result).encode()
        if url == plan.ISSUER + "/api/accounts/oauth/revoke":
            self.revoked = True
            return 200, b""
        assert headers["Authorization"] == f"Bearer access-session-{self.refreshes}"
        if url == plan.RESOURCE + "/models":
            assert method == "GET"
            return 200, b'{"models":[{"slug":"gpt-6.3-astra","display_name":"Demo","visibility":"list"}]}'
        assert method == "POST" and url == plan.RESOURCE + "/responses"
        payload = json.loads(body)
        assert headers.get("session-id") == headers.get("x-client-request-id") == payload.get("prompt_cache_key")
        self.calls.append(payload)
        return self.responses.pop(0)


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Provider]:
    home = init_agentos_home(tmp_path / "node").home
    fake = Provider(tmp_path)
    monkeypatch.setenv("AGENTOS_ROOT_API_KEY", "paid-key-must-never-be-used")
    monkeypatch.setattr("entity_adapters.http.stdlib_http_transport", fake)
    monkeypatch.setattr(cli, "_authorize", lambda host, old: (fake.claims["aud"], "attempt",
                                                             {"grant_type": "authorization_code"}))
    return home, fake


def login(home: Path, *args: str) -> Path:
    assert main(["chatgpt", "login", "--model", "gpt-6.3-astra", "--home", str(home), *args]) == 0
    session = KernelConfig.load(home).root.chatgpt_session
    assert session is not None
    return session


def test_interactive_plan_setup_and_resume(setup: tuple[Path, Provider], monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    home, fake = setup
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.delenv("AGENTOS_ROOT_API_KEY")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    # Empty Enter picks model 1 (default) from the ChatGPT catalog.
    answers = iter(["1", "", "/quit", "/quit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "Connected with ChatGPT plan: gpt-6.3-astra" in out
    assert "No inference requested" not in out
    assert KernelConfig.load(home).root.chatgpt_session is not None
    assert main([]) == 0
    assert not fake.calls


def test_plan_first_chat_and_tool_round_trip(setup: tuple[Path, Provider], capsys: pytest.CaptureFixture[str]) -> None:
    home, fake = setup
    path = login(home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (home / "runtime/active_epoch.json").exists() and not fake.calls
    report = diagnose(str(home))
    assert not report["blockers"] and not report["api_key_present"] and report["context"] == "first start"
    fake.responses = [(200, completed(dict(type="reasoning", encrypted_content="opaque-item"),
                                      dict(type="function_call", namespace="agentos", call_id="c", name="fs_list",
                                           arguments="{}"))),
                      (200, completed(dict(type="message", content=[dict(type="output_text", text="ready")])))]
    cfg = KernelConfig.load(home)
    with KernelRuntime.open(home, llm=HttpLLMClient(cfg.root, transport=fake), verbose=True) as rt:
        turn = rt.handle_user_message("test")
        assert turn.reply_text == "ready" and turn.tool_calls_executed == 1
        assert main(["chatgpt", "logout", "--home", str(home)]) == 1 and not fake.revoked
        with pytest.raises(ContextDenied, match="ROOT only"):
            rt.complete(LLMRequest("", "", ()), "task_0001")
    first, second = fake.calls
    assert first["stream"] and not first["store"] and "max_output_tokens" not in first
    assert "instructions" not in first and "instructions" not in second
    developer, history, user = first["input"]
    assert developer["role"] == "developer" and history["role"] == user["role"] == "user"
    prefix = developer["content"]
    assert isinstance(prefix, str) and "<soul>" in prefix and "<epoch_snapshot" in prefix
    assert "recent_ui_log_tail" not in prefix and "Historical records" in history["content"][0]["text"]
    assert user["content"][0]["type"] == "input_text" and user["content"][0]["text"].startswith("test\n")
    assert "prompt_cache_breakpoint" not in json.dumps(first)
    assert first["prompt_cache_key"] == second["prompt_cache_key"] and len(first["prompt_cache_key"]) == 36
    assert second["input"][-2]["status"] == "completed"
    assert second["input"][:3] == first["input"] and first["tools"] == second["tools"]
    assert "prompt_cache_options" not in first and "prompt_cache_retention" not in first
    assert first["tools"][0]["type"] == "namespace" and first["tools"][0]["name"] == "agentos"
    assert second["input"][-3]["encrypted_content"] == "opaque-item"
    assert second["input"][-1]["type"] == "function_call_output" and second["input"][-1]["call_id"] == "c"
    logs = (home / "logs/verbose.jsonl").read_text()
    visible = logs + (home / "kernel.toml").read_text() + capsys.readouterr().out + json.dumps(report)
    assert not any(value in visible for value in ("access-session-", "renew-session-", "opaque-item", "paid-key-"))


def test_plan_counters_survive_restart_without_changing_the_prefix(setup: tuple[Path, Provider]) -> None:
    home, fake = setup
    login(home)
    client = HttpLLMClient(KernelConfig.load(home).root, transport=fake)
    message = dict(type="message", content=[dict(type="output_text", text="ok")])
    previous_footer = ""
    cases: list[tuple[dict[str, Any], int | None, int | None, int | None, int | None]] = [
        ({}, None, None, None, None),
        ({"input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 2048},
          "output_tokens_details": {"reasoning_tokens": 0}}, 0, 0, 0, 2048),
        ({"input_tokens_details": {"cached_tokens": 1024, "cache_write_tokens": 0},
          "output_tokens_details": {"reasoning_tokens": 6}}, 1024, 50, 6, 0),
        ({"input_tokens_details": {"cached_tokens": None, "cache_write_tokens": None}}, None, None, None, None),
        ({"input_tokens_details": None}, None, None, None, None),
    ]
    for i, (details, cached, pct, reasoning, written) in enumerate(cases):
        usage = {"input_tokens": 2048, "output_tokens": 10, **details}
        response = dict(output=[message], status="completed", usage=usage)
        fake.responses.append((200, event("response.completed", response=response)))
        with KernelRuntime.open(home, llm=client, verbose=True) as rt:
            footer = rt.mmu.format_telemetry_footer()
            if i:
                assert footer == previous_footer
            turn = rt.handle_user_message("test")
            assert turn.epoch_id == 1 and turn.kv_hit_pct == pct
            call = fake.calls[-1]
            assert call["input"][-1]["content"][0]["text"].endswith(footer)
            assert call["prompt_cache_key"] == fake.calls[0]["prompt_cache_key"]
            assert "provider=chatgpt | model=gpt-6.3-astra | auth=chatgpt_plan | effort=provider_default" in footer
            assert "reasoning" not in call and "instructions" not in call and call["tools"] == fake.calls[0]["tools"]
            if i:
                assert call["input"][:-2] == fake.calls[-2]["input"]
                reply = call["input"][-2]
                assert reply["role"] == "assistant" and reply["status"] == "completed"
                assert reply["content"] == [{"type": "output_text", "text": "ok", "annotations": []}]
            previous_footer = rt.mmu.format_telemetry_footer()
            assert ("kv_hit=N/A" if pct is None else f"kv_hit={pct}%") in previous_footer
            if reasoning is None:
                assert "reasoning_tokens=" not in previous_footer
            else:
                assert f"reasoning_tokens={reasoning}" in previous_footer
            receipt = rt.db.conn.execute("SELECT units,cached FROM charges ORDER BY op DESC LIMIT 1").fetchone()
            assert tuple(receipt) == (2058, cached)
        rows = [json.loads(line) for line in (home / "logs/verbose.jsonl").read_text().splitlines()[-2:]]
        stats = rows[0]["response"]["usage"]
        assert stats["reported"] and stats["reasoning_tokens"] == reasoning
        assert stats["cache_write_tokens"] == written and stats["input_tokens"] == 2048
        assert stats["cached_tokens"] == cached and stats["kv_hit_pct"] == rows[1]["turn"]["kv_hit_pct"] == pct


@pytest.mark.parametrize("legacy", [1, 2])
def test_plan_existing_epoch_keeps_wire_layout_until_rotation(setup: tuple[Path, Provider], legacy: int) -> None:
    home, fake = setup
    login(home)
    client = HttpLLMClient(KernelConfig.load(home).root, transport=fake)
    with KernelRuntime.open(home, llm=client) as rt:
        rt.mmu.append_user_turn("old turn")
    snapshot = home / "runtime/active_epoch.json"
    old = json.loads(snapshot.read_text())
    del old["cache_session_id"]
    if legacy == 1:
        del old["prefix_version"]
    else:
        old["prefix_version"] = 2
    snapshot.write_text(json.dumps(old))
    fake.responses = [(200, completed(dict(type="message", content=[dict(type="output_text", text="ok")])))] * 3
    for _ in range(2):
        with KernelRuntime.open(home, llm=client) as rt:
            rt.handle_user_message("historical user text")
            call = fake.calls[-1]
            assert "prompt_cache_key" not in call
            prefix = old["zone_a"] + "\n\n" + old["zone_b"].split("\n\n<recent_ui_log_tail>")[0]
            if legacy == 1:
                assert call["instructions"] == prefix and call["input"][0]["role"] == "user"
            else:
                assert "instructions" not in call and call["input"][0]["role"] == "developer"
                assert call["input"][0]["content"] == [dict(type="input_text", text=prefix,
                                                           prompt_cache_breakpoint={"mode": "explicit"})]
            assert isinstance(call["input"][-1]["content"], str)
    with KernelRuntime.open(home, llm=client) as rt:
        rt.mmu.rotate_epoch("next snapshot")
        rt.handle_user_message("new turn")
        rt.mmu.rotate_epoch("another snapshot")
        next_key = rt.mmu.build_request(()).cache_session_id
    fresh = fake.calls[-1]
    assert next_key and fresh["prompt_cache_key"] != next_key and fresh["prompt_cache_key"]
    assert "instructions" not in fresh and fresh["input"][0]["role"] == "developer"
    assert "historical user text" not in str(fresh["input"][0])
    assert fresh["input"][1]["role"] == "user" and "historical user text" in fresh["input"][1]["content"][0]["text"]
    other = plan._plan_payload(LLMRequest("A", "B", ()), "unknown-model")
    assert other["input"] == [dict(role="developer", content="A\n\nB")]
    assert "prompt_cache_key" not in other


def test_missing_usage_and_small_nonzero_hits_are_not_cache_misses() -> None:
    usage = plan._plan_response({"output": [], "usage": None}, 200_000).usage
    assert not usage.reported and usage.cached_tokens is usage.kv_hit_pct is usage.reasoning_tokens is None
    partial = {"input_tokens_details": {"cached_tokens": 1}, "output_tokens": 3}
    stats = plan._plan_response({"output": [], "usage": partial}, 200_000).usage
    assert not stats.reported and stats.kv_hit_pct is None and stats.cached_tokens is None
    stats = plan._plan_response({"output": [], "usage": {**partial, "input_tokens": 2048}}, 200_000).usage
    assert stats.kv_hit_pct is not None and 0 < stats.kv_hit_pct < 0.1


@pytest.mark.parametrize("fault", ["nonce", "iss", "expired", "signature", "scope"])
def test_bad_grant_never_activates_or_calls_model(setup: tuple[Path, Provider], fault: str) -> None:
    home, fake = setup
    original = (home / "kernel.toml").read_bytes()
    if fault == "signature":
        fake.bad_signature = True
    elif fault == "expired":
        fake.claims["exp"] = 1
    elif fault == "scope":
        fake.scope = "openid"
    else:
        fake.claims[fault] = "wrong"
    assert main(["chatgpt", "login", "--model", "gpt-6.3-astra", "--home", str(home)]) == 1
    assert not fake.calls and (home / "kernel.toml").read_bytes() == original
    assert not (home / "runtime/active_epoch.json").exists()


def test_refresh_then_signout_and_account_change(setup: tuple[Path, Provider], monkeypatch: pytest.MonkeyPatch) -> None:
    home, fake = setup
    path = login(home)
    cfg = KernelConfig.load(home)
    with KernelRuntime.open(home) as rt:
        before = rt.route
    session = plan.check_session(path)
    session["expires_at"] = 0
    atomic_write_text(path, json.dumps(session))
    with ThreadPoolExecutor() as pool:
        assert list(pool.map(lambda _: plan.bearer(path, fake), range(2))) == ["access-session-1"] * 2
    assert fake.refreshes == 1 and plan.check_session(path)["refresh_token"] == "renew-session-1"
    assert cfg.recipient() == before and not diagnose(str(home))["blockers"]
    assert main(["chatgpt", "logout", "--home", str(home)]) == 0
    assert fake.revoked and "token" not in path.read_text() and diagnose(str(home))["blockers"]
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert main(["chat", "--home", str(home), "hello"]) == 1
    fake.claims.update(aud="different", sub="other")
    assert login(home, "--account", "new") != path
    assert diagnose(str(home))["context"] == "held"
    with KernelRuntime.open(home) as rt, pytest.raises(ContextDenied):
        rt.check_recipient()
    assert not fake.calls


def test_manually_configured_gateway_cannot_receive_plan_credentials(setup: tuple[Path, Provider]) -> None:
    home, fake = setup
    login(home)
    config = home / "kernel.toml"
    original = config.read_text()
    for key, value in [("base_url", "https://example.invalid"), ("api_key_ref", "env://AGENTOS_ROOT_API_KEY")]:
        config.write_text(original.replace(f'{key} = ""', f'{key} = "{value}"'))
        with pytest.raises(ValueError, match="fixed endpoint"):
            KernelConfig.load(home)
    assert not fake.calls


def test_rejected_refresh_clears_only_session_and_never_uses_api_key(setup: tuple[Path, Provider]) -> None:
    home, _ = setup
    path = login(home)
    session = plan.check_session(path)
    session["expires_at"] = 0
    atomic_write_text(path, json.dumps(session))
    cfg = KernelConfig.load(home)
    urls = []

    def reject(method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
        urls.append(url)
        return 400, b'{"error":"invalid_grant"}'

    with pytest.raises(LLMError, match="chatgpt login"):
        HttpLLMClient(cfg.root, transport=reject).complete(LLMRequest("", "", ()))
    assert urls == [plan.TOKEN]
    assert set(json.loads(path.read_text())) == {"client_id", "subject"}
    assert KernelConfig.load(home).recipient() == cfg.recipient()


@pytest.mark.parametrize("reply", [
    (429, b'{"error":{"message":"never echo"}}'),
    (200, event("response.failed", response={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})),
    (200, event("response.output_item.done", item={"type": "function_call", "name": "fs_list"})),
    (200, completed(dict(type="function_call", call_id="one", name="fs_list", arguments="broken"))),
])
def test_no_partial_calls_or_billing_fallback(setup: tuple[Path, Provider], reply: tuple[int, bytes]) -> None:
    home, fake = setup
    login(home)
    cfg = KernelConfig.load(home)
    fake.responses = [reply]
    with KernelRuntime.open(home, llm=HttpLLMClient(cfg.root, transport=fake)) as rt:
        with pytest.raises(LLMError) as error:
            rt.handle_user_message("test")
        assert "never echo" not in str(error.value)
        assert rt.db.conn.execute("SELECT count(*) FROM operations WHERE permission=?", ("syscall",)).fetchone()[0] == 0
    assert len(fake.calls) == 1
