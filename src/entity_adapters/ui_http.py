"""Minimal, hardened loopback HTTP+SSE API server for decoupled browser/PWA UI clients.

Security contract:
- Binds strictly to 127.0.0.1 (never 0.0.0.0; use Tailscale Serve for remote HTTPS access).
- Ephemeral per-session 256-bit Bearer token written to $AGENTOS_HOME/runtime/ui.token (0600).
- Rejects credentials in URL query parameters; requires Authorization: Bearer header.
- Strict Origin allowlist (loopback http://127.0.0.1:* / http://localhost:* plus explicit --ui-origin).
- Strict HTTP method allowlist (GET, POST, OPTIONS), rate limiting, bounded JSON bodies, and security headers.
- Never shares KernelRuntime's SQLite connection across threads: reads use ?mode=ro, writes enqueue into inbox_queue.
"""

from __future__ import annotations

import json
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from entity import __version__, memory
from entity.config import KernelConfig, atomic_write_text
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.model import StreamEvent
from entity.sandbox import SandboxViolationError
from entity_adapters import pilot_log, reflect, setup_flow, skills, tasks
from entity_adapters.operator import node_scrubber

DEFAULT_UI_PORT = 7700
MAX_JSON_BODY_BYTES = 262_144
MAX_CHAT_CHARS = 32_768
MAX_SSE_SUBSCRIBERS = 16
SSE_QUEUE_SIZE = 256
SSE_KEEPALIVE_SEC = 15.0
RATE_LIMIT_WINDOW_SEC = 60.0
MAX_REQUESTS_PER_WINDOW = 180
MAX_AUTH_FAILURES_PER_WINDOW = 20

_PID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_DIFF_ACTION_RE = re.compile(r"^/api/v1/diffs/([^/]+)/(approve|reject)$")
_DIFF_SHOW_RE = re.compile(r"^/api/v1/diffs/([^/]+)$")
_WORKER_ACTION_RE = re.compile(r"^/api/v1/workers/([^/]+)/action$")


def _is_loopback_origin(origin: str) -> bool:
    parsed = urlsplit(origin)
    if parsed.scheme != "http" or parsed.username or parsed.password or parsed.path not in ("", "/"):
        return False
    return parsed.hostname in {"127.0.0.1", "localhost"}


def _normalize_origin(raw: str) -> str:
    parsed = urlsplit(raw.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Invalid UI origin: {raw!r}")
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.hostname}{port}"


class _RateLimiter:
    def __init__(self, *, limit: int, window_sec: float = RATE_LIMIT_WINDOW_SEC) -> None:
        self._limit = limit
        self._window = window_sec
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= self._limit:
                return False
            bucket.append(now)
            return True


class UIEventBus:
    """Bounded thread-safe fan-out bus bridging KernelRuntime.event_sink to SSE subscribers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[queue.Queue[tuple[str, dict[str, Any]] | None]] = set()
        self._closed = False

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]] | None]:
        with self._lock:
            if self._closed or len(self._subs) >= MAX_SSE_SUBSCRIBERS:
                raise RuntimeError("Too many active SSE subscribers")
            q: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(maxsize=SSE_QUEUE_SIZE)
            self._subs.add(q)
            return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]] | None]) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait((event_name, payload))
            except queue.Full:
                # Drop oldest frame to keep slow browser tabs from stalling the kernel.
                with suppress(queue.Empty):
                    q.get_nowait()
                with suppress(queue.Full):
                    q.put_nowait((event_name, payload))

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subs = list(self._subs)
            self._subs.clear()
        for q in subs:
            with suppress(queue.Full):
                q.put_nowait(None)


class UIBackend:
    """Thread-safe controller backing the loopback HTTP+SSE UI API."""

    def __init__(
        self,
        rt: KernelRuntime,
        *,
        allowed_origins: Sequence[str] = (),
        token: str | None = None,
    ) -> None:
        self.rt = rt
        self.home = rt.config.home
        self.token = token or secrets.token_urlsafe(32)
        self.allowed_origins = frozenset(_normalize_origin(o) for o in allowed_origins if o.strip())
        self.bus = UIEventBus()
        self.req_limiter = _RateLimiter(limit=MAX_REQUESTS_PER_WINDOW)
        self.auth_limiter = _RateLimiter(limit=MAX_AUTH_FAILURES_PER_WINDOW)
        self._state_lock = threading.Lock()
        self._state: dict[str, Any] = {}
        self.refresh_state()

    def origin_allowed(self, origin: str) -> bool:
        if not origin:
            return True
        return _is_loopback_origin(origin) or origin in self.allowed_origins

    def refresh_state(self) -> dict[str, Any]:
        """Must be called from the KernelRuntime owner thread (startup + service tick)."""
        cfg = self.rt.config
        mmu = self.rt.mmu
        snap: dict[str, Any] = {
            "version": __version__,
            "epoch_id": mmu.epoch_id,
            "provider": cfg.root.provider,
            "model": cfg.root.model,
            "auth": "chatgpt_plan" if cfg.root.provider == "chatgpt" else "api_key",
            "ctx_pct": mmu.last_ctx_pct,
            "kv_hit_pct": mmu.last_kv_hit_pct,
            "soft_rotate_due": mmu.soft_rotate_due,
            "hard_oom_active": mmu.hard_oom_active,
            "mounts": sorted(cfg.mounts),
            "telegram_enabled": cfg.telegram.enabled,
            "busy": self.rt.is_turn_active(),
        }
        with self._state_lock:
            self._state = snap
        return snap

    def get_state(self) -> dict[str, Any]:
        with self._state_lock:
            out = dict(self._state)
        out["busy"] = self.rt.is_turn_active()
        return out

    def on_kernel_event(self, event: StreamEvent) -> None:
        """KernelRuntime.event_sink callback (called on the runtime owner thread)."""
        payload = dict(event.data)
        self.bus.publish(event.kind, payload)
        if event.kind in {"turn_start", "epoch_rotated", "turn_done", "turn_error"}:
            self.refresh_state()

    def _ro_conn(self) -> sqlite3.Connection:
        uri = (self.home / "runtime" / "kernel.sqlite").as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _load_cfg(self) -> KernelConfig:
        return KernelConfig.load(self.home)

    def _safe_read_text(self, path: Path, limit: int = 32_768) -> str:
        if path.is_symlink() or not path.is_file():
            return ""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return ""
        try:
            raw = os.read(fd, limit)
        finally:
            os.close(fd)
        return raw.decode("utf-8", errors="replace")

    # ---- Read endpoints ----

    def get_messages(self, limit: int = 50) -> dict[str, Any]:
        bounded = max(1, min(limit, 200))
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        with closing(self._ro_conn()) as conn:
            rows = conn.execute(
                "SELECT u.id, u.ts, u.sender, u.channel, u.epoch_id, e.event_id, u.content "
                "FROM ui_log u LEFT JOIN event_log e ON e.ui_id = u.id "
                "ORDER BY u.id DESC LIMIT ?",
                (bounded,),
            ).fetchall()
        items = []
        for row in reversed(rows):
            ch = str(row["channel"] or "cli")
            norm_ch = "telegram" if ch == "telegram" or ch.startswith("telegram:") else ch
            items.append({
                "id": int(row["id"]),
                "ts": str(row["ts"]),
                "role": str(row["sender"]),
                "channel": norm_ch,
                "epoch_id": int(row["epoch_id"]),
                "event_id": row["event_id"],
                "text": scrubber.scrub(str(row["content"])),
            })
        return {"messages": items}

    def get_tasks_and_workers(self) -> dict[str, Any]:
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
            cards = tasks.view(db, cfg, None)
            worker_rows = db.conn.execute(
                "SELECT pid, workbench, harness, state, started_at, heartbeat_at, blocked_reason, result_body "
                "FROM proc_table ORDER BY rowid DESC LIMIT 32"
            ).fetchall()
        workers = [
            {
                "pid": str(r["pid"]),
                "workbench": str(r["workbench"]),
                "harness": str(r["harness"]),
                "state": str(r["state"]),
                "started_at": str(r["started_at"] or ""),
                "heartbeat_at": str(r["heartbeat_at"] or ""),
                "blocked_reason": scrubber.scrub(str(r["blocked_reason"] or "")),
                "result_preview": scrubber.scrub(str(r["result_body"] or ""))[:500],
            }
            for r in worker_rows
        ]
        return {"cards": cards.get("open", []), "workers": workers}

    def get_pilot_log(
        self, *, query: str = "", kind: str = "", scope: str = "", limit: int = 30
    ) -> dict[str, Any]:
        bounded = max(1, min(limit, 100))
        if query.strip():
            entries = pilot_log.search_entries(self.home, query.strip(), kind=kind, scope=scope, limit=bounded)
        else:
            entries = pilot_log.list_entries(self.home, kind=kind, scope=scope, limit=bounded)
        return {"entries": [e.to_dict() for e in entries]}

    def add_pilot_log(self, body: Mapping[str, Any]) -> dict[str, Any]:
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        kind = str(body.get("kind") or "note").strip()
        title = str(body.get("title") or "").strip()
        text = str(body.get("body") or "").strip()
        scope = str(body.get("scope") or "personal").strip()
        raw_tags = body.get("tags", [])
        tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list)
            else [t.strip() for t in str(raw_tags).split(",") if t.strip()]
        )
        entry = pilot_log.append_entry(
            self.home, kind=kind, title=title, body=text, scope=scope, tags=tags, by="pilot", scrubber=scrubber
        )
        return {"entry": entry.to_dict()}

    def get_memory(self, *, query: str = "", workbench: str = "global") -> dict[str, Any]:
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        out: dict[str, Any] = {
            "global_state": scrubber.scrub(self._safe_read_text(self.home / "global" / "state.md")),
            "user_profile": scrubber.scrub(self._safe_read_text(self.home / "identity" / "USER.md")),
            "soul": scrubber.scrub(self._safe_read_text(self.home / "identity" / "SOUL.md")),
        }
        if query.strip():
            with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
                raw_hits = memory.search(
                    db,
                    cfg,
                    {"query": query.strip(), "workbench": workbench.strip() or "global"},
                    scrubber=scrubber,
                    record_exposure=False,
                )
            out["results"] = json.loads(raw_hits)
        return out

    def get_diffs(self) -> dict[str, Any]:
        cfg = self._load_cfg()
        return {"diffs": reflect.list_diffs(cfg)}

    def show_diff(self, diff_id: str) -> dict[str, Any]:
        cfg = self._load_cfg()
        return reflect.show_diff(cfg, diff_id)

    def decide_diff(self, diff_id: str, action: str) -> dict[str, Any]:
        cfg = self._load_cfg()
        if action == "approve":
            return reflect.approve_diff(cfg, diff_id)
        if action == "reject":
            return reflect.reject_diff(cfg, diff_id)
        raise ValueError(f"Unsupported diff action: {action!r}")

    def get_skills(self) -> dict[str, Any]:
        cfg = self._load_cfg()
        installed: list[dict[str, Any]] = []
        broker_set = set(cfg.security.broker_skills)
        for wb_id, wb_root in sorted(cfg.mounts.items()):
            sdir = wb_root / "skills"
            if not sdir.is_dir() or sdir.is_symlink():
                continue
            for cand in sorted(sdir.iterdir()):
                if cand.is_dir() and not cand.is_symlink() and (cand / "SKILL.md").is_file():
                    ref = f"{wb_id}/{cand.name}"
                    installed.append({
                        "ref": ref,
                        "workbench": wb_id,
                        "name": cand.name,
                        "broker": ref in broker_set,
                    })
        return {"installed": installed, "staged": skills.list_staged_skills(cfg)}

    def get_setup_state(self) -> dict[str, Any]:
        return setup_flow.dispatch_setup(self.home, {"op": "setup_state"})

    # ---- Write / control endpoints (durable inbox_queue IPC) ----

    def enqueue_chat(self, text: str) -> dict[str, Any]:
        cleaned = text.strip()
        if not cleaned or len(cleaned) > MAX_CHAT_CHARS:
            raise ValueError("Message text must be 1..32768 characters")
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        payload = json.dumps({"channel": "cli", "text": scrubber.scrub(cleaned)}, ensure_ascii=False)
        with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
            eid = db.enqueue_inbox(priority=1, source="operator", event_type="message", payload=payload)
        return {"event_id": eid, "queued": True}

    def cancel_chat(self) -> dict[str, Any]:
        return {"cancelled": self.rt.request_cancel()}

    def enqueue_rotate(self, note: str = "") -> dict[str, Any]:
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        payload = json.dumps({"note": scrubber.scrub(note.strip()[:240])}, ensure_ascii=False)
        with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
            eid = db.enqueue_inbox(priority=0, source="operator", event_type="hot_rotate", payload=payload)
        return {"event_id": eid, "queued": True}

    def enqueue_worker_action(self, pid: str, action: str, answer: str = "") -> dict[str, Any]:
        if not _PID_RE.fullmatch(pid):
            raise ValueError("Invalid worker pid")
        if action not in {"approve", "kill", "resume"}:
            raise ValueError("Unsupported worker action")
        if action == "resume" and not answer.strip():
            raise ValueError("Resume requires a non-empty answer")
        cfg = self._load_cfg()
        scrubber = node_scrubber(cfg)
        payload = json.dumps(
            {"pid": pid, "answer": scrubber.scrub(answer.strip()[:4000])},
            ensure_ascii=False,
        )
        with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
            eid = db.enqueue_inbox(priority=0, source="operator", event_type=action, payload=payload)
        return {"event_id": eid, "pid": pid, "action": action, "queued": True}


class _UIHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], backend: UIBackend) -> None:
        self.backend = backend
        super().__init__(server_address, _UIRequestHandler)


class _UIRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _UIHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        # Never log request lines or headers to stderr (prevents accidental credential leakage).
        return

    def _client_key(self) -> str:
        return str(self.client_address[0]) if self.client_address else "local"

    def _send_security_headers(self, origin: str) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if origin and self.server.backend.origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "600")

    def _send_json(self, status: int, payload: Mapping[str, Any], *, origin: str = "") -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers(origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_origin_and_auth(self, query: dict[str, list[str]]) -> tuple[bool, str]:
        origin = str(self.headers.get("Origin", "")).strip()
        if origin and not self.server.backend.origin_allowed(origin):
            self._send_json(403, {"error": "forbidden_origin", "message": "Origin not allowed"})
            return False, origin
        if "token" in query or "access_token" in query:
            self._send_json(
                400,
                {"error": "token_in_query", "message": "Send the session token in Authorization header only"},
                origin=origin,
            )
            return False, origin
        client = self._client_key()
        if not self.server.backend.req_limiter.allow(client):
            self._send_json(429, {"error": "rate_limited", "message": "Too many requests"}, origin=origin)
            return False, origin
        auth = str(self.headers.get("Authorization", "")).strip()
        prefix = "Bearer "
        presented = auth[len(prefix):] if auth.startswith(prefix) else ""
        if not presented or not secrets.compare_digest(presented, self.server.backend.token):
            if not self.server.backend.auth_limiter.allow(client):
                self._send_json(429, {"error": "rate_limited", "message": "Too many auth failures"}, origin=origin)
                return False, origin
            self._send_json(401, {"error": "unauthorized", "message": "Valid Bearer token required"}, origin=origin)
            return False, origin
        return True, origin

    def _read_json_body(self, origin: str) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length", "0").strip()
        if not raw_len.isdigit():
            self._send_json(400, {"error": "invalid_length", "message": "Invalid Content-Length"}, origin=origin)
            return None
        length = int(raw_len)
        if length > MAX_JSON_BODY_BYTES:
            self._send_json(413, {"error": "payload_too_large", "message": "Payload too large"}, origin=origin)
            return None
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid_json", "message": "Malformed JSON body"}, origin=origin)
            return None
        if not isinstance(parsed, dict):
            self._send_json(400, {"error": "invalid_json", "message": "Expected JSON object"}, origin=origin)
            return None
        return parsed

    def do_OPTIONS(self) -> None:
        origin = str(self.headers.get("Origin", "")).strip()
        if origin and not self.server.backend.origin_allowed(origin):
            self._send_json(403, {"error": "forbidden_origin", "message": "Origin not allowed"})
            return
        self.send_response(204)
        self._send_security_headers(origin)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=False)
        ok, origin = self._check_origin_and_auth(query)
        if not ok:
            return
        path = parsed.path.rstrip("/") or "/"
        backend = self.server.backend
        try:
            if path == "/api/v1/state":
                self._send_json(200, backend.get_state(), origin=origin)
                return
            if path == "/api/v1/messages":
                lim_raw = (query.get("limit") or ["50"])[0]
                limit = int(lim_raw) if lim_raw.isdigit() else 50
                self._send_json(200, backend.get_messages(limit=limit), origin=origin)
                return
            if path == "/api/v1/events":
                self._serve_sse(origin)
                return
            if path == "/api/v1/tasks":
                self._send_json(200, backend.get_tasks_and_workers(), origin=origin)
                return
            if path == "/api/v1/pilot-log":
                lim_raw = (query.get("limit") or ["30"])[0]
                limit = int(lim_raw) if lim_raw.isdigit() else 30
                self._send_json(
                    200,
                    backend.get_pilot_log(
                        query=(query.get("query") or [""])[0],
                        kind=(query.get("kind") or [""])[0],
                        scope=(query.get("scope") or [""])[0],
                        limit=limit,
                    ),
                    origin=origin,
                )
                return
            if path == "/api/v1/memory":
                self._send_json(
                    200,
                    backend.get_memory(
                        query=(query.get("query") or [""])[0],
                        workbench=(query.get("workbench") or ["global"])[0],
                    ),
                    origin=origin,
                )
                return
            if path == "/api/v1/diffs":
                self._send_json(200, backend.get_diffs(), origin=origin)
                return
            if (m := _DIFF_SHOW_RE.fullmatch(path)) is not None:
                self._send_json(200, backend.show_diff(m.group(1)), origin=origin)
                return
            if path == "/api/v1/skills":
                self._send_json(200, backend.get_skills(), origin=origin)
                return
            if path == "/api/v1/setup":
                self._send_json(200, backend.get_setup_state(), origin=origin)
                return
            self._send_json(404, {"error": "not_found", "message": "Endpoint not found"}, origin=origin)
        except FileNotFoundError:
            self._send_json(404, {"error": "not_found", "message": "Resource not found"}, origin=origin)
        except (ValueError, SandboxViolationError):
            self._send_json(400, {"error": "invalid_request", "message": "Invalid request"}, origin=origin)
        except Exception:
            self._send_json(500, {"error": "internal_error", "message": "Internal server error"}, origin=origin)

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query, keep_blank_values=False)
        ok, origin = self._check_origin_and_auth(query)
        if not ok:
            return
        body = self._read_json_body(origin)
        if body is None:
            return
        path = parsed.path.rstrip("/") or "/"
        backend = self.server.backend
        try:
            if path == "/api/v1/chat":
                text = body.get("text")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                self._send_json(202, backend.enqueue_chat(text), origin=origin)
                return
            if path == "/api/v1/chat/cancel":
                self._send_json(200, backend.cancel_chat(), origin=origin)
                return
            if path == "/api/v1/rotate":
                note = str(body.get("note") or "")
                self._send_json(202, backend.enqueue_rotate(note=note), origin=origin)
                return
            if path == "/api/v1/pilot-log":
                self._send_json(201, backend.add_pilot_log(body), origin=origin)
                return
            if (m := _DIFF_ACTION_RE.fullmatch(path)) is not None:
                self._send_json(200, backend.decide_diff(m.group(1), m.group(2)), origin=origin)
                return
            if (m := _WORKER_ACTION_RE.fullmatch(path)) is not None:
                action = str(body.get("action") or "").strip().lower()
                answer = str(body.get("answer") or "")
                self._send_json(202, backend.enqueue_worker_action(m.group(1), action, answer=answer), origin=origin)
                return
            self._send_json(404, {"error": "not_found", "message": "Endpoint not found"}, origin=origin)
        except FileNotFoundError:
            self._send_json(404, {"error": "not_found", "message": "Resource not found"}, origin=origin)
        except (ValueError, SandboxViolationError):
            self._send_json(400, {"error": "invalid_request", "message": "Invalid request"}, origin=origin)
        except Exception:
            self._send_json(500, {"error": "internal_error", "message": "Internal server error"}, origin=origin)

    def _reject_method(self) -> None:
        self._send_json(405, {"error": "method_not_allowed", "message": "Method not allowed"})

    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_TRACE = _reject_method
    do_HEAD = _reject_method

    def _serve_sse(self, origin: str) -> None:
        backend = self.server.backend
        try:
            sub = backend.bus.subscribe()
        except RuntimeError:
            self._send_json(503, {"error": "too_many_streams", "message": "Too many SSE streams"}, origin=origin)
            return
        self.send_response(200)
        self._send_security_headers(origin)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self._write_sse_frame("snapshot", backend.get_state())
            while True:
                try:
                    item = sub.get(timeout=SSE_KEEPALIVE_SEC)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                ev_name, payload = item
                self._write_sse_frame(ev_name, payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            backend.bus.unsubscribe(sub)

    def _write_sse_frame(self, event_name: str, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False)
        frame = f"event: {event_name}\ndata: {encoded}\n\n".encode()
        self.wfile.write(frame)
        self.wfile.flush()


@contextmanager
def serve_ui(
    rt: KernelRuntime,
    *,
    port: int = DEFAULT_UI_PORT,
    allowed_origins: Sequence[str] = (),
) -> Iterator[tuple[int, Path, Callable[[], None]]]:
    """Start the loopback 127.0.0.1 HTTP+SSE UI server alongside KernelRuntime.

    Yields `(bound_port, token_path, tick_fn)`. `tick_fn` should be invoked periodically
    on the KernelRuntime owner thread to refresh the read-only state snapshot.
    """
    if not (0 <= port <= 65535):
        raise ValueError("UI port must be in 0..65535")
    backend = UIBackend(rt, allowed_origins=allowed_origins)
    server = _UIHTTPServer(("127.0.0.1", port), backend)
    bound_port = int(server.server_address[1])
    token_path = rt.config.home / "runtime" / "ui.token"
    atomic_write_text(token_path, backend.token + "\n", mode=0o600)
    prev_sink = rt.event_sink
    rt.event_sink = backend.on_kernel_event
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.25}, name="ui-http", daemon=True)
    thread.start()
    try:
        yield bound_port, token_path, lambda: (backend.refresh_state(), None)[1]
    finally:
        rt.event_sink = prev_sink
        backend.bus.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)
        token_path.unlink(missing_ok=True)
