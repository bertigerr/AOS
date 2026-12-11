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
SUPPORTED_BASH_MODES = frozenset({"disabled", "bwrap", "host_unsandboxed"})
DEFAULT_TG_ENV_REF = "env://AGENTOS_TG_TOKEN"
KNOWN_WORKER_BINARIES: tuple[tuple[str, str], ...] = (
    ("pi", "pi"),
    ("claude_code", "claude"),
    ("codex", "codex"),
    ("agy", "agy"),
)
DEFAULT_GLOBAL_STATE_MD = (
    "# Global Node State\n\n## Focus\n- Node initialized.\n\n## Active Background Tasks\n- None.\n"
)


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
class SecurityConfig:
    bash_mode: str = "disabled"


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
    security: SecurityConfig = SecurityConfig()

    @classmethod
    def load(cls, home: Path | str | None = None) -> KernelConfig:
        resolved_home = resolve_agentos_home(home)
        cfg_path = resolved_home / "kernel.toml"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Missing kernel config at {cfg_path}; run 'agentos init' first.")
        return cls.from_dict(resolved_home, tomllib.loads(cfg_path.read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, home: Path, raw: Mapping[str, Any]) -> KernelConfig:
        node_tb = _as_table(raw.get("node"))
        tg_tb = _as_table(_as_table(raw.get("channels")).get("telegram"))
        root_tb = _as_table(raw.get("root"))
        sup_tb = _as_table(raw.get("supervisor"))
        sec_tb = _as_table(raw.get("security"))

        bash_mode = str(sec_tb.get("bash_mode", "disabled"))
        if bash_mode not in SUPPORTED_BASH_MODES:
            raise ValueError(f"Unsupported security.bash_mode={bash_mode!r}; expected {sorted(SUPPORTED_BASH_MODES)}")

        provider = str(root_tb.get("provider", "anthropic"))
        if provider not in SUPPORTED_ROOT_PROVIDERS:
            raise ValueError(f"Unsupported root.provider={provider!r}; expected {sorted(SUPPORTED_ROOT_PROVIDERS)}")
        soft_pct, hard_pct = int(root_tb.get("rotate_soft_pct", 65)), int(root_tb.get("rotate_hard_oom_pct", 90))
        if not (1 <= soft_pct < hard_pct <= 100):
            raise ValueError(f"Invalid rotation thresholds: soft={soft_pct}, hard={hard_pct}")
        ctx_window = int(root_tb.get("context_window_tokens", 200_000))
        ui_tail = int(root_tb.get("ui_tail_messages", 8))
        if ctx_window <= 0 or ui_tail < 0:
            raise ValueError("Invalid context_window_tokens or ui_tail_messages")

        harnesses: dict[str, HarnessConfig] = {}
        for h_name, h_val in _as_table(raw.get("harnesses")).items():
            h_tb = _as_table(h_val)
            cmd = tuple(str(x) for x in h_tb.get("cmd", []))
            r_cmd = tuple(str(x) for x in h_tb.get("resume_cmd", cmd))
            harnesses[str(h_name)] = HarnessConfig(str(h_name), bool(h_tb.get("enabled", True)), cmd, r_cmd)

        profiles: dict[str, ProfileConfig] = {}
        for p_name, p_val in _as_table(raw.get("profiles")).items():
            p_tb = _as_table(p_val)
            profiles[str(p_name)] = ProfileConfig(
                str(p_name),
                str(p_tb.get("harness", "pi")),
                float(p_tb.get("max_cost_usd", 1.0)),
                int(p_tb.get("timeout_sec", 900)),
                str(p_tb.get("base_url", "")),
                str(p_tb.get("model", "")),
            )

        mounts = {str(k): Path(str(v)).expanduser().resolve() for k, v in _as_table(raw.get("mounts")).items()}
        return cls(
            home=home,
            node=NodeConfig(
                str(node_tb.get("name", "Workstation Node")),
                str(node_tb.get("listen", "127.0.0.1:7700")),
                bool(node_tb.get("git_autocommit_identity", True)),
            ),
            telegram=TelegramConfig(
                bool(tg_tb.get("enabled", False)),
                str(tg_tb.get("bot_token_ref", DEFAULT_TG_ENV_REF)),
                int(tg_tb.get("allowed_user_id", 0)),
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
                int(sup_tb.get("max_concurrent_workers", 5)), int(sup_tb.get("max_spawn_depth", 1))
            ),
            harnesses=harnesses,
            profiles=profiles,
            mounts=mounts,
            security=SecurityConfig(bash_mode=bash_mode),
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
    return Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".agentos").resolve()


def resolve_secret_ref(ref: str, *, required: bool = True) -> str:
    cleaned = ref.strip()
    if not cleaned:
        if required:
            raise ValueError("Empty secret reference")
        return ""
    if cleaned.startswith("env://"):
        var_name = cleaned.removeprefix("env://").strip()
        resolved = os.environ.get(var_name, "").strip() if var_name else ""
        if not resolved and required:
            raise ValueError(f"Environment variable {var_name!r} is unset or empty")
        return resolved
    if cleaned.startswith("file://"):
        path = Path(cleaned.removeprefix("file://")).expanduser().resolve()
        resolved = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not resolved and required:
            raise ValueError(f"Secret file missing or empty: {path}")
        return resolved
    raise ValueError("Secret reference must start with 'env://' or 'file://'")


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


def _read_template(filename: str, fallback: str) -> str:
    candidate = Path(__file__).resolve().parents[2] / "templates" / filename
    return candidate.read_text(encoding="utf-8") if candidate.is_file() else fallback


def render_index_md(mounts: Mapping[str, Path], toolbox_dir: Path | None = None) -> str:
    lines = ["# AgentOS Node Index", "", "## Mounted Workbenches"]
    if mounts:
        lines.extend(f"- `{k}` -> `{v}`" for k, v in sorted(mounts.items()))
    else:
        lines.append("- None mounted yet (`agentos workbench mount <path>`).")
    lines.extend(["", "## Shared Toolbox"])
    tb = toolbox_dir if toolbox_dir is not None else (Path(__file__).resolve().parents[2] / "toolbox")
    skills = sorted(tb.glob("*/SKILL.md")) if tb.is_dir() else []
    lines.extend([f"- `{s.parent.name}`" for s in skills] or ["- No shared toolbox skills installed yet."])
    return "\n".join(lines) + "\n"


def init_agentos_home(home: Path | str | None = None) -> InitReport:
    root = resolve_agentos_home(home)
    for rel in (
        "",
        "identity",
        "global",
        "runtime",
        "runtime/sockets",
        "runtime/staging/skills",
        "runtime/tasks",
        "logs",
        "logs/epochs",
    ):
        d = root / rel if rel else root
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)

    seeds = (
        (root / "kernel.toml", _read_template("kernel.example.toml", '[root]\nprovider = "anthropic"\n')),
        (root / "identity" / "SOUL.md", _read_template("SOUL.example.md", "# SOUL\nDirect systems peer.\n")),
        (root / "identity" / "USER.md", _read_template("PILOT.example.md", "# PILOT\nOperator profile.\n")),
        (root / "global" / "state.md", DEFAULT_GLOBAL_STATE_MD),
    )
    created: list[Path] = []
    for path, content in seeds:
        if not path.exists():
            atomic_write_text(path, content, mode=0o600)
            created.append(path)

    cfg = KernelConfig.load(root)
    index_path = root / "index.md"
    if not index_path.exists():
        atomic_write_text(index_path, render_index_md(cfg.mounts), mode=0o600)
        created.append(index_path)

    db_path = root / "runtime" / "kernel.sqlite"
    db_existed = db_path.exists()
    with KernelDB(db_path, ui_log_jsonl_path=root / "logs" / "ui_log.jsonl"):
        pass
    if not db_existed:
        created.append(db_path)
    detected = {name: shutil.which(binary) for name, binary in KNOWN_WORKER_BINARIES}
    return InitReport(root, db_path, tuple(created), detected)
