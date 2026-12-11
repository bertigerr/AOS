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

SENSITIVE_ENV_TOKENS = (
    "API_KEY",
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE_KEY",
)

SAFE_ENV_PASSTHROUGH = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "TZ",
    "USER",
    "LOGNAME",
)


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
            candidate = raw.strip()
            if len(candidate) < MIN_SECRET_LEN:
                continue
            variants.add(candidate)
            url_enc = quote(candidate, safe="")
            if len(url_enc) >= MIN_SECRET_LEN:
                variants.add(url_enc)
            url_plus = quote_plus(candidate)
            if len(url_plus) >= MIN_SECRET_LEN:
                variants.add(url_plus)
            b64 = base64.b64encode(candidate.encode("utf-8")).decode("ascii")
            if len(b64) >= MIN_SECRET_LEN:
                variants.add(b64)
                stripped_b64 = b64.rstrip("=")
                if len(stripped_b64) >= MIN_SECRET_LEN:
                    variants.add(stripped_b64)
        self._patterns: tuple[str, ...] = tuple(sorted(variants, key=len, reverse=True))

    @classmethod
    def from_environment_and_mounts(
        cls,
        mounts: Mapping[str, Path],
        *,
        extra_secrets: Iterable[str] = (),
        environ: Mapping[str, str] | None = None,
    ) -> SecretScrubber:
        env_map = os.environ if environ is None else environ
        collected: list[str] = list(extra_secrets)
        for key, val in env_map.items():
            upper = key.upper()
            if any(marker in upper for marker in SENSITIVE_ENV_TOKENS) and val.strip():
                collected.append(val.strip())

        for wb_path in mounts.values():
            secrets_dir = resolve_workbench_secrets_dir(wb_path)
            if secrets_dir.is_dir():
                for cred_file in secrets_dir.rglob("*"):
                    if not cred_file.is_file() or cred_file.stat().st_size > 65_536:
                        continue
                    try:
                        text = cred_file.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    for line in text.splitlines():
                        cleaned = line.strip()
                        if not cleaned or cleaned.startswith("#"):
                            continue
                        if "=" in cleaned:
                            _, _, rhs = cleaned.partition("=")
                            cleaned = rhs.strip().strip("'\"")
                        if len(cleaned) >= MIN_SECRET_LEN:
                            collected.append(cleaned)
        return cls(collected)

    def scrub(self, text: str) -> str:
        if not text or not self._patterns:
            return text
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
            parsed = tomllib.loads(manifest.read_text(encoding="utf-8"))
            sec = parsed.get("security")
            if isinstance(sec, Mapping) and sec.get("secrets_dir"):
                rel_name = str(sec["secrets_dir"]).strip().strip("/") or ".creds"
        except (OSError, tomllib.TOMLDecodeError):
            rel_name = ".creds"
    return (workbench_root / rel_name).resolve()


def ensure_within_directory(target: Path, boundary_dir: Path) -> Path:
    resolved_boundary = boundary_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_boundary):
        raise SandboxViolationError(
            f"Path {resolved_target} escapes workbench boundary {resolved_boundary}"
        )
    return resolved_target


def build_sanitized_env(
    scratch_home: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    clean: dict[str, str] = {}
    for key in SAFE_ENV_PASSTHROUGH:
        val = source.get(key)
        if val:
            clean[key] = val
    for key, val in source.items():
        upper = key.upper()
        if any(marker in upper for marker in SENSITIVE_ENV_TOKENS):
            continue
        if upper.startswith("AGENTOS_"):
            continue
        if key not in clean and key.startswith("LC_"):
            clean[key] = val
    clean["HOME"] = str(scratch_home)
    clean.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return clean


def _check_command_excludes_secrets_dir(cmd: str, secrets_dir_name: str) -> None:
    for forbidden in {secrets_dir_name, ".creds"}:
        escaped = re.escape(forbidden)
        pattern = rf"(^|[\s/'\"=]){escaped}([\s/'\"]|$)"
        if re.search(pattern, cmd):
            raise SandboxViolationError(
                f"Direct access to secrets directory '{forbidden}' is forbidden in bash syscall; "
                "use out-of-process skill broker instead."
            )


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
    _check_command_excludes_secrets_dir(cmd, secrets_dir_name)

    cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
    scratch_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    clamped_timeout = max(1, min(int(timeout_sec), 120))
    bash_bin = shutil.which("bash") or "/bin/bash"

    try:
        proc = subprocess.run(
            [bash_bin, "-c", cmd],
            cwd=str(cwd),
            env=build_sanitized_env(scratch_home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=clamped_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        partial_err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        combined = scrubber.scrub(f"{partial_out}\n{partial_err}".strip())
        return BashResult(
            exit_code=124,
            output=f"[timeout after {clamped_timeout}s]\n{combined}".strip()[:MAX_BASH_OUTPUT_CHARS],
        )

    parts = [p for p in (proc.stdout, proc.stderr) if p]
    combined = "\n".join(parts).strip()
    scrubbed = scrubber.scrub(combined)
    if len(scrubbed) > MAX_BASH_OUTPUT_CHARS:
        scrubbed = scrubbed[:MAX_BASH_OUTPUT_CHARS] + "\n...[truncated by kernel]"
    return BashResult(exit_code=proc.returncode, output=scrubbed)
