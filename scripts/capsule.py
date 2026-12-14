"""Pack a pinned AOS snapshot or read its encrypted capsule offline. No AgentOS imports."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = (
    "LICENSE", "README.md", "pyproject.toml", "scripts/continuity.py", "scripts/capsule.py",
    "scripts/__init__.py", "scripts/vault.py", "toolbox/README.md", "toolbox/__init__.py", "toolbox/memory.py",
    "toolbox/reflect.py", "toolbox/reflection.py", "toolbox/mission.py", "toolbox/control.py",
    "toolbox/web/index.html", "toolbox/web/console.js", "toolbox/web/console.css",
    "templates/kernel.example.toml", "templates/workbench.example.toml", "templates/SOUL.example.md",
    "templates/PILOT.example.md", "src/agentos/py.typed", "src/agentos_adapters/py.typed",
)
RECOVERY = b"""# AOS recovery capsule v1

Private data. Keep offline. No provider, AOS service or original machine is needed.
Before decryption compare the CMS file SHA-256 with the independently kept receipt.
Use OpenSSL 3 CMS with the separate RSA private key. Never open partial output:
OpenSSL can emit bytes before the final authentication check. Require exit status 0.
After extraction verify `sha256sum -c checksums.sha256` in this directory.

Inside snapshot/home, read identity/{SOUL,USER}.md, global/state.md,
logs/ui_log.jsonl and logs/epochs/ as UTF-8. Each history line has its original
id and epoch_id. Task briefs under runtime/tasks refer to that history.
Where present, memory/history-v1.jsonl contains original episode IDs, ui_log
event numbers, evidence links, version reasons and discussions. memory/seen
records model exposure. Read identity/history for earlier identity revisions.
The SQLite copy is runtime/kernel.sqlite. Workbenches are separate and inert.
See manifest.json for versions and snapshot/manifest.json for file digests.

For a context drill, review the enclosed engine first. With Python 3.12+ on Linux:

    PYTHONPATH=engine/src python3 engine/scripts/continuity.py restore snapshot ../new-drill

Do not start services or replay tasks, approvals, messages or watches. Inspect
uncertain operations manually. Restore keys separately; grant permissions anew.
"""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def digest(stream: BinaryIO, copy: BinaryIO | None = None) -> str:
    """When consuming external files, use exactly the bytes that passed the pin check."""
    stream.seek(0)
    value = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        value.update(chunk)
        if copy is not None:
            copy.write(chunk)
    return value.hexdigest()


def member(name: str) -> Path:
    path = Path(name)
    require(bool(path.parts) and not path.is_absolute() and str(path) == name and "\\" not in name
            and name.isprintable() and not {"..", ".git", ".creds"}.intersection(path.parts)
            and not any(part.startswith(".env") for part in path.parts), "Invalid archive member")
    return path


def regular(path: Path) -> os.stat_result:
    info = path.lstat()
    require(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "Expected a regular file without links")
    return info


def crypt(src: BinaryIO, dst: BinaryIO, key: Path, *, encrypt: bool) -> None:
    binary = shutil.which("openssl")
    if not binary:
        raise ValueError("OpenSSL 3 required")
    if encrypt:
        options = ["-encrypt", "-outform", "DER", "-aes-256-gcm", "-recip", str(key),
                   "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256"]
    else:
        options = ["-decrypt", "-inform", "DER", "-inkey", str(key)]
    src.seek(0)
    result = subprocess.run([binary, "cms", "-binary", *options], stdin=src, stdout=dst,
                            stderr=subprocess.PIPE, env={"LC_ALL": "C", "OPENSSL_CONF": os.devnull}, timeout=600)
    require(result.returncode == 0, "CMS operation failed; check the key, OpenSSL and data integrity")
    dst.seek(0)


def checksums(hashes: dict[str, str]) -> bytes:
    return "".join(f"{value}  {name}\n" for name, value in sorted(hashes.items())).encode()


def archive(stream: BinaryIO, snapshot: Path, pin: str) -> None:
    path = snapshot / "manifest.json"
    regular(path)
    original = path.read_bytes()
    require(hashlib.sha256(original).hexdigest() == pin, "Snapshot ID differs from receipt")
    record = json.loads(original)
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    require(isinstance(record, dict) and record.get("format") == 2 and record.get("agentos") == version
            and isinstance(record.get("engine"), dict) and "src/agentos/__init__.py" in record["engine"]
            and isinstance(record.get("files"), dict) and "home/runtime/kernel.sqlite" in record["files"],
            "Take a new snapshot with matching engine fingerprints")
    meta = {"format": "aos-capsule", "version": 1, "agentos": version, "snapshot_id": pin,
            "created_at": datetime.now(UTC).isoformat(), "contents": ["RECOVERY.md", "engine/", "snapshot/"]}
    hashes: dict[str, str] = {}
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        def add(name: str, src: Path | bytes, expected: str | None = None) -> None:
            info = tarfile.TarInfo(str(member(name)))
            info.mode = 0o600
            info.size = regular(src).st_size if isinstance(src, Path) else len(src)
            source = src.open("rb") if isinstance(src, Path) else io.BytesIO(src)
            with source, tempfile.TemporaryFile() as checked:
                hashes[name] = digest(source, checked)
                require(info.size == checked.tell() and (expected is None or expected == hashes[name]),
                        "Snapshot or engine file changed")
                checked.seek(0)
                tar.addfile(info, checked)

        add("RECOVERY.md", RECOVERY)
        add("manifest.json", (json.dumps(meta, indent=2) + "\n").encode())
        add("snapshot/manifest.json", original)
        for name, expected in record["files"].items():
            require(name.startswith(("home/", "workbenches/")) and isinstance(expected, str), "Invalid snapshot entry")
            add(f"snapshot/{name}", snapshot / member(name), expected)
        for name, expected in record["engine"].items():
            require(name.startswith(("src/agentos/", "src/agentos_adapters/")) and name.endswith(".py")
                    and isinstance(expected, str), "Invalid engine entry")
            add(f"engine/{name}", ROOT / member(name), expected)
        for name in SUPPORT:
            add(f"engine/{name}", ROOT / name)
        add("checksums.sha256", checksums(hashes))


def extract(stream: BinaryIO, root: Path) -> str:
    hashes = {}
    with tarfile.open(fileobj=stream, mode="r:gz") as tar:
        for info in tar:
            require(info.isreg() and not info.issparse(), "Only regular files are supported")
            dest = root / member(info.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = tar.extractfile(info)
            if data is None:
                raise ValueError("Missing member data")
            with data, dest.open("xb+") as out:
                shutil.copyfileobj(data, out)
                if info.name != "checksums.sha256":
                    hashes[info.name] = digest(out)
    require(checksums(hashes) == (root / "checksums.sha256").read_bytes(), "Capsule checksum mismatch")
    meta = json.loads((root / "manifest.json").read_bytes())
    require(isinstance(meta, dict) and meta.get("format") == "aos-capsule" and meta.get("version") == 1,
            "Unsupported capsule format")
    pin = hashes["snapshot/manifest.json"]
    require(meta.get("snapshot_id") == pin and "RECOVERY.md" in hashes, "Incomplete capsule")
    record = json.loads((root / "snapshot/manifest.json").read_bytes())
    require(isinstance(record, dict) and record.get("agentos") == meta.get("agentos")
            and record.get("format") == 2, "Snapshot version mismatch")
    for prefix, section in (("snapshot", "files"), ("engine", "engine")):
        entries = record.get(section)
        require(isinstance(entries, dict) and bool(entries)
                and all(hashes.get(f"{prefix}/{name}") == value for name, value in entries.items()),
                "Snapshot or engine contents differ from the pinned manifest")
    return pin


def process(source: Path, destination: Path, key: Path, pin: str, *, pack: bool) -> dict[str, str]:
    source = source.resolve(strict=True)
    require(not key.is_symlink(), "Key or certificate must not be a link")
    key = key.resolve(strict=True)
    info = regular(key)
    require(pack or info.st_mode & 0o077 == 0, "Private key must be owner-only")
    require(not destination.is_symlink(), "Destination must not be a link")
    target = destination.resolve()
    require(not target.is_relative_to(source) and not target.exists(), "Use a new destination outside the source")
    for parent in target.parents:
        require(not any((parent / marker).exists() for marker in (".git", "kernel.toml", "workbench.toml")),
                "Keep recovery data outside repositories, homes and workbenches")
    with tempfile.TemporaryFile() as raw, tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp)
        if pack:
            archive(raw, source, pin)
            with (stage / "sealed").open("xb+") as encrypted:
                crypt(raw, encrypted, key, encrypt=True)
                sha = digest(encrypted)
            os.link(stage / "sealed", target)
        else:
            regular(source)
            with source.open("rb") as encrypted, tempfile.TemporaryFile() as checked:
                sha = digest(encrypted, checked)
                require(sha == pin, "Encrypted file differs from trusted SHA-256")
                crypt(checked, raw, key, encrypt=False)
            # Never extract plaintext emitted before the final GCM authentication result.
            pin = extract(raw, stage)
            os.rename(stage, target)
    return {"status": "sealed" if pack else "unpacked", "snapshot_id": pin, "sha256": sha}


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="capsule", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("pack", "unpack"):
        cmd = commands.add_parser(action)
        cmd.add_argument("source", type=Path)
        cmd.add_argument("destination", type=Path)
        cmd.add_argument("--cert" if action == "pack" else "--key", dest="key", type=Path, required=True)
        cmd.add_argument("--snapshot-id" if action == "pack" else "--sha256", dest="pin", required=True)
    args = parser.parse_args()
    try:
        receipt = process(args.source, args.destination, args.key, args.pin, pack=args.action == "pack")
    except (ValueError, KeyError, OSError, EOFError, tarfile.TarError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"capsule: {exc}\n")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
