"""Private JSON-lines pipe owned by the Tauri process. No network listener."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

from entity.config import KernelConfig, resolve_agentos_home
from entity.daemon import ContextDenied, KernelRuntime, RuntimeBusyError
from entity.db import KernelDB, utc_now_iso
from entity.mmu import snapshot_kv_hit_pct
from entity_adapters.http import HttpLLMClient
from entity_adapters.onboarding import SOUL, preferences
from entity_adapters.operator import node_scrubber, service_owner
from entity_adapters.operator import request as service_request
from entity_adapters.runtime import open_runtime
from entity_adapters.setup_flow import dispatch_setup
from entity_adapters.telegram import TelegramError, TelegramPoller

MirrorFn = Callable[[KernelConfig, str, str, str], bool]
TELEMETRY_LOG_REL = "logs/desktop-telemetry.jsonl"
_UI_EVENT_KINDS = frozenset({"session_start", "perf", "camera_pan", "ui_error", "action"})
_UI_ALLOWED_KEYS = frozenset({
    "kind", "boot_ms", "fps", "long_frames", "ipc_ms", "avg_ipc_ms",
    "zone", "from_zone", "to_zone", "cam_x", "trigger", "mode", "viewport",
    "renderer", "code", "name",
})
_PROVIDER_HOSTS = {
    "anthropic": "api.anthropic.com",
    "gemini": "generativelanguage.googleapis.com",
    "openai_compat": "api.openai.com",
    "chatgpt": "chatgpt.com",
}
_LAST_CPU_STAT: tuple[int, int] | None = None
_LLM_PROBE_CACHE: tuple[float, tuple[str, str, str], dict[str, object]] | None = None


def _read_cpu_pct() -> float | None:
    global _LAST_CPU_STAT
    try:
        first = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        parts = [int(x) for x in first.split()[1:9]]
        if len(parts) < 4:
            return None
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        prev = _LAST_CPU_STAT
        _LAST_CPU_STAT = (total, idle)
        if prev is not None and total > prev[0]:
            dt = total - prev[0]
            di = idle - prev[1]
            return round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        load1 = float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0])
        cores = max(1, os.cpu_count() or 1)
        return round(max(0.0, min(100.0, (load1 / cores) * 100.0)), 1)
    except (OSError, ValueError, IndexError):
        return None


def _host_resources(home: Path) -> dict[str, object]:
    cpu_pct = _read_cpu_pct()
    load_1m: float | None = None
    with suppress(OSError, ValueError, IndexError):
        load_1m = round(float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0]), 2)
    mem_total_gb: float | None = None
    mem_used_gb: float | None = None
    mem_pct: float | None = None
    try:
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, rest = line.split(":", 1)
                toks = rest.split()
                if toks and toks[0].isdigit():
                    info[k] = int(toks[0])
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        if total_kb > 0:
            used_kb = max(0, total_kb - avail_kb)
            mem_total_gb = round(total_kb / (1024 * 1024), 1)
            mem_used_gb = round(used_kb / (1024 * 1024), 1)
            mem_pct = round((used_kb / total_kb) * 100.0, 1)
    except (OSError, ValueError):
        pass
    disk_pct: float | None = None
    disk_free_gb: float | None = None
    try:
        du = shutil.disk_usage(home)
        if du.total > 0:
            disk_pct = round((du.used / du.total) * 100.0, 1)
            disk_free_gb = round(du.free / (1024 ** 3), 1)
    except OSError:
        pass
    return {
        "cpu_pct": cpu_pct,
        "cores": os.cpu_count() or 1,
        "load_1m": load_1m,
        "mem_used_gb": mem_used_gb,
        "mem_total_gb": mem_total_gb,
        "mem_pct": mem_pct,
        "disk_pct": disk_pct,
        "disk_free_gb": disk_free_gb,
    }


def _llm_target(cfg: KernelConfig) -> tuple[str, int]:
    if cfg.root.base_url:
        parsed = urlsplit(cfg.root.base_url)
        host = parsed.hostname or ""
        port = parsed.port or (80 if parsed.scheme == "http" else 443)
        return host, port
    return _PROVIDER_HOSTS.get(cfg.root.provider, ""), 443


def _llm_connectivity(cfg: KernelConfig, *, force: bool = False) -> dict[str, object]:
    global _LLM_PROBE_CACHE
    key = (cfg.root.provider, cfg.root.model, cfg.root.base_url)
    now = time.monotonic()
    if not force and _LLM_PROBE_CACHE is not None:
        ts, cached_key, cached_val = _LLM_PROBE_CACHE
        if cached_key == key and (now - ts) < 30.0:
            return cached_val
    configured = False
    try:
        HttpLLMClient(cfg.root).check_configured()
        configured = True
    except Exception:
        configured = False
    host, port = _llm_target(cfg)
    reachable: bool | None = None
    latency_ms: int | None = None
    if host and os.environ.get("ESQUADRA_SKIP_NET_PROBE", "").strip() != "1":
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=1.2):
                reachable = True
                latency_ms = max(1, round((time.monotonic() - t0) * 1000))
        except OSError:
            reachable = False
    val: dict[str, object] = {
        "configured": configured,
        "reachable": reachable,
        "latency_ms": latency_ms,
        "endpoint": host or cfg.root.provider,
        "auth": "chatgpt_plan" if cfg.root.provider == "chatgpt" else "api_key",
    }
    _LLM_PROBE_CACHE = (now, key, val)
    return val


def _append_telemetry(home: Path, record: dict[str, object]) -> None:
    try:
        log_dir = home / "logs"
        log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_path = log_dir / "desktop-telemetry.jsonl"
        line = json.dumps({"ts": utc_now_iso(), **record}, ensure_ascii=False) + "\n"
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def _sanitize_ui_event(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _UI_EVENT_KINDS:
        return None
    clean: dict[str, object] = {"source": "ui", "kind": kind}
    for key, val in raw.items():
        if key == "kind" or key not in _UI_ALLOWED_KEYS:
            continue
        if isinstance(val, bool | int | float):
            clean[key] = round(val, 2) if isinstance(val, float) else val
        elif isinstance(val, str):
            clean[key] = val[:48]
    return clean


def _mirror_to_telegram(cfg: KernelConfig, entity_name: str, user_text: str, reply_text: str) -> bool:
    if not cfg.telegram.enabled or cfg.telegram.allowed_user_id <= 0:
        return False
    scrubber = node_scrubber(cfg)
    prompt = scrubber.scrub(user_text.strip())
    reply = scrubber.scrub(reply_text.strip()) or "(empty reply)"
    if len(prompt) > 600:
        prompt = prompt[:597] + "..."
    body = f"[Desktop]\nYou: {prompt}\n\n{entity_name}: {reply}"
    try:
        TelegramPoller(cfg.telegram).send_message(cfg.telegram.allowed_user_id, body)
        return True
    except (TelegramError, ValueError, OSError):
        return False


def _normalize_channel(channel: str) -> str | None:
    if channel == "cli":
        return "cli"
    if channel == "telegram" or channel.startswith("telegram:"):
        return "telegram"
    return None


def _lock_held(home: Path) -> bool:
    path = home / "runtime" / "kernel.lock"
    try:
        with path.open("rb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def _service_live(cfg: KernelConfig) -> bool:
    return _lock_held(cfg.home) and service_owner(cfg)


def _start_background_service(cfg: KernelConfig, *, timeout_sec: float = 6.0) -> bool:
    log_dir = cfg.home / "logs"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = log_dir / "service.log"
    fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-u", "-m", "entity_adapters", "up", "--home", str(cfg.home)],
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=fd,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        os.close(fd)
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if _service_live(cfg):
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.12)
    return _service_live(cfg)


def _active_epoch_meta(home: Path) -> dict[str, object]:
    path = home / "runtime" / "active_epoch.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_workers(db: KernelDB) -> list[dict[str, str]]:
    rows = db.conn.execute(
        "SELECT pid, harness, workbench, state, started_at FROM proc_table "
        "ORDER BY CASE state WHEN 'RUNNING' THEN 0 WHEN 'BLOCKED' THEN 1 ELSE 2 END, pid DESC LIMIT 8"
    ).fetchall()
    return [
        {
            "pid": str(r["pid"]),
            "harness": str(r["harness"]),
            "workbench": str(r["workbench"]),
            "state": str(r["state"]),
            "started_at": str(r["started_at"] or ""),
        }
        for r in rows
    ]


def _safe_task_cards(db: KernelDB) -> list[dict[str, str]]:
    rows = db.conn.execute(
        "SELECT task, status, goal, next_step, due FROM task_cards "
        "WHERE status NOT IN ('done', 'closed', 'cancelled') ORDER BY COALESCE(due, '9999'), task ASC LIMIT 8"
    ).fetchall()
    return [
        {
            "task": str(r["task"])[:80],
            "status": str(r["status"])[:32],
            "goal": str(r["goal"])[:160],
            "next_step": str(r["next_step"])[:160],
            "due": str(r["due"] or "")[:32],
        }
        for r in rows
    ]


def _snapshot(
    cfg: KernelConfig,
    db: KernelDB,
    *,
    connection: str,
    epoch_id: int,
    ctx_pct: float,
    kv_hit_pct: float | None,
    soft_rotate_due: bool,
    hard_oom: bool,
    force_probe: bool = False,
) -> dict[str, object]:
    profile = preferences(cfg.home / "identity/SOUL.md", SOUL)
    messages: list[dict[str, object]] = []
    for m in db.recent_ui_log(120):
        chan = _normalize_channel(m.channel)
        if m.channel == "intro":
            # The acquaintance prompt is internal: only the greeting reply is user-visible.
            if m.sender != "assistant":
                continue
            chan = "cli"
        if chan is not None and m.sender in {"user", "assistant"}:
            messages.append(
                {
                    "id": m.id,
                    "role": m.sender,
                    "text": m.content,
                    "ts": m.ts,
                    "channel": chan,
                    "epoch": m.epoch_id,
                }
            )
    return {
        "name": profile.get("name") or "Entity",
        "messages": messages,
        "telemetry": {
            "connection": connection,
            "provider": cfg.root.provider,
            "model": cfg.root.model,
            "epoch_id": epoch_id,
            "ctx_pct": round(float(ctx_pct), 1),
            "kv_hit_pct": None if kv_hit_pct is None else round(float(kv_hit_pct), 1),
            "telegram": bool(cfg.telegram.enabled),
            "soft_rotate_due": bool(soft_rotate_due),
            "hard_oom": bool(hard_oom),
            "mounts": sorted(cfg.mounts.keys()),
            "workers": _safe_workers(db),
            "cards": _safe_task_cards(db),
            "telemetry_log": TELEMETRY_LOG_REL,
            "resources": _host_resources(cfg.home),
            "llm_link": _llm_connectivity(cfg, force=force_probe),
        },
    }


def snapshot_local(rt: KernelRuntime, *, force_probe: bool = False) -> dict[str, object]:
    return _snapshot(
        rt.config,
        rt.db,
        connection="local",
        epoch_id=rt.mmu.epoch_id,
        ctx_pct=rt.mmu.last_ctx_pct,
        kv_hit_pct=rt.mmu.last_kv_hit_pct,
        soft_rotate_due=rt.mmu.soft_rotate_due,
        hard_oom=rt.mmu.hard_oom_active,
        force_probe=force_probe,
    )


def snapshot_service(cfg: KernelConfig, *, force_probe: bool = False) -> dict[str, object]:
    meta = _active_epoch_meta(cfg.home)
    with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False) as db:
        raw_epoch = meta.get("epoch_id")
        if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool):
            epoch_id = raw_epoch
        else:
            epoch_id = db.current_epoch_id()
        ctx_raw = meta.get("last_ctx_pct", 0.0)
        ctx_pct = float(ctx_raw) if isinstance(ctx_raw, (int, float)) else 0.0
        kv_hit = snapshot_kv_hit_pct(meta)
        hard_oom = bool(meta.get("hot_rotate_requested")) or ctx_pct >= float(cfg.root.rotate_hard_oom_pct)
        soft_due = ctx_pct >= float(cfg.root.rotate_soft_pct)
        return _snapshot(
            cfg,
            db,
            connection="service",
            epoch_id=epoch_id,
            ctx_pct=ctx_pct,
            kv_hit_pct=kv_hit,
            soft_rotate_due=soft_due,
            hard_oom=hard_oom,
            force_probe=force_probe,
        )


def dispatch(
    rt: KernelRuntime,
    request: dict[str, Any],
    *,
    mirror_fn: MirrorFn = _mirror_to_telegram,
) -> dict[str, object]:
    op = request.get("op")
    if op == "history":
        return snapshot_local(rt)
    if op == "probe_llm":
        return snapshot_local(rt, force_probe=True)
    if op == "rotate":
        sp = rt.config.home / "global" / "state.md"
        cur = sp.read_text(encoding="utf-8") if sp.is_file() else ""
        rt.mmu.rotate_epoch(cur, note="Desktop HUD rotate", reason="desktop_rotate", allow_emergency_clamp=True)
        return snapshot_local(rt)
    text = request.get("text", "")
    if op != "send" or not isinstance(text, str) or not text.strip() or len(text.encode()) > 65536:
        return {"error": "invalid"}
    turn = rt.handle_user_message(text.strip(), channel="cli")
    if turn.status == "stopped":
        return {"error": "stopped"}
    snap = snapshot_local(rt)
    out: dict[str, object] = {"reply": turn.reply_text, "telemetry": snap["telemetry"]}
    if request.get("mirror") is True and rt.config.telegram.enabled:
        out["mirrored"] = mirror_fn(rt.config, str(snap["name"]), text.strip(), turn.reply_text)
    return out


def dispatch_service(
    cfg: KernelConfig,
    request: dict[str, Any],
    *,
    mirror_fn: MirrorFn = _mirror_to_telegram,
) -> dict[str, object]:
    if not _service_live(cfg):
        raise RuntimeBusyError("Service offline")
    op = request.get("op")
    if op == "history":
        return snapshot_service(cfg)
    if op == "probe_llm":
        return snapshot_service(cfg, force_probe=True)
    if op == "rotate":
        buf = StringIO()
        rc = service_request(cfg, "hot_rotate", {"note": "Desktop HUD rotate"}, buf)
        if rc != 0:
            return {"error": "request"}
        return snapshot_service(cfg)
    text = request.get("text", "")
    if op != "send" or not isinstance(text, str) or not text.strip() or len(text.encode()) > 65536:
        return {"error": "invalid"}
    buf = StringIO()
    rc = service_request(cfg, "message", {"text": text.strip()}, buf)
    body = buf.getvalue().rstrip("\n")
    if rc != 0:
        if "Context held" in body or "recipient grant" in body:
            return {"error": "context"}
        if body.startswith("Turn interrupted:"):
            return {"error": "stopped"}
        return {"error": "request"}
    snap = snapshot_service(cfg)
    out: dict[str, object] = {"reply": body, "telemetry": snap["telemetry"]}
    if request.get("mirror") is True and cfg.telegram.enabled:
        out["mirrored"] = mirror_fn(cfg, str(snap["name"]), text.strip(), body)
    return out


def serve(source: TextIO, output: TextIO) -> None:
    autostart = os.environ.get("ESQUADRA_AUTOSTART_SERVICE", "").strip() == "1"
    home = resolve_agentos_home()
    started = time.monotonic()
    ipc_count = 0
    _append_telemetry(home, {"source": "bridge", "kind": "bridge_start", "pid": os.getpid(), "autostart": autostart})
    with ExitStack() as stack, redirect_stdout(sys.stderr):
        rt: KernelRuntime | None = None
        attached: KernelConfig | None = None
        try:
            for line in source:
                t0 = time.monotonic()
                op_name = "unknown"
                conn_mode = "none"
                try:
                    payload = json.loads(line)
                    if not isinstance(payload, dict):
                        result: dict[str, object] = {"error": "invalid"}
                    elif payload.get("op") == "telemetry":
                        op_name = "telemetry"
                        event = _sanitize_ui_event(payload.get("event"))
                        if event is None:
                            result = {"error": "invalid"}
                        else:
                            _append_telemetry(home, event)
                            result = {"ok": True}
                    else:
                        op_name = str(payload.get("op") or "unknown")[:24]
                        if op_name.startswith("setup_"):
                            if rt is not None:
                                # Setup rewrites [root]: release the node first so the lock is free.
                                stack.close()
                                rt = None
                            conn_mode = "setup"
                            result = dispatch_setup(home, payload)
                        else:
                            if rt is None and (attached is None or not _service_live(attached)):
                                attached = None
                                cfg = KernelConfig.load(home)
                                if _service_live(cfg) or (
                                    autostart and not _lock_held(cfg.home) and _start_background_service(cfg)
                                ):
                                    attached = cfg
                                else:
                                    try:
                                        rt = stack.enter_context(open_runtime(home, owner="cli:chat"))
                                    except RuntimeBusyError:
                                        if not _service_live(cfg):
                                            raise
                                        attached = cfg
                            if rt is not None:
                                conn_mode = "local"
                                result = dispatch(rt, payload)
                            elif attached is not None:
                                conn_mode = "service"
                                result = dispatch_service(attached, payload)
                            else:
                                result = {"error": "busy"}
                except ContextDenied:
                    result = {"error": "context"}
                except RuntimeBusyError:
                    attached = None
                    result = {"error": "busy"}
                except Exception:
                    # Never forward provider errors, paths or tracebacks to the webview.
                    result = {"error": "setup" if rt is None and attached is None else "request"}
                if op_name != "telemetry":
                    ipc_count += 1
                    dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    if op_name in {"send", "rotate"} or "error" in result or ipc_count == 1 or dt_ms >= 200.0:
                        _append_telemetry(
                            home,
                            {
                                "source": "bridge",
                                "kind": "ipc",
                                "op": op_name,
                                "connection": conn_mode,
                                "ms": dt_ms,
                                "status": str(result["error"]) if "error" in result else "ok",
                            },
                        )
                print(json.dumps(result, ensure_ascii=False), file=output, flush=True)
        finally:
            _append_telemetry(
                home,
                {
                    "source": "bridge",
                    "kind": "bridge_stop",
                    "uptime_s": round(time.monotonic() - started, 1),
                    "ipc_calls": ipc_count,
                },
            )


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
