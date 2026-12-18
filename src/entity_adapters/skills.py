"""Skill distillation, quarantine inspection, offline bwrap smoke testing, and Pilot approval."""
from __future__ import annotations

import ast
import difflib
import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from entity.config import (
    WB_ID_RE,
    KernelConfig,
    WorkbenchManifest,
    add_broker_skill,
    atomic_write_text,
    render_index_md,
)
from entity.ctl import SKILL_NAME_RE, resolve_skill_entrypoint, run_sandboxed_skill
from entity.db import utc_now_iso
from entity.model import ChatMessage, LLMClient, LLMRequest
from entity.sandbox import (
    REDACTED,
    SandboxViolationError,
    SecretScrubber,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
)
from entity_adapters import reflect
from entity_adapters.operator import node_scrubber

_TASK_PID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_MAX_SKILL_MD_BYTES = 32_000
_MAX_SCRIPT_BYTES = 64_000

_DISTILL_SYSTEM_PROMPT = """You are the deterministic skill compiler for Esquadra (AgentOS).
Convert a repeated workflow (from scrubbed verbose traces, task traces, or a clear goal) into a compact,
self-contained, deterministic Python 3.12 standard-library skill.

Return STRICT JSON only (no prose outside the JSON object) with this exact schema:
{
  "skill_md": "---\\nname: <slug>\\ndescription: <one-line description>\\n---\\n\\n# <Title>\\n...",
  "script_py": "from __future__ import annotations\\nimport sys\\n...",
  "smoke_cases": [
    {
      "name": "basic",
      "args": ["arg1"],
      "expected_exit_code": 0,
      "expect_stdout_contains": ["expected substring"],
      "expect_stdout_not_contains": []
    }
  ]
}

Hard rules:
1. script_py MUST use Python 3.12 standard library ONLY (zero third-party imports).
2. Parse explicit sys.argv arguments cleanly. NEVER use shell=True, os.system, os.popen, eval, or exec.
3. Keep output concise, deterministic, and secret-free. Exit 0 on success and non-zero with clear stderr on error.
4. SKILL.md MUST start with YAML frontmatter containing `name:` and a concise single-line `description:`,
   followed by argument contract and expected output.
5. smoke_cases MUST contain at least one real functional offline test case (for example default invocation over
   `/work` or representative non-help arguments). A smoke suite with only `--help`/`-h` is rejected.
6. Keep script_py concise and focused so the JSON output stays compact and valid.
"""


def staging_skills_dir(home: Path) -> Path:
    root = home / "runtime/staging/skills"
    if root.is_symlink():
        raise SandboxViolationError("Refusing to use symlinked staging skills directory")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ensure_within_directory(root, home)


def parse_skill_ref(ref: str) -> tuple[str, str]:
    clean = ref.strip()
    parts = clean.split("/")
    if len(parts) != 2 or not WB_ID_RE.fullmatch(parts[0]) or not SKILL_NAME_RE.fullmatch(parts[1]):
        raise ValueError(f"Expected '<workbench>/<skill>' reference, got {ref!r}")
    return parts[0], parts[1]


def _staged_skill_dir(cfg: KernelConfig, wb_id: str, slug: str) -> Path:
    base = staging_skills_dir(cfg.home)
    wb_dir = base / wb_id
    if wb_dir.is_symlink():
        raise SandboxViolationError(f"Symlinked staging workbench directory: {wb_id}")
    skill_dir = wb_dir / slug
    if skill_dir.is_symlink():
        raise SandboxViolationError(f"Symlinked staged skill directory: {wb_id}/{slug}")
    return ensure_within_directory(skill_dir, base)


def _installed_skill_dir(cfg: KernelConfig, wb_id: str, slug: str) -> Path:
    if wb_id not in cfg.mounts:
        raise ValueError(f"Unknown mounted workbench: {wb_id!r}")
    wb_root = cfg.mounts[wb_id].resolve()
    if not wb_root.is_dir():
        raise ValueError(f"Mounted workbench directory missing: {wb_id!r}")
    WorkbenchManifest.load_optional(wb_id, wb_root)
    skills_root = wb_root / "skills"
    if skills_root.is_symlink():
        raise SandboxViolationError(f"Symlinked workbench skills directory: {wb_id}/skills")
    target = skills_root / slug
    if target.is_symlink():
        raise SandboxViolationError(f"Symlinked installed skill directory: {wb_id}/skills/{slug}")
    resolved = ensure_within_directory(target, wb_root)
    s_dir = resolve_workbench_secrets_dir(wb_root)
    if resolved == s_dir or resolved.is_relative_to(s_dir):
        raise SandboxViolationError("Skill directory cannot overlap workbench secrets_dir")
    return resolved


def _check_no_symlinks_tree(root: Path) -> None:
    if root.is_symlink():
        raise SandboxViolationError(f"Symlink rejected: {root}")
    for current, dirs, files in os.walk(root, followlinks=False):
        cur_path = Path(current)
        for name in (*dirs, *files):
            if (cur_path / name).is_symlink():
                raise SandboxViolationError(f"Symlink rejected inside skill tree: {name}")


def _validate_script_py(script_py: str, scrubber: SecretScrubber) -> str:
    clean = script_py.rstrip() + "\n" if script_py.strip() else ""
    if not clean:
        raise ValueError("Compiled scripts/run.py cannot be empty")
    if len(clean.encode("utf-8")) > _MAX_SCRIPT_BYTES:
        raise ValueError(f"Compiled scripts/run.py exceeds {_MAX_SCRIPT_BYTES} bytes")
    if scrubber.scrub(clean) != clean or REDACTED in clean:
        raise ValueError("Refusing to stage or approve script containing secrets")
    try:
        tree = ast.parse(clean, filename="scripts/run.py")
    except SyntaxError as exc:
        raise ValueError(f"Compiled scripts/run.py has syntax error: {exc.msg} (line {exc.lineno})") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"system", "popen"}:
                raise ValueError(f"Unsafe shell invocation rejected in compiled skill: .{node.func.attr}()")
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    raise ValueError("Unsafe shell=True rejected in compiled skill")
    return clean


def _validate_skill_md(skill_md: str, scrubber: SecretScrubber) -> str:
    clean = skill_md.rstrip() + "\n" if skill_md.strip() else ""
    if not clean:
        raise ValueError("Compiled SKILL.md cannot be empty")
    if len(clean.encode("utf-8")) > _MAX_SKILL_MD_BYTES:
        raise ValueError(f"Compiled SKILL.md exceeds {_MAX_SKILL_MD_BYTES} bytes")
    if scrubber.scrub(clean) != clean or REDACTED in clean:
        raise ValueError("Refusing to stage or approve SKILL.md containing secrets")
    return clean


def _validate_smoke_cases(raw_cases: Any, scrubber: SecretScrubber) -> list[dict[str, Any]]:
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("Compiled skill must provide at least one smoke test case")
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_cases[:16]):
        if not isinstance(item, dict):
            raise ValueError(f"Smoke case #{idx} must be a JSON object")
        name = str(item.get("name") or f"case-{idx + 1}").strip()[:64]
        raw_args = item.get("args", [])
        if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            raise ValueError(f"Smoke case {name!r}: 'args' must be a list of strings")
        args = [scrubber.scrub(a) for a in raw_args[:64]]
        raw_rc = item.get("expected_exit_code", 0)
        if not isinstance(raw_rc, int) or isinstance(raw_rc, bool):
            raise ValueError(f"Smoke case {name!r}: 'expected_exit_code' must be an integer")
        raw_inc = item.get("expect_stdout_contains", [])
        raw_exc = item.get("expect_stdout_not_contains", [])
        if not isinstance(raw_inc, list) or not isinstance(raw_exc, list):
            raise ValueError(f"Smoke case {name!r}: stdout expectations must be lists of strings")
        validated.append(
            {
                "name": name,
                "args": args,
                "expected_exit_code": raw_rc,
                "expect_stdout_contains": [scrubber.scrub(str(s)) for s in raw_inc[:16] if str(s)],
                "expect_stdout_not_contains": [scrubber.scrub(str(s)) for s in raw_exc[:16] if str(s)],
            }
        )
    if not any(
        not case["args"] or any(arg.strip().lower() not in {"-h", "--help", "help"} for arg in case["args"])
        for case in validated
    ):
        raise ValueError("Compiled skill must include at least one non-help functional smoke test case")
    return validated


def _read_task_traces(home: Path, pids: Sequence[str], scrubber: SecretScrubber) -> list[dict[str, Any]]:
    tasks_root = home / "runtime/tasks"
    collected: list[dict[str, Any]] = []
    for pid in pids:
        clean_pid = pid.strip()
        if not _TASK_PID_RE.fullmatch(clean_pid):
            raise ValueError(f"Invalid task pid: {pid!r}")
        task_dir = tasks_root / clean_pid
        if task_dir.is_symlink() or not task_dir.is_dir():
            raise FileNotFoundError(f"Task directory not found: {clean_pid}")
        ensure_within_directory(task_dir, tasks_root)
        entry: dict[str, Any] = {"pid": clean_pid}
        for filename, limit in (("brief.md", 4000), ("trace.jsonl", 8000), ("result.md", 4000)):
            fpath = task_dir / filename
            if fpath.is_file() and not fpath.is_symlink():
                entry[filename] = scrubber.scrub(fpath.read_text(encoding="utf-8", errors="replace"))[:limit]
        collected.append(entry)
    return collected


def distill_skill(
    cfg: KernelConfig,
    *,
    workbench: str,
    name: str,
    from_events: Sequence[int] = (),
    from_tasks: Sequence[str] = (),
    goal: str = "",
    llm: LLMClient | None = None,
    scrubber: SecretScrubber | None = None,
) -> dict[str, Any]:
    """Compile a recurring workflow from traces/tasks/goal into quarantine staging."""
    wb_id, slug = parse_skill_ref(f"{workbench}/{name}")
    if wb_id not in cfg.mounts:
        raise ValueError(f"Unknown mounted workbench: {wb_id!r}")
    active_scrubber = scrubber or node_scrubber(cfg)

    verbose_events = (
        reflect._read_verbose_summaries(cfg.home, active_scrubber, event_ids=from_events) if from_events else []
    )
    if from_events and not verbose_events:
        raise ValueError(f"No matching events found in logs/verbose.jsonl for {list(from_events)}")
    task_traces = _read_task_traces(cfg.home, from_tasks, active_scrubber) if from_tasks else []
    clean_goal = active_scrubber.scrub(goal.strip())[:4000]
    if not verbose_events and not task_traces and not clean_goal:
        raise ValueError("Provide --from-event, --from-task, or --goal to distill a skill")

    existing: dict[str, str] = {}
    installed_dir = _installed_skill_dir(cfg, wb_id, slug)
    if installed_dir.is_dir():
        for rel in ("SKILL.md", "scripts/run.py"):
            cand = installed_dir / rel
            if cand.is_file() and not cand.is_symlink():
                existing[rel] = active_scrubber.scrub(cand.read_text(encoding="utf-8", errors="replace"))[:8000]

    prompt_payload = {
        "workbench": wb_id,
        "skill_name": slug,
        "goal": clean_goal,
        "verbose_events": verbose_events,
        "task_traces": task_traces,
        "existing_skill": existing,
    }
    user_payload = active_scrubber.scrub(json.dumps(prompt_payload, ensure_ascii=False, indent=2))
    request = LLMRequest(
        zone_a=_DISTILL_SYSTEM_PROMPT,
        zone_b="",
        messages=(ChatMessage(role="user", content=user_payload),),
        tools=(),
    )
    parsed = reflect.complete_json_with_retry(
        cfg, request, task=f"skill_distill:{wb_id}/{slug}", scrubber=active_scrubber, llm=llm
    )

    skill_md = _validate_skill_md(str(parsed.get("skill_md") or ""), active_scrubber)
    script_py = _validate_script_py(str(parsed.get("script_py") or ""), active_scrubber)
    smoke_cases = _validate_smoke_cases(parsed.get("smoke_cases"), active_scrubber)

    staged_dir = _staged_skill_dir(cfg, wb_id, slug)
    (staged_dir / "scripts").mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(staged_dir / "SKILL.md", skill_md, mode=0o600)
    atomic_write_text(staged_dir / "scripts/run.py", script_py, mode=0o700)
    smoke_doc = {
        "workbench": wb_id,
        "skill": slug,
        "created_at": utc_now_iso(),
        "model": f"{cfg.root.provider}/{cfg.root.model}",
        "sources": {
            "events": [e["event_id"] for e in verbose_events],
            "tasks": [t["pid"] for t in task_traces],
            "goal": bool(clean_goal),
        },
        "cases": smoke_cases,
    }
    atomic_write_text(staged_dir / "smoke.json", json.dumps(smoke_doc, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    ref = f"{wb_id}/{slug}"
    return {
        "staged": True,
        "ref": ref,
        "staging_dir": str(staged_dir),
        "smoke_cases": len(smoke_cases),
        "next_steps": [
            f"entity skill show {ref}",
            f"entity skill test {ref}",
            f"entity skill approve {ref}",
        ],
    }


def list_staged_skills(cfg: KernelConfig) -> list[dict[str, Any]]:
    root = staging_skills_dir(cfg.home)
    items: list[dict[str, Any]] = []
    for wb_dir in sorted(root.iterdir()):
        if wb_dir.is_symlink() or not wb_dir.is_dir():
            continue
        if (wb_dir / "SKILL.md").is_file():
            # Legacy 1-level staging entry (<slug>/SKILL.md)
            items.append(
                {
                    "ref": wb_dir.name,
                    "workbench": "",
                    "skill": wb_dir.name,
                    "has_skill_md": True,
                    "has_script": (wb_dir / "scripts/run.py").is_file(),
                    "has_smoke": (wb_dir / "smoke.json").is_file(),
                    "installed_exists": False,
                }
            )
            continue
        for slug_dir in sorted(wb_dir.iterdir()):
            if slug_dir.is_symlink() or not slug_dir.is_dir():
                continue
            wb_id, slug = wb_dir.name, slug_dir.name
            installed_exists = wb_id in cfg.mounts and (cfg.mounts[wb_id] / "skills" / slug).is_dir()
            items.append(
                {
                    "ref": f"{wb_id}/{slug}",
                    "workbench": wb_id,
                    "skill": slug,
                    "has_skill_md": (slug_dir / "SKILL.md").is_file() and not (slug_dir / "SKILL.md").is_symlink(),
                    "has_script": (slug_dir / "scripts/run.py").is_file()
                    and not (slug_dir / "scripts/run.py").is_symlink(),
                    "has_smoke": (slug_dir / "smoke.json").is_file() and not (slug_dir / "smoke.json").is_symlink(),
                    "installed_exists": installed_exists,
                }
            )
    return items


def show_staged_skill(cfg: KernelConfig, ref: str, *, scrubber: SecretScrubber | None = None) -> dict[str, Any]:
    wb_id, slug = parse_skill_ref(ref)
    active_scrubber = scrubber or node_scrubber(cfg)
    staged_dir = _staged_skill_dir(cfg, wb_id, slug)
    if not staged_dir.is_dir():
        raise FileNotFoundError(f"Staged skill not found: {wb_id}/{slug}")
    _check_no_symlinks_tree(staged_dir)
    installed_dir = _installed_skill_dir(cfg, wb_id, slug) if wb_id in cfg.mounts else None

    files_out: dict[str, str] = {}
    diffs_out: dict[str, str] = {}
    for rel in ("SKILL.md", "scripts/run.py", "smoke.json"):
        staged_file = staged_dir / rel
        if not staged_file.is_file():
            continue
        staged_text = active_scrubber.scrub(staged_file.read_text(encoding="utf-8", errors="replace"))
        files_out[rel] = staged_text
        if rel in ("SKILL.md", "scripts/run.py"):
            existing_text = ""
            from_label = "/dev/null"
            if installed_dir is not None and (installed_dir / rel).is_file() and not (installed_dir / rel).is_symlink():
                raw_existing = (installed_dir / rel).read_text(encoding="utf-8", errors="replace")
                existing_text = active_scrubber.scrub(raw_existing)
                from_label = f"a/{wb_id}/skills/{slug}/{rel}"
            diffs_out[rel] = "".join(
                difflib.unified_diff(
                    existing_text.splitlines(True),
                    staged_text.splitlines(True),
                    fromfile=from_label,
                    tofile=f"b/{wb_id}/skills/{slug}/{rel}",
                )
            )
    return {"ref": f"{wb_id}/{slug}", "files": files_out, "diffs": diffs_out}


def test_staged_skill(cfg: KernelConfig, ref: str, *, scrubber: SecretScrubber | None = None) -> dict[str, Any]:
    """Run all smoke.json test cases for a staged skill inside offline bwrap (no .creds, no network)."""
    wb_id, slug = parse_skill_ref(ref)
    if wb_id not in cfg.mounts:
        raise ValueError(f"Unknown mounted workbench: {wb_id!r}")
    active_scrubber = scrubber or node_scrubber(cfg)
    staged_dir = _staged_skill_dir(cfg, wb_id, slug)
    if not staged_dir.is_dir():
        raise FileNotFoundError(f"Staged skill not found: {wb_id}/{slug}")
    _check_no_symlinks_tree(staged_dir)

    entrypoint = resolve_skill_entrypoint(staged_dir, slug)
    if entrypoint.suffix == ".py":
        _validate_script_py(entrypoint.read_text(encoding="utf-8"), active_scrubber)
    smoke_path = staged_dir / "smoke.json"
    if not smoke_path.is_file() or smoke_path.is_symlink():
        raise FileNotFoundError(f"Missing smoke.json in staged skill {wb_id}/{slug}")
    smoke_doc = json.loads(smoke_path.read_text(encoding="utf-8"))
    cases = _validate_smoke_cases(smoke_doc.get("cases") if isinstance(smoke_doc, dict) else smoke_doc, active_scrubber)

    wb_root = cfg.mounts[wb_id].resolve()
    manifest = WorkbenchManifest.load_optional(wb_id, wb_root)
    hidden_secrets = [resolve_workbench_secrets_dir(p) for p in cfg.mounts.values()]
    scratch = cfg.home / "runtime/scratch"

    results: list[dict[str, Any]] = []
    all_passed = True
    for case in cases:
        rc, output = run_sandboxed_skill(
            workbench=manifest,
            entrypoint=entrypoint,
            skill_args=case["args"],
            agentos_home=cfg.home,
            scratch_home=scratch,
            scrubber=active_scrubber,
            hidden_secret_dirs=hidden_secrets,
            staged_override=(slug, staged_dir),
        )
        failures: list[str] = []
        if rc != case["expected_exit_code"]:
            failures.append(f"exit_code={rc} (expected {case['expected_exit_code']})")
        for needle in case["expect_stdout_contains"]:
            if needle not in output:
                failures.append(f"missing expected substring: {needle!r}")
        for forbidden in case["expect_stdout_not_contains"]:
            if forbidden in output:
                failures.append(f"found forbidden substring: {forbidden!r}")
        passed = not failures
        all_passed = all_passed and passed
        results.append(
            {
                "name": case["name"],
                "args": case["args"],
                "exit_code": rc,
                "passed": passed,
                "failures": failures,
                "output": output,
            }
        )
    return {"ref": f"{wb_id}/{slug}", "passed": all_passed, "cases": results}


def approve_staged_skill(
    cfg: KernelConfig,
    ref: str,
    *,
    broker: bool = False,
    scrubber: SecretScrubber | None = None,
) -> dict[str, Any]:
    """Atomically promote a quarantined skill into <workbench>/skills/<slug>/ and rebuild index.md."""
    wb_id, slug = parse_skill_ref(ref)
    active_scrubber = scrubber or node_scrubber(cfg)
    staged_dir = _staged_skill_dir(cfg, wb_id, slug)
    if not staged_dir.is_dir():
        raise FileNotFoundError(f"Staged skill not found: {wb_id}/{slug}")
    _check_no_symlinks_tree(staged_dir)

    skill_md_path = staged_dir / "SKILL.md"
    script_path = staged_dir / "scripts/run.py"
    if not skill_md_path.is_file() or not script_path.is_file():
        raise ValueError(f"Staged skill {wb_id}/{slug} must contain SKILL.md and scripts/run.py")
    skill_md = _validate_skill_md(skill_md_path.read_text(encoding="utf-8"), active_scrubber)
    script_py = _validate_script_py(script_path.read_text(encoding="utf-8"), active_scrubber)
    smoke_path = staged_dir / "smoke.json"
    smoke_text = smoke_path.read_text(encoding="utf-8") if smoke_path.is_file() else ""
    if smoke_text and (active_scrubber.scrub(smoke_text) != smoke_text or REDACTED in smoke_text):
        raise ValueError("Refusing to approve smoke.json containing secrets")

    dest_dir = _installed_skill_dir(cfg, wb_id, slug)
    if dest_dir.exists():
        _check_no_symlinks_tree(dest_dir)
    (dest_dir / "scripts").mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(dest_dir / "SKILL.md", skill_md, mode=0o600)
    atomic_write_text(dest_dir / "scripts/run.py", script_py, mode=0o700)
    # Remove legacy shadowing entrypoints (e.g. scripts/<slug>.py) when promoting scripts/run.py.
    for legacy_name in {f"{slug}.py", f"{slug.replace('-', '_')}.py"}:
        legacy = dest_dir / "scripts" / legacy_name
        if legacy.is_file() and not legacy.is_symlink() and legacy.name != "run.py":
            legacy.unlink()
    if smoke_text:
        atomic_write_text(dest_dir / "smoke.json", smoke_text, mode=0o600)

    if broker:
        add_broker_skill(cfg.home, f"{wb_id}/{slug}")

    shutil.rmtree(staged_dir)
    parent = staged_dir.parent
    if parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()

    refreshed = KernelConfig.load(cfg.home)
    atomic_write_text(cfg.home / "index.md", render_index_md(refreshed.mounts), mode=0o600)
    return {
        "approved": True,
        "ref": f"{wb_id}/{slug}",
        "installed_dir": str(dest_dir),
        "broker": broker,
        "index_rebuilt": True,
    }


def reject_staged_skill(cfg: KernelConfig, ref: str) -> dict[str, Any]:
    wb_id, slug = parse_skill_ref(ref)
    staged_dir = _staged_skill_dir(cfg, wb_id, slug)
    if not staged_dir.is_dir():
        raise FileNotFoundError(f"Staged skill not found: {wb_id}/{slug}")
    _check_no_symlinks_tree(staged_dir)
    shutil.rmtree(staged_dir)
    parent = staged_dir.parent
    if parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
    return {"rejected": True, "ref": f"{wb_id}/{slug}"}
