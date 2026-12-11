"""Configuration parser (kernel.toml), secret ref resolver, and Contour 2 node bootstrap."""

from __future__ import annotations

import os
import shutil
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentos.db import KernelDB

SUPPORTED_ROOT_PROVIDERS = frozenset({"anthropic", "openai_compat", "gemini"})
DEFAULT_TG_ENV_REF = "env://AGENTOS_TG_TOKEN"
KNOWN_WORKER_BINARIES: tuple[tuple[str, str], ...] = (
    ("pi", "pi"),
    ("claude_code", "claude"),
    ("codex", "codex"),
    ("agy", "agy"),
)

DEFAULT_GLOBAL_STATE_MD = """# Global Node State

## Focus
- Node initialized. Configure `kernel.toml` and mount workbenches as needed.

## Active Background Tasks
- None.

## Mounted Workbenches
- See `index.md`.
"""

FALLBACK_SOUL_MD = """# SOUL — Kernel Identity & Voice

You are the ROOT supervisor session of an AgentOS node, working as a senior systems peer.
Skip filler praise and corporate hedging. Push back clearly against fragile workarounds.
"""

FALLBACK_PILOT_MD = """# PILOT — Operator Dossier & Working Contracts

Direct peer-to-peer engineering dialogue. Never push or mutate external state without approval.
"""

FALLBACK_KERNEL_TOML = """[node]
name = "Workstation Node"
listen = "127.0.0.1:7700"
git_autocommit_identity = true

[channels.telegram]
enabled = false
bot_token_ref = "env://AGENTOS_TG_TOKEN"
allowed_user_id = 0

[root]
provider = "anthropic"
base_url = ""
model = "claude-sonnet-4-5"
api_key_ref = "env://AGENTOS_ROOT_API_KEY"
context_window_tokens = 200000
max_output_tokens = 4096
cache_ttl_minutes = 60
rotate_soft_pct = 65
rotate_hard_oom_pct = 90
ui_tail_messages = 8

[supervisor]
max_concurrent_workers = 5
max_spawn_depth = 1

[mounts]
"""


@dataclass(frozen=True, slots=True)
class NodeConfig:
    name: str = "Workstation Node"
    listen: str = "127.0.0.1:7700"
    git_autocommit_identity: bool = True


@dataclass(frozen=True, slots=True)
class TelegramConfig:
    enabled: bool = False
    bot_token_ref: str = DEFAULT_TG_ENV_REF
    allowed_user_id: int = 0


@dataclass(frozen=True, slots=True)
class RootConfig:
    provider: str = "anthropic"
    base_url: str = ""
    model: str = "claude-sonnet-4-5"
    api_key_ref: str = "env://AGENTOS_ROOT_API_KEY"
    context_window_tokens: int = 200_000
    max_output_tokens: int = 4096
    cache_ttl_minutes: int = 60
    rotate_soft_pct: int = 65
    rotate_hard_oom_pct: int = 90
    ui_tail_messages: int = 8


@dataclass(frozen=True, slots=True)
class SupervisorConfig:
    max_concurrent_workers: int = 5
    max_spawn_depth: int = 1


@dataclass(frozen=True, slots=True)
class HarnessConfig:
    name: str
    enabled: bool
    cmd: tuple[str, ...]
    resume_cmd: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    name: str
    harness: str
    max_cost_usd: float
    timeout_sec: int
    base_url: str = ""
    model: str = ""


@dataclass(frozen=True, slots=True)
class KernelConfig:
    home: Path
    node: NodeConfig
    telegram: TelegramConfig
    root: RootConfig
    supervisor: SupervisorConfig
    harnesses: dict[str, HarnessConfig]
    profiles: dict[str, ProfileConfig]
    mounts: dict[str, Path]

    @classmethod
    def load(cls, home: Path | str | None = None) -> KernelConfig:
        resolved_home = resolve_agentos_home(home)
        cfg_path = resolved_home / "kernel.toml"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Missing kernel config at {cfg_path}; run 'agentos init' first.")
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        return cls.from_dict(resolved_home, raw)

    @classmethod
    def from_dict(cls, home: Path, raw: Mapping[str, Any]) -> KernelConfig:
        node_tb = _as_table(raw.get("node"))
        channels_tb = _as_table(raw.get("channels"))
        tg_tb = _as_table(channels_tb.get("telegram"))
        root_tb = _as_table(raw.get("root"))
        sup_tb = _as_table(raw.get("supervisor"))

        provider = str(root_tb.get("provider", "anthropic"))
        if provider not in SUPPORTED_ROOT_PROVIDERS:
            allowed = sorted(SUPPORTED_ROOT_PROVIDERS)
            raise ValueError(f"Unsupported root.provider={provider!r}; expected one of {allowed}")

        soft_pct = int(root_tb.get("rotate_soft_pct", 65))
        hard_pct = int(root_tb.get("rotate_hard_oom_pct", 90))
        if not (1 <= soft_pct < hard_pct <= 100):
            raise ValueError(f"Invalid rotation thresholds: soft={soft_pct}, hard={hard_pct}")

        ctx_window = int(root_tb.get("context_window_tokens", 200_000))
        if ctx_window <= 0:
            raise ValueError(f"context_window_tokens must be > 0, got {ctx_window}")

        ui_tail = int(root_tb.get("ui_tail_messages", 8))
        if ui_tail < 0:
            raise ValueError(f"ui_tail_messages must be >= 0, got {ui_tail}")

        harnesses: dict[str, HarnessConfig] = {}
        for h_name, h_val in _as_table(raw.get("harnesses")).items():
            h_tb = _as_table(h_val)
            cmd = tuple(str(x) for x in h_tb.get("cmd", []))
            resume_cmd = tuple(str(x) for x in h_tb.get("resume_cmd", cmd))
            harnesses[str(h_name)] = HarnessConfig(
                name=str(h_name),
                enabled=bool(h_tb.get("enabled", True)),
                cmd=cmd,
                resume_cmd=resume_cmd,
            )

        profiles: dict[str, ProfileConfig] = {}
        for p_name, p_val in _as_table(raw.get("profiles")).items():
            p_tb = _as_table(p_val)
            profiles[str(p_name)] = ProfileConfig(
                name=str(p_name),
                harness=str(p_tb.get("harness", "pi")),
                max_cost_usd=float(p_tb.get("max_cost_usd", 1.0)),
                timeout_sec=int(p_tb.get("timeout_sec", 900)),
                base_url=str(p_tb.get("base_url", "")),
                model=str(p_tb.get("model", "")),
            )

        mounts: dict[str, Path] = {}
        for m_id, m_path in _as_table(raw.get("mounts")).items():
            mounts[str(m_id)] = Path(str(m_path)).expanduser().resolve()

        return cls(
            home=home,
            node=NodeConfig(
                name=str(node_tb.get("name", "Workstation Node")),
                listen=str(node_tb.get("listen", "127.0.0.1:7700")),
                git_autocommit_identity=bool(node_tb.get("git_autocommit_identity", True)),
            ),
            telegram=TelegramConfig(
                enabled=bool(tg_tb.get("enabled", False)),
                bot_token_ref=str(tg_tb.get("bot_token_ref", "env://AGENTOS_TG_TOKEN")),
                allowed_user_id=int(tg_tb.get("allowed_user_id", 0)),
            ),
            root=RootConfig(
                provider=provider,
                base_url=str(root_tb.get("base_url", "")).rstrip("/"),
                model=str(root_tb.get("model", "claude-sonnet-4-5")),
                api_key_ref=str(root_tb.get("api_key_ref", "env://AGENTOS_ROOT_API_KEY")),
                context_window_tokens=ctx_window,
                max_output_tokens=int(root_tb.get("max_output_tokens", 4096)),
                cache_ttl_minutes=int(root_tb.get("cache_ttl_minutes", 60)),
                rotate_soft_pct=soft_pct,
                rotate_hard_oom_pct=hard_pct,
                ui_tail_messages=ui_tail,
            ),
            supervisor=SupervisorConfig(
                max_concurrent_workers=int(sup_tb.get("max_concurrent_workers", 5)),
                max_spawn_depth=int(sup_tb.get("max_spawn_depth", 1)),
            ),
            harnesses=harnesses,
            profiles=profiles,
            mounts=mounts,
        )


@dataclass(frozen=True, slots=True)
class InitReport:
    home: Path
    db_path: Path
    created_files: tuple[Path, ...]
    detected_harnesses: dict[str, str | None]


def _as_table(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def resolve_agentos_home(explicit: Path | str | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    env_home = os.environ.get("AGENTOS_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".agentos").resolve()


def resolve_secret_ref(ref: str, *, required: bool = True) -> str:
    cleaned = ref.strip()
    if not cleaned:
        if required:
            raise ValueError("Empty secret reference")
        return ""
    if cleaned.startswith("env://"):
        var_name = cleaned.removeprefix("env://").strip()
        if not var_name:
            raise ValueError(f"Invalid env secret reference: {ref!r}")
        resolved = os.environ.get(var_name, "").strip()
        if not resolved and required:
            raise ValueError(f"Environment variable {var_name!r} is unset or empty")
        return resolved
    if cleaned.startswith("file://"):
        secret_path = Path(cleaned.removeprefix("file://")).expanduser().resolve()
        if not secret_path.is_file():
            if required:
                raise ValueError(f"Secret file does not exist: {secret_path}")
            return ""
        resolved = secret_path.read_text(encoding="utf-8").strip()
        if not resolved and required:
            raise ValueError(f"Secret file is empty: {secret_path}")
        return resolved
    raise ValueError("Secret reference must start with 'env://' or 'file://' (raw credentials in config are forbidden)")


def atomic_write_text(target: Path, content: str, *, mode: int = 0o600) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_template(filename: str, fallback: str) -> str:
    candidate = _repo_root() / "templates" / filename
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return fallback


def render_index_md(mounts: Mapping[str, Path], toolbox_dir: Path | None = None) -> str:
    lines = ["# AgentOS Node Index", "", "## Mounted Workbenches"]
    if not mounts:
        lines.append("- None mounted yet (`agentos workbench mount <path>`).")
    else:
        for wb_id, wb_path in sorted(mounts.items()):
            lines.append(f"- `{wb_id}` -> `{wb_path}`")
    lines.extend(["", "## Shared Toolbox"])
    tb_root = toolbox_dir if toolbox_dir is not None else (_repo_root() / "toolbox")
    skill_files = sorted(tb_root.glob("*/SKILL.md")) if tb_root.is_dir() else []
    if not skill_files:
        lines.append("- No shared toolbox skills installed yet.")
    else:
        for sf in skill_files:
            lines.append(f"- `{sf.parent.name}`")
    return "\n".join(lines) + "\n"


def probe_worker_harnesses() -> dict[str, str | None]:
    return {name: shutil.which(binary) for name, binary in KNOWN_WORKER_BINARIES}


def init_agentos_home(home: Path | str | None = None) -> InitReport:
    resolved_home = resolve_agentos_home(home)
    subdirs = (
        resolved_home,
        resolved_home / "identity",
        resolved_home / "global",
        resolved_home / "runtime",
        resolved_home / "runtime" / "sockets",
        resolved_home / "runtime" / "staging" / "skills",
        resolved_home / "runtime" / "tasks",
        resolved_home / "logs",
        resolved_home / "logs" / "epochs",
    )
    for directory in subdirs:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)

    seed_files: tuple[tuple[Path, str], ...] = (
        (resolved_home / "kernel.toml", _read_template("kernel.example.toml", FALLBACK_KERNEL_TOML)),
        (resolved_home / "identity" / "SOUL.md", _read_template("SOUL.example.md", FALLBACK_SOUL_MD)),
        (resolved_home / "identity" / "USER.md", _read_template("PILOT.example.md", FALLBACK_PILOT_MD)),
        (resolved_home / "global" / "state.md", DEFAULT_GLOBAL_STATE_MD),
    )

    created: list[Path] = []
    for file_path, default_content in seed_files:
        if not file_path.exists():
            atomic_write_text(file_path, default_content, mode=0o600)
            created.append(file_path)

    cfg = KernelConfig.load(resolved_home)
    index_path = resolved_home / "index.md"
    if not index_path.exists():
        atomic_write_text(index_path, render_index_md(cfg.mounts), mode=0o600)
        created.append(index_path)

    db_path = resolved_home / "runtime" / "kernel.sqlite"
    db_existed = db_path.exists()
    with KernelDB(db_path, ui_log_jsonl_path=resolved_home / "logs" / "ui_log.jsonl"):
        pass
    if not db_existed:
        created.append(db_path)

    return InitReport(
        home=resolved_home,
        db_path=db_path,
        created_files=tuple(created),
        detected_harnesses=probe_worker_harnesses(),
    )
