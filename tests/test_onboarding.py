"""Offline terminal and epoch integration for personal setup."""

import io
import os
import termios
from pathlib import Path

import pytest
from test_cli_and_telegram import EchoLLM

from entity.config import init_agentos_home
from entity.daemon import KernelRuntime
from entity_adapters import onboarding as ui
from entity_adapters.bug_report import crash_enabled
from entity_adapters.cli import run_chat_cli


@pytest.fixture(autouse=True)
def default_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('AGENTOS_BUG_URL', raising=False)


@pytest.mark.parametrize(('raw', 'expected'), [('-aI--rA', 'Ai-Ra'), ('a1 *ЁB', 'Ab'), ('mary-jane', 'Mary-Jan'),
                                               ('abcdefg-', 'Abcdefg'), ('mAX', 'Max')])
def test_name(raw: str, expected: str) -> None:
    text = ''
    for key in raw:
        text = ui.name_input(text, key)
    assert text == expected
    assert ui.name_input(text, 'back') == expected[:-1]


def test_real_terminal_first_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init_agentos_home(tmp_path)
    llm = EchoLLM()
    master, slave = os.openpty()
    # Gender -> Male (right), Tab -> Name 'aI-rA', Enter -> Start brief, Enter -> nickname 'Anya',
    # Formal (down, enter), Employee (enter), Work + Everyday tasks (space, down, space, enter),
    # Friendly (enter), Crash reports Off (enter), Save and greet me (enter).
    keys = iter(['\x1b[C', '\t', *'aI-rA', '\n', '\n', *'Anya', '\n', '\x1b[B', '\n',
                 '\n', ' ', '\x1b[B', ' ', '\n', '\n', '\n', '\n'])
    read_key = ui.read_key

    def send(fd: int) -> str:
        assert not llm.requests
        os.write(master, next(keys).encode())
        return read_key(fd)

    monkeypatch.setattr(ui, 'read_key', send)
    commands = iter(['/settings', '/quit'])
    with os.fdopen(master, 'rb'), os.fdopen(slave) as stdin, os.fdopen(os.dup(slave), 'w') as stdout:
        before = termios.tcgetattr(slave)

        def chat(prompt: str) -> str:
            nonlocal keys
            assert prompt == 'pilot> '
            assert termios.tcgetattr(slave) == before
            assert len(llm.requests) == 1
            monkeypatch.setattr(ui, 'read_key', lambda fd: next(keys))
            keys = iter(['enter', 'down', 'back', 'x', 'enter', 'enter'])
            return next(commands)

        monkeypatch.setattr('builtins.input', chat)
        assert run_chat_cli(home=str(tmp_path), prompt_parts=(), stdin=stdin, stdout=stdout,
                            stderr=io.StringIO(), llm=llm) == 0
    assert not crash_enabled(tmp_path)
    first = llm.requests[0]
    assert all(value in first.zone_a for value in ('Ai-Ra', 'Male', 'EN', 'Anya', 'Formal', 'Work, Everyday tasks'))
    assert 'senior systems peer' not in first.zone_a
    assert 'Configure `kernel.toml`' not in first.zone_a
    assert 'English' in first.messages[-1].content
    assert 'PILOT LOG' in first.messages[-1].content
    with KernelRuntime.open(tmp_path, llm=llm) as rt:
        assert rt.mmu.epoch_id == 3
        assert 'Ai-Rx' in rt.mmu.zone_a
        assert ui.configure(rt, lambda _: pytest.fail('unexpected onboarding'), settings=False) == ''


def test_skip_brief_review_and_cancel(tmp_path: Path) -> None:
    init_agentos_home(tmp_path)
    llm = EchoLLM()
    with KernelRuntime.open(tmp_path, llm=llm) as rt:
        screens: list[str] = []
        # Identity (A-B) -> Skip brief -> Crash reports (On) -> Cancel on review: zero side effects.
        keys = iter(['enter', 'a', '-', 'enter', 'b', 'enter', 'down', 'enter', 'down', 'enter', 'esc'])

        def choose(screen: str) -> str:
            screens.append(screen)
            return next(keys)

        assert ui.configure(rt, choose, settings=False) == ''
        assert 'Automatically send crash reports?' in screens[-2]
        assert 'A-B · Female' in screens[-1]
        assert 'Crash reports: On' in screens[-1]
        assert 'A-B' not in rt.mmu.zone_a
        assert not crash_enabled(tmp_path)
        assert not ui.preferences(tmp_path / 'identity/SOUL.md', ui.SOUL)
        # Complete setup with Crash reports = On -> Save and greet me is the very last screen.
        keys = iter(['enter', 'enter', 'down', 'enter', 'down', 'enter', 'enter'])
        greeting = ui.configure(rt, choose, settings=False)
        assert 'English' in greeting and 'PILOT LOG' in greeting
        assert 'Automatically send crash reports?' in screens[-2]
        assert 'Save and greet me' in screens[-1]
        assert crash_enabled(tmp_path)
        epoch = rt.mmu.epoch_id
        keys = iter(['down', 'down', 'enter', 'up', 'enter'])
        ui.configure(rt, choose, settings=True)
        assert not crash_enabled(tmp_path) and rt.mmu.epoch_id == epoch
        assert 'Systems & AI Engineer' not in rt.mmu.zone_a
        assert 'senior systems peer' not in rt.mmu.zone_a
        assert 'Configure `kernel.toml`' not in rt.mmu.zone_a
        assert not llm.requests


def test_existing_profile_skip_cancel_and_repeat(tmp_path: Path) -> None:
    init_agentos_home(tmp_path)
    soul = tmp_path / 'identity/SOUL.md'
    user = tmp_path / 'identity/USER.md'
    soul.write_text('My own voice\n')
    user.write_text('Private notes\n')
    llm = EchoLLM()
    with KernelRuntime.open(tmp_path, llm=llm) as rt:
        rt.handle_user_message('previous conversation', channel='cli')
        old = rt.mmu.zone_a

        def run(*keys: str, settings: bool = True) -> str:
            inputs = iter(keys)
            return ui.configure(rt, lambda _: next(inputs), settings=settings)

        assert not run('esc', settings=False)
        assert not run(settings=False)
        assert not run('enter', 'enter', 'enter', 'esc')
        assert rt.mmu.zone_a == old and rt.mmu.epoch_id == 1
        assert not run('enter', 'enter', 'enter', 'enter')
        assert ui.preferences(soul, ui.SOUL)['name']
        assert not run('down', 'enter', *'Alex', 'enter', *(['esc'] * 4), 'enter')
        assert 'Alex' in rt.mmu.zone_a
        assert not run('up', 'enter', *(['esc'] * 5), 'enter')
        assert 'Alex' not in rt.mmu.zone_a
        assert soul.read_text().startswith('My own voice\n') and user.read_text().startswith('Private notes\n')
        assert 'previous conversation' in rt.mmu.zone_b
        assert len(llm.requests) == 1
