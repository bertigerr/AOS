"""Clean-room checks for the Git index, tracked edits and release artifacts."""
from __future__ import annotations

import ast
import hashlib
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from scripts import verify_release

ROOT = Path(__file__).resolve().parents[1]


def test_zero_runtime_dependencies() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["dependencies"] == []


def test_kernel_boundary_has_zero_adapter_imports() -> None:
    forbidden = ("entity_adapters", "toolbox", "scripts")
    prefixes = tuple(f"{p}." for p in forbidden)
    violations: list[str] = []
    for path in sorted((ROOT / "src" / "entity").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in forbidden or alias.name.startswith(prefixes):
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module and (
                node.module in forbidden or node.module.startswith(prefixes)
            ):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: from {node.module}")
    assert not violations, "Kernel src/entity/ must not import adapters/toolbox/scripts:\n" + "\n".join(violations)


def check_checkout(root: Path, git: str) -> None:
    # Read the index itself: a staged secret may be absent from the working copy.
    entries = subprocess.check_output([git, "ls-files", "--stage", "-z"], cwd=root)
    assert entries
    for entry in entries.rstrip(b"\0").split(b"\0"):
        meta, raw = entry.split(b"\t", 1)
        name = os.fsdecode(raw)
        blob = subprocess.check_output([git, "cat-file", "blob", meta.split()[1].decode()], cwd=root)
        verify_release.check_public_file(name, blob)
        path = root / name
        if path.is_file() and not path.is_symlink() and (content := path.read_bytes()) != blob:
            verify_release.check_public_file(name, content)


def test_clean_room_repository_integrity() -> None:
    if not (ROOT / ".git").exists():
        pytest.skip("No Git index in a source distribution")
    git = shutil.which("git")
    assert git
    check_checkout(ROOT, git)


def test_staged_and_tracked_but_not_private_local_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git = shutil.which("git")
    if not git:
        pytest.skip("Git unavailable")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    subprocess.run([git, "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.setattr(verify_release, "FORBIDDEN_TOKEN_SHA256", {hashlib.sha256(b"synthetic-nda").hexdigest()})
    path = tmp_path / "example.txt"
    (tmp_path / ".env").write_text("synthetic-nda")
    path.write_text("synthetic-nda")
    subprocess.run([git, "add", "example.txt"], cwd=tmp_path, check=True)
    path.write_text("public")
    with pytest.raises(RuntimeError, match="proprietary"):
        check_checkout(tmp_path, git)
    subprocess.run([git, "add", "example.txt"], cwd=tmp_path, check=True)
    check_checkout(tmp_path, git)
    path.write_text("synthetic-nda")
    with pytest.raises(RuntimeError, match="proprietary"):
        check_checkout(tmp_path, git)
