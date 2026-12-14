"""L0 Structural & Clean-Room Guardrails: Zero Runtime Deps, measured growth, and zero NDA/secret leaks."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

KERNEL_REFERENCE = 3000

FORBIDDEN_TOKEN_SHA256 = frozenset(
    {
        "d520833362192736f7571512d27885a4dd3b3f7f9db21a8a54d431dcb6476fd8",
        "d875fe73cb868206b2f6467ac3a4fe4072b96cec0f775bbb6739a837bcb28631",
        "a1f0936e9ae0b874bda692998602dd2d7b24e4acbb212c3856a30fa196505d05",
        # SHA-256 of additional forbidden token
        "064140363efc59a697ed6f9d6925571fae6b35405b13dcbf50da4429d95dc9cd",
    }
)
FORBIDDEN_FILENAMES = frozenset({"WORKLOG.md", ".env"})
FORBIDDEN_DIRS = frozenset({"raw-docs", ".creds", "agent-home", ".agentos"})
SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "embeddeddolt",
        "dolt",
        "proxieddb",
        "backup",
        "export-state",
    }
)

WORD_RE = re.compile(r"[a-zA-Z0-9]+")
TOKEN_SPLIT_RE = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*")
HARDCODED_SECRET_RE = re.compile(
    r"(sk-[a-zA-Z0-9]{24,}|ghp_[a-zA-Z0-9]{24,}"
    r"|(?<![A-Za-z0-9])(?:bot)?\d{6,14}:AA[A-Za-z0-9_-]{28,}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
HARDCODED_USER_HOME_RE = re.compile(
    r"(?:/home/[A-Za-z0-9._-]+(?:/|['\"\s]|$)"
    r"|/Users/[A-Za-z0-9._-]+(?:/|['\"\s]|$)"
    r"|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\|['\"\s]|$))"
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _iter_repo_files(repo_root: Path) -> list[Path]:
    # A local ignored credential file must never be read. Staged/tracked files
    # are not ignored by git check-ignore and still fail the filename check.
    git = shutil.which("git")
    local_env = git and (repo_root / ".git").exists() and subprocess.run(
        [git, "check-ignore", "-q", "--", ".env"], cwd=repo_root, check=False
    ).returncode == 0
    collected: list[Path] = []
    for path in repo_root.rglob("*"):
        rel_parts = path.relative_to(repo_root).parts
        if rel_parts == (".env",) and local_env:
            continue
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if path.is_file():
            collected.append(path)
    return collected


def test_zero_runtime_dependencies() -> None:
    pyproject_path = _repo_root() / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert deps == [], f"Invariant #1 violated: runtime dependencies must be empty, got {deps!r}"


def test_source_size() -> None:
    src_dir = _repo_root() / "src" / "agentos"
    py_files = sorted(src_dir.rglob("*.py"))
    assert py_files, "Expected at least __init__.py inside src/agentos/"
    total_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in py_files)
    all_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in src_dir.parent.rglob("*.py"))
    print(f"kernel={total_lines} ({total_lines - KERNEL_REFERENCE:+d} vs {KERNEL_REFERENCE}); src={all_lines}")
    assert all_lines < 4500, f"Kernel and adapters size: {all_lines}"
    if total_lines > KERNEL_REFERENCE:
        adr = (_repo_root() / "ARCHITECTURE.md").read_text(encoding="utf-8").split("### ADR-10.")[1].split("## 0.")[0]
        rows = re.findall(r"^\| (\d+) \| (\d+) \| \S.+ \|$", adr, re.MULTILINE)
        assert rows, "Document the privileged boundary, simpler alternative and regression in ADR-10"
        kernel, delivery = map(int, rows[-1])
        assert total_lines <= kernel and all_lines <= delivery, "Account for measured growth in ADR-10"


def test_clean_room_repository_integrity() -> None:
    repo_root = _repo_root()
    files = _iter_repo_files(repo_root)
    assert files, "Expected non-empty repository file list."

    for file_path in files:
        rel = file_path.relative_to(repo_root)
        assert file_path.name not in FORBIDDEN_FILENAMES, f"Forbidden private file inside repo: {rel}"
        for forbidden_dir in FORBIDDEN_DIRS:
            assert forbidden_dir not in rel.parts, f"Forbidden directory '{forbidden_dir}' inside repo: {rel}"

        text = file_path.read_text(encoding="utf-8", errors="ignore")
        assert not HARDCODED_SECRET_RE.search(text), f"Potential hardcoded secret detected in {rel}"
        assert not HARDCODED_USER_HOME_RE.search(text), f"Hardcoded OS user home path detected in {rel}"

        for regex in (WORD_RE, TOKEN_SPLIT_RE):
            for match in regex.finditer(text):
                digest = hashlib.sha256(match.group(0).lower().encode("utf-8")).hexdigest()
                assert digest not in FORBIDDEN_TOKEN_SHA256, (
                    f"Clean-Room violation in {rel}: forbidden proprietary token hash {digest[:12]}"
                )
