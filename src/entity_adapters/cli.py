"""Command-line interface for AgentOS (`entity init`, `entity chat`, `entity telegram`)."""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import secrets
import shlex
import shutil
import sqlite3
import sys
import time
import uuid
import warnings
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qs, urlencode, urlsplit

from entity import __version__, memory, meter
from entity.config import (
    KernelConfig,
    WorkbenchManifest,
    atomic_write_text,
    edit_root_settings,
    init_agentos_home,
    mount_workbench,
    resolve_agentos_home,
    resolve_secret_ref,
)
from entity.daemon import HomeRuntimeLock, RuntimeBusyError
from entity.db import KernelDB
from entity.model import LLMClient, LLMError
from entity_adapters import http, onboarding, pilot_log, telegram
from entity_adapters.bug_report import report_crash, save_report
from entity_adapters.operator import COMMANDS, diagnose, node_scrubber, operator_command, request, service_owner
from entity_adapters.runtime import open_runtime


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="entity", description="AgentOS supervisor CLI")
    parser.add_argument("--version", action="version", version=f"entity {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    update = sub.add_parser("update", help="Check, install or roll back an Entity update")
    update.add_argument("--home")
    update.add_argument("--check", action="store_true", help="Check only; do not install")
    target = update.add_mutually_exclusive_group()
    target.add_argument("--channel", choices=("stable", "dev"), help="Latest stable release (default) or main")
    target.add_argument("--version", help="Install a specific published version, e.g. 0.2.3")
    target.add_argument("--rollback", action="store_true", help="Return to the previous installation")
    update.add_argument("--restore-db", action="store_true", help="Also revert SQLite history with --rollback")
    p_setup = sub.add_parser("setup", help="Connect a model interactively, then open chat")
    p_setup.add_argument("--home")
    p_setup.add_argument("--no-chat", action="store_true", help="Exit after saving setup instead of opening chat")
    sub.add_parser("init", help="Initialize $AGENTOS_HOME and probe worker harnesses").add_argument(
        "--home", default=None)
    plan = sub.add_parser("chatgpt", help="Connect a ChatGPT plan directly to ROOT (no API key)")
    plan.add_argument("action", choices=("login", "status", "logout"))
    plan.add_argument("--home")
    plan.add_argument("--model", default="", help="Select a model slug from your account instead of prompting")
    plan.add_argument("--account", default="", help="Registration prefix from status, or new for another account")
    sub.add_parser("diagnose", help="Check local pilot readiness without provider calls").add_argument("--home")
    bug = sub.add_parser("bug", help="Send a report to the private bug inbox (use --local for a draft)")
    bug.add_argument("--local", action="store_true", help="Never send to the configured inbox")
    bug.add_argument("--home")
    bug.add_argument("--logs", action="store_true", help="Include times, IDs and statuses of the last 10 runs")
    bug.add_argument("description", nargs="*", help="What happened (omit private details)")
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
    p_model = sub.add_parser("model", help="Show, list, or switch the active ROOT model")
    p_model.add_argument("--home", default=None)
    mod_sub = p_model.add_subparsers(dest="model_action", required=True)
    mod_show = mod_sub.add_parser("show", help="Show current ROOT provider, model, endpoint, and authorization status")
    mod_show.add_argument("--home", default=argparse.SUPPRESS)
    mod_list = mod_sub.add_parser("list", help="Query available models from the configured provider or gateway")
    mod_list.add_argument("--home", default=argparse.SUPPRESS)
    mod_set = mod_sub.add_parser("set", help="Switch ROOT model in kernel.toml (and optionally authorize fresh epoch)")
    mod_set.add_argument("model", help="Target model ID (e.g. gemini-4-hydrogen, claude-sonnet-4-5)")
    mod_set.add_argument("--provider", choices=("anthropic", "openai_compat", "gemini"), default="")
    mod_set.add_argument("--base-url", default=None, help="Optional provider/gateway base URL")
    mod_set.add_argument("--api-key-ref", default=None, help="Optional secret ref (env://VAR or file:///path)")
    mod_set.add_argument("--window", type=int, default=0, help="Optional context_window_tokens override")
    mod_set.add_argument("--max-output", type=int, default=0, help="Optional max_output_tokens override")
    mod_set.add_argument(
        "--authorize",
        action="store_true",
        help="Immediately authorize fresh context for the new model (requires stopped owner)",
    )
    mod_set.add_argument("--home", default=argparse.SUPPRESS)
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
    p_wb_mount.add_argument(
        "--approve-brokers",
        action="store_true",
        help="Approve broker_skills declared in [toolbox].broker_skills of workbench.toml",
    )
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

    p_log = sub.add_parser("log", help="Read or write entries in the personal PILOT LOG journal")
    p_log.add_argument("--home")
    log_sub = p_log.add_subparsers(dest="log_action", required=True)
    log_add = log_sub.add_parser("add", help="Append a PILOT LOG entry")
    log_add.add_argument("--kind", choices=pilot_log.VALID_KINDS, default="note")
    log_add.add_argument("--title", required=True)
    log_add.add_argument("--body", required=True)
    log_add.add_argument("--scope", default="personal")
    log_add.add_argument("--tags", default="")
    log_add.add_argument("--task-id", default="")
    log_ls = log_sub.add_parser("list", help="List recent PILOT LOG entries")
    log_ls.add_argument("--kind", default="")
    log_ls.add_argument("--scope", default="")
    log_ls.add_argument("--day", default="")
    log_ls.add_argument("--limit", type=int, default=30)
    log_find = log_sub.add_parser("search", help="Search PILOT LOG entries")
    log_find.add_argument("query")
    log_find.add_argument("--kind", default="")
    log_find.add_argument("--scope", default="")
    log_find.add_argument("--limit", type=int, default=20)
    log_del = log_sub.add_parser("delete", help="Delete a PILOT LOG entry by ID")
    log_del.add_argument("entry_id")

    p_mem = sub.add_parser("memory", help="Rebuild or search the local cross-epoch memory index")
    p_mem.add_argument("--home", default=None)
    mem_sub = p_mem.add_subparsers(dest="memory_action", required=True)
    mem_re = mem_sub.add_parser("reindex", help="Rebuild memory_chunks/memory_fts from local sources")
    mem_re.add_argument("--home", default=argparse.SUPPRESS)
    mem_find = mem_sub.add_parser("search", help="Search the local cross-epoch memory index")
    mem_find.add_argument("query")
    mem_find.add_argument("--workbench", default="global", help="Scope: 'global' (default) or mounted workbench ID")
    mem_find.add_argument("--from", dest="date_from", default=None, help="Inclusive ISO start date/timestamp")
    mem_find.add_argument("--to", dest="date_to", default=None, help="Inclusive ISO end date/timestamp")
    mem_find.add_argument("--home", default=argparse.SUPPRESS)

    p_ref = sub.add_parser("reflect", help="Run cold LLM reflection over --verbose traces and closed epochs")
    p_ref.add_argument("--home", default=None)
    p_ref.add_argument("--epochs", type=int, default=3, help="Number of recent closed epochs to inspect (default: 3)")
    p_ref.add_argument("--events", action="append", default=[],
                       help="Specific verbose event IDs (comma-separated or repeatable)")

    p_diff = sub.add_parser("diff", help="Inspect, approve or reject pending reflection diffs")
    p_diff.add_argument("--home", default=None)
    diff_sub = p_diff.add_subparsers(dest="diff_action", required=True)
    diff_ls = diff_sub.add_parser("list", help="List pending diffs in runtime/staging/diffs")
    diff_ls.add_argument("--home", default=argparse.SUPPRESS)
    diff_sh = diff_sub.add_parser("show", help="Show a pending diff and its unified patch")
    diff_sh.add_argument("diff_id")
    diff_sh.add_argument("--home", default=argparse.SUPPRESS)
    diff_ok = diff_sub.add_parser("approve", help="Verify base hash and atomically apply a pending diff")
    diff_ok.add_argument("diff_id")
    diff_ok.add_argument("--home", default=argparse.SUPPRESS)
    diff_no = diff_sub.add_parser("reject", help="Discard a pending diff")
    diff_no.add_argument("diff_id")
    diff_no.add_argument("--home", default=argparse.SUPPRESS)

    p_skill = sub.add_parser("skill", help="Compile, inspect, test, approve or reject quarantined skills")
    p_skill.add_argument("--home", default=None)
    sk_sub = p_skill.add_subparsers(dest="skill_action", required=True)
    sk_distill = sk_sub.add_parser("distill", help="Compile traces/tasks/goal into a quarantined deterministic skill")
    sk_distill.add_argument("--workbench", required=True, help="Target mounted workbench ID")
    sk_distill.add_argument("--name", required=True, help="Skill slug (alphanumeric, -, _)")
    sk_distill.add_argument("--from-event", action="append", default=[],
                            help="Verbose event IDs (comma-separated or repeatable)")
    sk_distill.add_argument("--from-task", action="append", default=[],
                            help="Task PIDs from runtime/tasks/ (repeatable)")
    sk_distill.add_argument("--goal", default="", help="Explicit goal description for the compiled skill")
    sk_distill.add_argument("--home", default=argparse.SUPPRESS)
    sk_ls = sk_sub.add_parser("list", help="List quarantined skills in runtime/staging/skills")
    sk_ls.add_argument("--home", default=argparse.SUPPRESS)
    sk_sh = sk_sub.add_parser("show", help="Show quarantined skill files and diff against installed skill")
    sk_sh.add_argument("ref", help="<workbench>/<skill>")
    sk_sh.add_argument("--home", default=argparse.SUPPRESS)
    sk_test = sk_sub.add_parser("test", help="Run smoke.json cases for a quarantined skill inside offline bwrap")
    sk_test.add_argument("ref", help="<workbench>/<skill>")
    sk_test.add_argument("--home", default=argparse.SUPPRESS)
    sk_ok = sk_sub.add_parser("approve", help="Promote a quarantined skill into <workbench>/skills/<slug>/")
    sk_ok.add_argument("ref", help="<workbench>/<skill>")
    sk_ok.add_argument("--broker", action="store_true",
                       help="Also add <workbench>/<skill> to [security].broker_skills in kernel.toml")
    sk_ok.add_argument("--home", default=argparse.SUPPRESS)
    sk_no = sk_sub.add_parser("reject", help="Delete a quarantined skill draft")
    sk_no.add_argument("ref", help="<workbench>/<skill>")
    sk_no.add_argument("--home", default=argparse.SUPPRESS)

    for command, help_text in COMMANDS.items():
        client = sub.add_parser(command, help=help_text)
        client.add_argument("--home")
        if command == "up":
            client.add_argument("--verbose", action="store_true", help=trace_help)
            client.add_argument("--ui", action="store_true", help="Expose local 127.0.0.1 HTTP+SSE UI API")
            client.add_argument("--ui-port", type=int, default=7700, help="Port for --ui on 127.0.0.1 (default: 7700)")
            client.add_argument(
                "--ui-origin", action="append", default=[],
                help="Additional allowed Origin for --ui CORS (repeatable)",
            )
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
    stdout.write(msg)
    if report.db_path in report.created_files and report.home / "kernel.toml" in report.created_files:
        stdout.write("\nBefore your first chat, choose ONE option:\n"
                     "1. Continue with ChatGPT (eligible plans, no API key):\n"
                     f"   entity chatgpt login --home {shlex.quote(str(report.home))}\n"
                     "2. Use a provider API key (separate billing). Choose a provider in kernel.toml [root]:\n"
                     "  gemini         Google AI Studio   https://aistudio.google.com/api-keys\n"
                     "  anthropic      Claude Console     https://platform.claude.com/settings/keys\n"
                     "  openai_compat  OpenAI             https://platform.openai.com/api-keys\n"
                     "For a custom base_url, get the key and model from that service instead.\n"
                     "Set provider and model, then set AGENTOS_ROOT_API_KEY in the service environment.\n"
                     "Never paste a key into chat. Check locally before starting:\n"
                     f"  entity diagnose --home {shlex.quote(str(report.home))}\n\n"
                     "Optional tools found on this computer (sign-in and plan not checked):\n")
        tips = {
            "pi": "Pi: open /login to see supported plans and /model to select a model.",
            "codex": "Codex / ChatGPT: check sign-in with codex login status.",
            "claude_code": "Claude Code: check sign-in with claude auth status.",
            "agy": "Google Antigravity: check your quota with agy usage.",
        }
        for name, hint in tips.items():
            if report.detected_harnesses.get(name):
                stdout.write(f"  - {hint}\n")
        if shutil.which("gemini"):
            stdout.write("  - Gemini CLI: separate from the Gemini API key used for chat.\n")
        elif not any(report.detected_harnesses.values()):
            stdout.write("  None. No extra tools are needed for chat.\n")
    else:
        stdout.write("Detected worker harnesses:\n")
        for name, binary_path in report.detected_harnesses.items():
            stdout.write(f"  - {name}: {binary_path or 'not found'}\n")
    stdout.write(f"Return to this assistant after setup: entity chat --home {shlex.quote(str(report.home))}\n")
    return 0

def _chat_input(reader: Callable[[str], str]) -> tuple[str, str]:
    raw = reader("pilot> ")
    text = raw.strip()
    # A multiline paste is one message, even if its first line looks like a local command.
    return text, "" if "\n" in raw or "\r" in raw else text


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
    reader = input_fn or input
    if is_interactive and not combined and input_fn is None:
        try:
            import readline
        except ImportError:
            stderr.write("No readline: pipe multiline input to chat instead of pasting it.\n")
        else:
            readline.set_auto_history(False)
            if "GNU readline" in (readline.__doc__ or ""):
                readline.parse_and_bind("set enable-bracketed-paste on")

    def read_turn() -> tuple[str, str]:
        while True:
            line, command = _chat_input(reader)
            if command.split(maxsplit=1)[:1] != ["/bug"]:
                return line, command
            try:
                description = command.removeprefix("/bug").strip()
                flags = set()
                while description.split(maxsplit=1)[:1] in (["--logs"], ["--local"]):
                    flag, *rest = description.split(maxsplit=1)
                    flags.add(flag)
                    description = rest[0] if rest else ""
                save_report(home, description, stdout, logs="--logs" in flags, local="--local" in flags)
            except (OSError, ValueError, sqlite3.Error) as exc:
                stderr.write(f"Cannot save bug report: {exc}\n")

    def handle_reflect_slash(
        cfg_obj: KernelConfig, command: str, line: str, *, active_llm: LLMClient | None = None
    ) -> bool:
        from entity_adapters import reflect

        try:
            if command == "/diffs":
                diffs = reflect.list_diffs(cfg_obj)
                if not diffs:
                    stdout.write("No pending reflection diffs.\n")
                    return True
                for item in diffs:
                    stale_tag = " [STALE]" if item.get("stale") else ""
                    stdout.write(
                        f"- {item['id']}: {item['target']} ({item['category']}){stale_tag} — "
                        f"{item['rationale'][:120]}\n"
                    )
                stdout.write("Use /diff <id>, /approve <id|all>, or /reject <id|all>.\n")
                return True
            if command.startswith("/diff "):
                diff_id = line.split(None, 1)[1].strip()
                rec = reflect.show_diff(cfg_obj, diff_id)
                stdout.write(
                    f"Diff {rec['id']} -> {rec.get('target', '')} (stale={bool(rec.get('stale'))})\n"
                    f"Rationale: {rec.get('rationale', '')}\n{rec.get('unified_diff', '')}\n"
                )
                return True
            if command.startswith("/approve "):
                arg = line.split(None, 1)[1].strip()
                if arg == "all":
                    diffs = reflect.list_diffs(cfg_obj)
                    applied = 0
                    for item in diffs:
                        if item.get("stale"):
                            stdout.write(f"Skipped stale diff {item['id']} ({item['target']})\n")
                            continue
                        if item.get("target") == "identity/SOUL.md":
                            stdout.write(
                                f"Skipped {item['id']} (identity/SOUL.md requires explicit /approve {item['id']})\n"
                            )
                            continue
                        res = reflect.approve_diff(cfg_obj, str(item["id"]))
                        stdout.write(f"Approved {res['id']} -> {res['target']}\n")
                        applied += 1
                    if not applied:
                        stdout.write("No eligible pending diffs approved.\n")
                else:
                    res = reflect.approve_diff(cfg_obj, arg)
                    stdout.write(f"Approved {res['id']} -> {res['target']}\n")
                return True
            if command.startswith("/reject "):
                arg = line.split(None, 1)[1].strip()
                if arg == "all":
                    diffs = reflect.list_diffs(cfg_obj)
                    for item in diffs:
                        res = reflect.reject_diff(cfg_obj, str(item["id"]))
                        stdout.write(f"Rejected {res['id']} ({res['target']})\n")
                    if not diffs:
                        stdout.write("No pending reflection diffs.\n")
                else:
                    res = reflect.reject_diff(cfg_obj, arg)
                    stdout.write(f"Rejected {res['id']} ({res['target']})\n")
                return True
            if command == "/reflect":
                report = reflect.run_reflection(cfg_obj, epochs=3, llm=active_llm)
                staged = report.get("staged_diffs") or []
                stdout.write(f"Reflection summary: {report.get('summary', '')}\n")
                if staged:
                    for item in staged:
                        stdout.write(f"- {item['id']}: {item['target']} — {item['rationale'][:120]}\n")
                    stdout.write("Use /diff <id>, /approve <id|all>, or /reject <id|all>.\n")
                else:
                    stdout.write("No new diffs staged.\n")
                return True
        except (OSError, ValueError, FileNotFoundError, LLMError) as exc:
            stderr.write(f"Error: {exc}\n")
            return True
        return False

    def report_event(eid: int) -> None:
        stderr.write(f"[event_id={eid}]\n")

    trace = report_event if verbose else None
    try:
        rt_ctx = open_runtime(home, llm=llm, owner="cli:chat", verbose=verbose)
    except (RuntimeBusyError, FileNotFoundError, ValueError) as exc:
        if isinstance(exc, RuntimeBusyError) and service_owner(cfg := KernelConfig.load(home)):
            if combined:
                return request(cfg, "message", {"text": combined}, stdout, trace=trace)
            if is_interactive:
                while True:
                    try:
                        line, command = read_turn()
                    except (KeyboardInterrupt, EOFError):
                        return 0
                    if command in {"/quit", "/exit"}:
                        return 0
                    if command == "/settings":
                        stdout.write("Stop the service and run entity locally to edit settings.\n")
                    elif command == "/status":
                        request(cfg, "status", {}, stdout)
                    elif command == "/rotate" or command.startswith("/rotate "):
                        request(cfg, "hot_rotate", {"note": line.removeprefix("/rotate").strip()}, stdout)
                    elif handle_reflect_slash(cfg, command, line):
                        continue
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
        interactive_ui = stdin.isatty() and stdout.isatty() and input_fn is None
        greeting = ""
        if interactive_ui:
            try:
                greeting = onboarding.terminal(rt, stdin, stdout)
            except (EOFError, KeyboardInterrupt):
                return 0
        if rt.config.root.chatgpt_session:
            stdout.write("Using ChatGPT plan · Manage usage: https://chatgpt.com/settings/usage\n")
        stdout.write(
            f"AgentOS ROOT REPL · model={rt.config.root.model} — "
            "/settings, /model, /diffs, /reflect, /status, /bug, /rotate, /quit\n"
        )
        while True:
            try:
                if greeting:
                    line, command, greeting = greeting, "", ""
                    if interactive_ui:
                        entity_name = onboarding.preferences(rt.config.home / "identity/SOUL.md", onboarding.SOUL).get(
                            "name", "Entity"
                        )
                        stdout.write(f"\n◆ {entity_name}...\n")
                        stdout.flush()
                else:
                    line, command = read_turn()
                if command == "/settings":
                    if interactive_ui:
                        onboarding.terminal(rt, stdin, stdout, settings=True)
                    else:
                        stderr.write("/settings requires an interactive terminal.\n")
                    continue
            except (EOFError, KeyboardInterrupt):
                stdout.write("\n")
                return 0
            if not line:
                continue
            if command in {"/quit", "/exit"}:
                return 0
            if command == "/status":
                stdout.write(f"{rt.mmu.format_telemetry_footer()}\n")
                continue
            if command == "/model" or command.startswith("/model "):
                root_cfg = rt.config.root
                base = root_cfg.base_url or "(provider default)"
                stdout.write(
                    f"ROOT model: {root_cfg.provider}/{root_cfg.model} "
                    f"(base_url={base}, window={root_cfg.context_window_tokens}, "
                    f"soft_tokens={root_cfg.rotate_soft_tokens})\n"
                    "Use `entity model list` or `entity model set <model> --authorize` when stopped to switch.\n"
                )
                continue
            if command == "/rotate" or command.startswith("/rotate "):
                note = rt.scrubber.scrub(line.removeprefix("/rotate").strip() or "manual CLI hot-rotate")
                rt.db.enqueue_inbox(
                    priority=0, source="cli", event_type="hot_rotate",
                    payload=json.dumps({"note": note}, ensure_ascii=False))
                for notice in rt.process_p0_interrupts():
                    stdout.write(f"{notice}\n")
                continue
            if handle_reflect_slash(rt.config, command, line, active_llm=rt.llm):
                continue
            from entity_adapters import reflect as _reflect

            before_diffs = {item["id"] for item in _reflect.list_diffs(rt.config)}
            try:
                turn = rt.handle_user_message(line, channel="cli", on_enqueue=trace)
            except KeyboardInterrupt:
                rt.mmu.heal_dangling_tool_calls()
                stdout.write("\n[Interrupted]\n")
                continue
            except (LLMError, ValueError) as exc:
                stderr.write(f"Error: {exc}\n")
                continue
            stdout.write(f"\n{turn.reply_text}\n{rt.mmu.format_telemetry_footer()}\n")
            after_diffs = [item for item in _reflect.list_diffs(rt.config) if item["id"] not in before_diffs]
            if after_diffs:
                stdout.write(
                    f"[auto-reflect: {len(after_diffs)} new pending diff(s) ready — "
                    "use /diffs, /diff <id>, /approve <id>, or /reject <id>]\n"
                )
            stdout.write("\n")

def _cmd_workbench(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> int:
    try:
        if args.wb_command == "mount":
            from entity.config import add_broker_skill
            from entity.ctl import resolve_skill_dir, resolve_skill_entrypoint

            mf = mount_workbench(args.home, args.path)
            stdout.write(f"Mounted workbench '{mf.id}' ({mf.name}) -> {mf.root}\n")
            if mf.declared_broker_skills:
                if getattr(args, "approve_brokers", False):
                    approved: list[str] = []
                    for slug in mf.declared_broker_skills:
                        skill_dir, _ = resolve_skill_dir(mf, slug)
                        resolve_skill_entrypoint(skill_dir, slug)
                        ref = f"{mf.id}/{slug}"
                        add_broker_skill(args.home, ref)
                        approved.append(ref)
                    stdout.write(f"Approved broker skills: {', '.join(approved)}\n")
                else:
                    pending = ", ".join(f"{mf.id}/{s}" for s in mf.declared_broker_skills)
                    stdout.write(
                        f"Declared broker skills (not yet granted): {pending}\n"
                        "Inspect skills/ and re-run with --approve-brokers to authorize them.\n"
                    )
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

def _authorize(host: str, previous: dict[str, Any], *, on_url: Callable[[str], None] | None = None,
               ) -> tuple[str, str, dict[str, str]]:
    """Use a one-time local launch URL so the terminal never receives a returning ID token."""
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    start = "/start/" + secrets.token_urlsafe(24)
    callback: dict[str, str] = {}
    dynamic = "dynamic_agent_client"

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, format: str, *args: object) -> None:
            return  # Authorization codes and the one-time launch URL are not log data.

        def do_GET(self) -> None:
            request = urlsplit(self.path)
            if self.headers.get("Host") != authority:
                self.send_error(403)
                return
            if request.path == start:
                self.send_response(302)
                self.send_header("Location", url)
            elif request.path == "/auth/callback":
                values = parse_qs(request.query, keep_blank_values=True)
                if values.get("state") != [state] or any(len(v) != 1 for v in values.values()):
                    self.send_error(400)
                    return
                callback.update({k: v[0] for k, v in values.items()})
                self.send_response(200)
            else:
                self.send_error(404)
                return
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Return to the AgentOS terminal to finish sign-in.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        authority = f"127.0.0.1:{server.server_port}"
        redirect = f"http://{authority}/auth/callback"
        client = previous.get("client_id", dynamic)
        params = dict(client_id=client, ext_agent_host_id=host, response_type="code", redirect_uri=redirect,
                      scope=f"openid profile email offline_access resource.invoke {http.DIRECT}",
                      resource=http.RESOURCE, state=state, nonce=nonce,
                      code_challenge_method="S256", code_challenge=challenge)
        if client == dynamic:
            params["agent_name_hint"] = "AgentOS"
        elif previous.get("id_token"):
            params["id_token_hint"] = previous["id_token"]
        url = http.ISSUER + "/api/accounts/authorize?" + urlencode(params)
        launch = f"http://{authority}{start}"
        if on_url is not None:
            on_url(launch)
        else:
            print(f"Continue with ChatGPT in your browser: {launch}", flush=True)
        deadline = time.monotonic() + 180
        server.timeout = 1
        while not callback and time.monotonic() < deadline:
            server.handle_request()
    if not callback or "error" in callback or not callback.get("code"):
        raise ValueError("ChatGPT sign-in cancelled or timed out")
    issued = callback.get("client_id", client)
    if not issued or issued == dynamic or (client != dynamic and client != issued):
        raise ValueError("Missing or mismatched ChatGPT registration")
    return issued, nonce, dict(grant_type="authorization_code", code=callback["code"], code_verifier=verifier,
                               redirect_uri=redirect)


_API_PROVIDERS: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "2": ("openai_compat", "OpenAI", "https://platform.openai.com/api-keys", ("gpt-5", "gpt-5-mini", "gpt-4.1")),
    "3": (
        "anthropic",
        "Anthropic (Claude)",
        "https://platform.claude.com/settings/keys",
        ("claude-sonnet-4-5", "claude-opus-4-5", "claude-haiku-4-5"),
    ),
    "4": ("gemini", "Google Gemini", "https://aistudio.google.com/api-keys", ("gemini-2.5-pro", "gemini-2.5-flash")),
}


def _chatgpt_catalog(path: Path) -> dict[str, str]:
    """Slug -> display name for the models this ChatGPT account may pick."""
    headers = {"Authorization": "Bearer " + http.bearer(path, http.stdlib_http_transport)}
    status, raw = http.stdlib_http_transport("GET", http.RESOURCE + "/models", headers, b"", 20)
    if status != 200:
        raise ValueError(f"ChatGPT model list unavailable (HTTP {status}). Check plan and workspace access.")
    return {m["slug"]: str(m.get("display_name") or m["slug"]) for m in http.json_object(raw).get("models", [])
            if isinstance(m, dict) and m.get("visibility") == "list" and isinstance(m.get("slug"), str)}


def _choose_model(path: Path, desired: str) -> str:
    models = _chatgpt_catalog(path)
    if not models:
        raise ValueError("No ChatGPT models available to this account")
    if not desired:
        ordered = list(models)
        for number, (slug, label) in enumerate(models.items(), 1):
            suffix = " (default)" if number == 1 else ""
            print(f"  {number}. {label} ({slug}){suffix}")
        try:
            choice = input(f"Choose a model number [Enter = 1 ({ordered[0]})]: ").strip()
        except EOFError:
            raise ValueError("Use --model SLUG when running without interactive input") from None
        if not choice:
            desired = ordered[0]
        elif choice in {str(n) for n in range(1, len(models) + 1)}:
            desired = ordered[int(choice) - 1]
    if desired not in models:
        raise ValueError("Choose a model from this account's ChatGPT catalog")
    return desired


def _chatgpt(cfg: KernelConfig, action: str, model: str, account: str, *, in_setup: bool = False) -> None:
    """Mutating commands run under the node owner lock, never inside a SQLite transaction."""
    directory = cfg.home / "runtime/chatgpt"
    current = cfg.root.chatgpt_session
    saved = sorted(directory.glob("*.json"))
    if action == "status":
        print(f"ROOT: {cfg.root.provider} / {cfg.root.model}. Manage usage: {http.USAGE}")
        if not saved:
            print(f"No local ChatGPT registration. {http.LOGIN}")
        for path in saved:
            state = "connected locally" if http.registration(path).get("refresh_token") else "sign-in required"
            print(f"{'*' if path == current else '-'} {path.stem[:12]}: {state}")
        return
    selected = current
    if account:
        matches = [p for p in saved if p.stem.startswith(account)]
        if account != "new" and len(matches) != 1:
            raise ValueError("Select one account from entity chatgpt status or use --account new")
        selected = matches[0] if matches else None
    elif current is None and len(saved) == 1:
        selected = saved[0]
    elif current is None and saved:
        raise ValueError("Choose --account from entity chatgpt status")
    # Host-local credentials are intentionally omitted from a transferred node.
    if action == "login" and selected and not selected.exists():
        selected = None
    old = http.registration(selected) if selected else {}
    if action == "logout":
        if not selected:
            raise ValueError("No ChatGPT account selected")
        confirmed = False
        try:
            if refresh := old.get("refresh_token"):
                form = urlencode({"token": refresh, "token_type_hint": "refresh_token", "client_id": old["client_id"]})
                status, _ = http.stdlib_http_transport(
                    "POST", http.ISSUER + "/api/accounts/oauth/revoke",
                    {"Content-Type": "application/x-www-form-urlencoded"}, form.encode(), 15)
                confirmed = status == 200
        except LLMError:
            confirmed = False
        finally:
            http.clear_session(selected, old)
        print("Signed out." if confirmed else f"Signed out locally. Remote revocation not confirmed: {http.USAGE}")
        return
    http.openssl()
    config = cfg.home / "kernel.toml"
    original = config.read_text()
    host = directory / "host"
    if not host.exists():
        atomic_write_text(host, uuid.uuid4().urn)
    client, nonce, grant = _authorize(host.read_text(), old)
    path = http.exchange(directory, old, client, nonce, grant, http.stdlib_http_transport)
    choice = _choose_model(path, model)
    text = edit_root_settings(cfg.home, original, dict(provider="chatgpt", model=choice, chatgpt_account=path.stem,
                                                       base_url="", api_key_ref=""))
    if config.read_text() != original:
        raise ValueError("Configuration changed during sign-in. ROOT was not switched.")
    atomic_write_text(config, text)
    if in_setup:
        print(f"✓ Connected with ChatGPT plan: {choice}. Manage usage: {http.USAGE}")
    else:
        print(f"Using ChatGPT plan: {choice} ({path.stem[:12]}). Manage usage: {http.USAGE}\n"
              "No inference requested. Run entity diagnose; changed recipients need a fresh context grant.")


_SETUP_ERROR_HINTS: dict[str, str] = {
    "auth": "Gateway rejected the API key (HTTP 401/403).",
    "not_found": "Gateway did not expose a /models endpoint (HTTP 404).",
    "empty": "Gateway returned an empty model list.",
    "network": "Could not reach gateway (check URL, HTTPS_PROXY, or SSL_CERT_FILE).",
    "provider": "Gateway returned an unexpected HTTP response.",
    "invalid": "Invalid gateway URL or credentials.",
}


def _read_hidden_api_key() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass("API key (hidden; saved in a private file on this computer): ").strip()
        except getpass.GetPassWarning:
            raise ValueError("Cannot hide key input. Use an interactive terminal.") from None
    if not key or not key.isprintable():
        raise ValueError("Invalid API key")
    return key


def _choose_api_model(label: str, presets: tuple[str, ...]) -> str:
    print(f"{label} models:")
    for number, slug in enumerate(presets, 1):
        suffix = " (default)" if number == 1 else ""
        print(f"  {number}. {slug}{suffix}")
    raw = input(f"Model [Enter = {presets[0]}, 1-{len(presets)}, or type model ID]: ").strip()
    if not raw:
        return presets[0]
    if raw.isdigit() and 1 <= int(raw) <= len(presets):
        return presets[int(raw) - 1]
    if not raw.isprintable():
        raise ValueError("A model ID is required")
    return raw


def _choose_custom_model(rows: list[dict[str, str]]) -> str:
    shown = rows[:25]
    print(f"Available models ({len(rows)}):")
    for number, row in enumerate(shown, 1):
        ident = row["id"]
        label = row.get("label") or ident
        extra = f" — {label}" if label != ident else ""
        suffix = " (default)" if number == 1 else ""
        print(f"  {number}. {ident}{extra}{suffix}")
    if len(rows) > len(shown):
        print(f"  ... and {len(rows) - len(shown)} more (type any exact model ID)")
    raw = input(f"Model [Enter = {shown[0]['id']}, 1-{len(shown)}, or type model ID]: ").strip()
    if not raw:
        return shown[0]["id"]
    if raw.isdigit() and 1 <= int(raw) <= len(shown):
        return shown[int(raw) - 1]["id"]
    if not raw.isprintable() or any(ch.isspace() for ch in raw):
        raise ValueError("Invalid model ID")
    return raw


def _setup_custom_api(home: Path) -> bool:
    from entity_adapters import setup_flow

    raw_url = input("Base URL (e.g. https://gateway.example/v1): ").strip()
    if not raw_url:
        return False
    try:
        base_url = setup_flow._endpoint_url(raw_url)
    except setup_flow.SetupError:
        raise ValueError("Invalid Base URL (expected http:// or https:// URL)") from None
    if not base_url:
        raise ValueError("A Base URL is required for Custom API")

    print("Wire protocol:\n"
          "  1. openai_compat (default — LiteLLM, OpenRouter, vLLM, Ollama, OpenAI gateways)\n"
          "  2. anthropic (Claude-compatible gateway)\n"
          "  3. gemini (Gemini-compatible gateway)\n"
          "  4. auto-detect")
    proto_raw = input("Protocol [Enter = 1]: ").strip().lower()
    proto_map = {
        "": "openai_compat",
        "1": "openai_compat",
        "openai": "openai_compat",
        "openai_compat": "openai_compat",
        "2": "anthropic",
        "anthropic": "anthropic",
        "3": "gemini",
        "gemini": "gemini",
        "4": "custom",
        "auto": "custom",
        "auto-detect": "custom",
        "custom": "custom",
    }
    proto = proto_map.get(proto_raw)
    if proto is None:
        raise ValueError("Choose a protocol from 1 to 4")

    key = _read_hidden_api_key()
    print("Checking gateway models...", flush=True)
    provider = proto
    model = ""
    try:
        if proto == "custom":
            provider, rows = setup_flow.detect_models(base_url, key, transport=http.stdlib_http_transport)
            print(f"Detected protocol: {provider}")
        else:
            rows = setup_flow.list_models(proto, base_url, key, transport=http.stdlib_http_transport)
        model = _choose_custom_model(rows)
    except setup_flow.SetupError as exc:
        hint = _SETUP_ERROR_HINTS.get(exc.code, f"Gateway model discovery failed ({exc.code}).")
        print(f"! {hint}")
        if proto == "custom":
            provider = "openai_compat"
        manual = input("Enter model ID manually (or press Enter to cancel): ").strip()
        if not manual:
            return False
        if not manual.isprintable() or any(ch.isspace() for ch in manual):
            raise ValueError("Invalid model ID") from None
        model = manual

    config = home / "kernel.toml"
    original = config.read_text(encoding="utf-8")
    path = home / "runtime" / (secrets.token_hex(16) + ".key")
    text = edit_root_settings(home, original, dict(
        provider=provider,
        model=model,
        base_url=base_url,
        chatgpt_account="",
        api_key_ref="file://" + str(path),
    ))
    if config.read_text(encoding="utf-8") != original:
        raise ValueError("Configuration changed during setup; try again")
    atomic_write_text(path, key)
    atomic_write_text(config, text)
    print(f"✓ Connected: Custom API ({provider} / {model} @ {base_url})")
    return True


def _setup(home: Path) -> bool:
    from entity_adapters import setup_flow

    custom_saved = False
    lock = HomeRuntimeLock.acquire(home, owner="setup")
    try:
        if not (home / "kernel.toml").exists():
            init_agentos_home(home)
        cfg = KernelConfig.load(home)
        print(f"◆ Welcome to Entity · {home}\n"
              "Messages and assistant context go to the provider you choose.\n"
              "  1. Sign in with ChatGPT (eligible plans, no API key)\n"
              "  2. OpenAI API key\n  3. Anthropic (Claude) API key\n  4. Google Gemini API key\n"
              "  5. Custom API / Gateway (LiteLLM, OpenRouter, vLLM, self-hosted)\n"
              "API keys use separate billing. Press Enter to quit without connecting.")
        choice = input("Choose [1-5]: ").strip()
        if not choice:
            return False
        if choice == "1":
            _chatgpt(cfg, "login", "", "", in_setup=True)
        elif choice == "5":
            if not _setup_custom_api(home):
                return False
            custom_saved = True
        else:
            if choice not in _API_PROVIDERS:
                raise ValueError("Run entity setup and choose a number from 1 to 5")
            provider, label, key_url, presets = _API_PROVIDERS[choice]
            config = home / "kernel.toml"
            original = config.read_text()
            model = _choose_api_model(label, presets)
            path = home / "runtime" / (secrets.token_hex(16) + ".key")
            text = edit_root_settings(home, original, dict(provider=provider, model=model,
                                      base_url="", chatgpt_account="", api_key_ref="file://" + str(path)))
            print(f"Get a key here: {key_url}")
            key = _read_hidden_api_key()
            if config.read_text() != original:
                raise ValueError("Configuration changed during setup; try again")
            atomic_write_text(path, key)
            atomic_write_text(config, text)
            print(f"✓ Connected: {label} ({model})")
    except EOFError:
        return False
    finally:
        lock.release()

    if custom_saved:
        proof = setup_flow._context_proof(KernelConfig.load(home))
        if proof:
            try:
                confirm = input("Endpoint changed. Authorize a fresh context epoch now? [Y/n]: ").strip().lower()
            except EOFError:
                confirm = "n"
            if confirm in {"", "y", "yes"}:
                with open_runtime(home, owner="cli:setup") as rt:
                    rt.mmu.authorize(proof)
                print("✓ Fresh context epoch authorized.")
            else:
                print(f"Run later: entity context --home {shlex.quote(str(home))} --authorize {proof}")

    print(f"Next time: entity chat --home {shlex.quote(str(home))}" if home != resolve_agentos_home(None)
          else "Next time: entity")
    return True


def _run(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    words = list(sys.argv[1:] if argv is None else argv)
    if not words and sys.stdin.isatty():
        home = resolve_agentos_home(None)
        root = KernelConfig.load(home).root if (home / "kernel.toml").exists() else None
        if root and root.chatgpt_session:
            saved = root.chatgpt_session
            connected = saved.exists() and bool(http.registration(saved).get("refresh_token"))
        else:
            connected = bool(root and resolve_secret_ref(root.api_key_ref, required=False))
        words = ["chat" if connected else "setup"]
    args = parser.parse_args(words)
    try:
        return _dispatch(args, parser)
    except Exception as exc:
        if args.command != "bug":
            try:
                report_crash(getattr(args, "home", None), exc)
            except Exception as failure:
                # A reporting failure must not mask or retry the original operation.
                print(f"Crash report unconfirmed ({type(failure).__name__}).", file=sys.stderr)
        raise


def _dispatch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.command == "update":
        from entity_adapters.updater import run

        return run(args, resolve_agentos_home(args.home))
    if args.command in {"chat", "setup"} and sys.stdin.isatty() and sys.stderr.isatty():
        from entity_adapters.updater import notify

        notify()
    if args.command == "setup":
        if not sys.stdin.isatty():
            raise ValueError("Run entity setup in an interactive terminal")
        if not _setup(resolve_agentos_home(args.home)):
            return 0
        if getattr(args, "no_chat", False):
            return 0
        args = parser.parse_args(["chat"] + (["--home", args.home] if args.home else []))
    if args.command == "chatgpt":
        cfg = KernelConfig.load(args.home)
        lock = None if args.action == "status" else HomeRuntimeLock.acquire(cfg.home, owner="chatgpt")
        try:
            _chatgpt(cfg, args.action, args.model, args.account)
        finally:
            if lock:
                lock.release()
        return 0
    if args.command == "task":
        from entity_adapters import tasks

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
                from entity.db import digest

                meter.settle(db, args.op, actual=args.actual_micros, receipt=digest(args.receipt))
                meter.sync_worker(db, db.conn.execute("SELECT task FROM charges WHERE op=?", (args.op,)).fetchone()[0])
            report = meter.summary(db.conn, meter.policy(home))
            report["calls"] = [dict(r) for r in db.conn.execute(
                "SELECT op,task,price,actual,units,unit,state FROM charges WHERE window=?", (report["day"],))]
            print(json.dumps(report))
        return 0
    if args.command == "bug":
        return save_report(args.home, " ".join(args.description), sys.stdout, logs=args.logs, local=args.local)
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
                raise ValueError("Specify --event, --owner and --proof from entity reconcile")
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
        with open_runtime(args.home) as rt:
            if args.authorize:
                rt.mmu.authorize(args.authorize)
            print(json.dumps({"epoch": rt.mmu.epoch_id, "provider": rt.config.root.provider,
                              "model": rt.config.root.model, "recipient": rt.route,
                              "authorized": rt.route == rt.mmu.recipient == rt.db.get_meta("recipient")}))
        return 0
    if args.command == "model":
        return _cmd_model(args, stdout=sys.stdout)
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
    if args.command == "log":
        return _cmd_log(args, stdout=sys.stdout)
    if args.command == "memory":
        return _cmd_memory(args, stdout=sys.stdout)
    if args.command == "reflect":
        return _cmd_reflect(args, stdout=sys.stdout)
    if args.command == "diff":
        return _cmd_diff(args, stdout=sys.stdout)
    if args.command == "skill":
        return _cmd_skill(args, stdout=sys.stdout)
    parser.error(f"Unknown command: {args.command}")


def _cmd_log(args: argparse.Namespace, *, stdout: TextIO) -> int:
    home = resolve_agentos_home(args.home)
    action = args.log_action
    cfg_path = home / "kernel.toml"
    scrubber = node_scrubber(KernelConfig.load(home)) if cfg_path.is_file() else None
    result: dict[str, Any]
    if action == "add":
        tags = [t.strip() for t in str(args.tags).split(",") if t.strip()]
        entry = pilot_log.append_entry(
            home,
            kind=args.kind,
            title=args.title,
            body=args.body,
            scope=args.scope,
            tags=tags,
            by="pilot",
            task_id=args.task_id,
            scrubber=scrubber,
        )
        result = {"entry": entry.to_dict()}
    elif action == "list":
        items = pilot_log.list_entries(home, kind=args.kind, scope=args.scope, day=args.day, limit=args.limit)
        result = {"entries": [e.to_dict() for e in items]}
    elif action == "search":
        items = pilot_log.search_entries(home, args.query, kind=args.kind, scope=args.scope, limit=args.limit)
        result = {"entries": [e.to_dict() for e in items]}
    elif action == "delete":
        result = {"deleted": pilot_log.delete_entry(home, args.entry_id)}
    else:
        raise ValueError(f"Unknown log action: {action}")
    stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


def _cmd_memory(args: argparse.Namespace, *, stdout: TextIO) -> int:
    cfg = KernelConfig.load(args.home)
    scrubber = node_scrubber(cfg)
    with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
        if args.memory_action == "reindex":
            count = memory.reindex(cfg, db, scrubber)
            stdout.write(json.dumps({"reindexed_chunks": count}, ensure_ascii=False) + "\n")
            return 0
        if args.memory_action == "search":
            if not db.get_meta("memory_build") and memory.has_indexable_sources(cfg):
                memory.reindex(cfg, db, scrubber)
            query_args: dict[str, Any] = {"query": args.query, "workbench": args.workbench}
            if args.date_from is not None:
                query_args["from"] = args.date_from
            if args.date_to is not None:
                query_args["to"] = args.date_to
            result = memory.search(db, cfg, query_args, scrubber=scrubber, record_exposure=False)
            stdout.write(json.dumps(json.loads(result), ensure_ascii=False, indent=2) + "\n")
            return 0
    raise ValueError(f"Unknown memory action: {args.memory_action}")


def _parse_event_ids(raw_items: Sequence[str]) -> tuple[int, ...]:
    parsed: list[int] = []
    for item in raw_items:
        for part in item.replace(",", " ").split():
            if not part.isdigit():
                raise ValueError(f"Invalid event ID: {part!r}")
            parsed.append(int(part))
    return tuple(parsed)


def _cmd_reflect(args: argparse.Namespace, *, stdout: TextIO) -> int:
    from entity_adapters import reflect

    cfg = KernelConfig.load(args.home)
    report = reflect.run_reflection(cfg, epochs=args.epochs, events=_parse_event_ids(args.events))
    stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0


def _cmd_diff(args: argparse.Namespace, *, stdout: TextIO) -> int:
    from entity_adapters import reflect

    cfg = KernelConfig.load(args.home)
    action = args.diff_action
    if action == "list":
        stdout.write(json.dumps({"diffs": reflect.list_diffs(cfg)}, ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "show":
        stdout.write(json.dumps(reflect.show_diff(cfg, args.diff_id), ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "approve":
        stdout.write(json.dumps(reflect.approve_diff(cfg, args.diff_id), ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "reject":
        stdout.write(json.dumps(reflect.reject_diff(cfg, args.diff_id), ensure_ascii=False, indent=2) + "\n")
        return 0
    raise ValueError(f"Unknown diff action: {action}")


def _cmd_model(args: argparse.Namespace, *, stdout: TextIO) -> int:
    from entity_adapters import setup_flow

    cfg = KernelConfig.load(args.home)
    action = args.model_action
    if action == "show":
        report = diagnose(str(cfg.home))
        stdout.write(
            json.dumps(
                {
                    "provider": cfg.root.provider,
                    "model": cfg.root.model,
                    "base_url": cfg.root.base_url,
                    "context_window_tokens": cfg.root.context_window_tokens,
                    "max_output_tokens": cfg.root.max_output_tokens,
                    "rotate_soft_tokens": cfg.root.rotate_soft_tokens,
                    "auto_reflect_every_epochs": cfg.root.auto_reflect_every_epochs,
                    "context": report.get("context", ""),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        return 0
    if action == "list":
        if cfg.root.provider == "chatgpt":
            models = [cfg.root.model]
        else:
            api_key = resolve_secret_ref(cfg.root.api_key_ref)
            rows = setup_flow.list_models(
                cfg.root.provider,
                cfg.root.base_url,
                api_key,
                transport=http.stdlib_http_transport,
            )
            models = [row["id"] for row in rows]
        stdout.write(
            json.dumps(
                {
                    "provider": cfg.root.provider,
                    "base_url": cfg.root.base_url,
                    "active": cfg.root.model,
                    "models": models,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        return 0
    if action == "set":
        target_model = str(args.model).strip()
        if not target_model or len(target_model) > 255 or not target_model.isprintable():
            raise ValueError("Invalid target model name")
        if cfg.root.provider == "chatgpt" and not args.provider:
            raise ValueError("Use `entity chatgpt model --model SLUG` for ChatGPT plan accounts")
        lock = HomeRuntimeLock.acquire(cfg.home, owner="cli:model")
        try:
            cfg_path = cfg.home / "kernel.toml"
            original = cfg_path.read_text(encoding="utf-8")
            updates: dict[str, str | int] = {"model": target_model}
            if args.provider:
                updates["provider"] = args.provider
                updates["chatgpt_account"] = ""
            if args.base_url is not None:
                try:
                    updates["base_url"] = setup_flow._endpoint_url(str(args.base_url))
                except setup_flow.SetupError:
                    raise ValueError("Invalid base_url (expected http:// or https:// URL)") from None
            if getattr(args, "api_key_ref", None) is not None:
                ref = str(args.api_key_ref).strip()
                if ref and not ref.startswith(("env://", "file://")):
                    raise ValueError("api_key_ref must start with env:// or file://")
                updates["api_key_ref"] = ref
            if args.window > 0:
                updates["context_window_tokens"] = int(args.window)
            if getattr(args, "max_output", 0) > 0:
                updates["max_output_tokens"] = int(args.max_output)
            updated_toml = edit_root_settings(cfg.home, original, updates)
            atomic_write_text(cfg_path, updated_toml, mode=0o600)
        finally:
            lock.release()
        new_cfg = KernelConfig.load(cfg.home)
        authorized = False
        epoch = 1
        recipient = new_cfg.recipient()
        if args.authorize:
            with open_runtime(cfg.home) as rt:
                epoch = rt.mmu.epoch_id
                if rt.route != rt.mmu.recipient or rt.route != rt.db.get_meta("recipient"):
                    rt.mmu.authorize(f"{rt.mmu.epoch_id}:{rt.route}")
                epoch = rt.mmu.epoch_id
                authorized = rt.route == rt.mmu.recipient == rt.db.get_meta("recipient")
        else:
            report = diagnose(str(cfg.home))
            authorized = report.get("context") in ("authorized", "first start")
        hint = "" if authorized else f"entity context --home {cfg.home} --authorize {epoch}:{recipient}"
        stdout.write(
            json.dumps(
                {
                    "provider": new_cfg.root.provider,
                    "model": new_cfg.root.model,
                    "base_url": new_cfg.root.base_url,
                    "context_window_tokens": new_cfg.root.context_window_tokens,
                    "epoch": epoch,
                    "authorized": authorized,
                    "authorize_hint": hint,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        return 0
    raise ValueError(f"Unknown model action: {action}")


def _cmd_skill(args: argparse.Namespace, *, stdout: TextIO) -> int:
    from entity_adapters import skills

    cfg = KernelConfig.load(args.home)
    action = args.skill_action
    if action == "distill":
        report = skills.distill_skill(
            cfg,
            workbench=args.workbench,
            name=args.name,
            from_events=_parse_event_ids(args.from_event),
            from_tasks=tuple(args.from_task),
            goal=args.goal,
        )
        stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "list":
        stdout.write(json.dumps({"skills": skills.list_staged_skills(cfg)}, ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "show":
        stdout.write(json.dumps(skills.show_staged_skill(cfg, args.ref), ensure_ascii=False, indent=2) + "\n")
        return 0
    if action == "test":
        result = skills.test_staged_skill(cfg, args.ref)
        stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0 if result["passed"] else 1
    if action == "approve":
        stdout.write(
            json.dumps(skills.approve_staged_skill(cfg, args.ref, broker=args.broker), ensure_ascii=False, indent=2)
            + "\n"
        )
        return 0
    if action == "reject":
        stdout.write(json.dumps(skills.reject_staged_skill(cfg, args.ref), ensure_ascii=False, indent=2) + "\n")
        return 0
    raise ValueError(f"Unknown skill action: {action}")


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _run(argv)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. Check entity inbox before retrying.", file=sys.stderr)
        return 130
