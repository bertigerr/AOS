"""Install the exact release wheel offline and exercise its public console commands."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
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


FORBIDDEN_TOKEN_SHA256 = frozenset({
    "d520833362192736f7571512d27885a4dd3b3f7f9db21a8a54d431dcb6476fd8",
    "d875fe73cb868206b2f6467ac3a4fe4072b96cec0f775bbb6739a837bcb28631",
    "a1f0936e9ae0b874bda692998602dd2d7b24e4acbb212c3856a30fa196505d05",
    "064140363efc59a697ed6f9d6925571fae6b35405b13dcbf50da4429d95dc9cd",
})
SECRET = re.compile(
    r"(sk-[a-zA-Z0-9]{24,}|ghp_[a-zA-Z0-9]{24,}"
    r"|(?<![A-Za-z0-9])(?:bot)?\d{6,14}:AA[A-Za-z0-9_-]{28,}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)"
)
USER_HOME = re.compile(
    r"(?:/home/[A-Za-z0-9._-]+(?:/|['\"\s]|$)"
    r"|/Users/[A-Za-z0-9._-]+(?:/|['\"\s]|$)"
    r"|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\|['\"\s]|$))"
)


def check_public_file(name: str, data: bytes) -> None:
    parts = Path(name).parts
    require(not set(parts).intersection({"WORKLOG.md", ".env", "raw-docs", ".creds", "agent-home", ".agentos"}),
            f"Private file: {name}")
    text = data.decode("utf-8", errors="ignore")
    require(not SECRET.search(text), f"Potential hardcoded secret in {name}")
    require(not USER_HOME.search(text), f"Hardcoded user home in {name}")
    for regex in (r"[a-zA-Z0-9]+", r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*"):
        for token in set(re.findall(regex, text)):
            require(hashlib.sha256(token.lower().encode()).hexdigest() not in FORBIDDEN_TOKEN_SHA256,
                    f"Forbidden proprietary token in {name}")


def verify_source(source: tarfile.TarFile, version: str) -> None:
    """Boot the extracted console without site packages, credentials or provider calls."""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        source.extractall(base, filter="data")
        tree, home = base / f"agentos-{version}", base / "node"
        for name in ("uv.lock", "AGENTS.md", "scripts/forge/__main__.py", "scripts/capsule.py",
                     "toolbox/web/index.html", "toolbox/web/console.js", "toolbox/web/console.css"):
            require((tree / name).is_file(), f"Missing operator source {name}")
        env = {"HOME": str(base), "AGENTOS_HOME": str(home), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
               "PYTHONPATH": str(tree / "src")}
        cli = [sys.executable, "-S", "-P", "-m", "agentos"]
        subprocess.run([*cli, "init"], cwd=base, env=env, check=True, timeout=10, stdout=subprocess.DEVNULL)
        config = home / "kernel.toml"
        config.write_text(config.read_text().replace("127.0.0.1:7700", "127.0.0.1:0"))
        with subprocess.Popen([*cli, "up", "--mission"], cwd=base, env=env, stdout=subprocess.PIPE,
                              text=True) as owner:
            try:
                line = owner.stdout.readline() if owner.stdout else ""
                require(line.startswith("Mission Control http://127.0.0.1:"), "Console did not start")
                token = (home / "runtime/mission.token").read_text()
                port = int(line.split()[2].rsplit(":", 1)[1])
                client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    client.request("POST", "/api", json.dumps({"action": "state"}),
                                   {"Content-Type": "application/json", "Authorization": "Bearer " + token})
                    with client.getresponse() as response:
                        state = json.load(response)
                        require(response.status == 200 and state["epoch"] == 1, "Console state")
                        require(state["version"] == version, "Source console version mismatch")
                finally:
                    client.close()
            finally:
                owner.terminate()
                require(owner.wait(timeout=10) == 0, "Console shutdown")
        require(not (home / "runtime/mission.token").exists(), "Console token left behind")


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
        for member in binary.infolist():
            check_public_file(member.filename, binary.read(member))
        for template in (root / "templates").glob("*.example.*"):
            require(binary.read(f"agentos/templates/{template.name}") == template.read_bytes(), template.name)
        require(not any(p.startswith(("scripts/", "toolbox/")) for p in binary.namelist()),
                "Operator-only code in runtime wheel")
        verify_source(source, version)
        metadata = binary.read(f"agentos-{version}.dist-info/METADATA")
        require(b"Requires-Dist:" not in metadata, "Unexpected runtime dependency")
        require(f"Version: {version}".encode() in metadata.splitlines(), "Wheel metadata version mismatch")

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
                banner = service.stdout.readline() if service.stdout else ""
                require(f"AgentOS up (version={version}," in banner, "Wrong service build or startup failed")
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
