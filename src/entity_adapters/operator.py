"""Local operator client and foreground service. SQLite is the durable IPC boundary."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, closing
from pathlib import Path
from typing import Any, TextIO

from entity import __version__, meter
from entity.config import KernelConfig, resolve_agentos_home, resolve_secret_ref
from entity.ctl import rpc_call
from entity.daemon import KernelRuntime, RuntimeBusyError
from entity.db import KernelDB, utc_now_iso
from entity.llm import LLMError
from entity.sandbox import SecretScrubber
from entity.telegram import TelegramError, TelegramPoller
from entity.watch import add_watch, cancel_watch

COMMANDS = {
    "up": "Own the node and process queued commands, tasks and optional Telegram updates",
    "trigger": "Send an operator-configured P3 event to Mission Control",
    "ps": "List processes and delivery state",
    "result": "Read the recorded task result",
    "inbox": "Read recent local replies and task notifications",
    "submit": "Delegate a brief to a mounted workbench through entity up",
    "kill": "Cancel a live or blocked task",
    "review": "Inspect a worker's pending approval request",
    "approve": "Approve a stopped worker's current request and resume once",
    "resume": "Answer a blocked question",
}


def service_owner(cfg: KernelConfig) -> bool:
    path = cfg.home / "runtime/kernel.lock"
    try:
        return bool(json.loads(path.read_text()).get("owner") == "service")
    except (OSError, ValueError):
        return False


def node_scrubber(cfg: KernelConfig) -> SecretScrubber:
    refs = (cfg.root.api_key_ref, cfg.telegram.bot_token_ref)
    return SecretScrubber.from_environment_and_mounts(
        cfg.mounts, extra_secrets=(resolve_secret_ref(ref, required=False) for ref in refs)
    )


def request(cfg: KernelConfig, command: str, payload: dict[str, str], stdout: TextIO, *,
            trace: Callable[[int], None] | None = None) -> int:
    if not service_owner(cfg):
        raise RuntimeBusyError("Start entity up for background work")
    scrubber = node_scrubber(cfg)
    clean = {key: scrubber.scrub(val) for key, val in payload.items()}
    if trace is not None:
        clean["verbose"] = "yes"
    with KernelDB(cfg.home / "runtime/kernel.sqlite", scrub_fn=scrubber.scrub, initialize=False) as db:
        eid = db.enqueue_inbox(
            priority=int(command in {"spawn", "message"}), source="operator", event_type=command,
            payload=json.dumps(clean, ensure_ascii=False),
        )
        if trace is not None:
            trace(eid)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            row = db.conn.execute("SELECT body FROM deliveries WHERE event_id=? AND target='cli'", (eid,)).fetchone()
            if row:
                body = str(row[0])
                stdout.write(body + "\n")
                stdout.flush()
                with db.conn:
                    db.conn.execute("UPDATE deliveries SET delivered_at=? WHERE event_id=?", (utc_now_iso(), eid))
                return int(body.startswith(("Error:", "[kernel: temporary", "Turn interrupted")))
            time.sleep(0.1)
    raise TimeoutError(f"Request {eid} still pending. Check entity inbox before retrying.")


type Console = Callable[[KernelRuntime], AbstractContextManager[Callable[[], None]]]


def run_service(home: str | None, *, require_telegram: bool = False, console: Console | None = None,
                verbose: bool = False) -> int:
    stop = threading.Event()
    with KernelRuntime.open(home, owner="service", verbose=verbose) as rt, ExitStack() as stack:
        telegram = rt.config.telegram
        if require_telegram and not telegram.enabled:
            raise ValueError("channels.telegram.enabled is false in kernel.toml")
        poller = TelegramPoller(telegram) if telegram.enabled else None
        if poller:
            if rt.db.get_meta("telegram_owner") not in {None, str(telegram.allowed_user_id)}:
                raise ValueError("Telegram owner changed. Use a separate home.")
            resolve_secret_ref(telegram.bot_token_ref)
        tick = stack.enter_context(console(rt)) if console else None
        previous = signal.signal(signal.SIGTERM, lambda *_: stop.set())
        print(f"AgentOS up (version={__version__}, epoch={rt.mmu.epoch_id}, telegram={telegram.enabled})", flush=True)
        try:
            retry_after = 0.0
            while not stop.is_set():
                if tick:
                    tick()
                try:
                    if poller and time.monotonic() >= retry_after:
                        poller.poll_once(rt)
                    else:
                        rt.pump()
                except (LLMError, TelegramError) as exc:
                    print(f"{type(exc).__name__}: pending events retained", file=sys.stderr)
                    retry_after = time.monotonic() + 3
                rows = rt.db.conn.execute(
                    "SELECT d.event_id,d.body FROM deliveries d JOIN inbox_queue q ON q.id=d.event_id "
                    "WHERE target='cli' AND delivered_at IS NULL AND q.source!='operator' ORDER BY event_id LIMIT 32"
                ).fetchall()
                for row in rows:
                    print(row["body"], flush=True)
                    with rt.db.conn:
                        rt.db.conn.execute("UPDATE deliveries SET delivered_at=? WHERE event_id=?",
                                           (utc_now_iso(), row["event_id"]))
                stop.wait(0.15)
        except KeyboardInterrupt:
            return 0
        finally:
            signal.signal(signal.SIGTERM, previous)
    return 0


def _owner_status(runtime: Path) -> str:
    # The lock file and its PID can outlive the daemon. Only the flock indicates liveness.
    try:
        with (runtime / "kernel.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return "running"
    except FileNotFoundError:
        return "not started"
    return "stopped"


def diagnose(home: str | None) -> dict[str, Any]:
    """Local preflight: never open a runtime, repair state or call a provider."""
    root = resolve_agentos_home(home)
    runtime = root / "runtime"
    blockers: list[str] = []
    report: dict[str, Any] = {"version": __version__, "home": str(root), "blockers": blockers}
    try:
        cfg = KernelConfig.load(root)
        policy = meter.policy(root)
        report.update(provider=cfg.root.provider, model=cfg.root.model, owner=_owner_status(runtime),
                      api_key_present=bool(resolve_secret_ref(cfg.root.api_key_ref, required=False)),
                      bwrap_installed=bool(shutil.which("bwrap")), mounts=sorted(cfg.mounts))
        if cfg.root.chatgpt_session:
            from entity_adapters.http import USAGE, check_session

            report.update(chatgpt_account=cfg.root.chatgpt_session.stem[:12], manage_usage=USAGE)
            try:
                check_session(cfg.root.chatgpt_session)
            except (ValueError, OSError):
                blockers.append("ChatGPT plan not connected; run entity chatgpt login")
        elif not report["api_key_present"]:
            blockers.append("Set root.api_key_ref in the service environment or run entity chatgpt login")
        if cfg.telegram.enabled and (cfg.telegram.allowed_user_id <= 0 or not resolve_secret_ref(
                cfg.telegram.bot_token_ref, required=False)):
            blockers.append("Check Telegram owner and token")
        if policy.get("strict") and policy.get("price") != "free" and (
                policy.get("price") != "fixed" or not policy.get("per_call_micros") or not policy.get("daily_micros")):
            blockers.append("Strict budget needs a free or bounded fixed tariff; check entity budget")
        profiles = {}
        for name, profile in cfg.profiles.items():
            harness = cfg.harnesses.get(profile.harness)
            if profile.harness == "native_lite":
                profiles[name] = "not available on ChatGPT plan" if cfg.root.chatgpt_session else "built-in"
            elif not harness or not harness.enabled:
                profiles[name] = "disabled or missing"
            else:
                profiles[name] = "installed on host" if shutil.which(harness.cmd[0]) else "not found on host"
        report["profiles"] = profiles
        route = cfg.recipient()
    except (OSError, ValueError, TypeError, OverflowError):
        blockers.append("Check kernel.toml and secret references; run entity init if missing")
        return report
    try:
        uri = (runtime / "kernel.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            meta = dict(db.execute("SELECT key,value FROM kernel_meta WHERE key IN "
                                   "('recipient','current_epoch_id','rotation_in_progress','telegram_owner')"))
            history = db.execute("SELECT 1 FROM ui_log LIMIT 1").fetchone()
            report["waiting_approval"] = [r[0] for r in db.execute(
                "SELECT pid FROM proc_table WHERE state='BLOCKED_APPROVAL'")]
            report["held_deliveries"] = db.execute(
                "SELECT count(*) FROM deliveries WHERE target LIKE 'held:telegram:%' AND delivered_at IS NULL"
            ).fetchone()[0]
    except sqlite3.Error:
        blockers.append("Check runtime/kernel.sqlite; stop the owner and run entity init for a missing schema")
        return report
    if cfg.telegram.enabled and meta.get("telegram_owner") not in (None, str(cfg.telegram.allowed_user_id)):
        blockers.append("Telegram owner changed; use a separate home")
    snapshot = runtime / "active_epoch.json"
    if meta.get("rotation_in_progress"):
        blockers.append("Incomplete rotation; inspect a stopped copy")
    elif not snapshot.exists() and not history and meta.get("current_epoch_id") == "1":
        report["context"] = "first start"
    else:
        try:
            active = json.loads(snapshot.read_bytes())
            if not isinstance(active, dict) or str(active.get("epoch_id")) != meta.get("current_epoch_id"):
                raise ValueError
            if route == active.get("recipient") == meta.get("recipient"):
                report["context"] = "authorized"
            else:
                report["context"] = "held"
                blockers.append("Stop the owner and inspect entity context before authorizing a fresh epoch")
        except (OSError, ValueError):
            blockers.append("Check runtime/active_epoch.json against the node history")
    return report


def inspect_node(cfg: KernelConfig, command: str, pid: str) -> int:
    uri = (cfg.home / "runtime/kernel.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
        if command == "result":
            row = conn.execute("SELECT state,result_body FROM proc_table WHERE pid=?", (pid,)).fetchone()
            if not row or not row[1]:
                raise ValueError(f"No recorded result for {pid}")
            print(row[1])
            return int(row[0] != "DONE")
        if command == "inbox":
            rows = conn.execute(
                "SELECT event_id,body FROM deliveries WHERE target='cli' ORDER BY event_id DESC LIMIT 50"
            ).fetchall()
            for eid, body in reversed(rows):
                print(f"[{eid}] {body}")
        else:
            print("PID\tSTATE\tWORKBENCH\tHARNESS\tDELIVERY")
            for row in conn.execute(
                "SELECT p.pid,p.state,p.workbench,p.harness,COALESCE((SELECT CASE WHEN d.delivered_at IS NULL "
                "THEN 'pending' ELSE 'delivered' END FROM inbox_queue q LEFT JOIN deliveries d ON d.event_id=q.id "
                "WHERE source=p.pid ORDER BY q.id DESC LIMIT 1),'-') FROM proc_table p ORDER BY p.rowid"
            ):
                print(*row, sep="\t")
    return 0


def operator_command(args: argparse.Namespace) -> int:
    cmd = args.command
    if cmd == "up" and args.mission:
        # Never discover operator code in the caller's working directory or a private mount.
        checkout = Path(__file__).resolve().parents[2]
        if checkout / "src/entity_adapters" != Path(__file__).resolve().parent or not (
            checkout / "toolbox/mission.py"
        ).is_file():
            raise ValueError("Mission Control requires the matching source checkout; run uv sync --frozen there")
        sys.path.insert(0, str(checkout))
        try:
            from toolbox.mission import serve
        finally:
            sys.path.pop(0)
        os.umask(0o077)
        return run_service(args.home, verbose=args.verbose, console=lambda rt: serve(
            rt, schedule=args.schedule, remember=args.memory, vec=Path(args.vec) if args.vec else None))
    if cmd == "up" and (args.memory or args.schedule or args.vec):
        raise ValueError("Use --mission to enable operator services")
    if cmd in {"up", "telegram"}:
        return run_service(args.home, require_telegram=cmd == "telegram", verbose=args.verbose)
    cfg = KernelConfig.load(args.home)
    if cmd == "trigger":
        result = rpc_call(cfg.home / "runtime/cron.sock", {"name": args.name}, timeout_sec=4)
        print(json.dumps(result))
        return int(not result.get("ok"))
    if cmd == "watch":
        with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False) as db:
            if args.action == "list":
                for row in db.conn.execute("SELECT id,state,workbench,path,context,target FROM watches ORDER BY id"):
                    print(*row, sep="\t")
            elif args.action == "cancel":
                cancel_watch(db, args.id)
                print(f"Cancelled watch {args.id}")
            else:
                wid = add_watch(db, cfg, node_scrubber(cfg), args.workbench, args.path, args.reason, args.decision,
                                args.next_step, args.every, args.telegram)
                print(f"Watch {wid} saved. Checks run while entity up is active.")
        return 0
    pid = getattr(args, "pid", "")
    if cmd in {"ps", "inbox", "result"}:
        return inspect_node(cfg, cmd, pid)
    payload = {"pid": pid, "answer": getattr(args, "answer", "")}
    if cmd == "submit":
        cmd = "spawn"
        payload = {"workbench": args.workbench, "brief": args.brief, "profile": args.profile}
    try:
        runtime = KernelRuntime.open(args.home, owner="operator")
    except RuntimeBusyError:
        return request(cfg, cmd, payload, sys.stdout)
    with runtime:
        if cmd in {"spawn", "approve", "resume"}:
            raise RuntimeBusyError("Start entity up first")
        print(runtime.procmgr.control(pid, cmd, operator=True))
    return 0
