import json
from io import StringIO
from pathlib import Path

import pytest
from test_procmgr import _ScriptedLLM
from test_release import USAGE

from entity.config import init_agentos_home
from entity.daemon import KernelRuntime
from entity.llm import LLMResponse
from entity_adapters.desktop import dispatch, serve


def test_desktop_history_and_turn(tmp_path: Path) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    model = _ScriptedLLM([LLMResponse('hello', (), USAGE)])
    with KernelRuntime.open(home, llm=model) as rt:
        for text in ('  ', 'я' * 32769):
            assert dispatch(rt, {'op': 'send', 'text': text}) == {'error': 'invalid'}
        assert dispatch(rt, {'op': 'history'})['messages'] == []
        assert not model.requests
        assert dispatch(rt, {'op': 'send', 'text': 'Привет\nEntity'}) == {'reply': 'hello'}
    with KernelRuntime.open(home, llm=model) as rt:
        assert dispatch(rt, {'op': 'history'})['messages'] == [
            {'role': 'user', 'text': 'Привет\nEntity'}, {'role': 'assistant', 'text': 'hello'}]
    assert len(model.requests) == 1


def test_desktop_pipe_single_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / 'home').home
    monkeypatch.setenv('AGENTOS_HOME', str(home))
    monkeypatch.setenv('AGENTOS_ROOT_API_KEY', 'test')
    output = StringIO()
    with KernelRuntime.open(home):
        serve(StringIO('{"op":"history"}\n'), output)
    assert json.loads(output.getvalue()) == {'error': 'busy'}
    output = StringIO()
    serve(StringIO('{"op":"history"}\n{"op":"unknown"}\n'), output)
    history, error = map(json.loads, output.getvalue().splitlines())
    assert history['messages'] == []
    assert error == {'error': 'invalid'}
    with KernelRuntime.open(home):
        pass
