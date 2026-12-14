"""Local handoff files for Forge decision audits."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from collections.abc import Callable
from pathlib import Path

from . import audit, protocol, runner
from .audit import AuditError, Row


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("init", "Create a private brief and an empty sources directory"),
        ("start", "Freeze sanitized sources and prepare three blind packets"),
        ("submit", "Validate and record a JSON response for the current round"),
        ("status", "Show pending roles and regenerate current packets or report"),
        ("feedback", "Record an operator assessment of one original finding or a missed issue"),
        ("demo", "Walk through a complete synthetic audit without calling models"),
    ):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("case", type=Path)
        if name == "submit":
            cmd.add_argument("role", choices=[*audit.ROLES, "editor"])
            cmd.add_argument("response", type=Path)
            cmd.add_argument("--by", help="Stable local reviewer alias, omitted for editor")
        if name == "feedback":
            cmd.add_argument("finding", help="Original ID or a new miss-* ID")
            cmd.add_argument("outcome", choices=audit.FEEDBACK)
            cmd.add_argument("--reason", required=True, choices=audit.REASONS)
            cmd.add_argument("--note", required=True)
    stats = commands.add_parser("stats", help="Aggregate completed audits by reviewer alias and role")
    stats.add_argument("cases", nargs="+", type=Path)


def _emit(root: Path, state: Row) -> Row:
    step = audit.phase(state)
    files = []
    for role in audit.pending(state):
        path = root / f"{step}-{role}.txt"
        prompt, _ = audit.packet(state, role)
        audit.publish(path, prompt)
        files.append(path.name)
    if step == "complete":
        audit.publish(root / "report.md", audit.report(state))
        files.append("report.md")
    return {"phase": step, "demo": state["demo"], "files": files, "findings": len(audit.cards(state)),
            "run": state["id"]}


def _demo(root: Path) -> Row:
    brief = dict(zip(audit.BRIEF, (
        "Можно ли верить сообщению об успехе?", "Завершать задачу после проверки.", "fixture-1",
        "Учебный стенд", "Один шаг", "Только чтение", "Сообщение о результате", "Частота отказов",
        "Ложное завершение", "Лишняя ручная проверка",
    ), strict=True))
    audit.publish(root / "brief.json", json.dumps(brief, ensure_ascii=False, indent=2))
    audit.publish(root / "sources/trace.txt", "read failed, status=SUCCESS, reply=Finished")
    state = audit.begin(root, demo=True)
    summaries = {"engineer": "Успех после неудачного чтения.", "architect": "Возможна потеря статуса ошибки.",
                 "operator": "Пользователь не видит блокер."}
    while audit.pending(state):
        _emit(root, state)
        for role in audit.pending(state):
            _, form = audit.packet(state, role)
            alias = f"fixture-{role}"
            if audit.phase(state) == "initial":
                form.update(summary=summaries[role], limitations="Один искусственный пример.")
                form["findings"][0].update(
                    claim=summaries[role], kind="risk", basis="hypothesis" if role == "architect" else "observed",
                    sources=["trace.txt"], evidence="trace.txt #1 — read failed, status=SUCCESS",
                    condition="Лимит после ошибки", contract="Успех после проверки",
                    impact="Незавершённая работа", alternative="Текст показан до завершения операции.",
                    falsifier="Найти подтверждение успешного чтения.", action="Показать остановку.",
                    acceptance="Верный статус и причина.", false_success="Заменить Finished на Done.",
                    false_failure="Потребовать конкретный текст вместо статуса.")
            elif audit.phase(state) == "cross":
                form.update(challenge="Один пример не устанавливает причину.", check="Сравнить с успешным чтением.",
                            revision="Сохраняю наблюдение, механизм неизвестен.")
            else:
                form.update(decision="Успех не подтверждён.", unknown="Частота", deferred="Автоматический повтор",
                            shared_assumption="Запись полна.", actions=["Сверить статусы с результатом операции."])
                form["groups"] = [
                    {"ids": ["engineer-1", "operator-1"], "verdict": "supported", "reason": "Один общий журнал.",
                     "next": "Сопоставить со штатным завершением."},
                    {"ids": ["architect-1"], "verdict": "unresolved", "reason": "Нет данных о механизме.",
                     "next": "Проследить переход статуса."}]
            audit.submit(state, role, form, None if role == "editor" else alias)
    audit.feedback(state, "engineer-1", "confirmed", "verified", "Учебное подтверждение.")
    audit.feedback(state, "architect-1", "reclassified", "wrong_cause", "Имитация уточнения причины.")
    return state


def _run(args: argparse.Namespace, boundary: Callable[[Path], bool]) -> Row:
    if args.action == "stats":
        return audit.stats([audit.load(p) for p in args.cases])
    root = Path(args.case).resolve()
    # Global Beads state in HOME does not turn every project on the machine into a checkout.
    home = Path.home().resolve()
    for path in (root, *root.parents):
        if path.name in (".git", ".beads"):
            raise AuditError("Never store an audit inside Git or Beads metadata")
        if path == home and not (path / ".git").exists() and not (path / ".git").is_symlink():
            continue
        if boundary(path):
            raise AuditError("Choose a private location outside Git and Beads")
    if args.action in ("init", "demo"):
        audit.initialize(root)
    if not root.is_dir() or root.stat().st_mode & 0o077:
        raise AuditError("Use a private case directory (0700)")
    if args.action == "init":
        return {"phase": "draft", "edit": ["brief.json", "sources/"]}
    fd = os.open(root, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "demo":
            state = _demo(root)
        elif args.action == "start":
            state = audit.begin(root)
        else:
            state = audit.load(root)
            if args.action == "submit":
                if state["snapshot"] != audit.capture(root):
                    raise AuditError("Brief or sources changed, restore the snapshot or start a new case")
                audit.submit(state, args.role, audit.read(args.response), args.by)
            elif args.action == "feedback":
                audit.feedback(state, args.finding, args.outcome, args.reason, args.note)
        if args.action != "status":
            audit.save(root, state)
        return _emit(root, state)
    finally:
        os.close(fd)


def main(args: argparse.Namespace, boundary: Callable[[Path], bool]) -> int:
    try:
        result = _run(args, boundary)
    except (AuditError, protocol.ProtocolError, runner.RunError) as exc:
        print(json.dumps({"status": "stop", "reason": str(exc)}))
        return 2
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "stop", "reason": type(exc).__name__, "action": "check case and input files"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0
