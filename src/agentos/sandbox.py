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
MIN_B64_SLICE_LEN = 8
MAX_BASH_OUTPUT_CHARS = 16_000
SENSITIVE_ENV_TOKENS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE_KEY")
SAFE_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "TZ", "USER", "LOGNAME")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\s*=\s*(.+)$")
QUOTED_SECRET_RE = re.compile(r"""['"]([^'"\n]{8,})['"]""")


class SandboxViolationError(PermissionError):
    """Raised when a command or path violates AgentOS sandbox boundaries."""


@dataclass(frozen=True, slots=True)
class BashResult:
    exit_code: int
    output: str


def _b64_alignment_slices(raw: bytes) -> list[str]:
    slices: list[str] = []
    for pad in (0, 1, 2):
        buf = (b"\x00" * pad) + raw
        enc = base64.b64encode(buf).decode("ascii")
        start = (0, 2, 3)[pad]
        end = (len(buf) // 3) * 4 + (len(buf) % 3)
        sub = enc[start:end]
        if len(sub) >= MIN_B64_SLICE_LEN:
            slices.append(sub)
    return slices


class SecretScrubber:
    """Scrubs direct, URL-encoded, and 3-offset Base64-encoded occurrences of known secrets."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        variants: set[str] = set()
        for raw in secrets:
            s = raw.strip()
            if len(s) < MIN_SECRET_LEN:
                continue
            raw_bytes = s.encode("utf-8")
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            for cand in (s, quote(s, safe=""), quote_plus(s), b64, b64.rstrip("="), *_b64_alignment_slices(raw_bytes)):
                if len(cand) >= MIN_SECRET_LEN:
                    variants.add(cand)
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
                if cred_file.is_symlink() or not cred_file.is_file() or cred_file.stat().st_size > 65_536:
                    continue
                text = cred_file.read_text(encoding="utf-8", errors="ignore")
                collected.extend(m.group(1) for m in QUOTED_SECRET_RE.finditer(text))
                for line in text.splitlines():
                    cleaned = line.strip()
                    if not cleaned or cleaned.startswith("#"):
                        continue
                    assign = ENV_ASSIGN_RE.match(cleaned)
                    val = assign.group(1).strip().strip("'\"") if assign else cleaned
                    if len(val) >= MIN_SECRET_LEN:
                        collected.append(val)
        return cls(collected)

    def scrub(self, text: str) -> str:
        out = text
        for pat in self._patterns:
            if pat in out:
                out = out.replace(pat, REDACTED)
        return out


def ensure_within_directory(target: Path, boundary_dir: Path) -> Path:
    resolved_boundary, resolved_target = boundary_dir.resolve(), target.resolve()
    if not resolved_target.is_relative_to(resolved_boundary):
        raise SandboxViolationError(f"Path {resolved_target} escapes workbench boundary {resolved_boundary}")
    return resolved_target


def resolve_workbench_secrets_dir(workbench_root: Path) -> Path:
    wb_resolved = workbench_root.resolve()
    default_dir = wb_resolved / ".creds"
    manifest = wb_resolved / "workbench.toml"
    rel_name = ".creds"
    if manifest.is_file() and not manifest.is_symlink():
        try:
            sec = tomllib.loads(manifest.read_text(encoding="utf-8")).get("security")
            if isinstance(sec, Mapping) and sec.get("secrets_dir"):
                rel_name = str(sec["secrets_dir"]).strip().strip("/") or ".creds"
        except (OSError, tomllib.TOMLDecodeError):
            rel_name = ".creds"
    candidate = wb_resolved / rel_name
    if candidate.is_symlink():
        return default_dir
    try:
        resolved = ensure_within_directory(candidate, wb_resolved)
    except SandboxViolationError:
        return default_dir
    return default_dir if resolved == wb_resolved else resolved


def build_sanitized_env(scratch_home: Path, *, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    clean = {k: source[k] for k in SAFE_ENV_PASSTHROUGH if source.get(k)}
    for k, v in source.items():
        if k.startswith("LC_") and not any(m in k.upper() for m in SENSITIVE_ENV_TOKENS):
            clean.setdefault(k, v)
    clean["HOME"] = str(scratch_home)
    clean.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return clean


def _check_command_excludes_secrets_dirs(cmd: str, forbidden_names: Iterable[str]) -> None:
    names = {n.strip("/") for n in forbidden_names if n.strip("/")} | {".creds"}
    boundary = r"(^|[\s/'\"=<>|;&()`$*?\[:])"
    tail = r"([\s/'\"<>|;&()`$*?\]*]|$)"
    for name in names:
        stem = name[:5] if name.startswith(".cred") and len(name) >= 5 else name
        if re.search(rf"{boundary}{re.escape(stem)}{tail}", cmd) or name in cmd:
            raise SandboxViolationError(f"Direct access to secrets directory '{name}' is forbidden in bash syscall.")


def run_sandboxed_bash(
    cmd: str,
    *,
    cwd: Path,
    scratch_home: Path,
    scrubber: SecretScrubber,
    secrets_dir_name: str = ".creds",
    extra_forbidden_dirs: Iterable[str] = (),
    timeout_sec: int = 30,
) -> BashResult:
    if not cmd.strip():
        raise ValueError("bash command must be non-empty")
    _check_command_excludes_secrets_dirs(cmd, (secrets_dir_name, *extra_forbidden_dirs))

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
