"""Local operator client and foreground service. SQLite is the durable IPC boundary."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, closing
from pathlib import Path
from typing import TextIO

from agentos import __version__
from agentos.config import KernelConfig, resolve_secret_ref
from agentos.ctl import rpc_call
from agentos.daemon import KernelRuntime, RuntimeBusyError
from agentos.db import KernelDB, utc_now_iso
from agentos.llm import LLMError
from agentos.sandbox import SecretScrubber
from agentos.telegram import TelegramError, TelegramPoller
from agentos.watch import add_watch, cancel_watch

COMMANDS = {
    "up": "Own the node and process queued commands, tasks and optional Telegram updates",
    "trigger": "Send an operator-configured P3 event to Mission Control",
    "ps": "List processes and delivery state",
    "result": "Read the recorded task result",
    "inbox": "Read recent local replies and task notifications",
    "submit": "Delegate a brief to a mounted workbench through agentos up",
    "kill": "Cancel a live or blocked task",
    "review": "Inspect the request and current task revision",
    "approve": "Resume the reviewed worker revision once",
    "resume": "Answer a blocked question",
    "dismiss": "Discard ROOT's pending request and release its hold",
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


def request(cfg: KernelConfig, command: str, payload: dict[str, str], stdout: TextIO) -> int:
    if not service_owner(cfg):
        raise RuntimeBusyError("Start agentos up for background work")
    scrubber = node_scrubber(cfg)
    clean = {key: scrubber.scrub(val) for key, val in payload.items()}
    with KernelDB(cfg.home / "runtime/kernel.sqlite", scrub_fn=scrubber.scrub, initialize=False) as db:
        eid = db.enqueue_inbox(
            priority=int(command in {"spawn", "message"}), source="operator", event_type=command,
            payload=json.dumps(clean, ensure_ascii=False),
        )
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
    raise TimeoutError(f"Request {eid} still pending. Check agentos inbox before retrying.")


type Console = Callable[[KernelRuntime], AbstractContextManager[Callable[[], None]]]


def run_service(home: str | None, *, require_telegram: bool = False, console: Console | None = None) -> int:
    stop = threading.Event()
    with KernelRuntime.open(home, owner="service") as rt, ExitStack() as stack:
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
        if checkout / "src/agentos_adapters" != Path(__file__).resolve().parent or not (
            checkout / "toolbox/mission.py"
        ).is_file():
            raise ValueError("Mission Control requires the matching source checkout; run uv sync --frozen there")
        sys.path.insert(0, str(checkout))
        try:
            from toolbox.mission import serve
        finally:
            sys.path.pop(0)
        os.umask(0o077)
        return run_service(args.home, console=lambda rt: serve(
            rt, schedule=args.schedule, remember=args.memory, vec=Path(args.vec) if args.vec else None))
    if cmd == "up" and (args.memory or args.schedule or args.vec):
        raise ValueError("Use --mission to enable operator services")
    if cmd in {"up", "telegram"}:
        return run_service(args.home, require_telegram=cmd == "telegram")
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
                print(f"Watch {wid} saved. Checks run while agentos up is active.")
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
            raise RuntimeBusyError("Start agentos up first")
        if cmd == "dismiss":
            runtime.db.set_meta("approval_hold", "")
            print("Request dismissed. No action was authorized.")
        else:
            print(runtime.procmgr.control(pid, cmd, operator=True))
    return 0
