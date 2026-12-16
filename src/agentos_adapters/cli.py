"""Command-line interface for AgentOS (`agentos init`, `agentos chat`, `agentos telegram`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Sequence
from typing import TextIO

from agentos import __version__, meter
from agentos.config import KernelConfig, WorkbenchManifest, init_agentos_home, mount_workbench
from agentos.daemon import HomeRuntimeLock, KernelRuntime, RuntimeBusyError
from agentos.db import KernelDB
from agentos.llm import LLMClient, LLMError
from agentos_adapters import telegram
from agentos_adapters.operator import COMMANDS, diagnose, operator_command, request, service_owner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentos", description="AgentOS supervisor CLI")
    parser.add_argument("--version", action="version", version=f"agentos {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Initialize $AGENTOS_HOME and probe worker harnesses").add_argument(
        "--home", default=None)
    sub.add_parser("diagnose", help="Check local pilot readiness without provider calls").add_argument("--home")
    task = sub.add_parser("task", help="List open cards or inspect a task without calling a model")
    task.add_argument("--home")
    task.add_argument("--id")
    task.add_argument("--record", action="store_true", help="Read one owner-approved JSON record on stdin")
    budget = sub.add_parser("budget", help="Inspect usage or reconcile a call against an independent receipt")
    budget.add_argument("--home")
    budget.add_argument("--op", type=int)
    budget.add_argument("--actual-micros", type=int)
    budget.add_argument("--receipt")
    reconcile = sub.add_parser("reconcile", help="Inspect or resolve a held Telegram delivery")
    reconcile.add_argument("--home")
    reconcile.add_argument("--owner", type=int)
    reconcile.add_argument("--event", type=int)
    reconcile.add_argument("--proof")
    reconcile.add_argument("--decision", choices=("confirm", "cancel", "retry"))
    reconcile.add_argument("--accept-duplicate-risk", action="store_true")
    context = sub.add_parser("context", help="Inspect or authorize a fresh recipient with no prior history")
    context.add_argument("--authorize", metavar="EPOCH:DIGEST")
    context.add_argument("--home")
    p_chat = sub.add_parser("chat", help="Interactive console REPL or single-turn pipe chat with ROOT")
    p_chat.add_argument("prompt", nargs="*", help="Optional single-turn prompt (combines with piped stdin)")
    p_chat.add_argument("--home", default=None)
    p_telegram = sub.add_parser("telegram", help="Run stdlib Telegram Long-Polling bridge")
    p_telegram.add_argument("--home", default=None)
    trace_help = "Write private ROOT context, calls and replies to logs/verbose.jsonl"
    for cmd in (p_chat, p_telegram):
        cmd.add_argument("--verbose", action="store_true", help=trace_help)
    p_wb = sub.add_parser("workbench", help="Manage external workbench cartridges")
    wb_sub = p_wb.add_subparsers(dest="wb_command", required=True)
    p_wb_mount = wb_sub.add_parser("mount", help="Mount an external workbench by its workbench.toml")
    p_wb_mount.add_argument("path", help="Path to external workbench directory")
    p_wb_mount.add_argument("--home", default=None)
    p_wb_list = wb_sub.add_parser("list", help="List mounted workbenches")
    p_wb_list.add_argument("--home", default=None)
    watch = sub.add_parser("watch", help="Return once when a local text file changes")
    watch.add_argument("--home")
    actions = watch.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("cancel").add_argument("id", type=int)
    add = actions.add_parser("add")
    add.add_argument("workbench")
    add.add_argument("path")
    for option in ("--reason", "--decision", "--next-step"):
        add.add_argument(option, required=True)
    add.add_argument("--every", type=int, default=60, help="Poll interval in seconds")
    add.add_argument("--telegram", action="store_true", help="Send the diff to the configured Telegram owner")
    for command, help_text in COMMANDS.items():
        client = sub.add_parser(command, help=help_text)
        client.add_argument("--home")
        if command == "up":
            client.add_argument("--verbose", action="store_true", help=trace_help)
            client.add_argument("--mission", action="store_true", help="Enable Mission Control (source install)")
            client.add_argument("--memory", action="store_true", help="Reflect and reindex local memory on idle")
            client.add_argument("--schedule", action="store_true", help="Run due backups and monthly recovery drills")
            client.add_argument("--vec", help="Absolute path of a trusted sqlite-vec library")
        if command == "trigger":
            client.add_argument("name")
        if command in {"result", "kill", "review", "approve", "resume"}:
            client.add_argument("pid")
        if command == "resume":
            client.add_argument("answer")
        if command == "submit":
            client.add_argument("workbench")
            client.add_argument("brief")
            client.add_argument("--profile", default="")
    return parser

def _cmd_init(home: str | None, *, stdout: TextIO) -> int:
    report = init_agentos_home(home)
    stdout.write(f"Initialized AgentOS home: {report.home}\nSQLite WAL database:      {report.db_path}\n")
    msg = (
        f"Created {len(report.created_files)} file(s).\n"
        if report.created_files
        else "All Contour 2 files already present (idempotent no-op).\n"
    )
    stdout.write(msg + "Detected worker harnesses:\n")
    for name, binary_path in report.detected_harnesses.items():
        stdout.write(f"  - {name}: {binary_path or 'not found'}\n")
    return 0

def run_chat_cli(
    *, home: str | None, prompt_parts: Sequence[str], stdin: TextIO, stdout: TextIO, stderr: TextIO,
    llm: LLMClient | None = None, input_fn: Callable[[str], str] | None = None, verbose: bool = False,
) -> int:
    prompt_arg = " ".join(p for p in prompt_parts if p).strip()
    is_interactive = stdin.isatty() or input_fn is not None
    piped_text = "" if is_interactive else stdin.read().strip()
    combined = (
        f"{prompt_arg}\n\n<stdin>\n{piped_text}\n</stdin>"
        if (prompt_arg and piped_text)
        else (prompt_arg or piped_text)
    )
    def report_event(eid: int) -> None:
        stderr.write(f"[event_id={eid}]\n")

    trace = report_event if verbose else None
    try:
        rt_ctx = KernelRuntime.open(home, llm=llm, owner="cli:chat", verbose=verbose)
    except (RuntimeBusyError, FileNotFoundError, ValueError) as exc:
        if isinstance(exc, RuntimeBusyError) and service_owner(cfg := KernelConfig.load(home)):
            if combined:
                return request(cfg, "message", {"text": combined}, stdout, trace=trace)
            if is_interactive:
                reader = input_fn or input
                while True:
                    try:
                        line = reader("pilot> ").strip()
                    except (KeyboardInterrupt, EOFError):
                        return 0
                    if line in {"/quit", "/exit"}:
                        return 0
                    if line == "/status":
                        request(cfg, "status", {}, stdout)
                    elif line == "/rotate" or line.startswith("/rotate "):
                        request(cfg, "hot_rotate", {"note": line.removeprefix("/rotate").strip()}, stdout)
                    elif line:
                        request(cfg, "message", {"text": line}, stdout, trace=trace)
        stderr.write(f"Error: {exc}\n")
        return 1
    with rt_ctx as rt:
        if prompt_arg or piped_text or not is_interactive:
            if not combined:
                stderr.write("Error: empty chat input.\n")
                return 1
            try:
                turn = rt.handle_user_message(combined, channel="cli", on_enqueue=trace)
            except (LLMError, ValueError) as exc:
                stderr.write(f"Error: {exc}\n")
                return 1
            stdout.write(f"{turn.reply_text}\n")
            stderr.write(f"{rt.mmu.format_telemetry_footer()}\n")
            return int(turn.status == "stopped")
        reader = input_fn if input_fn is not None else input
        stdout.write(
            f"AgentOS ROOT REPL (epoch={rt.mmu.epoch_id}, model={rt.config.root.model}) "
            "— /status, /rotate [note], /quit\n"
        )
        while True:
            try:
                line = reader("pilot> ").strip()
            except (EOFError, KeyboardInterrupt):
                stdout.write("\n")
                return 0
            if not line:
                continue
            if line in {"/quit", "/exit"}:
                return 0
            if line == "/status":
                stdout.write(f"{rt.mmu.format_telemetry_footer()}\n")
                continue
            if line == "/rotate" or line.startswith("/rotate "):
                note = rt.scrubber.scrub(line.removeprefix("/rotate").strip() or "manual CLI hot-rotate")
                rt.db.enqueue_inbox(
                    priority=0, source="cli", event_type="hot_rotate",
                    payload=json.dumps({"note": note}, ensure_ascii=False))
                for notice in rt.process_p0_interrupts():
                    stdout.write(f"{notice}\n")
                continue
            try:
                turn = rt.handle_user_message(line, channel="cli", on_enqueue=trace)
            except KeyboardInterrupt:
                rt.mmu.heal_dangling_tool_calls()
                stdout.write("\n[Interrupted]\n")
                continue
            except (LLMError, ValueError) as exc:
                stderr.write(f"Error: {exc}\n")
                continue
            stdout.write(f"\n{turn.reply_text}\n{rt.mmu.format_telemetry_footer()}\n\n")

def _cmd_workbench(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    try:
        if args.wb_command == "mount":
            mf = mount_workbench(args.home, args.path)
            stdout.write(f"Mounted workbench '{mf.id}' ({mf.name}) -> {mf.root}\n")
            return 0
        if args.wb_command == "list":
            cfg = KernelConfig.load(args.home)
            if not cfg.mounts:
                stdout.write("No workbenches mounted.\n")
                return 0
            for wb_id, wb_path in sorted(cfg.mounts.items()):
                mf = WorkbenchManifest.load_optional(wb_id, wb_path)
                stdout.write(f"{wb_id}\t{mf.default_profile}\t{wb_path}\n")
            return 0
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        stderr.write(f"Error: {exc}\n")
        return 1
    return 1

def _run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "task":
        from agentos_adapters import tasks

        cfg = KernelConfig.load(args.home)
        change = json.loads(sys.stdin.read(8193)) if args.record else None
        lock = HomeRuntimeLock.acquire(cfg.home)
        try:
            with KernelDB(cfg.home / "runtime/kernel.sqlite") as db:
                if args.record:
                    if not args.id or not isinstance(change, dict):
                        raise ValueError("Specify a task and JSON object")
                    tasks.record(db, cfg, args.id, change)
                print(json.dumps(tasks.view(db, cfg, args.id), ensure_ascii=False))
        finally:
            lock.release()
        return 0
    if args.command == "budget":
        home = KernelConfig.load(args.home).home
        with KernelDB(home / "runtime/kernel.sqlite", initialize=False) as db:
            if args.op is not None:
                if args.actual_micros is None or not args.receipt:
                    raise ValueError("Supply both amount and receipt")
                from agentos.db import digest

                meter.settle(db, args.op, actual=args.actual_micros, receipt=digest(args.receipt))
                meter.sync_worker(db, db.conn.execute("SELECT task FROM charges WHERE op=?", (args.op,)).fetchone()[0])
            report = meter.summary(db.conn, meter.policy(home))
            report["calls"] = [dict(r) for r in db.conn.execute(
                "SELECT op,task,price,actual,units,unit,state FROM charges WHERE window=?", (report["day"],))]
            print(json.dumps(report))
        return 0
    if args.command == "diagnose":
        report = diagnose(args.home)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(bool(report["blockers"]))
    if args.command == "reconcile":
        cfg = KernelConfig.load(args.home)
        with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False) as db:
            if not args.decision:
                print(json.dumps(telegram.held(db)))
                return 0
            if not (args.event and args.owner and args.proof):
                raise ValueError("Specify --event, --owner and --proof from agentos reconcile")
            # Serialize with sendMessage: a hold also exists while a send is still in flight.
            try:
                lock = HomeRuntimeLock.acquire(cfg.home)
            except RuntimeBusyError:
                return request(cfg, "reconcile", {
                    "owner": str(args.owner), "event": str(args.event), "proof": args.proof,
                    "decision": args.decision, "risk": "yes" if args.accept_duplicate_risk else "no",
                }, sys.stdout)
            try:
                telegram.decide(db, args.owner, args.event, args.proof, args.decision, risk=args.accept_duplicate_risk)
                print(json.dumps(telegram.held(db)))
            finally:
                lock.release()
        return 0
    if args.command == "context":
        with KernelRuntime.open(args.home) as rt:
            if args.authorize:
                rt.mmu.authorize(args.authorize)
            print(json.dumps({"epoch": rt.mmu.epoch_id, "provider": rt.config.root.provider,
                              "model": rt.config.root.model, "recipient": rt.route,
                              "authorized": rt.route == rt.mmu.recipient == rt.db.get_meta("recipient")}))
        return 0
    if args.command == "init":
        return _cmd_init(args.home, stdout=sys.stdout)
    if args.command == "chat":
        return run_chat_cli(
            home=args.home, prompt_parts=args.prompt, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
            verbose=args.verbose)
    if args.command in COMMANDS or args.command in {"telegram", "watch"}:
        return operator_command(args)
    if args.command == "workbench":
        return _cmd_workbench(args, stdout=sys.stdout, stderr=sys.stderr)
    parser.error(f"Unknown command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _run(argv)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Check agentos inbox before retrying.", file=sys.stderr)
        return 130
