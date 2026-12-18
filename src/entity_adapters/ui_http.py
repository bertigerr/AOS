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
import shutil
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
from entity.config import KernelConfig, WorkbenchManifest, atomic_write_text, resolve_secret_ref
from entity.ctl import resolve_skill_dir, resolve_skill_entrypoint, run_brokered_skill, run_sandboxed_skill
from entity.daemon import KernelRuntime
from entity.db import KernelDB
from entity.model import StreamEvent, TransportFn
from entity.sandbox import SandboxViolationError, resolve_workbench_secrets_dir
from entity_adapters import http, pilot_log, reflect, setup_flow, skills, tasks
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
MAX_CONCURRENT_SKILL_RUNS = 4
DEFAULT_SKILL_TIMEOUT_SEC = 30
MAX_SKILL_TIMEOUT_SEC = 60
MAX_SKILL_ARGS = 64
MAX_SKILL_ARG_CHARS = 4096
MODEL_CATALOG_TTL_SEC = 60.0


class _ConcurrencyLimitError(RuntimeError):
    """Raised when too many direct UI skill executions are already running."""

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
        model_transport: TransportFn | None = None,
    ) -> None:
        self.rt = rt
        self.home = rt.config.home
        self.token = token or secrets.token_urlsafe(32)
        self.allowed_origins = frozenset(_normalize_origin(o) for o in allowed_origins if o.strip())
        self.model_transport: TransportFn = model_transport or http.stdlib_http_transport
        self.bus = UIEventBus()
        self.req_limiter = _RateLimiter(limit=MAX_REQUESTS_PER_WINDOW)
        self.auth_limiter = _RateLimiter(limit=MAX_AUTH_FAILURES_PER_WINDOW)
        self._skill_sem = threading.BoundedSemaphore(MAX_CONCURRENT_SKILL_RUNS)
        self._model_cache_lock = threading.Lock()
        self._model_cache: tuple[tuple[str, str], float, list[dict[str, str]]] | None = None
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
        if event.kind in {"turn_start", "epoch_rotated", "model_switched", "turn_done", "turn_error"}:
            if event.kind == "model_switched":
                with self._model_cache_lock:
                    self._model_cache = None
            snap = self.refresh_state()
            if event.kind in {"epoch_rotated", "model_switched"}:
                self.bus.publish("snapshot", snap)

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

    def run_skill(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Run an installed deterministic workbench skill directly (~0 LLM tokens, scrubbed output)."""
        wb_raw = body.get("workbench")
        skill_raw = body.get("skill")
        if not isinstance(wb_raw, str) or not wb_raw.strip():
            raise ValueError("workbench must be a non-empty string")
        if not isinstance(skill_raw, str) or not skill_raw.strip():
            raise ValueError("skill must be a non-empty string")
        wb_id, skill_name = wb_raw.strip(), skill_raw.strip()

        raw_args = body.get("args", [])
        if raw_args is None:
            skill_args: list[str] = []
        elif isinstance(raw_args, list) and all(isinstance(a, str) for a in raw_args):
            if len(raw_args) > MAX_SKILL_ARGS or any(len(a) > MAX_SKILL_ARG_CHARS for a in raw_args):
                raise ValueError("Skill args exceed allowed bounds")
            skill_args = list(raw_args)
        else:
            raise ValueError("args must be a list of strings")

        raw_timeout = body.get("timeout_sec", DEFAULT_SKILL_TIMEOUT_SEC)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
            raise ValueError("timeout_sec must be an integer")
        timeout_sec = max(1, min(raw_timeout, MAX_SKILL_TIMEOUT_SEC))

        cfg = self._load_cfg()
        wb_root = cfg.mounts.get(wb_id)
        if wb_root is None:
            raise FileNotFoundError(f"Workbench {wb_id!r} is not mounted")

        manifest = WorkbenchManifest.load_optional(wb_id, wb_root)
        skill_dir, is_wb_local = resolve_skill_dir(manifest, skill_name)
        entrypoint = resolve_skill_entrypoint(skill_dir, skill_name)
        is_brokered = f"{wb_id}/{skill_name}" in cfg.security.broker_skills
        scrubber = node_scrubber(cfg)
        scratch = self.home / "runtime" / "scratch"

        if not is_brokered:
            skill_md = skill_dir / "SKILL.md"
            if not is_wb_local or not skill_md.is_file() or skill_md.is_symlink():
                raise SandboxViolationError(f"Skill {wb_id}/{skill_name} is not an approved workbench skill")

        if not self._skill_sem.acquire(blocking=False):
            raise _ConcurrencyLimitError("Too many concurrent skill executions")
        t0 = time.monotonic()
        try:
            if is_brokered:
                refs = (cfg.root.api_key_ref, cfg.telegram.bot_token_ref)
                base_secrets = [v for r in refs if (v := resolve_secret_ref(r, required=False))]
                rc, raw_out = run_brokered_skill(
                    workbench=manifest,
                    entrypoint=entrypoint,
                    skill_args=skill_args,
                    scratch_home=scratch,
                    base_secrets=base_secrets,
                    timeout_sec=timeout_sec,
                )
            else:
                hidden_secrets = [resolve_workbench_secrets_dir(p) for p in cfg.mounts.values()]
                rc, raw_out = run_sandboxed_skill(
                    workbench=manifest,
                    entrypoint=entrypoint,
                    skill_args=skill_args,
                    agentos_home=self.home,
                    scratch_home=scratch,
                    scrubber=scrubber,
                    hidden_secret_dirs=hidden_secrets,
                    timeout_sec=timeout_sec,
                )
        finally:
            self._skill_sem.release()

        duration_ms = int((time.monotonic() - t0) * 1000)
        output = scrubber.scrub(raw_out)
        parsed_json: object | None = None
        stripped = output.strip()
        if stripped.startswith(("{", "[")):
            with suppress(json.JSONDecodeError):
                parsed_json = json.loads(stripped)

        result: dict[str, Any] = {
            "workbench": wb_id,
            "skill": skill_name,
            "broker": is_brokered,
            "exit_code": rc,
            "ok": rc == 0,
            "duration_ms": duration_ms,
            "output": output,
        }
        if parsed_json is not None:
            result["json"] = parsed_json
        return result

    def get_setup_state(self) -> dict[str, Any]:
        return setup_flow.dispatch_setup(self.home, {"op": "setup_state"})

    def get_models(self, *, refresh: bool = False) -> dict[str, Any]:
        """Return active ROOT LLM config, live provider model catalog, and worker profile roster."""
        cfg = self._load_cfg()
        root = cfg.root
        cache_key = (root.provider, root.base_url)
        now = time.monotonic()
        models: list[dict[str, str]] = []
        catalog_error = ""

        if root.provider == "chatgpt":
            models = [{"id": root.model, "label": root.model}]
        else:
            cached: list[dict[str, str]] | None = None
            if not refresh:
                with self._model_cache_lock:
                    if (
                        self._model_cache is not None
                        and self._model_cache[0] == cache_key
                        and (now - self._model_cache[1]) < MODEL_CATALOG_TTL_SEC
                    ):
                        cached = list(self._model_cache[2])
            if cached is not None:
                models = cached
            else:
                try:
                    api_key = resolve_secret_ref(root.api_key_ref, required=False)
                    if not api_key:
                        catalog_error = "unconfigured"
                    else:
                        rows = setup_flow.list_models(
                            root.provider,
                            root.base_url,
                            api_key,
                            transport=self.model_transport,
                        )
                        models = [
                            {"id": str(r["id"]), "label": str(r.get("label") or r["id"])}
                            for r in rows
                            if r.get("id")
                        ]
                        with self._model_cache_lock:
                            self._model_cache = (cache_key, now, list(models))
                except setup_flow.SetupError as exc:
                    catalog_error = exc.code
                except (ValueError, OSError):
                    catalog_error = "network"

        if root.model and not any(m["id"] == root.model for m in models):
            models.insert(0, {"id": root.model, "label": root.model})

        harnesses_out: list[dict[str, Any]] = []
        harness_info: dict[str, tuple[bool, bool]] = {}
        for name, h in sorted(cfg.harnesses.items()):
            installed = bool(h.cmd and shutil.which(h.cmd[0]))
            harness_info[name] = (h.enabled, installed)
            harnesses_out.append({"name": name, "enabled": h.enabled, "installed": installed})

        profiles_out: list[dict[str, Any]] = []
        for name, p in sorted(cfg.profiles.items()):
            h_enabled, h_installed = harness_info.get(p.harness, (False, False))
            profiles_out.append({
                "name": name,
                "harness": p.harness,
                "model": p.model,
                "max_cost_usd": p.max_cost_usd,
                "timeout_sec": p.timeout_sec,
                "harness_enabled": h_enabled,
                "harness_installed": h_installed,
            })

        return {
            "active": {
                "provider": root.provider,
                "model": root.model,
                "auth": "chatgpt_plan" if root.provider == "chatgpt" else "api_key",
                "base_url": root.base_url,
                "context_window_tokens": root.context_window_tokens,
                "max_output_tokens": root.max_output_tokens,
                "switchable": root.provider != "chatgpt",
            },
            "models": models,
            "catalog_error": catalog_error,
            "profiles": profiles_out,
            "harnesses": harnesses_out,
        }

    def probe_models(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Probe a provider or custom API gateway for available models without mutating kernel.toml."""
        raw_provider = body.get("provider", "openai_compat")
        if not isinstance(raw_provider, str):
            raise ValueError("provider must be a string")
        provider = raw_provider.strip() or "openai_compat"
        if provider not in (*setup_flow.API_PROVIDERS, "custom"):
            raise ValueError("Unsupported provider; expected openai_compat, anthropic, gemini, or custom")

        raw_base_url = body.get("base_url", "")
        if not isinstance(raw_base_url, str):
            raise ValueError("base_url must be a string")
        try:
            base_url = setup_flow._endpoint_url(raw_base_url)
        except setup_flow.SetupError:
            raise ValueError("Invalid base_url (expected http:// or https:// URL)") from None
        if provider == "custom" and not base_url:
            raise ValueError("base_url is required when provider is 'custom'")

        raw_key = body.get("api_key", "")
        if raw_key is not None and not isinstance(raw_key, str):
            raise ValueError("api_key must be a string")
        api_key = (raw_key or "").strip()
        if api_key and (len(api_key) > 4096 or not api_key.isprintable()):
            raise ValueError("Invalid api_key")
        if not api_key:
            cfg = self._load_cfg()
            api_key = resolve_secret_ref(cfg.root.api_key_ref, required=False)
            if not api_key:
                return {"ok": False, "error": "unconfigured", "protocol": provider, "base_url": base_url, "models": []}

        try:
            if provider == "custom":
                protocol, rows = setup_flow.detect_models(base_url, api_key, transport=self.model_transport)
            else:
                rows = setup_flow.list_models(provider, base_url, api_key, transport=self.model_transport)
                protocol = provider
        except setup_flow.SetupError as exc:
            return {"ok": False, "error": exc.code, "protocol": provider, "base_url": base_url, "models": []}
        except (ValueError, OSError):
            return {"ok": False, "error": "network", "protocol": provider, "base_url": base_url, "models": []}

        models = [{"id": str(r["id"]), "label": str(r.get("label") or r["id"])} for r in rows if r.get("id")]
        return {"ok": True, "protocol": protocol, "base_url": base_url, "models": models}

    def enqueue_model_switch(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Queue a P0 operator model/gateway switch (requires confirm=True; writes new key to 0600 file)."""
        if body.get("confirm") is not True:
            raise ValueError("Explicit confirm=true required to switch ROOT model and rotate epoch")
        raw_model = body.get("model")
        if not isinstance(raw_model, str):
            raise ValueError("model must be a string")
        target = raw_model.strip()
        if not target or len(target) > 255 or not target.isprintable() or any(ch.isspace() for ch in target):
            raise ValueError("Invalid target model name")

        cfg = self._load_cfg()
        switch_payload: dict[str, str] = {"model": target}

        raw_provider = body.get("provider")
        target_provider = ""
        if raw_provider is not None and raw_provider != "":
            if not isinstance(raw_provider, str):
                raise ValueError("provider must be a string")
            target_provider = raw_provider.strip()
            if target_provider not in setup_flow.API_PROVIDERS:
                raise ValueError("Unsupported provider; expected openai_compat, anthropic, or gemini")
            switch_payload["provider"] = target_provider

        eff_provider = target_provider or cfg.root.provider
        if eff_provider == "chatgpt":
            raise ValueError("Use `entity chatgpt model --model SLUG` for ChatGPT plan accounts")

        has_base_url = "base_url" in body and body["base_url"] is not None
        eff_base_url = cfg.root.base_url
        if has_base_url:
            if not isinstance(body["base_url"], str):
                raise ValueError("base_url must be a string")
            try:
                eff_base_url = setup_flow._endpoint_url(body["base_url"])
            except setup_flow.SetupError:
                raise ValueError("Invalid base_url (expected http:// or https:// URL)") from None
            switch_payload["base_url"] = eff_base_url

        raw_key = body.get("api_key")
        if raw_key is not None and raw_key != "":
            if not isinstance(raw_key, str):
                raise ValueError("api_key must be a string")
            api_key = raw_key.strip()
            if not api_key or len(api_key) > 4096 or not api_key.isprintable():
                raise ValueError("Invalid api_key")
            key_path = self.home / "runtime" / (secrets.token_hex(16) + ".key")
            atomic_write_text(key_path, api_key, mode=0o600)
            switch_payload["api_key_ref"] = "file://" + str(key_path)
        elif (
            (target_provider and target_provider != cfg.root.provider)
            or (has_base_url and eff_base_url != cfg.root.base_url)
            or cfg.root.provider == "chatgpt"
        ) and not resolve_secret_ref(cfg.root.api_key_ref, required=False):
            raise ValueError("api_key is required when configuring a new API provider or gateway")

        with self._model_cache_lock:
            self._model_cache = None
        scrubber = node_scrubber(cfg)
        payload = json.dumps(switch_payload, ensure_ascii=False)
        with KernelDB(self.home / "runtime" / "kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
            eid = db.enqueue_inbox(priority=0, source="operator", event_type="switch_model", payload=payload)
        return {
            "event_id": eid,
            "provider": eff_provider,
            "model": target,
            "base_url": eff_base_url,
            "queued": True,
        }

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
            if path == "/api/v1/models":
                refresh = (query.get("refresh") or ["0"])[0] in {"1", "true", "yes"}
                self._send_json(200, backend.get_models(refresh=refresh), origin=origin)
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
            if path == "/api/v1/skills/run":
                self._send_json(200, backend.run_skill(body), origin=origin)
                return
            if path == "/api/v1/models/probe":
                self._send_json(200, backend.probe_models(body), origin=origin)
                return
            if path == "/api/v1/models/select":
                self._send_json(202, backend.enqueue_model_switch(body), origin=origin)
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
        except _ConcurrencyLimitError:
            self._send_json(429, {"error": "busy", "message": "Too many concurrent skill executions"}, origin=origin)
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
    model_transport: TransportFn | None = None,
) -> Iterator[tuple[int, Path, Callable[[], None]]]:
    """Start the loopback 127.0.0.1 HTTP+SSE UI server alongside KernelRuntime.

    Yields `(bound_port, token_path, tick_fn)`. `tick_fn` should be invoked periodically
    on the KernelRuntime owner thread to refresh the read-only state snapshot.
    """
    if not (0 <= port <= 65535):
        raise ValueError("UI port must be in 0..65535")
    backend = UIBackend(rt, allowed_origins=allowed_origins, model_transport=model_transport)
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
