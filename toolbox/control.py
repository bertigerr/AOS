"""Privileged operator actions. Never expose this interface to tools or worker sockets."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import tomllib
from urllib.parse import urlsplit

from agentos.config import KernelConfig, atomic_write_text
from agentos.daemon import KernelRuntime
from agentos.model import ChatMessage, LLMRequest
from agentos.sandbox import SecretScrubber
from scripts.continuity import regular, require
from toolbox.memory import Row, field

IDENTITY = {"SOUL": "SOUL.md", "PILOT": "USER.md"}


def revision(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def identity(cfg: KernelConfig, name: str) -> dict[str, str]:
    path = cfg.home / "identity" / IDENTITY[name]
    require(path.resolve() == path and regular(path).st_size <= 65536, "Unsafe identity file")
    text = path.read_text()
    return {"text": text, "revision": revision(text)}


def git(cfg: KernelConfig, *args: str) -> str:
    binary = shutil.which("git", path=os.defpath)
    if not binary:
        raise ValueError("Git unavailable")
    repo = cfg.home / "runtime/identity.git"
    require(repo.resolve() == repo, "Unsafe identity history")
    command = [binary, "--no-pager", "--git-dir", str(repo), "--work-tree", str(cfg.home / "identity"),
               "-c", "core.hooksPath=/dev/null", "-c", "user.name=Pilot", "-c", "user.email=pilot@node.invalid"]
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C.UTF-8"}
    return subprocess.run([*command, *args], env=env, cwd=cfg.home / "identity", capture_output=True,
                          text=True, timeout=10, check=True).stdout


def record(cfg: KernelConfig, name: str, text: str) -> None:
    version = cfg.home / "identity/history" / f"{time.time_ns()}-{name}.md"
    require(version.parent.resolve() == version.parent, "Unsafe identity history")
    atomic_write_text(version, text)
    if cfg.node.git_autocommit_identity and shutil.which("git", path=os.defpath):
        if not (cfg.home / "runtime/identity.git").exists():
            git(cfg, "init", "-q")
        git(cfg, "add", "--", IDENTITY[name])
        git(cfg, "commit", "-q", "--allow-empty", "-m", f"Pilot: {name}")


def log(cfg: KernelConfig, name: str) -> str:
    if (cfg.home / "runtime/identity.git").is_dir():
        return git(cfg, "log", "-12", "-p", "--no-ext-diff", "--no-textconv", "--", IDENTITY[name])[:64000]
    history = sorted((cfg.home / "identity/history").glob(f"*-{name}.md"))[-12:]
    return "".join("".join(difflib.unified_diff(a.read_text().splitlines(True), b.read_text().splitlines(True),
                   a.name, b.name)) for a, b in zip(history, history[1:], strict=False))[:64000]


def save(rt: KernelRuntime, data: Row) -> str:
    name = data["name"]
    previous = identity(rt.config, name)
    require(previous["revision"] == data["revision"], "Identity changed; reload before saving")
    text = field(data["text"], 32000) + "\n"
    require(name != "SOUL" or len(text.splitlines()) < 35, "SOUL must be under 35 lines")
    require(rt.scrubber.scrub(text) == text, "Do not put credentials in identity")
    if previous["text"] != text:
        record(rt.config, name, previous["text"])
        atomic_write_text(rt.config.home / "identity" / IDENTITY[name], text)
        record(rt.config, name, text)
    if data.get("rotate") is True:
        rt.mmu.rotate_epoch((rt.config.home / "global/state.md").read_text(),
                            note="Pilot identity edit", reason="p0_hot_rotate")
    return identity(rt.config, name)["revision"]


def endpoint(value: str) -> str:
    if value:
        url = urlsplit(value)
        require(bool(url.hostname) and not url.username and not url.password and not url.query and not url.fragment
                and (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))),
                "Use a public HTTPS base URL without credentials")
    return value.rstrip("/")


def engine(cfg: KernelConfig) -> Row:
    try:
        base_url: str | None = endpoint(cfg.root.base_url)
    except ValueError:
        base_url = None
    return dict(provider=cfg.root.provider, model=cfg.root.model, base_url=base_url,
                configured=bool(cfg.root.api_key_ref), revision=revision((cfg.home / "kernel.toml").read_text()),
                installed={cmd: bool(shutil.which(cmd)) for cmd in ("pi", "claude", "codex", "agy")})


def configure(cfg: KernelConfig, data: Row) -> str:
    """Edit the simple ROOT table only. Reject complex TOML instead of silently rewriting unrelated policy."""
    config = cfg.home / "kernel.toml"
    original = config.read_text()
    require(data["revision"] == revision(original), "Configuration changed; reload")
    root = KernelConfig.load(cfg.home).root
    provider, model = field(data["provider"], 32), field(data["model"], 255)
    url = endpoint(str(data["base_url"]).strip())
    secret = data.get("key", "")
    require((root.provider, root.base_url) == (provider, url) or bool(secret),
            "Changing endpoint requires a new key")
    values = {"provider": provider, "model": model, "base_url": url}
    if secret:
        secret = field(secret, 4096)
        require(secret.isprintable(), "Invalid key")
        path = cfg.home / "runtime" / (secrets.token_hex(16) + ".key")
        values["api_key_ref"] = "file://" + str(path)
    updated = []
    inside = False
    for line in original.splitlines():
        if line.strip().startswith("["):
            inside = bool(re.fullmatch(r"\s*\[root\]\s*(#.*)?", line))
            updated.append(line)
            if inside:
                updated.extend(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in values.items())
        elif not inside or line.partition("=")[0].strip() not in values:
            updated.append(line)
    text = "\n".join(updated) + "\n"
    expected = tomllib.loads(original)
    expected["root"].update(values)
    require(tomllib.loads(text) == expected, "Edit complex TOML manually")
    KernelConfig.from_dict(cfg.home, expected)
    if secret:
        atomic_write_text(path, secret)
    atomic_write_text(config, text)
    return "Saved. Restart the owner to switch engines."


def probe(rt: KernelRuntime) -> Row:
    """Explicit, paid probe with synthetic data only. It never uses the live MMU."""
    require(not rt.db.conn.in_transaction, "Finish writes before testing")
    prompt = LLMRequest("Answer OK. " + "Static synthetic context. " * 350, "",
                        (ChatMessage("user", "Cache check"),), ())
    first, second = rt.llm.complete(prompt), rt.llm.complete(prompt)
    return {"first": first.usage.kv_hit_pct, "second": second.usage.kv_hit_pct,
            "cached_tokens": second.usage.cached_tokens}


def quarantine(cfg: KernelConfig, scrubber: SecretScrubber) -> dict[str, str]:
    result = {}
    root = cfg.home / "runtime/staging/skills"
    if root.resolve() != root:
        raise ValueError("Invalid staging root")
    for path in sorted(root.glob("*/SKILL.md"))[:20]:
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 32000:
            continue
        name = path.relative_to(root).as_posix()
        lines = path.read_text(errors="replace").splitlines(True)
        result[name] = scrubber.scrub("".join(difflib.unified_diff([], lines, "/dev/null", name)))
    return result


def processes(cfg: KernelConfig, db: sqlite3.Connection) -> Row:
    rows = [dict(r) for r in db.execute(
        "SELECT pid,workbench,harness,state,profile,deadline_at,tokens_used,cost_usd,blocked_reason "
        "FROM proc_table ORDER BY rowid DESC LIMIT 100")]
    totals: Row = {}
    for row in rows:
        group = totals.setdefault(row["workbench"], {"tokens": 0, "usd": 0.0, "cached": None})
        group["tokens"] += row["tokens_used"]
        group["usd"] += row["cost_usd"]
        trace = cfg.home / "runtime/tasks" / row["pid"] / "trace.jsonl"
        if trace.resolve() != trace or not trace.is_file() or trace.stat().st_size > 5_000_000:
            continue
        with trace.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                usage = event.get("usage") if isinstance(event, dict) else None
                if isinstance(usage, dict):
                    value = usage.get("cache_read_input_tokens", usage.get("cached_tokens"))
                    if type(value) is int and value >= 0:
                        group["cached"] = (group["cached"] or 0) + value
    return {"rows": rows, "totals": totals}
