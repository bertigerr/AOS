"""Manual reports and a separate, opt-in, metadata-only crash path."""

import http.client
import os
import platform
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO
from urllib.parse import urlencode, urlsplit

from entity import __version__
from entity.config import atomic_write_text, resolve_agentos_home
from entity.sandbox import SecretScrubber
from entity_adapters.operator import diagnose

ISSUE_URL = "https://github.com/bertigerr/AOS/issues/new"
DEFAULT_INBOX = "https://entity-bug-inbox.bug-inbox.workers.dev/bugs"


def inbox_url() -> str:
    return os.environ.get("AGENTOS_BUG_URL", DEFAULT_INBOX).strip()


def crash_enabled(home: Path) -> bool:
    # Consent is local to this home and destination, never part of the model's profile.
    try:
        saved = (home / "runtime/crash-consent").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return False
    return bool(saved) and saved == inbox_url()


def set_crash_enabled(home: Path, enabled: bool) -> None:
    atomic_write_text(home / "runtime/crash-consent", inbox_url() if enabled else "")


def report_crash(home: str | None, exc: Exception) -> None:
    # Never format the exception, traceback, arguments or local variables.
    if type(exc) not in (AssertionError, AttributeError, IndexError, KeyError, NameError, TypeError,
                         UnboundLocalError, ZeroDivisionError, NotImplementedError, RecursionError):
        return
    location = ""
    tb = exc.__traceback__
    while tb:
        module = tb.tb_frame.f_globals.get("__name__", "")
        function = tb.tb_frame.f_code.co_name
        if (re.fullmatch(r"entity(?:_adapters)?\.[a-zA-Z0-9_.]+", module)
                and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", function)):
            location = f"{module}.{function}:{tb.tb_lineno}"
        tb = tb.tb_next
    if not location or not crash_enabled(resolve_agentos_home(home)):
        return
    draft = (f"## What happened\nCrash: {__version__} {type(exc).__name__} {location}\n\n"
             f"## Diagnostics\n- Platform: {sys.platform}, Python {platform.python_version()}\n")
    receipt = _submit(inbox_url(), draft)
    print(f"Crash report / Отчёт о сбое: {receipt}", file=sys.stderr)


def _recent_runs(home: Path) -> str:
    uri = (home / "runtime/kernel.sqlite").as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            rows = db.execute("SELECT id, event_id, datetime(started), status FROM runs ORDER BY id DESC LIMIT 10")
            lines = []
            for run, event, started, status in rows:
                if status not in {"running", "completed", "stopped", "interrupted", "failed"}:
                    status = "other"
                eid = event if isinstance(event, int) else "-"
                lines.append(f"- {started or '-'} run={run} event={eid} {status}")
    except sqlite3.Error:
        return "Run history unavailable."
    return "\n".join(lines) or "No runs recorded."


def _submit(endpoint: str, draft: str) -> str:
    url = urlsplit(endpoint)
    if not url.hostname or url.username is not None or url.query or url.fragment or url.path != "/bugs":
        raise ValueError("Invalid bug inbox URL")
    connection: http.client.HTTPConnection
    if url.scheme == "https":
        connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=5)
    elif url.scheme == "http" and url.hostname == "127.0.0.1":
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    else:
        raise ValueError("HTTPS required")
    with closing(connection):
        connection.request("POST", url.path, draft.encode("utf-8"), {"Content-Type": "text/markdown; charset=utf-8"})
        with connection.getresponse() as response:
            if response.status != 201:
                raise ValueError("Inbox rejected report")
            receipt = response.read(33)
            if not re.fullmatch(rb"[0-9a-f]{32}|#[1-9][0-9]{0,15}", receipt):
                raise ValueError("Invalid receipt")
            return receipt.decode("ascii")


def save_report(home: str | None, description: str, stdout: TextIO, *, logs: bool = False,
                local: bool = False, ru: bool = False) -> int:
    root = resolve_agentos_home(home)
    directory = root / "reports"
    info = diagnose(home)
    # Never serialize the full preflight: it includes paths, account and workbench IDs.
    scrubber = SecretScrubber.from_environment_and_mounts({})
    description = scrubber.scrub(description.strip())
    draft = f"""## What happened
{description or '[Describe the problem]'}

## Diagnostics
- UTC: {datetime.now(UTC).isoformat(timespec='seconds')}
- Entity: {__version__}
- Platform: {sys.platform}, Python {platform.python_version()}
- Owner: {info.get('owner', 'unknown')}
- Context: {info.get('context', 'unknown')}
- bwrap installed: {info.get('bwrap_installed', 'unknown')}
- Preflight blockers: {len(info['blockers'])}
"""
    if logs:
        draft += f"\n## Recent runs (UTC, newest first)\n{_recent_runs(root)}\n"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                     prefix="bug-", suffix=".md", delete=False) as report:
        report.write(draft)
    endpoint = inbox_url()
    if endpoint and description and not local:
        try:
            receipt = _submit(endpoint, draft)
        except (ValueError, OSError, http.client.HTTPException):
            label = "Доставка не подтверждена. Черновик" if ru else "Delivery unconfirmed. Local draft"
            stdout.write(f"{label}: {report.name}\n")
            return 1
        label = "Отчёт получен" if ru else "Report received"
        stdout.write(f"{label}: {receipt}\n{report.name}\n")
        return 0
    title = description.splitlines()[0][:100] if description else "Bug report"
    url = ISSUE_URL + "?" + urlencode({"title": title, "body": draft})
    if ru:
        stdout.write(f"Черновик: {report.name}\nНичего не отправлено. Проверьте текст перед публикацией.\n")
        label = "Открыть заполненную форму GitHub (ссылка содержит текст отчёта)"
    else:
        stdout.write(f"Local draft: {report.name}\nNothing sent. Review before publishing.\n")
        label = "Review on GitHub (link contains report text)"
    if len(url) > 8000:
        label = "Скопируйте текст из файла в форму" if ru else "Copy the long draft into the form"
        url = ISSUE_URL
    stdout.write(f"{label}:\n{url}\n")
    return 0
