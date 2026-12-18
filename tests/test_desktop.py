import json
import threading
from io import StringIO
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from entity.config import KernelConfig, init_agentos_home
from entity.daemon import KernelRuntime
from entity.model import LLMResponse
from entity_adapters.desktop import _mirror_to_telegram, dispatch, serve
from entity_adapters.runtime import open_runtime
from entity_adapters.telegram import TelegramError, TelegramPoller


def test_desktop_history_telemetry_turn_and_rotate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('ESQUADRA_SKIP_NET_PROBE', '1')
    home = init_agentos_home(tmp_path / 'home').home
    model = _ScriptedLLM([LLMResponse('hello', (), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        rt.db.append_ui_log(sender='user', channel='telegram:332432688', epoch_id=1, content='from tg')
        for text in ('  ', 'я' * 32769):
            assert dispatch(rt, {'op': 'send', 'text': text}) == {'error': 'invalid'}
        snap = dispatch(rt, {'op': 'history'})
        msgs = snap['messages']
        assert isinstance(msgs, list)
        assert [m['text'] for m in msgs] == ['from tg']
        assert msgs[0]['channel'] == 'telegram'
        assert '332432688' not in json.dumps(snap)
        telemetry = snap['telemetry']
        assert isinstance(telemetry, dict)
        assert telemetry['connection'] == 'local'
        assert telemetry['epoch_id'] == 1
        assert telemetry['workers'] == []
        assert telemetry['telemetry_log'] == 'logs/desktop-telemetry.jsonl'
        assert isinstance(telemetry['resources'], dict)
        assert telemetry['resources']['cores'] >= 1
        assert isinstance(telemetry['llm_link'], dict)
        assert telemetry['llm_link']['endpoint'] == 'api.anthropic.com'
        assert not model.requests

        probed = dispatch(rt, {'op': 'probe_llm'})
        assert isinstance(probed['telemetry'], dict)

        sent = dispatch(rt, {'op': 'send', 'text': 'Привет\nEntity'})
        assert sent['reply'] == 'hello'
        assert isinstance(sent['telemetry'], dict)

        rotated = dispatch(rt, {'op': 'rotate'})
        assert rotated['telemetry']['epoch_id'] == 2  # type: ignore[index]

    with KernelRuntime.open(home, llm=model) as rt:
        snap2 = dispatch(rt, {'op': 'history'})
        msgs2 = snap2['messages']
        assert isinstance(msgs2, list)
        assert [(m['role'], m['text'], m['channel']) for m in msgs2] == [
            ('user', 'from tg', 'telegram'),
            ('user', 'Привет\nEntity', 'cli'),
            ('assistant', 'hello', 'cli'),
        ]
    assert len(model.requests) == 1


def test_desktop_pipe_single_owner_and_service_attach(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    monkeypatch.setenv('AGENTOS_HOME', str(home))
    monkeypatch.setenv('AGENTOS_ROOT_API_KEY', 'test')
    monkeypatch.setenv('ESQUADRA_SKIP_NET_PROBE', '1')

    # Non-service owner still blocks with 'busy'
    output = StringIO()
    with open_runtime(home, owner='cli:chat'):
        serve(StringIO('{"op":"history"}\n'), output)
    assert json.loads(output.getvalue()) == {'error': 'busy'}

    # Running background service allows transparent desktop attach (history + send + rotate)
    model = _ScriptedLLM([LLMResponse('via service', (), USAGE)])
    ready = threading.Event()
    stop = threading.Event()
    svc_err: list[Exception] = []

    def run_service_thread() -> None:
        try:
            with KernelRuntime.open(home, llm=model, owner='service') as service_rt:
                ready.set()
                while not stop.is_set():
                    service_rt.pump()
                    stop.wait(0.02)
        except Exception as exc:
            svc_err.append(exc)
            ready.set()

    worker = threading.Thread(target=run_service_thread, daemon=True)
    worker.start()
    assert ready.wait(timeout=5)
    assert not svc_err
    try:
        svc_out = StringIO()
        serve(
            StringIO('{"op":"history"}\n{"op":"send","text":"hi service"}\n{"op":"rotate"}\n'),
            svc_out,
        )
    finally:
        stop.set()
        worker.join(timeout=5)
    assert not svc_err

    hist, sent, rot = map(json.loads, svc_out.getvalue().splitlines())
    assert hist['telemetry']['connection'] == 'service'
    assert sent['reply'] == 'via service'
    assert sent['telemetry']['connection'] == 'service'
    assert rot['telemetry']['epoch_id'] == 2
    assert 'auth_token' not in json.dumps(hist)

    # Stale service lock file left by a dead process must not fool service detection
    (home / 'runtime').mkdir(parents=True, exist_ok=True)
    (home / 'runtime' / 'kernel.lock').write_text('{"pid": 999999, "owner": "service"}\n', encoding='utf-8')
    output = StringIO()
    serve(
        StringIO(
            '{"op":"history"}\n'
            '{"op":"telemetry","event":{"kind":"perf","fps":165,"ipc_ms":7,"cam_x":-0.5,"renderer":"webview2","secret":"DROP_ME"}}\n'
            '{"op":"unknown"}\n'
        ),
        output,
    )
    history, tel_ack, error = map(json.loads, output.getvalue().splitlines())
    assert history['telemetry']['connection'] == 'local'
    assert tel_ack == {'ok': True}
    assert error == {'error': 'invalid'}

    # Desktop telemetry log was written automatically without disallowed fields
    log_path = home / 'logs' / 'desktop-telemetry.jsonl'
    assert log_path.is_file()
    entries = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()]
    kinds = {e['kind'] for e in entries}
    assert {'bridge_start', 'ipc', 'perf', 'bridge_stop'}.issubset(kinds)
    perf_entry = next(e for e in entries if e['kind'] == 'perf')
    assert perf_entry['renderer'] == 'webview2'
    assert perf_entry['cam_x'] == -0.5
    assert 'DROP_ME' not in log_path.read_text(encoding='utf-8')

    with KernelRuntime.open(home):
        pass


def test_desktop_mirror_to_telegram_scrubs_and_fails_soft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    toml_path = home / 'kernel.toml'
    toml_path.write_text(
        toml_path.read_text(encoding='utf-8')
        .replace('enabled = false', 'enabled = true')
        .replace('allowed_user_id = 0', 'allowed_user_id = 4242'),
        encoding='utf-8',
    )
    monkeypatch.setenv('AGENTOS_ROOT_API_KEY', 'test-root-secret-value-9999')
    monkeypatch.setenv('AGENTOS_TG_TOKEN', 'test-telegram-token-9999')
    monkeypatch.setenv('ESQUADRA_SKIP_NET_PROBE', '1')

    sent_payloads: list[tuple[int, str]] = []
    monkeypatch.setattr(
        TelegramPoller,
        'send_message',
        lambda self, chat_id, text: sent_payloads.append((chat_id, text)),
    )
    cfg = KernelConfig.load(home)
    assert _mirror_to_telegram(cfg, 'Entity', 'key test-root-secret-value-9999', 'ok') is True
    assert len(sent_payloads) == 1
    assert sent_payloads[0][0] == 4242
    assert '[Desktop]' in sent_payloads[0][1]
    assert 'test-root-secret-value-9999' not in sent_payloads[0][1]

    # Mirror off -> no Telegram call; mirror on + TelegramError -> reply still succeeds with mirrored=False
    model = _ScriptedLLM([LLMResponse('first', (), USAGE), LLMResponse('second', (), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        res_off = dispatch(rt, {'op': 'send', 'text': 'quiet', 'mirror': False})
        assert res_off['reply'] == 'first'
        assert 'mirrored' not in res_off
        assert len(sent_payloads) == 1

        def boom(self: TelegramPoller, chat_id: int, text: str) -> None:
            raise TelegramError('network down')

        monkeypatch.setattr(TelegramPoller, 'send_message', boom)
        res_fail = dispatch(rt, {'op': 'send', 'text': 'echo me', 'mirror': True})
        assert res_fail['reply'] == 'second'
        assert res_fail['mirrored'] is False
