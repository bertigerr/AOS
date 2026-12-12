"""Stdlib Telegram Long-Polling adapter with fail-closed auth and post-delivery offset commit."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from agentos.config import TelegramConfig, resolve_secret_ref
from agentos.daemon import KernelRuntime
from agentos.db import utc_now_iso
from agentos.llm import LLMError, TransportFn, stdlib_http_transport

MAX_TELEGRAM_TEXT_LEN = 4000
OFFSET_META_KEY = "telegram_update_offset"
PENDING_REPLY_META_KEY = "telegram_pending_reply"

class TelegramError(RuntimeError):
    """Raised on Telegram Bot API failures without exposing the bot credential."""

def _redact_cred(text: str, cred: str) -> str:
    if not cred:
        return text
    return text.replace(cred, "***REDACTED***").replace(quote(cred, safe=""), "***REDACTED***")

def split_telegram_chunks(text: str, *, max_len: int = MAX_TELEGRAM_TEXT_LEN) -> list[str]:
    if max_len < 1:
        raise ValueError("Invalid chunk length")
    chunks: list[str] = []
    remaining = text.strip() or "(empty reply)"
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        cut = max_len if cut <= 0 else cut
        if part := remaining[:cut].rstrip():
            chunks.append(part)
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks

def _load_pending_reply(runtime: KernelRuntime) -> dict[str, Any] | None:
    raw = runtime.db.get_meta(PENDING_REPLY_META_KEY, "")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TelegramError("Invalid legacy outbox") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("chunks"), list):
        raise TelegramError("Invalid legacy outbox")
    return parsed

def _advance_offset(runtime: KernelRuntime, next_offset: int) -> None:
    cur = int(runtime.db.get_meta(OFFSET_META_KEY) or 0)
    if next_offset > cur:
        runtime.db.set_meta(OFFSET_META_KEY, str(next_offset))

class TelegramPoller:
    """Long-polling Telegram bridge (`getUpdates` / `sendMessage`) over stdlib HTTPS."""

    def __init__(
        self, config: TelegramConfig, *, bot_credential: str | None = None,
        api_base: str = "https://api.telegram.org", poll_timeout_sec: int = 1,
        transport: TransportFn = stdlib_http_transport
    ) -> None:
        if config.allowed_user_id <= 0:
            raise ValueError("channels.telegram.allowed_user_id must be > 0 (fail-closed authorization)")
        self.config = config
        self._explicit_cred = bot_credential
        self._api_base = api_base.rstrip("/")
        self.poll_timeout_sec = max(0, poll_timeout_sec)
        self._transport = transport

    def _call_api(self, method: str, payload: Mapping[str, Any], *, http_timeout: float) -> Any:
        cred = self._explicit_cred if self._explicit_cred is not None else resolve_secret_ref(self.config.bot_token_ref)
        url = f"{self._api_base}/bot{cred}/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            status, raw = self._transport("POST", url, {"content-type": "application/json"}, body, http_timeout)
        except LLMError as exc:
            raise TelegramError(f"Telegram network failure during {method}: {_redact_cred(str(exc), cred)}") from None
        text = _redact_cred(raw.decode("utf-8", errors="replace"), cred)
        if not (200 <= status < 300):
            raise TelegramError(f"Telegram HTTP {status} on {method}: {text[:200]}")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            raise TelegramError(f"Invalid JSON from Telegram on {method}") from None
        if not isinstance(parsed, Mapping) or not parsed.get("ok"):
            desc = parsed.get("description", "unknown error") if isinstance(parsed, Mapping) else "bad payload"
            raise TelegramError(f"Telegram API rejected {method}: {desc}")
        return parsed.get("result")

    def send_message(self, chat_id: int, text: str) -> None:
        for chunk in split_telegram_chunks(text):
            self._call_api("sendMessage", {"chat_id": chat_id, "text": chunk}, http_timeout=30.0)

    def _flush(self, runtime: KernelRuntime) -> int:
        db, chat_id = runtime.db, self.config.allowed_user_id
        handled = 0
        if legacy := _load_pending_reply(runtime):
            if legacy["chat_id"] != chat_id:
                raise TelegramError("Pending reply belongs to a different owner")
            for index in range(legacy["sent_chunks"], len(legacy["chunks"])):
                self.send_message(chat_id, legacy["chunks"][index])
                legacy["sent_chunks"] = index + 1
                db.set_meta(PENDING_REPLY_META_KEY, json.dumps(legacy))
            _advance_offset(runtime, legacy["update_id"] + 1)
            db.set_meta(PENDING_REPLY_META_KEY, "")
            handled += 1
        pending = db.conn.execute(
            "SELECT d.*,q.source FROM deliveries d JOIN inbox_queue q ON q.id=d.event_id "
            "WHERE target=? AND delivered_at IS NULL ORDER BY event_id LIMIT 32", (f"telegram:{chat_id}",),
        ).fetchall()
        for row in pending:
            chunks = split_telegram_chunks(row["body"])
            for index in range(row["sent_chunks"], len(chunks)):
                self.send_message(chat_id, chunks[index])
                with db.conn:
                    db.conn.execute("UPDATE deliveries SET sent_chunks=? WHERE event_id=?", (index+1, row["event_id"]))
            # A crash between the final send and local acknowledgement can repeat a message,
            # never a model turn or a delegated job.
            if row["source"].startswith(f"tg:{chat_id}:"):
                _advance_offset(runtime, int(row["source"].split(":")[-1]) + 1)
                db.set_meta(PENDING_REPLY_META_KEY, "")
            with db.conn:
                db.conn.execute("UPDATE deliveries SET delivered_at=? WHERE event_id=?",
                                (utc_now_iso(), row["event_id"]))
            handled += 1
        return handled

    def poll_once(self, runtime: KernelRuntime) -> int:
        chat_id = self.config.allowed_user_id
        owner = runtime.db.get_meta("telegram_owner")
        if owner is None:
            runtime.db.set_meta("telegram_owner", str(chat_id))
        elif owner != str(chat_id):
            raise TelegramError("Telegram owner changed. Use a separate home.")
        runtime.pump()
        handled = self._flush(runtime)
        offset = int(runtime.db.get_meta(OFFSET_META_KEY) or 0)
        updates = self._call_api(
            "getUpdates", {"offset": offset, "timeout": self.poll_timeout_sec, "allowed_updates": ["message"]},
            http_timeout=float(self.poll_timeout_sec + 10))
        if not isinstance(updates, list):
            return handled
        for item in updates:
            if not isinstance(item, Mapping):
                continue
            upd_id = item.get("update_id")
            if not isinstance(upd_id, int) or upd_id < int(runtime.db.get_meta(OFFSET_META_KEY) or 0):
                continue
            msg = item.get("message")
            sender = msg.get("from") if isinstance(msg, Mapping) else None
            chat = msg.get("chat") if isinstance(msg, Mapping) else None
            authorized = (
                isinstance(msg, Mapping)
                and isinstance(sender, Mapping)
                and isinstance(chat, Mapping)
                and sender.get("id") == self.config.allowed_user_id
                and chat.get("id") == self.config.allowed_user_id
            )
            user_text = str(msg.get("text", "")).strip() if (authorized and isinstance(msg, Mapping)) else ""
            if not user_text:
                _advance_offset(runtime, upd_id + 1)
                continue
            source = f"tg:{chat_id}:{upd_id}"
            prior = runtime.db.conn.execute(
                "SELECT id,status FROM inbox_queue WHERE source=? LIMIT 1", (source,)
            ).fetchone()
            if prior is None:
                payload = {"channel": f"telegram:{chat_id}", "text": runtime.scrubber.scrub(user_text)}
                eid = runtime.db.enqueue_inbox(
                    priority=1, source=source, event_type="message", payload=json.dumps(payload, ensure_ascii=False)
                )
            else:
                eid = prior["id"]
            runtime.process_next_turn(event_id=eid, publish=True)
            handled += self._flush(runtime)
            if int(runtime.db.get_meta(OFFSET_META_KEY) or 0) <= upd_id:
                break
        return handled

    def run_forever(
        self, runtime: KernelRuntime, *, stop_event: threading.Event | None = None, error_backoff_sec: float = 2.0
    ) -> None:
        while stop_event is None or not stop_event.is_set():
            try:
                self.poll_once(runtime)
            except (TelegramError, LLMError) as exc:
                print(f"{type(exc).__name__}: retrying delivery", file=sys.stderr)
                if stop_event is not None and stop_event.wait(error_backoff_sec):
                    break
                if stop_event is None:
                    time.sleep(error_backoff_sec)
