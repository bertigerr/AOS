"""Private JSON-lines pipe owned by the Tauri process. No network listener."""

from __future__ import annotations

import json
import sys
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TextIO

from entity.config import KernelConfig
from entity.daemon import ContextDenied, KernelRuntime, RuntimeBusyError
from entity.db import KernelDB
from entity.mmu import snapshot_kv_hit_pct
from entity_adapters.onboarding import SOUL, preferences
from entity_adapters.operator import request as service_request
from entity_adapters.operator import service_owner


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
    messages = [
        {
            "id": m.id,
            "role": m.sender,
            "text": m.content,
            "ts": m.ts,
            "channel": m.channel,
            "epoch": m.epoch_id,
        }
        for m in db.recent_ui_log(120)
        if m.channel in {"cli", "telegram"} and m.sender in {"user", "assistant"}
    ]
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


def dispatch(rt: KernelRuntime, request: dict[str, str]) -> dict[str, object]:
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
    return {"reply": turn.reply_text, "telemetry": snap["telemetry"]}


def dispatch_service(cfg: KernelConfig, request: dict[str, str]) -> dict[str, object]:
    if not service_owner(cfg):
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
    return {"reply": body, "telemetry": snap["telemetry"]}


def serve(source: TextIO, output: TextIO) -> None:
    with ExitStack() as stack, redirect_stdout(sys.stderr):
        rt: KernelRuntime | None = None
        attached: KernelConfig | None = None
        for line in source:
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    result: dict[str, object] = {"error": "invalid"}
                else:
                    if rt is None and (attached is None or not service_owner(attached)):
                        attached = None
                        try:
                            rt = stack.enter_context(KernelRuntime.open(owner="cli:chat"))
                        except RuntimeBusyError:
                            cfg = KernelConfig.load()
                            if not service_owner(cfg):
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
