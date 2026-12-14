"""Secret Scrubber, safe read-only FS inspectors, and OS/opt-in bash runner (ARCHITECTURE.md Section 9)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus

from agentos.config import WorkbenchManifest
from agentos.guard import capture

REDACTED = "***REDACTED***"
MIN_SECRET_LEN = 6
MIN_B64_SLICE_LEN = 8
MAX_OUTPUT_CHARS = 16_000
MAX_READ_FILE_BYTES = 262_144
_CURSOR_KEY = os.urandom(32)
SENSITIVE_ENV_TOKENS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE_KEY")
SAFE_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "TZ", "USER", "LOGNAME")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\s*=\s*(.+)$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
QUOTED_SECRET_RE = re.compile(r"""['"]([^'"\n]{8,})['"]""")

class SandboxViolationError(PermissionError):
    """Raised when a command or path violates AgentOS security boundaries."""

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

def load_workbench_credentials(secrets_dir: Path) -> tuple[dict[str, str], list[str]]:
    env_vars: dict[str, str] = {}
    values: list[str] = []
    if not secrets_dir.is_dir() or secrets_dir.is_symlink():
        return env_vars, values
    for cred_file in sorted(secrets_dir.rglob("*")):
        if cred_file.is_symlink() or not cred_file.is_file() or cred_file.stat().st_size > 65_536:
            continue
        text = cred_file.read_text(encoding="utf-8", errors="ignore")
        values.extend(m.group(1) for m in QUOTED_SECRET_RE.finditer(text))
        saw_kv = False
        for line in text.splitlines():
            cleaned = line.strip()
            if not cleaned or cleaned.startswith("#"):
                continue
            m = ENV_ASSIGN_RE.match(cleaned)
            if m:
                key, val = cleaned.partition("=")[0].strip(), m.group(1).strip().strip("'\"")
                if ENV_KEY_RE.match(key):
                    env_vars[key], saw_kv = val, True
            else:
                val = cleaned
            if len(val) >= MIN_SECRET_LEN:
                values.append(val)
        if not saw_kv and text.strip() and (stem := re.sub(r"[^A-Za-z0-9_]", "_", cred_file.stem).upper().strip("_")):
            env_vars[f"AGENTOS_CRED_{stem}"] = text.strip()
    return env_vars, values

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
        cls, mounts: Mapping[str, Path], *, extra_secrets: Iterable[str] = (), environ: Mapping[str, str] | None = None
    ) -> SecretScrubber:
        env_map = os.environ if environ is None else environ
        collected = [
            val.strip() for key,
            val in env_map.items() if val.strip() and any(m in key.upper() for m in SENSITIVE_ENV_TOKENS)]
        collected.extend(extra_secrets)
        for wb_path in mounts.values():
            _, vals = load_workbench_credentials(resolve_workbench_secrets_dir(wb_path))
            collected.extend(vals)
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
    try:
        manifest = WorkbenchManifest.load_optional("mounted", workbench_root)
    except (OSError, ValueError):
        return workbench_root.resolve() / ".creds"
    return (manifest.root / manifest.secrets_dir).resolve()

def sensitive_path(path: Path) -> bool:
    private = {".creds", ".git", ".runtime", "SOUL.md", "mission.token", "continuity.toml", "triggers.toml",
               "continuity.json", "continuity.id", "aos-target"}
    return any(p in private or p.startswith(".env") or p.lower().endswith((".cms", ".key", ".pem", ".p12", ".agekey"))
               for p in path.parts)

def safe_read_target(base_dir: Path, rel_path: str, excluded_dirs: Iterable[Path]) -> Path:
    base_resolved = base_dir.resolve()
    raw = (base_resolved / (rel_path.strip() or ".")).resolve()
    ensure_within_directory(raw, base_resolved)
    excluded_resolved = tuple(p.resolve() for p in excluded_dirs)
    for ex in excluded_resolved:
        if raw == ex or raw.is_relative_to(ex):
            raise SandboxViolationError(f"Access to protected directory is forbidden: {rel_path!r}")
    if sensitive_path(raw.relative_to(base_resolved)):
        raise SandboxViolationError("Access to .creds or private files is forbidden.")
    return raw

def safe_list_dir(
    base_dir: Path, rel_path: str = ".", *, excluded_dirs: Iterable[Path] = (), scrubber: SecretScrubber
) -> str:
    excluded = tuple(p.resolve() for p in excluded_dirs)
    target = safe_read_target(base_dir, rel_path, excluded)
    if not target.is_dir():
        raise ValueError(f"Not a directory: {rel_path!r}")
    base_resolved = base_dir.resolve()
    rows: list[str] = []
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
        if sensitive_path(Path(entry.name)):
            continue
        try:
            resolved_entry = entry.resolve()
        except OSError:
            continue
        if not resolved_entry.is_relative_to(base_resolved):
            continue
        if sensitive_path(resolved_entry.relative_to(base_resolved)):
            continue
        if any(resolved_entry == ex or resolved_entry.is_relative_to(ex) for ex in excluded):
            continue
        if resolved_entry.is_dir():
            rows.append(f"{entry.name}/")
        elif resolved_entry.is_file():
            rows.append(f"{entry.name} ({resolved_entry.stat().st_size} B)")
        if len(rows) >= 200:
            rows.append("...[truncated at 200 entries]")
            break
    return scrubber.scrub("\n".join(rows) if rows else "(empty directory)")

def safe_read_file(
    base_dir: Path, rel_path: str, *, excluded_dirs: Iterable[Path] = (), scrubber: SecretScrubber,
    start_line: int = 1, max_lines: int = 200, whole: bool = False, cursor: str = ""
) -> str:
    if not rel_path.strip():
        raise ValueError("fs_read requires a non-empty file path")
    target = safe_read_target(base_dir, rel_path, excluded_dirs)
    try:
        st = target.stat()
    except FileNotFoundError as exc:
        raise ValueError(f"File not found: {rel_path!r}") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise SandboxViolationError(f"Not a regular file: {rel_path!r}")
    version = hashlib.sha256(f"{target}:{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_size}".encode()).hexdigest()

    def token(offset: int, line: int, column: int) -> str:
        value = f"{offset}:{line}:{column}"
        return value + ":" + hmac.digest(_CURSOR_KEY, (version + value).encode(), "sha256").hex()

    offset, line, column = 0, 1, 0
    if cursor:
        if not re.fullmatch(r"(?:[0-9]{1,20}:){3}[a-f0-9]{64}", cursor):
            raise ValueError("Invalid cursor")
        offset, line, column = map(int, cursor.split(":")[:3])
        if whole or not hmac.compare_digest(token(offset, line, column), cursor):
            raise ValueError("Stale cursor or changed source; restart without cursor")
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        raw = os.pread(fd, MAX_READ_FILE_BYTES, offset)
        current = os.fstat(fd)
        if not os.path.samestat(st, current) or current.st_ctime_ns != st.st_ctime_ns:
            raise ValueError("Source changed during read")
    finally:
        os.close(fd)
    if whole:
        if st.st_size > MAX_OUTPUT_CHARS or b"\0" in raw:
            raise ValueError("Expected a UTF-8 text file of at most 16000 bytes")
        return scrubber.scrub(raw.decode("utf-8"))
    if not st.st_size:
        return "(empty file) EOF"
    if offset + len(raw) < st.st_size:
        raw = raw[:raw.rfind(b"\n") + 1]
        if not raw:
            raise ValueError("Single line exceeds byte window; split it locally before reading")
    first = max(1, start_line, line)
    count, room = max(1, min(max_lines, 400)), MAX_OUTPUT_CHARS - 256
    rows: list[str] = []
    for part in raw.splitlines(keepends=True):
        if line >= first:
            if len(rows) == count or room < 32:
                break
            text = scrubber.scrub(part.rstrip(b"\r\n").decode("utf-8", errors="replace"))
            prefix = f"{line}: " if not column else f"{line} (+{column}): "
            fragment = text[column:column + room - len(prefix) - 1]
            rows.append(prefix + fragment)
            room -= len(rows[-1]) + 1
            if column + len(fragment) < len(text):
                column += len(fragment)
                break
        offset, line, column = offset + len(part), line + 1, 0
    coverage = f"{first}..{first + len(rows) - 1}" if rows else "none"
    end = "EOF" if offset == st.st_size else f"truncated; repeat with cursor={token(offset, line, column)}"
    return "\n".join([f"[lines={coverage} version={version} {end}]", *rows])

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

def copy_workspace(source: Path, work: Path, hidden: set[Path]) -> None:
    def ignore(parent: str, names: list[str]) -> set[str]:
        skipped = set()
        for name in names:
            path = Path(parent) / name
            if (sensitive_path(Path(name)) or path.is_symlink() or path in hidden
                    or not (path.is_dir() or (path.is_file() and path.stat().st_nlink == 1))):
                skipped.add(name)
        return skipped
    shutil.copytree(source, work, ignore=ignore)
    for name in ("AGENTS.md", "state.md"):
        if (work / name).is_file():
            os.chmod(work / name, 0o444)

def run_configured_bash(
    cmd: str, *, mode: str, cwd: Path, scratch_home: Path, agentos_home: Path, scrubber: SecretScrubber,
    hidden_secret_dirs: Iterable[Path] = (), secrets_dir_name: str = ".creds",
    extra_forbidden_dirs: Iterable[str] = (), timeout_sec: int = 30
) -> BashResult:
    if mode == "disabled":
        raise SandboxViolationError(
            "bash syscall is disabled (security.bash_mode='disabled'); use fs_list/fs_read instead.")
    if mode not in {"bwrap", "host_unsandboxed"}:
        raise SandboxViolationError(f"Unsupported bash_mode: {mode!r}")
    if not cmd.strip():
        raise ValueError("bash command must be non-empty")
    forbidden_names = {secrets_dir_name, *extra_forbidden_dirs, *(p.name for p in hidden_secret_dirs)}
    _check_command_excludes_secrets_dirs(cmd, forbidden_names)
    cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
    scratch_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    clamped = max(1, min(int(timeout_sec), 120))
    bash_bin = shutil.which("bash") or "/bin/bash"
    env = build_sanitized_env(scratch_home)
    argv = [bash_bin, "-c", cmd]
    if mode == "bwrap":
        if not shutil.which("bwrap"):
            raise SandboxViolationError("bwrap unavailable, refusing to fall back to the host.")
        with tempfile.TemporaryDirectory(dir=agentos_home / "runtime") as directory:
            work = Path(directory) / "work"
            copy_workspace(cwd, work, {*hidden_secret_dirs, agentos_home})
            argv = worker_command(argv, work, env, socket=None)
            rc, output = capture(argv, work, env, clamped)
    else:
        rc, output = capture(argv, cwd, env, clamped)
    combined = scrubber.scrub(output)
    if mode == "bwrap" and rc and combined.startswith("bwrap:"):
        raise SandboxViolationError(f"OS bwrap sandbox unavailable ({combined.splitlines()[0]}).")
    if len(combined) > MAX_OUTPUT_CHARS:
        combined = combined[:MAX_OUTPUT_CHARS] + "\n...[truncated by kernel]"
    return BashResult(rc, combined)

def worker_command(argv: list[str], work: Path, env: dict[str, str], *, socket: Path | None) -> list[str]:
    """Minimal Linux root. No host home, host /tmp, network or parent processes."""
    binary = shutil.which("bwrap")
    if not binary:
        raise SandboxViolationError("bwrap unavailable, refusing to fall back to the host.")
    args = [binary, "--die-with-parent", "--unshare-all", "--new-session", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/scratch", "--dir", "/worker"]
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    args.extend(["--bind" if socket else "--ro-bind", str(work), "/work", "--chdir", "/work"])
    env.update(HOME="/worker", TMPDIR="/scratch", PATH="/usr/bin:/bin", WORKBENCH_RUNTIME="/scratch")
    if socket:
        args.extend(["--ro-bind", str(socket), "/broker.sock", "--ro-bind", str(Path(__file__).parent), "/opt/agentos"])
        launcher = work.parent / "agentos-ctl"
        if not launcher.exists():
            launcher.write_text("#!/bin/sh\nexec /usr/bin/python3 -I -c 'import sys; sys.path.insert(0,\"/opt\"); "
                                "from agentos.ctl import main; sys.exit(main())' \"$@\"\n")
            launcher.chmod(0o500)
        args.extend(["--ro-bind", str(launcher), "/opt/bin/agentos-ctl"])
        env.update(AGENTOS_SOCKET="/broker.sock", PATH="/opt/bin:/usr/bin:/bin")
        for name in ("AGENTS.md", "state.md", "verifiers", "skills"):
            if (work / name).is_symlink():
                raise SandboxViolationError(f"Refusing a symlink as a read-only mount: {name}")
            if (work / name).exists():
                args.extend(["--ro-bind", str(work / name), f"/work/{name}"])
    return [*args, "--", *argv]
