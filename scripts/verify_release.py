"""Install the exact release wheel offline and exercise its public console commands."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def verify(directory: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    archive = directory / f"agentos-{version}.tar.gz"
    wheel = directory / f"agentos-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as binary, tarfile.open(archive) as source:
        for name in binary.namelist() + source.getnames():
            parts = Path(name).parts
            require(not set(parts).intersection({".env", ".git", ".beads", ".creds", ".venv", "__pycache__"}),
                    f"Private member {name}")
            require(not name.endswith((".sqlite", ".pyc", "gemini-api-curl-example.txt")), f"Private file {name}")
        for template in (root / "templates").glob("*.example.*"):
            require(binary.read(f"agentos/templates/{template.name}") == template.read_bytes(), template.name)
        metadata = binary.read(f"agentos-{version}.dist-info/METADATA")
        require(b"Requires-Dist:" not in metadata, "Unexpected runtime dependency")

    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv required for the release check")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        venv, home, wb = base / "venv", base / "node", base / "sample"
        subprocess.run([uv, "venv", "--python", sys.executable, str(venv)], check=True)
        subprocess.run([uv, "pip", "install", "--offline", "--no-deps", "--python", str(venv / "bin/python"),
                        str(wheel)], check=True)
        env = {"HOME": str(base), "AGENTOS_HOME": str(home), "PATH": f"{venv}/bin:/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
        exe = str(venv / "bin/agentos")

        def cli(*args: str) -> str:
            return subprocess.check_output([exe, *args], env=env, cwd=base, text=True, timeout=15)

        require(cli("--version").strip() == f"agentos {version}", "Version mismatch")
        subprocess.run([str(venv / "bin/agentos-ctl"), "--help"], cwd=base, env=env, check=True,
                       stdout=subprocess.DEVNULL)
        cli("init")
        require("idempotent" in cli("init"), "Non-idempotent bootstrap")
        for dest, name in (("identity/SOUL.md", "SOUL.example.md"), ("identity/USER.md", "PILOT.example.md"),
                           ("kernel.toml", "kernel.example.toml")):
            require((home / dest).read_bytes() == (root / "templates" / name).read_bytes(), dest)
        wb.mkdir()
        (wb / "workbench.toml").write_text(
            '[workbench]\nid="sample"\ndefault_profile="test"\n[security]\nsandbox="local"\n'
            '[verification]\nverifier_cmd="python -I verify.py"\n'
        )
        (wb / "worker.py").write_text("open('answer', 'w').write('42')\nprint('sample result')\n")
        (wb / "verify.py").write_text("raise SystemExit(open('answer').read() != '42')\n")
        config = home / "kernel.toml"
        config.write_text(config.read_text().replace("[security]", '[security]\ntrusted_local_workers=["sample"]')
                          + '\n[harnesses.test]\ncmd=["python","-I","worker.py"]\n[profiles.test]\nharness="test"\n')
        cli("workbench", "mount", str(wb))
        with subprocess.Popen([exe, "up"], cwd=base, env=env, stdout=subprocess.PIPE, text=True) as service:
            try:
                require(bool(service.stdout and "AgentOS up" in service.stdout.readline()), "Service startup failed")
                pid = json.loads(cli("submit", "sample", "check"))["pid"]
                for _ in range(25):
                    if "verifier passed" in cli("inbox"):
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f"No verified delivery: {cli('ps')}")
                require("sample result" in cli("result", pid), "Missing task result")
                require(not (wb / "answer").exists(), "Worker modified the original")
            finally:
                service.terminate()
                require(service.wait(timeout=10) == 0, "Service shutdown failed")

    sums = "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in (wheel, archive))
    (directory / "SHA256SUMS").write_text(sums)
    print(f"Installed release {version} passed offline checks.\n{sums}")


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())
