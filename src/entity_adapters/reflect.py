"""Cold LLM reflection over --verbose traces and closed epochs, plus Pilot-approved pending diffs."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from entity import meter
from entity.config import KernelConfig, WorkbenchManifest, atomic_write_text
from entity.daemon import ContextDenied, KernelRuntime
from entity.db import KernelDB, utc_now_iso
from entity.mmu import MAX_GLOBAL_STATE_LINES, RotationRecord
from entity.model import ChatMessage, LLMClient, LLMRequest, LLMResponse
from entity.sandbox import (
    REDACTED,
    SandboxViolationError,
    SecretScrubber,
    ensure_within_directory,
    resolve_workbench_secrets_dir,
    safe_read_file,
)
from entity_adapters.http import HttpLLMClient


def _default_scrubber(cfg: KernelConfig) -> SecretScrubber:
    from entity_adapters.operator import node_scrubber

    return node_scrubber(cfg)

DIFF_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_EPOCH_NUM_RE = re.compile(r"^epoch_(\d+)\.jsonl$")
_SKILL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MAX_FILE_BYTES = 32_000
_MAX_SOUL_LINES = 35
_IDENTITY_LABELS = {"identity/SOUL.md": "SOUL", "identity/USER.md": "PILOT"}

_REFLECT_SYSTEM_PROMPT = """You are the offline cold-reflection analyst for an Esquadra (AgentOS) personal AI node.
You analyze scrubbed cold logs (--verbose traces, closed epoch archives, and optional Pilot eval-inbox notes)
against current node state and profile files. You never execute tools or edit files directly.

Return STRICT JSON only (no prose outside the JSON object) with this exact schema:
{
  "summary": "Concise synthesis of what worked, what failed, and what was missed.",
  "proposals": [
    {
      "target": "global/state.md | identity/USER.md | workbench/<wb_id>/state.md | workbench/<wb_id>/AGENTS.md",
      "category": "forgotten_state | anti_pattern | pilot_contract | workbench_fact",
      "rationale": "Specific reason citing observed evidence.",
      "evidence": ["event:34", "epoch:2"],
      "new_content": "Complete replacement file text (not a patch)."
    }
  ],
  "skill_candidates": [
    {
      "workbench": "<wb_id>",
      "name": "lowercase-slug",
      "summary": "Repeated workflow observed 2+ times suitable for deterministic compilation.",
      "evidence": ["event:12", "event:19"]
    }
  ]
}

Rules:
1. Extract:
   - Forgotten status/decision updates for global/state.md (<120 lines) or workbench/<wb_id>/state.md.
   - Anti-patterns, style corrections, or working contracts for identity/USER.md or workbench/<wb_id>/AGENTS.md.
   - Repeated multi-step workflows (2+ occurrences) as skill_candidates.
2. Only propose a diff when grounded in concrete evidence from the supplied logs. Keep proposals minimal
   and preserve existing accurate content.
3. Never include secrets, tokens, or speculative filler. If no file changes are warranted, return "proposals": [].
4. Never propose edits to identity/SOUL.md unless explicitly requested by the Pilot in eval-inbox.md (<35 lines).
"""


def staging_diffs_dir(home: Path) -> Path:
    root = home / "runtime/staging/diffs"
    if root.is_symlink():
        raise SandboxViolationError("Refusing to use symlinked staging diffs directory")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    resolved = ensure_within_directory(root, home)
    return resolved


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_diff_target(cfg: KernelConfig, target: str) -> Path:
    """Resolve an allowlisted logical diff target to a verified local path."""
    clean = target.strip()
    if clean == "global/state.md":
        dest = cfg.home / "global/state.md"
        if dest.is_symlink():
            raise SandboxViolationError("Refusing to target symlinked global/state.md")
        return ensure_within_directory(dest, cfg.home)
    if clean in ("identity/USER.md", "identity/SOUL.md"):
        dest = cfg.home / clean
        if dest.is_symlink():
            raise SandboxViolationError(f"Refusing to target symlinked {clean}")
        return ensure_within_directory(dest, cfg.home)
    if clean.startswith("workbench/"):
        parts = clean.split("/")
        if len(parts) == 3 and parts[2] in ("state.md", "AGENTS.md"):
            wb_id, filename = parts[1], parts[2]
            if wb_id not in cfg.mounts:
                raise ValueError(f"Unknown mounted workbench in target: {wb_id!r}")
            wb_root = cfg.mounts[wb_id].resolve()
            if not wb_root.is_dir():
                raise ValueError(f"Mounted workbench directory missing: {wb_id!r}")
            WorkbenchManifest.load_optional(wb_id, wb_root)
            raw_dest = wb_root / filename
            if raw_dest.is_symlink():
                raise SandboxViolationError(f"Refusing to target symlinked {clean}")
            dest = ensure_within_directory(raw_dest, wb_root)
            s_dir = resolve_workbench_secrets_dir(wb_root)
            if dest == s_dir or dest.is_relative_to(s_dir):
                raise SandboxViolationError(f"Target {clean} resolves inside workbench secrets_dir")
            return dest
    raise ValueError(f"Unsupported diff target: {target!r}")


def _read_target_text(cfg: KernelConfig, target: str) -> str:
    dest = resolve_diff_target(cfg, target)
    if not dest.exists():
        return ""
    if dest.is_symlink() or not dest.is_file():
        raise SandboxViolationError(f"Unsafe target file: {target}")
    return dest.read_text(encoding="utf-8")


def _validate_target_content(target: str, content: str, scrubber: SecretScrubber) -> str:
    normalized = content.rstrip() + "\n" if content.strip() else ""
    if not normalized:
        raise ValueError(f"Proposed content for {target} cannot be empty")
    if len(normalized.encode("utf-8")) > _MAX_FILE_BYTES:
        raise ValueError(f"Proposed content for {target} exceeds {_MAX_FILE_BYTES} bytes")
    if scrubber.scrub(normalized) != normalized or REDACTED in normalized:
        raise ValueError(f"Refusing to stage or apply redacted/secret content for {target}")
    lines = normalized.splitlines()
    if target == "global/state.md" and len(lines) >= MAX_GLOBAL_STATE_LINES:
        raise ValueError(f"global/state.md must stay under {MAX_GLOBAL_STATE_LINES} lines (got {len(lines)})")
    if target == "identity/SOUL.md" and len(lines) >= _MAX_SOUL_LINES:
        raise ValueError(f"identity/SOUL.md must stay under {_MAX_SOUL_LINES} lines (got {len(lines)})")
    return normalized


def cold_complete(
    cfg: KernelConfig,
    request: LLMRequest,
    *,
    task: str,
    scrubber: SecretScrubber,
    llm: LLMClient | None = None,
    timeout: float = 120.0,
) -> LLMResponse:
    """Execute one recipient-checked, metered cold LLM call without mutating active MMU state."""
    route = cfg.recipient()
    if KernelConfig.load(cfg.home).recipient() != route:
        raise ContextDenied("Context held: inspect entity context")
    client = llm or HttpLLMClient(cfg.root)
    if isinstance(client, HttpLLMClient):
        if client.config != cfg.root:
            raise ContextDenied("Client does not match configured recipient")
        client = client.with_timeout(timeout)

    active_path = cfg.home / "runtime/active_epoch.json"
    if active_path.is_file() and not active_path.is_symlink():
        raw_active = json.loads(active_path.read_bytes())
        if isinstance(raw_active, dict) and raw_active.get("recipient") != route:
            raise ContextDenied("Context held: stop the owner and inspect entity context")

    with KernelDB(cfg.home / "runtime/kernel.sqlite", initialize=False, scrub_fn=scrubber.scrub) as db:
        if db.get_meta("recipient") != route:
            raise ContextDenied("No local recipient grant. Inspect entity context")
        run_id = db.start_run(task)
        budget_cfg = meter.policy(cfg.home)
        op = db.intent(run_id, "model", json.dumps(asdict(request), ensure_ascii=False), route, task)
        meter.reserve(db, op, budget_cfg, route)
        try:
            if db.get_meta("recipient") != route or KernelConfig.load(cfg.home).recipient() != route:
                raise ContextDenied("Recipient changed before dispatch")
        except Exception:
            meter.cancel(db, op)
            db.finish_run(run_id, "cancelled", "")
            raise
        meter.dispatch(db, op)
        db.conn.commit()
        try:
            response = client.complete(request)
        except BaseException:
            meter.uncertain(db, op)
            db.finish_run(run_id, "interrupted", "")
            raise
        usage = response.usage
        rate_micros = (
            meter.estimate_token_micros(
                budget_cfg,
                model=cfg.root.model,
                provider=cfg.root.provider,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                reasoning_tokens=usage.reasoning_tokens,
            )
            if usage.reported
            else None
        )
        meter.settle(
            db,
            op,
            units=usage.input_tokens + usage.output_tokens if usage.reported else None,
            cached=usage.cached_tokens if usage.reported else None,
            reasoning=usage.reasoning_tokens if usage.reported else None,
            rate_micros=rate_micros,
        )
        clean_text = scrubber.scrub(response.text)
        db.outcome(op, "responded", clean_text)
        db.finish_run(run_id, "completed", clean_text)
        return response


def _read_verbose_summaries(
    home: Path,
    scrubber: SecretScrubber,
    *,
    event_ids: Sequence[int] = (),
    max_events: int = 20,
) -> list[dict[str, Any]]:
    wanted = {int(eid) for eid in event_ids}
    paths = [
        p
        for p in (home / "logs/verbose.jsonl.1", home / "logs/verbose.jsonl")
        if p.is_file() and not p.is_symlink()
    ]
    if not paths:
        return []
    grouped: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for path in paths:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                row = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("event_id"), int):
                continue
            eid = int(row["event_id"])
            if wanted and eid not in wanted:
                continue
            if eid not in grouped:
                grouped[eid] = {
                    "event_id": eid,
                    "channel": "",
                    "model": "",
                    "user": "",
                    "tools": [],
                    "reply": "",
                    "status": "",
                    "error": "",
                }
                order.append(eid)
            item = grouped[eid]
            kind = str(row.get("kind") or "")
            if kind == "start":
                item["channel"] = str(row.get("channel") or item["channel"])
                item["model"] = str(row.get("model") or item["model"])
            elif kind == "request":
                req = row.get("request")
                if isinstance(req, dict) and isinstance(req.get("messages"), list):
                    for msg in reversed(req["messages"]):
                        if isinstance(msg, dict) and msg.get("role") == "user" and msg.get("content"):
                            item["user"] = scrubber.scrub(str(msg["content"]))[:800]
                            break
            elif kind == "tool":
                res = row.get("result")
                if isinstance(res, dict):
                    item["tools"].append(
                        {
                            "name": str(res.get("name") or ""),
                            "executed": bool(row.get("executed", True)),
                            "is_error": bool(res.get("is_error")),
                            "error_kind": str(res.get("error_kind") or ""),
                            "output": scrubber.scrub(str(res.get("output") or ""))[:400],
                        }
                    )
            elif kind == "finish":
                turn = row.get("turn")
                if isinstance(turn, dict):
                    item["status"] = str(turn.get("status") or "")
                    item["reply"] = scrubber.scrub(str(turn.get("reply_text") or ""))[:800]
            elif kind == "error":
                item["status"] = "error"
                item["error"] = scrubber.scrub(f"{row.get('error', '')}: {row.get('detail', '')}")[:400]
    selected_ids = [eid for eid in order if eid in wanted] if wanted else order[-max_events:]
    return [grouped[eid] for eid in selected_ids]


def _read_closed_epochs(
    home: Path,
    scrubber: SecretScrubber,
    *,
    limit: int = 3,
    max_turns: int = 40,
    max_text_chars: int = 600,
) -> list[dict[str, Any]]:
    epochs_dir = home / "logs/epochs"
    if limit <= 0 or not epochs_dir.is_dir() or epochs_dir.is_symlink():
        return []
    matched: list[tuple[int, Path]] = []
    for path in epochs_dir.iterdir():
        if not path.is_file() or path.is_symlink():
            continue
        if m := _EPOCH_NUM_RE.fullmatch(path.name):
            matched.append((int(m.group(1)), path))
    matched.sort(key=lambda pair: pair[0])
    results: list[dict[str, Any]] = []
    for epoch_num, path in matched[-limit:]:
        header: dict[str, Any] = {"epoch_id": epoch_num}
        turns: list[dict[str, Any]] = []
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                row = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "epoch_meta":
                header.update(
                    closed_at=str(row.get("closed_at") or ""),
                    reason=str(row.get("reason") or ""),
                    note=scrubber.scrub(str(row.get("note") or "")),
                    last_ctx_pct=row.get("last_ctx_pct"),
                )
            elif row.get("type") == "turn":
                msg = row.get("message")
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "")
                content = scrubber.scrub(str(msg.get("content") or "").strip())
                if role in ("user", "assistant") and content:
                    turns.append({"role": role, "text": content[:max_text_chars]})
                elif role == "tool":
                    for tr in msg.get("tool_results") or ():
                        if isinstance(tr, dict):
                            turns.append(
                                {
                                    "role": "tool",
                                    "name": str(tr.get("name") or ""),
                                    "is_error": bool(tr.get("is_error")),
                                    "output": scrubber.scrub(str(tr.get("output") or ""))[: min(300, max_text_chars)],
                                }
                            )
        results.append({**header, "turns": turns[-max_turns:]})
    return results


def _collect_baselines(cfg: KernelConfig, scrubber: SecretScrubber) -> dict[str, str]:
    baselines: dict[str, str] = {}
    for logical in ("global/state.md", "identity/USER.md"):
        path = cfg.home / logical
        if path.is_file() and not path.is_symlink():
            baselines[logical] = scrubber.scrub(path.read_text(encoding="utf-8", errors="replace"))[:12000]
    for wb_id, wb_root in sorted(cfg.mounts.items()):
        if not wb_root.is_dir() or wb_root.resolve() != wb_root:
            continue
        mf = WorkbenchManifest.load_optional(wb_id, wb_root)
        s_dir = resolve_workbench_secrets_dir(wb_root)
        for rel in ("state.md", "AGENTS.md"):
            candidate = wb_root / rel
            if candidate.is_file() and not candidate.is_symlink() and not candidate.is_relative_to(s_dir):
                text = safe_read_file(wb_root, rel, excluded_dirs=[s_dir], scrubber=scrubber, whole=True)
                baselines[f"workbench/{wb_id}/{rel}"] = text[:8000]
            elif mf.id == wb_id:
                baselines[f"workbench/{wb_id}/{rel}"] = ""
    return baselines


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_MAX_REFLECT_PAYLOAD_CHARS = 48_000


def _parse_json_response(raw: str) -> dict[str, Any]:
    text = raw.strip()
    candidates: list[str] = [text]
    for match in _JSON_FENCE_RE.finditer(text):
        fenced = match.group(1).strip()
        if fenced:
            candidates.append(fenced)
    decoder = json.JSONDecoder()
    last_error: ValueError | None = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError as exc:
            last_error = exc
        pos = 0
        while (idx := candidate.find("{", pos)) >= 0:
            try:
                obj, _ = decoder.raw_decode(candidate, idx)
                if isinstance(obj, dict):
                    return obj
            except ValueError as exc:
                last_error = exc
            pos = idx + 1
    if last_error is not None:
        raise ValueError(f"Model did not return valid JSON object: {last_error}") from None
    raise ValueError("Reflection response root must be a JSON object")


def complete_json_with_retry(
    cfg: KernelConfig,
    request: LLMRequest,
    *,
    task: str,
    scrubber: SecretScrubber,
    llm: LLMClient | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Run cold_complete expecting a JSON object, with one bounded JSON-repair retry on parse failure."""
    response = cold_complete(cfg, request, task=task, scrubber=scrubber, llm=llm, timeout=timeout)
    cleaned = scrubber.scrub(response.text)
    try:
        return _parse_json_response(cleaned)
    except ValueError as first_err:
        trunc_note = (
            "Your previous response was truncated at max_output_tokens. Keep proposals minimal and compact.\n"
            if response.stop_reason.upper() in {"MAX_TOKENS", "LENGTH"}
            else ""
        )
        repair_prompt = (
            "Your previous response could not be parsed as a valid JSON object.\n"
            f"{trunc_note}"
            f"Parse error: {first_err}\n"
            "Return ONLY one valid, complete, minified JSON object matching the exact schema "
            "(no markdown fences, no commentary, keep content concise so it is not truncated).\n\n"
            f"Invalid output excerpt:\n{cleaned[:1500]}"
        )
        repair_req = LLMRequest(
            zone_a=request.zone_a,
            zone_b=request.zone_b,
            messages=(*request.messages, ChatMessage(role="user", content=repair_prompt)),
            tools=(),
        )
        retry_resp = cold_complete(cfg, repair_req, task=f"{task}:repair", scrubber=scrubber, llm=llm, timeout=timeout)
        return _parse_json_response(scrubber.scrub(retry_resp.text))


def run_reflection(
    cfg: KernelConfig,
    *,
    epochs: int = 3,
    events: Sequence[int] = (),
    llm: LLMClient | None = None,
    scrubber: SecretScrubber | None = None,
) -> dict[str, Any]:
    """Run one cold LLM reflection over traces/epochs/eval-inbox and stage pending diffs."""
    active_scrubber = scrubber or _default_scrubber(cfg)
    verbose_events = _read_verbose_summaries(cfg.home, active_scrubber, event_ids=events)
    closed_epochs = _read_closed_epochs(cfg.home, active_scrubber, limit=0 if events else max(0, epochs))
    eval_path = cfg.home / "eval-inbox.md"
    eval_inbox = ""
    if eval_path.is_file() and not eval_path.is_symlink():
        eval_inbox = active_scrubber.scrub(eval_path.read_text(encoding="utf-8", errors="replace")).strip()[:8000]
    if not verbose_events and not closed_epochs and not eval_inbox:
        raise ValueError("No cold logs found (logs/verbose.jsonl, logs/epochs/, or eval-inbox.md)")

    baselines = _collect_baselines(cfg, active_scrubber)
    payload = {
        "mounted_workbenches": sorted(cfg.mounts),
        "eval_inbox": eval_inbox,
        "verbose_events": verbose_events,
        "closed_epochs": closed_epochs,
        "current_files": baselines,
    }
    user_body = active_scrubber.scrub(json.dumps(payload, ensure_ascii=False, indent=2))
    if len(user_body) > _MAX_REFLECT_PAYLOAD_CHARS and closed_epochs:
        closed_epochs = _read_closed_epochs(
            cfg.home, active_scrubber, limit=0 if events else max(0, epochs), max_turns=18, max_text_chars=260
        )
        payload["closed_epochs"] = closed_epochs
        user_body = active_scrubber.scrub(json.dumps(payload, ensure_ascii=False))
    request = LLMRequest(
        zone_a=_REFLECT_SYSTEM_PROMPT,
        zone_b="",
        messages=(ChatMessage(role="user", content=user_body),),
        tools=(),
    )
    parsed = complete_json_with_retry(cfg, request, task="reflect", scrubber=active_scrubber, llm=llm)

    staged_diffs: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    diffs_dir = staging_diffs_dir(cfg.home)

    raw_proposals = parsed.get("proposals")
    if isinstance(raw_proposals, list):
        for idx, item in enumerate(raw_proposals[:16]):
            if not isinstance(item, dict):
                continue
            target = str(item.get("target") or "").strip()
            rationale = active_scrubber.scrub(str(item.get("rationale") or "").strip())[:1000]
            category = str(item.get("category") or "general").strip()[:48]
            raw_evidence = item.get("evidence")
            evidence = (
                [active_scrubber.scrub(str(e))[:80] for e in raw_evidence[:16]]
                if isinstance(raw_evidence, list)
                else []
            )
            new_raw = str(item.get("new_content") or "")
            try:
                dest = resolve_diff_target(cfg, target)
                current_text = _read_target_text(cfg, target)
                new_text = _validate_target_content(target, new_raw, active_scrubber)
            except (ValueError, SandboxViolationError, OSError) as exc:
                skipped.append({"target": target or f"proposal#{idx}", "reason": str(exc)})
                continue
            if new_text == current_text:
                skipped.append({"target": target, "reason": "no changes"})
                continue
            unified = "".join(
                difflib.unified_diff(
                    current_text.splitlines(True),
                    new_text.splitlines(True),
                    fromfile=f"a/{target}",
                    tofile=f"b/{target}",
                )
            )
            diff_id = f"diff-{int(time.time())}-{secrets.token_hex(3)}"
            record: dict[str, Any] = {
                "id": diff_id,
                "created_at": utc_now_iso(),
                "status": "pending",
                "target": target,
                "target_path": str(dest),
                "category": category,
                "base_sha256": _sha256_text(current_text),
                "new_content": new_text,
                "unified_diff": unified,
                "rationale": rationale,
                "evidence": evidence,
                "model": f"{cfg.root.provider}/{cfg.root.model}",
            }
            atomic_write_text(diffs_dir / f"{diff_id}.json", json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            staged_diffs.append(
                {
                    "id": diff_id,
                    "target": target,
                    "category": category,
                    "rationale": rationale,
                    "evidence": evidence,
                }
            )

    candidates: list[dict[str, Any]] = []
    raw_candidates = parsed.get("skill_candidates")
    if isinstance(raw_candidates, list):
        for item in raw_candidates[:12]:
            if not isinstance(item, dict):
                continue
            wb = str(item.get("workbench") or "").strip()
            slug = str(item.get("name") or "").strip().lower()
            summary = active_scrubber.scrub(str(item.get("summary") or "").strip())[:500]
            raw_ev = item.get("evidence")
            ev_list = [active_scrubber.scrub(str(e))[:80] for e in raw_ev[:16]] if isinstance(raw_ev, list) else []
            if summary:
                entry: dict[str, Any] = {"workbench": wb, "name": slug, "summary": summary, "evidence": ev_list}
                if wb in cfg.mounts and _SKILL_SLUG_RE.fullmatch(slug):
                    entry["suggested_cmd"] = f"entity skill distill --workbench {wb} --name {slug}"
                candidates.append(entry)

    return {
        "summary": active_scrubber.scrub(str(parsed.get("summary") or "").strip()),
        "sources": {
            "verbose_events": [e["event_id"] for e in verbose_events],
            "closed_epochs": [e["epoch_id"] for e in closed_epochs],
            "eval_inbox": bool(eval_inbox),
        },
        "staged_diffs": staged_diffs,
        "skipped": skipped,
        "skill_candidates": candidates,
    }


def _diff_path(cfg: KernelConfig, diff_id: str) -> Path:
    if not DIFF_ID_RE.fullmatch(diff_id):
        raise ValueError(f"Invalid diff id: {diff_id!r}")
    base = staging_diffs_dir(cfg.home)
    path = ensure_within_directory(base / f"{diff_id}.json", base)
    if path.is_symlink():
        raise SandboxViolationError("Refusing to read symlinked staged diff")
    return path


def _load_diff(cfg: KernelConfig, diff_id: str) -> dict[str, Any]:
    path = _diff_path(cfg, diff_id)
    if not path.is_file():
        raise FileNotFoundError(f"Pending diff not found: {diff_id}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Malformed pending diff: {diff_id}")
    return raw


def _is_stale(cfg: KernelConfig, record: dict[str, Any]) -> bool:
    try:
        current = _read_target_text(cfg, str(record.get("target") or ""))
    except (ValueError, OSError, SandboxViolationError):
        return True
    return _sha256_text(current) != str(record.get("base_sha256") or "")


def list_diffs(cfg: KernelConfig) -> list[dict[str, Any]]:
    base = staging_diffs_dir(cfg.home)
    items: list[dict[str, Any]] = []
    for path in sorted(base.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
            continue
        items.append(
            {
                "id": rec["id"],
                "target": str(rec.get("target") or ""),
                "category": str(rec.get("category") or ""),
                "created_at": str(rec.get("created_at") or ""),
                "rationale": str(rec.get("rationale") or ""),
                "evidence": rec.get("evidence") or [],
                "stale": _is_stale(cfg, rec),
            }
        )
    return items


def show_diff(cfg: KernelConfig, diff_id: str) -> dict[str, Any]:
    rec = _load_diff(cfg, diff_id)
    return {**rec, "stale": _is_stale(cfg, rec)}


def _record_identity_history(cfg: KernelConfig, target: str, text: str) -> None:
    label = _IDENTITY_LABELS[target]
    hist_dir = cfg.home / "identity/history"
    hist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if hist_dir.resolve() != hist_dir:
        raise SandboxViolationError("Unsafe identity history directory")
    atomic_write_text(hist_dir / f"{time.time_ns()}-{label}.md", text, mode=0o600)
    if cfg.node.git_autocommit_identity and (git_bin := shutil.which("git", path=os.defpath)):
        repo = cfg.home / "runtime/identity.git"
        if repo.resolve() != repo:
            raise SandboxViolationError("Unsafe identity git repository")
        ident_dir = cfg.home / "identity"
        base_cmd = [
            git_bin, "--no-pager", "--git-dir", str(repo), "--work-tree", str(ident_dir),
            "-c", "core.hooksPath=/dev/null", "-c", "user.name=Pilot", "-c", "user.email=pilot@node.invalid",
        ]
        env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C.UTF-8"}
        if not repo.exists():
            subprocess.run(
                [*base_cmd, "init", "-q"], env=env, cwd=ident_dir, capture_output=True, timeout=10, check=True
            )
        filename = Path(target).name
        subprocess.run(
            [*base_cmd, "add", "--", filename], env=env, cwd=ident_dir, capture_output=True, timeout=10, check=True
        )
        subprocess.run(
            [*base_cmd, "commit", "-q", "--allow-empty", "-m", f"Pilot: {label} (approved diff)"],
            env=env, cwd=ident_dir, capture_output=True, timeout=10, check=True,
        )


def approve_diff(cfg: KernelConfig, diff_id: str, *, scrubber: SecretScrubber | None = None) -> dict[str, Any]:
    active_scrubber = scrubber or _default_scrubber(cfg)
    path = _diff_path(cfg, diff_id)
    rec = _load_diff(cfg, diff_id)
    target = str(rec.get("target") or "").strip()
    dest = resolve_diff_target(cfg, target)
    current_text = _read_target_text(cfg, target)
    expected_sha = str(rec.get("base_sha256") or "")
    actual_sha = _sha256_text(current_text)
    if actual_sha != expected_sha:
        raise ValueError(
            f"Target {target} changed since diff was staged (expected base sha256 {expected_sha[:12]}, "
            f"found {actual_sha[:12]}). Reject this diff and re-run entity reflect."
        )
    new_text = _validate_target_content(target, str(rec.get("new_content") or ""), active_scrubber)
    if target in _IDENTITY_LABELS and current_text != new_text:
        _record_identity_history(cfg, target, current_text)
    atomic_write_text(dest, new_text, mode=0o600)
    if target in _IDENTITY_LABELS and current_text != new_text:
        _record_identity_history(cfg, target, new_text)
    path.unlink()
    return {
        "approved": True,
        "id": diff_id,
        "target": target,
        "path": str(dest),
        "new_sha256": _sha256_text(new_text),
    }


def reject_diff(cfg: KernelConfig, diff_id: str) -> dict[str, Any]:
    path = _diff_path(cfg, diff_id)
    rec = _load_diff(cfg, diff_id)
    path.unlink()
    return {"rejected": True, "id": diff_id, "target": str(rec.get("target") or "")}


def pending_diffs_footer(rt: KernelRuntime) -> tuple[str, ...]:
    """Expose count of fresh pending reflection diffs in Zone C telemetry without mutating Zone A/B."""
    try:
        fresh = [item for item in list_diffs(rt.config) if not item.get("stale")]
    except (OSError, ValueError, SandboxViolationError):
        return ()
    return (f"pending_diffs={len(fresh)}",) if fresh else ()


def maybe_auto_reflect(rt: KernelRuntime, rec: RotationRecord) -> dict[str, Any] | None:
    """Periodically stage cold reflection diffs after epoch rotations without ever auto-applying edits."""
    every = rt.config.root.auto_reflect_every_epochs
    if every <= 0 or rec.reason == "recipient":
        return None
    if any(not item.get("stale") for item in list_diffs(rt.config)):
        return None
    last_reflected = int(rt.db.get_meta("last_auto_reflect_epoch") or 0)
    if rec.closed_epoch_id - last_reflected < every:
        return None
    report = run_reflection(
        rt.config,
        epochs=min(every, 5),
        llm=rt.llm,
        scrubber=rt.scrubber,
    )
    rt.db.set_meta("last_auto_reflect_epoch", str(rec.closed_epoch_id))
    staged = report.get("staged_diffs") or []
    if staged:
        targets = ", ".join(str(item.get("target") or "") for item in staged[:6])
        notice = (
            f"[auto-reflect] Staged {len(staged)} pending diff(s) after epoch {rec.closed_epoch_id} "
            f"({targets}). Review via /diffs, entity diff list, or UI before approving."
        )
        rt.db.append_ui_log(
            sender="system_notice",
            channel="kernel",
            epoch_id=rec.new_epoch_id,
            content=notice,
        )
    return report


def tool_inspect_diffs(cfg: KernelConfig, args: dict[str, Any]) -> str:
    """Read-only ROOT tool to inspect staged reflection diffs and present them to the Pilot."""
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        diffs = list_diffs(cfg)
        return json.dumps(
            {
                "pending_diffs": diffs[:12],
                "total": len(diffs),
                "approval_note": (
                    "Only the Pilot can approve or reject diffs via /approve <id>, "
                    "entity diff approve <id>, or the UI."
                ),
            },
            ensure_ascii=False,
        )
    if action == "show":
        diff_id = str(args.get("diff_id") or "").strip()
        if not diff_id:
            raise ValueError("reflect_diffs action='show' requires diff_id")
        rec = show_diff(cfg, diff_id)
        return json.dumps(
            {
                "id": rec["id"],
                "target": rec.get("target", ""),
                "category": rec.get("category", ""),
                "rationale": rec.get("rationale", ""),
                "evidence": rec.get("evidence", []),
                "stale": bool(rec.get("stale", False)),
                "unified_diff": str(rec.get("unified_diff", ""))[:8000],
            },
            ensure_ascii=False,
        )
    raise ValueError("reflect_diffs action must be 'list' or 'show'")


def tool_stage_reflection(rt: KernelRuntime, args: dict[str, Any]) -> str:
    """Staging-only ROOT tool to run cold reflection and create pending diffs (never applies changes)."""
    raw_epochs = args.get("epochs", 3)
    epochs = max(1, min(int(raw_epochs or 3), 5))
    report = run_reflection(rt.config, epochs=epochs, llm=rt.llm, scrubber=rt.scrubber)
    return json.dumps(
        {
            "summary": report.get("summary", ""),
            "staged_diffs": report.get("staged_diffs", []),
            "skill_candidates": report.get("skill_candidates", []),
            "approval_note": (
                "Proposals are staged only. Ask the Pilot to review and approve via "
                "/diffs, /approve <id>, entity diff approve <id>, or the UI."
            ),
        },
        ensure_ascii=False,
    )
