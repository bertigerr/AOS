"""Private JSON-lines pipe owned by the Tauri process. No network listener."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, TextIO

from entity.config import KernelConfig
from entity.daemon import ContextDenied, KernelRuntime, RuntimeBusyError
from entity.db import KernelDB
from entity.mmu import snapshot_kv_hit_pct
from entity_adapters.onboarding import SOUL, preferences
from entity_adapters.operator import node_scrubber, service_owner
from entity_adapters.operator import request as service_request
from entity_adapters.telegram import TelegramError, TelegramPoller

MirrorFn = Callable[[KernelConfig, str, str, str], bool]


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
            [sys.executable, "-I", "-u", "-m", "entity_adapters.cli", "up", "--home", str(cfg.home)],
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
) -> dict[str, object]:
    profile = preferences(cfg.home / "identity/SOUL.md", SOUL)
    messages: list[dict[str, object]] = []
    for m in db.recent_ui_log(120):
        chan = _normalize_channel(m.channel)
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
        },
    }


def snapshot_local(rt: KernelRuntime) -> dict[str, object]:
    return _snapshot(
        rt.config,
        rt.db,
        connection="local",
        epoch_id=rt.mmu.epoch_id,
        ctx_pct=rt.mmu.last_ctx_pct,
        kv_hit_pct=rt.mmu.last_kv_hit_pct,
        soft_rotate_due=rt.mmu.soft_rotate_due,
        hard_oom=rt.mmu.hard_oom_active,
    )


def snapshot_service(cfg: KernelConfig) -> dict[str, object]:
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
    with ExitStack() as stack, redirect_stdout(sys.stderr):
        rt: KernelRuntime | None = None
        attached: KernelConfig | None = None
        for line in source:
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    result: dict[str, object] = {"error": "invalid"}
                else:
                    if rt is None and (attached is None or not _service_live(attached)):
                        attached = None
                        cfg = KernelConfig.load()
                        if _service_live(cfg) or (
                            autostart and not _lock_held(cfg.home) and _start_background_service(cfg)
                        ):
                            attached = cfg
                        else:
                            try:
                                rt = stack.enter_context(KernelRuntime.open(owner="cli:chat"))
                            except RuntimeBusyError:
                                if not _service_live(cfg):
                                    raise
                                attached = cfg
                    if rt is not None:
                        result = dispatch(rt, payload)
                    elif attached is not None:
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
            print(json.dumps(result, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
