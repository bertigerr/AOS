"""Private JSON-lines pipe owned by the Tauri process. No network listener."""

import json
import sys
from contextlib import ExitStack, redirect_stdout
from typing import TextIO

from entity.daemon import ContextDenied, KernelRuntime, RuntimeBusyError
from entity_adapters.onboarding import SOUL, preferences


def dispatch(rt: KernelRuntime, request: dict[str, str]) -> dict[str, object]:
    if request.get('op') == 'history':
        profile = preferences(rt.config.home / 'identity/SOUL.md', SOUL)
        return {'name': profile.get('name') or 'Entity', 'messages': [
            {'role': m.sender, 'text': m.content} for m in rt.db.recent_ui_log(100)
            if m.channel == 'cli' and m.sender in {'user', 'assistant'}
        ]}
    text = request.get('text', '')
    if request.get('op') != 'send' or not text.strip() or len(text.encode()) > 65536:
        return {'error': 'invalid'}
    turn = rt.handle_user_message(text.strip(), channel='cli')
    if turn.status == 'stopped':
        return {'error': 'stopped'}
    return {'reply': turn.reply_text}


def serve(source: TextIO, output: TextIO) -> None:
    with ExitStack() as stack, redirect_stdout(sys.stderr):
        rt = None
        for line in source:
            try:
                if rt is None:
                    rt = stack.enter_context(KernelRuntime.open(owner='cli:chat'))
                result = dispatch(rt, json.loads(line))
            except ContextDenied:
                result = {'error': 'context'}
            except RuntimeBusyError:
                result = {'error': 'busy'}
            except Exception:
                # Never forward provider errors, paths or tracebacks to the webview.
                result = {'error': 'setup' if rt is None else 'request'}
            print(json.dumps(result), file=output, flush=True)


if __name__ == '__main__':
    serve(sys.stdin, sys.stdout)
