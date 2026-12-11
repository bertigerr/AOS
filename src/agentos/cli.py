"""Command-line interface for AgentOS (`agentos init`, `agentos chat`, ...)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from agentos.config import init_agentos_home


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentos", description="AgentOS supervisor CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize $AGENTOS_HOME (Contour 2) and probe worker harnesses")
    p_init.add_argument("--home", default=None, help="Override AGENTOS_HOME directory")
    return parser


def _cmd_init(home: str | None) -> int:
    report = init_agentos_home(home)
    sys.stdout.write(f"Initialized AgentOS home: {report.home}\n")
    sys.stdout.write(f"SQLite WAL database:      {report.db_path}\n")
    if report.created_files:
        sys.stdout.write(f"Created {len(report.created_files)} file(s).\n")
    else:
        sys.stdout.write("All Contour 2 files already present (idempotent no-op).\n")
    sys.stdout.write("Detected worker harnesses:\n")
    for name, binary_path in report.detected_harnesses.items():
        status = binary_path if binary_path is not None else "not found"
        sys.stdout.write(f"  - {name}: {status}\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "init":
        return _cmd_init(args.home)
    parser.error(f"Unknown command: {args.command}")
