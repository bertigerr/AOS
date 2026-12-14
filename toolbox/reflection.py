"""Operator side of the isolated, asynchronous reflection boundary."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from agentos_adapters import memory as index
from toolbox.memory import Ledger, Row, field, identifier

FIELDS = ("id", "model", "basis", "choice", "alternatives", "exposed")


def evaluate(episodes: list[Row]) -> Row | None:
    binary = shutil.which("bwrap", path=os.defpath)
    if not binary:
        raise ValueError("Isolated reflection requires bubblewrap")
    script = Path(__file__).with_name("reflect.py").resolve()
    args = [binary, "--die-with-parent", "--unshare-all", "--unshare-user", "--disable-userns", "--new-session",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind", str(script), "/reflect.py", "/usr/bin/python3", "-I", "-S", "/reflect.py"]
    projection = [{k: e[k] for k in FIELDS} for e in episodes]
    proc = subprocess.run(args, cwd="/", env={"LC_ALL": "C.UTF-8"}, shell=False, timeout=15,
                          input=json.dumps(projection).encode(), capture_output=True)
    if proc.returncode:
        raise ValueError("Reflection isolation or evaluation failed")
    result: Row | None = json.loads(proc.stdout)
    if result is not None:
        ids = {e["id"] for e in projection}
        if (result["status"] not in ("open", "active", "weakened", "retired")
                or not ids.issuperset(result["support"] + result["contrary"])):
            raise ValueError("Unbound reflection")
    return result


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def reflect(ledger: Ledger) -> list[Row]:
    """Take a snapshot, release locks, evaluate, then reject any change before publishing."""
    with ledger.edit() as rows:
        digest = index.fingerprint(ledger.cfg.home)
    allowed = {index.scope(ledger.cfg, n) for n in ("global", *ledger.cfg.mounts)}
    groups: dict[tuple[str, str, str], list[Row]] = defaultdict(list)
    previous: dict[tuple[str, str, str], Row] = {}
    for item in rows:
        if item["scope"] not in allowed or item["kind"] not in ("episode", "version"):
            continue
        key = item["scope"], item["layer"], item["topic"]
        if item["kind"] == "version":
            previous[key] = item
        else:
            groups[key].append(item)
    updates = []
    for group, episodes in groups.items():
        scope, layer, topic = group
        prior = previous.get(group, {})
        episodes.sort(key=lambda e: e["events"][-1])
        batch = identifier([e["id"] for e in episodes])
        if prior.get("batch") == batch or not any(e["basis"] == "choice" for e in episodes):
            continue
        assessment = evaluate(episodes)
        if not assessment:
            continue
        before = prior.get("id")
        actor = "I" if layer == "Personality" else "Together we"
        choice = assessment["choice"]
        claim = f"{actor} tend to choose {choice} ({topic})."
        if before and prior["model"] != assessment["model"]:
            assessment["reason"] = "New model; previous support is not inherited. " + assessment["reason"]
        elif before and prior["choice"] != choice and assessment["status"] in ("active", "weakened"):
            assessment["reason"] = "Replaced the prior view after independent choices. " + assessment["reason"]
        links = assessment["support"] + assessment["contrary"] + ([before] if before else [])
        updates.append(dict(kind="version", id=identifier(group, batch, before), scope=scope, layer=layer,
                            at=now(), topic=topic, previous=before, claim=claim, batch=batch, links=links,
                            falsifier=f"Choosing another option when {choice} is available.", **assessment))
    if updates:
        with ledger.edit() as latest:
            if digest != index.fingerprint(ledger.cfg.home):
                raise ValueError("History changed during reflection")
            for update in updates:
                latest.append(update)
                invite(latest, update)
    return updates


def invite(rows: list[Row], version: Row) -> None:
    """Curiosity creates a discussion record only, never an inbox job."""
    thread = identifier("question", version["scope"], version["layer"], version["topic"])
    previous = next((r for r in reversed(rows) if r.get("thread") == thread and r["who"] == "assistant"), None)
    if previous:
        before = next(r for r in rows if r["id"] == previous["links"][-1])
        if (before["support"], before["contrary"]) == (version["support"], version["contrary"]):
            return
        text = f'New evidence: {version["claim"]} {version["reason"]} Revisit this interpretation?'
        rows.append(dict(kind="response", thread=thread, id=identifier(thread, version["id"]), who="assistant",
                         action="revisit", at=now(), text=text, scope=version["scope"], links=[thread, version["id"]]))
    else:
        text = f'{version["claim"]} Could this be situational? {version["falsifier"]}'
        rows.append(dict(kind="question", thread=thread, id=thread, who="assistant", action="invite",
                         at=now(), text=text, scope=version["scope"], links=[version["id"]]))


def respond(ledger: Ledger, thread: str, action: str, text: str = "") -> Row:
    if action not in ("talk", "defer", "view", "resolve"):
        raise ValueError("A discussion is not an approval")
    with ledger.edit() as rows:
        prior = [r for r in rows if r.get("thread") == thread]
        if not prior or prior[0]["kind"] != "question":
            raise ValueError("Unknown discussion")
        scope = prior[0]["scope"]
        note = ledger.scrub(field(text, 3000)) if action in ("view", "resolve") else ""
        item = dict(kind="response", id=identifier(thread, len(prior)), thread=thread,
                    who="pilot", at=now(), action=action, text=note, scope=scope, links=[thread, prior[-1]["id"]])
        rows.append(item)
        return item


def questions(rows: list[Row]) -> list[Row]:
    threads: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        if row["kind"] in ("question", "response"):
            threads[row["thread"]].append(row)
    return [{"id": key, "status": items[-1]["action"], "messages": items}
            for key, items in threads.items() if items[-1]["action"] != "resolve"]
