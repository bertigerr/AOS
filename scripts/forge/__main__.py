"""Local Forge tools. Offline acceptance demos and decision audits."""
from __future__ import annotations

import argparse
import json
import re
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import agy, audit_cli, pi, roster
from .pairing import Budget, Decision, Route, plan
from .review import Client, review
from .workspace import ACTOR, WorkspaceError, _bd, _command, git, prepare, recover

# These tiny executables consume actual adapter argv in /work. Neither knows
# about the host, credentials, the staging checkout or the other client's log.
PI = """
import json, sys
from pathlib import Path
args = sys.argv[1:]
request = json.loads(Path("forge-request.json").read_bytes())
session = "fixture-dev"
fix = bool(request["findings"])
if fix:
    assert args[args.index("--session")+1] == session
    assert request["findings"][0]["path"] == "src/answer.py"
else:
    assert "--session" not in args
if request["title"] == "Quarantine":
    path = Path("src/answer.py")
    code = path.read_text()
    if fix:
        code = code.replace("delivered_at IS NULL", "delivered_at IS NULL AND target NOT GLOB 'held:*'")
    else:
        code = code.replace("status!='DONE'", "status!='DONE' AND status NOT GLOB 'HELD:*'")
    path.write_text(code)
else:
    answer = 42 if fix else 41
    Path("src/answer.py").write_text(f"answer = {answer}\\n")
print(json.dumps({"type": "session", "id": session}))
print(json.dumps({"type": "message_update", "usage": {"totalTokens": 101}}))
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "provider": "fixture",
    "model": args[args.index("--model")+1], "content": [{"type":"text","text":"edited"}],
    "stopReason": "stop", "usage": {"totalTokens": 101}}}))
print(json.dumps({"type": "agent_end", "willRetry": False}))
print(json.dumps({"type": "agent_settled", "aborted": False}))
"""
AGY = """
import json, sys
from pathlib import Path
args = sys.argv[1:]
assert "--conversation" not in args
assert {p.name for p in Path.cwd().iterdir()} == {"forge-request.json"}
req = json.loads(Path("forge-request.json").read_bytes())
binding, packet = req["binding"], req["packet"]
sid = "fixture-review-" + str(binding["round"])
code = packet["changes"]["src/answer.py"]["after"]["text"]
reason = "Read the assigned integer."
if packet["title"] == "Quarantine":
    import sqlite3
    reason = "Quarantine twice and compare undelivered recipients and pending statuses."
    db = sqlite3.connect(":memory:")
    db.executescript('''
    CREATE TABLE inbox_queue(status);
    INSERT INTO inbox_queue VALUES ('DISPATCHING'), ('DONE');
    CREATE TABLE deliveries(target, delivered_at);
    INSERT INTO deliveries VALUES ('cli',NULL), ('cli',1);
    ''')
    import ast
    statements = [ast.literal_eval(n.args[0]) for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Call)]
    for _ in range(2):
        for statement in statements:
            db.execute(statement)
    ok = (db.execute("SELECT status FROM inbox_queue").fetchall() == [("HELD:DISPATCHING",), ("DONE",)]
          and db.execute("SELECT target FROM deliveries").fetchall() == [("held:cli",), ("cli",)])
else:
    ok = code == "answer = 42\\n"
verdict = {**binding, "decision": "approve" if ok else "reject", "findings": [] if ok else [
    {"path":"src/answer.py", "criterion":packet["criteria"], "reproduce":reason}]}
print(json.dumps({"event":"init", "conversation_id":sid, "init":{"model":args[args.index("--model")+1]}}))
print(json.dumps({"event":"result", "result":{"conversation_id":sid, "status":"SUCCESS",
    "response":json.dumps(verdict), "usage":{"total_tokens":25}}}))
"""


def _developer(route: Route) -> list[str]:
    args = pi.argv("Read forge-request.json", provider="fixture", model=route.model,
                   resume=route.session is not None, session=route.session)
    return ["python3", "-I", "-c", PI, *args]


def _reviewer(route: Route) -> list[str]:
    return ["python3", "-I", "-c", AGY, *agy.argv("Read forge-request.json", model=route.model)]


def _snapshot(now: int, independent: bool) -> bytes:
    common = {"pool": "demo", "authorized": True, "verified": True}
    bucket = {"id": "window", "window": "hour", "remaining_amount": 10,
              "reset_time": datetime.fromtimestamp(now + 3600, UTC).isoformat()}
    data = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [{"buckets": [bucket]}]}}}
    return json.dumps({
        "max_age": 300,
        "catalogs": {"pi": "provider model context max-out thinking images\nfixture one 1K 1K no no",
                     "agy": "two  Fixture"},
        "routes": [dict(common, runner="pi", provider="fixture", model="one", family="first"),
                   dict(common, runner="agy", model="two", family="second" if independent else "first")],
        "pools": {"demo": {"source": "agy", "bucket": "window", "observed": now, "data": data}},
    }).encode()


def _boundary(parent: Path) -> bool:
    # Some sandboxes create empty .git mount points even above the temporary directory.
    # Gitfiles, links and nonempty directories may represent real or interrupted checkouts.
    marker, db = parent / ".git", parent / ".beads"
    if db.exists() or db.is_symlink() or marker.is_symlink():
        return True
    try:
        return next(marker.iterdir(), None) is not None
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return True


HOLD = """import sqlite3


def hold(db: sqlite3.Connection) -> None:
    db.execute("UPDATE inbox_queue SET status='HELD:'||status WHERE status!='DONE'")
    db.execute("UPDATE deliveries SET target='held:'||target WHERE delivered_at IS NULL")
"""
ONCE = """import sqlite3

from answer import hold


def test_pending() -> None:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE inbox_queue(status)")
    db.execute("CREATE TABLE deliveries(target, delivered_at)")
    db.execute("INSERT INTO inbox_queue VALUES ('PENDING')")
    hold(db)
    assert db.execute("SELECT status FROM inbox_queue").fetchone()[0] == "HELD:PENDING"
    db.close()
"""


def _init(root: Path, bead: str, *, continuity: bool = False) -> None:
    if not re.fullmatch("demo-[a-z0-9]+", bead) or any(_boundary(p) for p in root.parents):
        raise WorkspaceError("Use a demo-* ID and a new location outside any repository")
    root.mkdir(mode=0o700)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", ACTOR)
    git(root, "config", "user.email", "fixture@example.invalid")
    title, criteria = ("Quarantine", "Hold pending events and unsent deliveries exactly once across repeated snapshots."
                       ) if continuity else ("Set answer", "The answer must equal 42.")
    for name, text in {
        "scripts/__init__.py": "", "toolbox/__init__.py": "",
        "src/answer.py": HOLD if continuity else "answer = 0\n",
        "tests/test_type.py": ONCE if continuity else
            "from answer import answer\n\n\ndef test_ok() -> None:\n    assert type(answer) is int\n",
        "AGENTS.md": "Run Ruff, strict mypy and pytest. Do not approve on tests alone.",
        "ARCHITECTURE.md": criteria,
    }.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(text)
    git(root, "add", "src", "tests", "scripts", "toolbox", "AGENTS.md", "ARCHITECTURE.md")
    git(root, "commit", "-qm", "Synthetic base")
    _command(root, "bd", "--sandbox", "--actor", ACTOR, "init", "-p", "demo", "--non-interactive",
             "--skip-hooks", "--skip-agents", "-q")
    _command(root, "bd", "--sandbox", "--actor", ACTOR, "create", title, "--type=task",
             "--description=Edit src/answer.py", "--acceptance=" + criteria, "--id=" + bead)


def demo(root: Path, bead: str, *, independent: bool, dry_run: bool, continuity: bool = False) -> dict[str, Any]:
    snapshot = _snapshot(int(time.time()), independent)

    def select() -> Decision:
        current = roster.inspect(snapshot, now=int(time.time()), installed=frozenset({"pi", "agy"}))
        return plan(current.routes[:1], current.routes[1:], current.capacity,
                    {("demo", "window"): Budget("count", 3, 3, 1, 1)}, now=current.now, max_age=current.max_age)

    decision = select()
    if not decision.pair or dry_run:
        return {"bead": bead, "status": "planned" if decision.pair else "wait", "reason": decision.reason}
    root = root.resolve()
    started = time.monotonic()
    _init(root, bead, continuity=continuity)
    work = prepare(root, bead)
    result = review(work, scope=frozenset({"src/answer.py"}), select=select,
                    clients={"pi": Client(_developer, pi.decode), "agy": Client(_reviewer, agy.decode)},
                    deadline=time.monotonic() + 180, max_tokens=500)
    row = work.verify()
    summary = f"Offline fixture: {result.status}, {len(result.attempts)} attempts; digest {result.digest or 'none'}."
    _bd(root, "update", bead, "--if-revision=" + row["revision"], "--append-notes=" + summary,
        "--set-metadata=forge_state=" + result.status)
    return {**asdict(result), "bead": bead, "elapsed_s": round(time.monotonic() - started, 2),
            "run": work.run_id, "worktree": str(work.path), "base": work.base}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("demo", help="Create one synthetic task outside any existing repository")
    run.add_argument("root", type=Path)
    run.add_argument("--bead", default="demo-answer")
    run.add_argument("--continuity", action="store_true", help="Exercise recovery quarantine on synthetic SQLite")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--no-reviewer", action="store_true", help="Simulate two clients from the same model family")
    inspect = commands.add_parser("inspect", help="Inspect a known run without replay")
    inspect.add_argument("root", type=Path)
    inspect.add_argument("bead")
    inspect.add_argument("run")
    audit_cli.configure(commands.add_parser("audit", help="Independent decision audits and operator feedback"))
    args = parser.parse_args()
    if args.command == "audit":
        return audit_cli.main(args, _boundary)
    try:
        if args.command == "inspect":
            work = recover(args.root, args.bead, args.run)
            result = {"status": "inspect", "worktree": str(work.path), "branch": work.branch,
                      "base": work.base, "dirty": bool(git(work.path, "status", "--porcelain"))}
        else:
            result = demo(args.root, args.bead, independent=not args.no_reviewer, dry_run=args.dry_run,
                          continuity=args.continuity)
    except (OSError, WorkspaceError, ValueError) as exc:
        result = {"status": "stop", "reason": type(exc).__name__, "action": "inspect before retrying"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("reviewed", "planned", "inspect") else 2


if __name__ == "__main__":
    raise SystemExit(main())
