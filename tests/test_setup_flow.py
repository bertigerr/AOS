import json
import stat
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from entity.config import KernelConfig, init_agentos_home
from entity.daemon import HomeRuntimeLock, KernelRuntime
from entity.model import LLMError, LLMResponse
from entity_adapters import bug_report, setup_flow
from entity_adapters.desktop import dispatch, serve
from entity_adapters.runtime import open_runtime


def dispatch_snapshot(rt: KernelRuntime) -> list[dict[str, object]]:
    snap = dispatch(rt, {'op': 'history'})
    return snap['messages']  # type: ignore[return-value]

ANTHROPIC_MODELS = json.dumps({
    'data': [
        {'id': 'claude-sonnet-5-5', 'display_name': 'Claude Sonnet 5.5', 'type': 'model'},
        {'id': 'claude-opus-4-5', 'type': 'model'},
    ],
    'has_more': False,
}).encode()
OPENAI_MODELS = json.dumps({
    'object': 'list', 'data': [{'id': 'gpt-5'}, {'id': 'gpt-5-mini'}],
}).encode()
GEMINI_MODELS = json.dumps({
    'models': [{'name': 'models/gemini-2.5-pro', 'displayName': 'Gemini 2.5 Pro'}],
}).encode()


class FakeTransport:
    def __init__(self, routes: dict[tuple[str, str], tuple[int, bytes]]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def __call__(self, method: str, url: str, headers: Any, body: bytes, timeout_sec: float = 120.0,
                 ) -> tuple[int, bytes]:
        self.calls.append((method, url, dict(headers)))
        return self.routes.get((method, url), (404, b'{"error":"not found"}'))


def _save_payload(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        'op': 'setup_save', 'provider': 'anthropic', 'model': 'claude-sonnet-5-5',
        'base_url': 'https://gateway.example/api', 'api_key': 'secret-key-1234',
    }
    base.update(over)
    return base


def test_setup_state_fresh_home_initialises_and_reports_not_connected(tmp_path: Path) -> None:
    home = tmp_path / 'home'
    st = setup_flow.dispatch_setup(home, {'op': 'setup_state'})
    assert (home / 'kernel.toml').is_file()
    assert st['connected'] is False
    assert st['provider'] == 'anthropic'
    assert st['provider_kind'] == 'api'
    assert st['base_url'] == ''
    assert st['context_held'] is False
    assert 'proof' not in st


def test_setup_models_anthropic_endpoint_and_headers(tmp_path: Path) -> None:
    tr = FakeTransport({('GET', 'https://gateway.example/api/v1/models'): (200, ANTHROPIC_MODELS)})
    res = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'anthropic', 'base_url': 'https://gateway.example/api/',
                   'api_key': 'k-1'}, transport=tr)
    assert res['protocol'] == 'anthropic'
    assert res['models'] == [
        {'id': 'claude-sonnet-5-5', 'label': 'Claude Sonnet 5.5'},
        {'id': 'claude-opus-4-5', 'label': 'claude-opus-4-5'},
    ]
    method, url, headers = tr.calls[0]
    assert (method, url) == ('GET', 'https://gateway.example/api/v1/models')
    assert headers['x-api-key'] == 'k-1'
    assert headers['anthropic-version'] == '2023-06-01'
    assert 'authorization' not in headers


def test_setup_models_openai_and_gemini_endpoints(tmp_path: Path) -> None:
    tr_openai = FakeTransport({('GET', 'https://api.openai.com/v1/models'): (200, OPENAI_MODELS)})
    res = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'openai_compat', 'base_url': '', 'api_key': 'sk-x'},
        transport=tr_openai)
    assert res['protocol'] == 'openai_compat'
    assert [m['id'] for m in res['models']] == ['gpt-5', 'gpt-5-mini']
    assert tr_openai.calls[0][2]['authorization'] == 'Bearer sk-x'

    tr_gemini = FakeTransport({
        ('GET', 'https://generativelanguage.googleapis.com/v1beta/models'): (200, GEMINI_MODELS),
    })
    res_g = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'gemini', 'base_url': '', 'api_key': 'g-key'},
        transport=tr_gemini)
    assert res_g['protocol'] == 'gemini'
    assert res_g['models'] == [{'id': 'gemini-2.5-pro', 'label': 'Gemini 2.5 Pro'}]
    assert tr_gemini.calls[0][2]['x-goog-api-key'] == 'g-key'


def test_setup_models_custom_detects_protocol(tmp_path: Path) -> None:
    # Anthropic-shaped gateway: the model list and the messages route both answer.
    tr = FakeTransport({
        ('GET', 'https://gateway.example/api/v1/models'): (200, ANTHROPIC_MODELS),
        ('POST', 'https://gateway.example/api/v1/messages'): (400, b'{"detail":"Model not found"}'),
    })
    res = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'custom', 'base_url': 'https://gateway.example/api',
                   'api_key': 'k'}, transport=tr)
    assert res['protocol'] == 'anthropic'
    assert [c[0] for c in tr.calls] == ['GET', 'POST']

    # OpenAI-only gateway: the messages route is missing, the chat completions route answers.
    tr2 = FakeTransport({
        ('GET', 'https://gw.example/api/models'): (401, b'{"error":"unauthorized"}'),
        ('GET', 'https://gw.example/api/v1/models'): (200, OPENAI_MODELS),
        ('POST', 'https://gw.example/api/v1/chat/completions'): (400, b'{"error":"model required"}'),
    })
    res2 = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'custom', 'base_url': 'https://gw.example/api',
                   'api_key': 'sk-y'}, transport=tr2)
    assert res2['protocol'] == 'openai_compat'
    assert [m['id'] for m in res2['models']] == ['gpt-5', 'gpt-5-mini']


def test_setup_models_reports_error_codes(tmp_path: Path) -> None:
    auth = FakeTransport({('GET', 'https://api.anthropic.com/v1/models'): (401, b'{}')})
    res = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'anthropic', 'base_url': '', 'api_key': 'bad'},
        transport=auth)
    assert res == {'error': 'auth'}

    empty = FakeTransport({('GET', 'https://api.anthropic.com/v1/models'): (200, b'{"data": []}')})
    res_e = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'anthropic', 'base_url': '', 'api_key': 'k'},
        transport=empty)
    assert res_e == {'error': 'empty'}

    def boom(*_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
        raise LLMError('LLM transport error contacting api.anthropic.com: gaierror')

    res_n = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'anthropic', 'base_url': '', 'api_key': 'k'},
        transport=boom)
    assert res_n == {'error': 'network'}

    bad_url = setup_flow.dispatch_setup(
        tmp_path, {'op': 'setup_models', 'provider': 'custom', 'base_url': 'not-a-url', 'api_key': 'k'},
        transport=auth)
    assert bad_url == {'error': 'invalid'}


def test_setup_save_writes_private_key_file_and_root_settings(tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('AGENTOS_ROOT_API_KEY', raising=False)
    home = init_agentos_home(tmp_path / 'home').home
    before = (home / 'kernel.toml').read_text(encoding='utf-8')

    res = setup_flow.dispatch_setup(home, _save_payload())
    assert res['connected'] is True
    assert res['provider'] == 'anthropic'
    assert res['model'] == 'claude-sonnet-5-5'
    assert res['base_url'] == 'https://gateway.example/api'
    assert 'secret-key-1234' not in json.dumps(res)

    cfg = KernelConfig.load(home)
    assert cfg.root.provider == 'anthropic'
    assert cfg.root.model == 'claude-sonnet-5-5'
    assert cfg.root.base_url == 'https://gateway.example/api'
    key_path = Path(cfg.root.api_key_ref.removeprefix('file://'))
    assert key_path.read_text(encoding='utf-8') == 'secret-key-1234'
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert key_path.parent == home / 'runtime'

    text = (home / 'kernel.toml').read_text(encoding='utf-8')
    assert '[channels.telegram]' in text and 'rotate_soft_pct' in text
    assert before.count('[root]') == text.count('[root]') == 1


def test_setup_save_validates_inputs(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    assert setup_flow.dispatch_setup(home, _save_payload(model='')) == {'error': 'invalid'}
    assert setup_flow.dispatch_setup(home, _save_payload(api_key='')) == {'error': 'invalid'}
    assert setup_flow.dispatch_setup(home, _save_payload(provider='nope')) == {'error': 'invalid'}
    assert setup_flow.dispatch_setup(home, _save_payload(base_url='ftp://gw')) == {'error': 'invalid'}
    assert setup_flow.dispatch_setup(home, _save_payload(base_url='   '))['base_url'] == ''
    assert setup_flow.dispatch_setup(home, _save_payload(model='x' * 300)) == {'error': 'invalid'}

    # Built-in providers ignore a custom base URL unless it is a valid endpoint.
    res = setup_flow.dispatch_setup(home, _save_payload(provider='openai_compat', model='gpt-5', base_url=''))
    assert res['base_url'] == ''
    assert KernelConfig.load(home).root.provider == 'openai_compat'


def test_setup_save_refuses_when_node_is_owned(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    lock = HomeRuntimeLock.acquire(home, owner='service')
    try:
        assert setup_flow.dispatch_setup(home, _save_payload()) == {'error': 'busy'}
    finally:
        lock.release()
    assert setup_flow.dispatch_setup(home, _save_payload())['connected'] is True


def test_setup_state_flags_changed_recipient_and_authorize(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('AGENTOS_ROOT_API_KEY', 'test-key')
    monkeypatch.setenv('ESQUADRA_SKIP_NET_PROBE', '1')
    home = init_agentos_home(tmp_path / 'home').home
    with open_runtime(home) as rt:
        assert rt.mmu.epoch_id == 1

    res = setup_flow.dispatch_setup(home, _save_payload())
    assert res['context_held'] is True
    proof = str(res['proof'])
    assert proof.startswith('1:')

    authorized = setup_flow.dispatch_setup(home, {'op': 'setup_authorize', 'proof': proof})
    assert authorized['context_held'] is False
    assert authorized['connected'] is True

    stale = setup_flow.dispatch_setup(home, {'op': 'setup_authorize', 'proof': '9:deadbeef'})
    assert stale == {'error': 'stale'}


def test_setup_chatgpt_ops_require_pending_sign_in(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    assert setup_flow.dispatch_setup(home, {'op': 'setup_chatgpt_poll'}) == {'status': 'idle'}
    assert setup_flow.dispatch_setup(home, {'op': 'setup_chatgpt_finish', 'model': 'gpt-6'}) == {
        'error': 'invalid',
    }


def test_desktop_pipe_routes_setup_ops_without_a_runtime(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    monkeypatch.setenv('AGENTOS_HOME', str(home))
    output = StringIO()
    serve(
        StringIO(
            '{"op":"setup_state"}\n'
            '{"op":"setup_chatgpt_poll"}\n'
            '{"op":"setup_unknown"}\n'
        ),
        output,
    )
    state, poll, unknown = map(json.loads, output.getvalue().splitlines())
    assert state['connected'] is False
    assert poll == {'status': 'idle'}
    assert unknown == {'error': 'invalid'}


def test_desktop_pipe_releases_local_runtime_for_setup(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    monkeypatch.setenv('AGENTOS_HOME', str(home))
    monkeypatch.setenv('ESQUADRA_SKIP_NET_PROBE', '1')
    monkeypatch.delenv('AGENTOS_ROOT_API_KEY', raising=False)
    first = json.dumps(_save_payload())
    second = json.dumps(_save_payload(model='claude-opus-4-5'))
    output = StringIO()
    serve(
        StringIO('{"op":"history"}\n' + first + '\n{"op":"history"}\n' + second + '\n'),
        output,
    )
    history, saved, history2, saved2 = map(json.loads, output.getvalue().splitlines())
    # An unconnected node cannot open a runtime: the desktop opens on setup instead.
    assert history == {'error': 'setup'}
    assert saved['connected'] is True
    assert saved['model'] == 'claude-sonnet-5-5'
    # The runtime opened by `history` is released before the next setup op takes the lock.
    assert history2['telemetry']['model'] == 'claude-sonnet-5-5'
    assert saved2['connected'] is True
    assert saved2['model'] == 'claude-opus-4-5'


def test_setup_state_flags_intro_and_intro_state_lists_options(tmp_path: Path) -> None:
    home = tmp_path / 'home'
    setup_flow.dispatch_setup(home, {'op': 'setup_state'})
    # Fresh node: provider is not connected yet, but the acquaintance is pending.
    state = setup_flow.dispatch_setup(home, _save_payload())
    assert state['connected'] is True
    assert state['intro_needed'] is True

    intro = setup_flow.dispatch_setup(home, {'op': 'setup_intro_state'})
    assert intro['needed'] is True
    assert intro['identity'] == {}
    assert intro['profile'] == {}
    options = intro['options']
    assert options['gender'] == ['Female', 'Male']
    assert 'Programming' in options['goals']
    assert isinstance(intro['crash'], dict)
    assert intro['crash']['available'] == bool(bug_report.inbox_url())


def test_intro_save_saves_preferences_rotates_and_greets(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('AGENTOS_ROOT_API_KEY', raising=False)
    home = init_agentos_home(tmp_path / 'home').home
    setup_flow.dispatch_setup(home, _save_payload())
    model = _ScriptedLLM([LLMResponse('hello from Luna', (), USAGE)])

    res = setup_flow.dispatch_setup(home, {
        'op': 'setup_intro_save',
        'identity': {'gender': 'Female', 'name': 'Luna'},
        'profile': {'nickname': 'Albert', 'address': 'Informal', 'occupation': 'Freelance',
                    'goals': 'Work, Programming', 'style': 'Concise'},
    }, llm=model)
    assert res['greeting'] == 'hello from Luna'
    assert res['identity']['name'] == 'Luna'
    assert res['profile']['goals'] == 'Work, Programming'
    assert len(model.requests) == 1

    soul = (home / 'identity' / 'SOUL.md').read_text(encoding='utf-8')
    user = (home / 'identity' / 'USER.md').read_text(encoding='utf-8')
    assert 'Luna' in soul and 'Albert' in user
    assert setup_flow.dispatch_setup(home, {'op': 'setup_state'})['intro_needed'] is False
    assert setup_flow.dispatch_setup(home, {'op': 'setup_intro_state'})['needed'] is False

    with open_runtime(home, owner='cli:chat') as rt:
        assert rt.mmu.epoch_id == 2
        messages = dispatch_snapshot(rt)
    assert [m['role'] for m in messages] == ['assistant']
    assert messages[0]['text'] == 'hello from Luna'


def test_intro_save_rejects_unknown_option_and_skip_marks_node(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    setup_flow.dispatch_setup(home, _save_payload())
    assert setup_flow.dispatch_setup(home, {
        'op': 'setup_intro_save', 'identity': {'gender': 'Robot', 'name': 'Luna'}, 'profile': {},
    }) == {'error': 'invalid'}
    assert setup_flow.dispatch_setup(home, {
        'op': 'setup_intro_save', 'identity': {'gender': 'Female', 'name': 'Ann-Marie'}, 'profile': {},
    }) == {'error': 'invalid'}

    skipped = setup_flow.dispatch_setup(home, {'op': 'setup_intro_skip'})
    assert skipped['intro_needed'] is False
    assert setup_flow.dispatch_setup(home, {'op': 'setup_intro_state'})['needed'] is False
