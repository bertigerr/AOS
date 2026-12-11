"""Stdlib Telegram Long-Polling adapter with fail-closed auth and post-delivery offset commit."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from agentos.config import TelegramConfig, resolve_secret_ref
from agentos.daemon import KernelRuntime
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
    cleaned = text.strip() or "(empty reply)"
    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        cut = max_len if cut <= 0 else cut
        chunks.append(remaining[:cut].rstrip())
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
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("chunks"), list):
        return None
    return parsed


def _advance_offset(runtime: KernelRuntime, next_offset: int) -> None:
    cur_raw = runtime.db.get_meta(OFFSET_META_KEY, "0")
    cur = int(cur_raw) if cur_raw is not None else 0
    if next_offset > cur:
        runtime.db.set_meta(OFFSET_META_KEY, str(next_offset))


class TelegramPoller:
    """Long-polling Telegram bridge (`getUpdates` / `sendMessage`) over stdlib HTTPS."""

    def __init__(
        self,
        config: TelegramConfig,
        *,
        bot_credential: str | None = None,
        api_base: str = "https://api.telegram.org",
        poll_timeout_sec: int = 25,
        transport: TransportFn = stdlib_http_transport,
    ) -> None:
        if config.allowed_user_id <= 0:
            raise ValueError("channels.telegram.allowed_user_id must be > 0 (fail-closed authorization)")
        self.config = config
        self._explicit_cred = bot_credential
        self._api_base = api_base.rstrip("/")
        self.poll_timeout_sec = max(0, poll_timeout_sec)
        self._transport = transport

    def _call_api(self, method: str, payload: Mapping[str, Any], *, http_timeout: float) -> Any:
        cred = (
            self._explicit_cred if self._explicit_cred is not None else resolve_secret_ref(self.config.bot_token_ref)
        )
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

    def _deliver_and_commit_offset(
        self,
        runtime: KernelRuntime,
        *,
        upd_id: int,
        chat_id: int,
        chunks: list[str],
        sent_chunks: int = 0,
        persist_outbox: bool = True,
    ) -> None:
        if persist_outbox:
            state = {"update_id": upd_id, "chat_id": chat_id, "chunks": chunks, "sent_chunks": sent_chunks}
            runtime.db.set_meta(PENDING_REPLY_META_KEY, json.dumps(state, ensure_ascii=False))
        for idx in range(sent_chunks, len(chunks)):
            self._call_api("sendMessage", {"chat_id": chat_id, "text": chunks[idx]}, http_timeout=30.0)
            if persist_outbox and idx + 1 < len(chunks):
                state = {"update_id": upd_id, "chat_id": chat_id, "chunks": chunks, "sent_chunks": idx + 1}
                runtime.db.set_meta(PENDING_REPLY_META_KEY, json.dumps(state, ensure_ascii=False))
        if persist_outbox:
            runtime.db.set_meta(PENDING_REPLY_META_KEY, "")
        _advance_offset(runtime, upd_id + 1)

    def poll_once(self, runtime: KernelRuntime) -> int:
        handled = 0
        pending = _load_pending_reply(runtime)
        if pending is not None:
            self._deliver_and_commit_offset(
                runtime,
                upd_id=int(pending["update_id"]),
                chat_id=int(pending["chat_id"]),
                chunks=[str(c) for c in pending["chunks"]],
                sent_chunks=int(pending.get("sent_chunks", 0) or 0),
                persist_outbox=True,
            )
            handled += 1

        raw_offset = runtime.db.get_meta(OFFSET_META_KEY, "0")
        offset = int(raw_offset) if raw_offset is not None else 0
        updates = self._call_api(
            "getUpdates",
            {"offset": offset, "timeout": self.poll_timeout_sec, "allowed_updates": ["message"]},
            http_timeout=float(self.poll_timeout_sec + 10),
        )
        if not isinstance(updates, list):
            return handled

        for item in updates:
            if not isinstance(item, Mapping):
                continue
            upd_id = int(item.get("update_id", 0) or 0)
            msg = item.get("message")
            sender = msg.get("from") if isinstance(msg, Mapping) else None
            chat = msg.get("chat") if isinstance(msg, Mapping) else None
            authorized = (
                isinstance(msg, Mapping)
                and isinstance(sender, Mapping)
                and isinstance(chat, Mapping)
                and int(sender.get("id", 0) or 0) == self.config.allowed_user_id
                and int(chat.get("id", 0) or 0) == self.config.allowed_user_id
            )
            user_text = str(msg.get("text", "")).strip() if (authorized and isinstance(msg, Mapping)) else ""
            if not user_text:
                _advance_offset(runtime, upd_id + 1)
                continue

            try:
                turn = runtime.handle_user_message(user_text, channel="telegram")
                chunks = split_telegram_chunks(turn.reply_text)
                persist_outbox = True
            except (LLMError, ValueError):
                chunks = ["[kernel: temporary LLM error; please retry]"]
                persist_outbox = False

            self._deliver_and_commit_offset(
                runtime,
                upd_id=upd_id,
                chat_id=self.config.allowed_user_id,
                chunks=chunks,
                sent_chunks=0,
                persist_outbox=persist_outbox,
            )
            handled += 1
        return handled

    def run_forever(
        self, runtime: KernelRuntime, *, stop_event: threading.Event | None = None, error_backoff_sec: float = 2.0
    ) -> None:
        while stop_event is None or not stop_event.is_set():
            try:
                self.poll_once(runtime)
            except (TelegramError, LLMError):
                if stop_event is not None and stop_event.wait(error_backoff_sec):
                    break
                if stop_event is None:
                    time.sleep(error_backoff_sec)
