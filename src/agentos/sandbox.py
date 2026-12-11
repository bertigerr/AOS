"""Secret Scrubber, environment sanitizer, and Stage 1 sandboxed bash runner (ARCHITECTURE.md Section 9)."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus

REDACTED = "***REDACTED***"
MIN_SECRET_LEN = 6
MAX_BASH_OUTPUT_CHARS = 16_000
SENSITIVE_ENV_TOKENS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE_KEY")
SAFE_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "TZ", "USER", "LOGNAME")


class SandboxViolationError(PermissionError):
    """Raised when a command or path violates AgentOS sandbox boundaries."""


@dataclass(frozen=True, slots=True)
class BashResult:
    exit_code: int
    output: str


class SecretScrubber:
    """Scrubs direct, URL-encoded, and Base64-encoded occurrences of known secrets."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        variants: set[str] = set()
        for raw in secrets:
            s = raw.strip()
            if len(s) < MIN_SECRET_LEN:
                continue
            b64 = base64.b64encode(s.encode("utf-8")).decode("ascii")
            for cand in (s, quote(s, safe=""), quote_plus(s), b64, b64.rstrip("=")):
                if len(cand) >= MIN_SECRET_LEN:
                    variants.add(cand)
        self._patterns: tuple[str, ...] = tuple(sorted(variants, key=len, reverse=True))

    @classmethod
    def from_environment_and_mounts(
        cls, mounts: Mapping[str, Path], *, extra_secrets: Iterable[str] = (), environ: Mapping[str, str] | None = None
    ) -> SecretScrubber:
        env_map = os.environ if environ is None else environ
        collected = [
            val.strip()
            for key, val in env_map.items()
            if val.strip() and any(m in key.upper() for m in SENSITIVE_ENV_TOKENS)
        ]
        collected.extend(extra_secrets)
        for wb_path in mounts.values():
            s_dir = resolve_workbench_secrets_dir(wb_path)
            if not s_dir.is_dir():
                continue
            for cred_file in s_dir.rglob("*"):
                if not cred_file.is_file() or cred_file.stat().st_size > 65_536:
                    continue
                for line in cred_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    cleaned = line.strip()
                    if not cleaned or cleaned.startswith("#"):
                        continue
                    if "=" in cleaned:
                        cleaned = cleaned.partition("=")[2].strip().strip("'\"")
                    if len(cleaned) >= MIN_SECRET_LEN:
                        collected.append(cleaned)
        return cls(collected)

    def scrub(self, text: str) -> str:
        out = text
        for pat in self._patterns:
            if pat in out:
                out = out.replace(pat, REDACTED)
        return out


def resolve_workbench_secrets_dir(workbench_root: Path) -> Path:
    manifest = workbench_root / "workbench.toml"
    rel_name = ".creds"
    if manifest.is_file():
        try:
            sec = tomllib.loads(manifest.read_text(encoding="utf-8")).get("security")
            if isinstance(sec, Mapping) and sec.get("secrets_dir"):
                rel_name = str(sec["secrets_dir"]).strip().strip("/") or ".creds"
        except (OSError, tomllib.TOMLDecodeError):
            rel_name = ".creds"
    return (workbench_root / rel_name).resolve()


def ensure_within_directory(target: Path, boundary_dir: Path) -> Path:
    resolved_boundary, resolved_target = boundary_dir.resolve(), target.resolve()
    if not resolved_target.is_relative_to(resolved_boundary):
        raise SandboxViolationError(f"Path {resolved_target} escapes workbench boundary {resolved_boundary}")
    return resolved_target


def build_sanitized_env(scratch_home: Path, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    clean = {k: source[k] for k in SAFE_ENV_PASSTHROUGH if source.get(k)}
    for k, v in source.items():
        if k.startswith("LC_") and not any(m in k.upper() for m in SENSITIVE_ENV_TOKENS):
            clean.setdefault(k, v)
    clean["HOME"] = str(scratch_home)
    clean.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return clean


def run_sandboxed_bash(
    cmd: str,
    *,
    cwd: Path,
    scratch_home: Path,
    scrubber: SecretScrubber,
    secrets_dir_name: str = ".creds",
    timeout_sec: int = 30,
) -> BashResult:
    if not cmd.strip():
        raise ValueError("bash command must be non-empty")
    for forbidden in {secrets_dir_name, ".creds"}:
        if re.search(rf"(^|[\s/'\"=]){re.escape(forbidden)}([\s/'\"]|$)", cmd):
            raise SandboxViolationError(
                f"Direct access to secrets directory '{forbidden}' is forbidden in bash syscall."
            )

    cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
    scratch_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    clamped = max(1, min(int(timeout_sec), 120))
    bash_bin = shutil.which("bash") or "/bin/bash"
    try:
        proc = subprocess.run(
            [bash_bin, "-c", cmd],
            cwd=str(cwd),
            env=build_sanitized_env(scratch_home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=clamped,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        p_out = exc.stdout if isinstance(exc.stdout, str) else ""
        p_err = exc.stderr if isinstance(exc.stderr, str) else ""
        out = f"{p_out}\n{p_err}".strip()
        return BashResult(124, f"[timeout after {clamped}s]\n{scrubber.scrub(out)}".strip()[:MAX_BASH_OUTPUT_CHARS])

    combined = scrubber.scrub("\n".join(p for p in (proc.stdout, proc.stderr) if p).strip())
    if len(combined) > MAX_BASH_OUTPUT_CHARS:
        combined = combined[:MAX_BASH_OUTPUT_CHARS] + "\n...[truncated by kernel]"
    return BashResult(proc.returncode, combined)
