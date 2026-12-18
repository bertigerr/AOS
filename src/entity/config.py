"""Configuration parser (kernel.toml & workbench.toml), secret ref resolver, and node bootstrap."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from entity.db import KernelDB

SUPPORTED_ROOT_PROVIDERS = frozenset({"anthropic", "openai_compat", "gemini", "chatgpt"})
SUPPORTED_BASH_MODES = frozenset({"disabled", "bwrap", "host_unsandboxed"})
SUPPORTED_WB_SANDBOXES = frozenset({"local", "bwrap", "docker"})
WB_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
DEFAULT_TG_ENV_REF = "env://AGENTOS_TG_TOKEN"
KNOWN_WORKER_BINARIES: tuple[tuple[str, str], ...] = (
    ("pi", "pi"), ("claude_code", "claude"), ("codex", "codex"), ("agy", "agy"),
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
    max_output_tokens: int = 16_384
    cache_ttl_minutes: int = 60
    rotate_soft_pct: int = 65
    rotate_hard_oom_pct: int = 90
    ui_tail_messages: int = 8
    chatgpt_session: Path | None = None
    rotate_soft_tokens: int = 120_000
    auto_reflect_every_epochs: int = 3

@dataclass(frozen=True, slots=True)
class SupervisorConfig:
    max_concurrent_workers: int = 5
    max_spawn_depth: int = 1

@dataclass(frozen=True, slots=True)
class SecurityConfig:
    bash_mode: str = "disabled"
    trusted_local_workers: tuple[str, ...] = ()
    broker_skills: tuple[str, ...] = ()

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
class WorkbenchManifest:
    id: str
    name: str
    root: Path
    default_profile: str = "surgical_code"
    toolbox_allow: tuple[str, ...] = ()
    declared_broker_skills: tuple[str, ...] = ()
    verifier_cmd: str = ""
    sandbox: str = "bwrap"
    secrets_dir: str = ".creds"
    egress_allowlist: tuple[str, ...] = ()
    expose_git_ro: bool = False

    @classmethod
    def load(cls, workbench_root: Path | str) -> WorkbenchManifest:
        wb_dir = Path(workbench_root).expanduser().resolve()
        if not wb_dir.is_dir():
            raise FileNotFoundError(f"Workbench directory does not exist: {wb_dir}")
        mp = wb_dir / "workbench.toml"
        if mp.is_symlink() or not mp.is_file():
            raise FileNotFoundError(f"Missing workbench.toml in {wb_dir}")
        return cls.from_dict(wb_dir, tomllib.loads(mp.read_text(encoding="utf-8")))

    @classmethod
    def load_optional(cls, mount_id: str, workbench_root: Path) -> WorkbenchManifest:
        wb_dir = workbench_root.resolve()
        mp = wb_dir / "workbench.toml"
        if mp.is_symlink():
            raise ValueError(f"Symlinked workbench manifest: {mp}")
        if mp.is_file():
            return cls.from_dict(wb_dir, tomllib.loads(mp.read_text(encoding="utf-8")), fallback_id=mount_id)
        return cls(id=mount_id, name=mount_id, root=wb_dir)

    @classmethod
    def from_dict(cls, wb_dir: Path, raw: Mapping[str, Any], *, fallback_id: str = "") -> WorkbenchManifest:
        wb_tb, tb_tb = _as_table(raw.get("workbench")), _as_table(raw.get("toolbox"))
        ver_tb, sec_tb = _as_table(raw.get("verification")), _as_table(raw.get("security"))
        wb_id = str(wb_tb.get("id", fallback_id)).strip()
        if not WB_ID_RE.match(wb_id):
            raise ValueError(f"Invalid workbench.id={wb_id!r}; expected alphanumeric slug")
        sandbox = str(sec_tb.get("sandbox", "bwrap")).strip()
        if sandbox not in SUPPORTED_WB_SANDBOXES:
            raise ValueError(f"Unsupported workbench security.sandbox={sandbox!r}")
        secrets_rel = str(sec_tb.get("secrets_dir", ".creds")).strip() or ".creds"
        if Path(secrets_rel).is_absolute():
            raise ValueError("Expected a relative security.secrets_dir")
        if ".." in Path(secrets_rel).parts or secrets_rel == ".":
            raise ValueError("Invalid security.secrets_dir")
        sec_path = (wb_dir / secrets_rel).resolve()
        if sec_path != wb_dir / secrets_rel or sec_path == wb_dir or not sec_path.is_relative_to(wb_dir):
            raise ValueError(f"Invalid workbench security.secrets_dir={secrets_rel!r} (must stay inside workbench)")
        expose_git_ro = sec_tb.get("expose_git_ro", False)
        if type(expose_git_ro) is not bool:
            raise ValueError("Expected a boolean security.expose_git_ro")
        return cls(
            id=wb_id, name=str(wb_tb.get("name", wb_id)).strip() or wb_id, root=wb_dir,
            default_profile=str(wb_tb.get("default_profile", "surgical_code")).strip() or "surgical_code",
            toolbox_allow=_str_tuple(tb_tb.get("allow")),
            declared_broker_skills=_str_tuple(tb_tb.get("broker_skills")),
            verifier_cmd=str(ver_tb.get("verifier_cmd", "")).strip(),
            sandbox=sandbox, secrets_dir=secrets_rel, egress_allowlist=_str_tuple(sec_tb.get("egress_allowlist")),
            expose_git_ro=expose_git_ro,
        )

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

    def recipient(self) -> str:
        """Pin the model destination, not local tools or workspace configuration."""
        root = self.root
        # OAuth access tokens rotate. Pin the verified subject + issued client (workspace) instead.
        identity = root.chatgpt_session.stem if root.chatgpt_session else resolve_secret_ref(
            root.api_key_ref, required=False)
        binding = ("recipient-v2", root.provider, root.model, root.base_url, identity)
        return hashlib.sha256(repr(binding).encode()).hexdigest()

    @classmethod
    def load(cls, home: Path | str | None = None) -> KernelConfig:
        resolved_home = resolve_agentos_home(home)
        cfg_path = resolved_home / "kernel.toml"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Missing kernel config at {cfg_path}; run 'entity init' first.")
        return cls.from_dict(resolved_home, tomllib.loads(cfg_path.read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, home: Path, raw: Mapping[str, Any]) -> KernelConfig:
        node_tb = _as_table(raw.get("node"))
        tg_tb = _as_table(_as_table(raw.get("channels")).get("telegram"))
        root_tb, sup_tb, sec_tb = _as_table(raw.get("root")), _as_table(raw.get("supervisor")), _as_table(
            raw.get("security")
        )
        if (bash_mode := str(sec_tb.get("bash_mode", "disabled"))) not in SUPPORTED_BASH_MODES:
            raise ValueError(f"Unsupported security.bash_mode={bash_mode!r}; expected {sorted(SUPPORTED_BASH_MODES)}")
        if (provider := str(root_tb.get("provider", "anthropic"))) not in SUPPORTED_ROOT_PROVIDERS:
            raise ValueError(f"Unsupported root.provider={provider!r}; expected {sorted(SUPPORTED_ROOT_PROVIDERS)}")
        session = None
        if provider == "chatgpt":
            account = str(root_tb.get("chatgpt_account", ""))
            if root_tb.get("base_url") or root_tb.get("api_key_ref") or not re.fullmatch("[0-9a-f]{64}", account):
                raise ValueError("ChatGPT uses a fixed endpoint and no API key; run entity chatgpt login")
            session = home / "runtime" / "chatgpt" / f"{account}.json"
        soft_pct, hard_pct = int(root_tb.get("rotate_soft_pct", 65)), int(root_tb.get("rotate_hard_oom_pct", 90))
        if not (1 <= soft_pct < hard_pct <= 100):
            raise ValueError(f"Invalid rotation thresholds: soft={soft_pct}, hard={hard_pct}")
        soft_tokens = int(root_tb.get("rotate_soft_tokens", 120_000))
        if soft_tokens < 0:
            raise ValueError(f"Invalid rotate_soft_tokens={soft_tokens}; expected >= 0")
        auto_reflect_every = int(root_tb.get("auto_reflect_every_epochs", 3))
        if auto_reflect_every < 0:
            raise ValueError(f"Invalid auto_reflect_every_epochs={auto_reflect_every}; expected >= 0")
        max_output = int(root_tb.get("max_output_tokens", 16_384))
        if max_output < 1:
            raise ValueError(f"Invalid max_output_tokens={max_output}; expected >= 1")
        ctx_win, ui_tail = int(root_tb.get("context_window_tokens", 200_000)), int(root_tb.get("ui_tail_messages", 8))
        if any(int(sup_tb.get(name, 1)) < 1 for name in ("max_concurrent_workers", "max_spawn_depth")):
            raise ValueError("Worker limits must be positive")
        if ctx_win <= 0 or ui_tail < 0:
            raise ValueError("Invalid context_window_tokens or ui_tail_messages")
        if type(tg_tb.get("enabled", False)) is not bool:
            raise ValueError("Telegram enabled must be a boolean")
        harnesses = {}
        for name, value in _as_table(raw.get("harnesses")).items():
            table = _as_table(value)
            enabled, cmd, resume = table.get("enabled", True), table.get("cmd", []), table.get("resume_cmd", [])
            for parts in (cmd, resume):
                if not isinstance(parts, list) or not all(isinstance(part, str) and part for part in parts):
                    raise ValueError(f"Harness {name} requires argv arrays")
            if type(enabled) is not bool or (enabled and not cmd):
                raise ValueError(f"Invalid harness {name} configuration")
            harnesses[name] = HarnessConfig(name, enabled, tuple(cmd), tuple(resume))
        profiles = {
            str(k): ProfileConfig(
                str(k), str(t.get("harness", "pi")), float(t.get("max_cost_usd", 1.0)),
                int(t.get("timeout_sec", 900)), str(t.get("base_url", "")), str(t.get("model", "")),
            )
            for k, v in _as_table(raw.get("profiles")).items() if (t := _as_table(v)) is not None
        }
        mounts = {str(k): Path(str(v)).expanduser().resolve() for k, v in _as_table(raw.get("mounts")).items()}
        for key, path in mounts.items():
            if not WB_ID_RE.fullmatch(key) or path.is_relative_to(home) or home.is_relative_to(path):
                raise ValueError(f"Invalid mount {key!r} or overlap with AGENTOS_HOME")
            if any(path.is_relative_to(other) for name, other in mounts.items() if name != key):
                raise ValueError("Overlapping workbenches")
        # Enrollment checks existing mounts. Check the reverse order too, even without the dashboard.
        if mounts and (home / "runtime/continuity.id").exists():
            spec = tomllib.loads((home / "continuity.toml").read_text(encoding="utf-8"))
            try:
                guarded = [spec["certificate"], spec["key"]]
                guarded.extend(t["token_file"] if t["kind"] == "offsite" else t["directory"]
                               for t in spec["targets"].values())
                for value in guarded:
                    p = Path(value)
                    if not p.is_absolute() or p.resolve() != p or any(
                            p.is_relative_to(m) or m.is_relative_to(p) for m in mounts.values()):
                        raise ValueError("Invalid or overlapping recovery location")
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("Invalid recovery locations") from exc
        for profile in profiles.values():
            if not (profile.timeout_sec > 0 and 0 < profile.max_cost_usd < float("inf")):
                raise ValueError(f"Invalid budget for {profile.name}")
        return cls(
            home=home,
            node=NodeConfig(str(node_tb.get("name", "Workstation Node")), str(node_tb.get("listen", "127.0.0.1:7700")),
                            bool(node_tb.get("git_autocommit_identity", True))),
            telegram=TelegramConfig(
                bool(tg_tb.get("enabled", False)), str(tg_tb.get("bot_token_ref", DEFAULT_TG_ENV_REF)),
                int(tg_tb.get("allowed_user_id", 0))),
            root=RootConfig(
                provider, str(root_tb.get("base_url", "")).rstrip("/"), str(root_tb.get("model", "claude-sonnet-4-5")),
                "" if session else str(root_tb.get("api_key_ref", "env://AGENTOS_ROOT_API_KEY")), ctx_win,
                max_output, int(root_tb.get("cache_ttl_minutes", 60)),
                soft_pct, hard_pct, ui_tail, session, soft_tokens, auto_reflect_every,
            ),
            supervisor=SupervisorConfig(int(sup_tb.get("max_concurrent_workers", 5)),
                                        int(sup_tb.get("max_spawn_depth", 1))),
            harnesses=harnesses, profiles=profiles, mounts=mounts, security=SecurityConfig(
                bash_mode, _str_tuple(sec_tb.get("trusted_local_workers")), _str_tuple(sec_tb.get("broker_skills")),
            ),
        )

@dataclass(frozen=True, slots=True)
class InitReport:
    home: Path
    db_path: Path
    created_files: tuple[Path, ...]
    detected_harnesses: dict[str, str | None]

def _as_table(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}

def _str_tuple(raw: Any) -> tuple[str, ...]:
    return tuple(str(x).strip() for x in raw if str(x).strip()) if isinstance(raw, list) else ()

def resolve_agentos_home(explicit: Path | str | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser().resolve()
    env_home = os.environ.get("AGENTOS_HOME", "").strip()
    return Path(env_home).expanduser().resolve() if env_home else (Path.home() / ".agentos").resolve()

def resolve_secret_ref(ref: str, *, required: bool = True) -> str:
    if not (cleaned := ref.strip()):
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

def edit_root_settings(home: Path, original: str, values: Mapping[str, str | int]) -> str:
    """Change simple ROOT fields only. Refuse to rewrite unrelated TOML policy."""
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
    expected.setdefault("root", {}).update(values)
    if tomllib.loads(text) != expected:
        raise ValueError("Edit complex TOML manually")
    KernelConfig.from_dict(home, expected)
    return text

def _read_template(filename: str, fallback: str) -> str:
    cand = Path(__file__).with_name("templates") / filename
    if not cand.exists():
        cand = Path(__file__).resolve().parents[2] / "templates" / filename
    return cand.read_text(encoding="utf-8") if cand.is_file() else fallback

def _skill_summary(skill_md: Path) -> str:
    """Extract a concise one-line description from a workbench SKILL.md."""
    if skill_md.is_symlink() or not skill_md.is_file():
        return ""
    try:
        raw = skill_md.read_bytes()[:4096].decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:30]:
            stripped = line.strip()
            if stripped == "---":
                break
            if stripped.lower().startswith("description:"):
                desc = stripped.partition(":")[2].strip().strip("'\"")
                if desc:
                    return desc[:120]
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped == "---" or stripped.startswith("```"):
            continue
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading[:120]
            continue
        return stripped[:120]
    return ""


def _workbench_skill_lines(wb_path: Path) -> list[str]:
    skills_dir = wb_path / "skills"
    if not skills_dir.is_dir() or skills_dir.is_symlink():
        return []
    entries: list[str] = []
    for cand in sorted(skills_dir.iterdir()):
        if not cand.is_dir() or cand.is_symlink():
            continue
        skill_md = cand / "SKILL.md"
        if not skill_md.is_file() or skill_md.is_symlink():
            continue
        summary = _skill_summary(skill_md)
        suffix = f": {summary}" if summary else ""
        entries.append(f"  - skill `{cand.name}`{suffix}")
    return entries


def render_index_md(mounts: Mapping[str, Path], toolbox_dir: Path | None = None) -> str:
    lines = ["# AgentOS Node Index", "", "## Mounted Workbenches"]
    if mounts:
        for wb_id, wb_path in sorted(mounts.items()):
            try:
                mf = WorkbenchManifest.load_optional(wb_id, wb_path)
                allow = ",".join(mf.toolbox_allow) or "none"
                lines.append(f"- `{wb_id}` ({mf.name}) -> `{wb_path}` [profile={mf.default_profile}, toolbox={allow}]")
            except (OSError, ValueError, tomllib.TOMLDecodeError):
                lines.append(f"- `{wb_id}` -> `{wb_path}`")
            lines.extend(_workbench_skill_lines(wb_path))
    else:
        lines.append("- None mounted yet (`entity workbench mount <path>`).")
    tb = toolbox_dir if toolbox_dir is not None else (Path(__file__).resolve().parents[2] / "toolbox")
    skills = [f"- `{s.parent.name}`" for s in sorted(tb.glob("*/SKILL.md"))] if tb.is_dir() else []
    return "\n".join([*lines, "", "## Shared Toolbox", *(skills or ["- No shared skills installed."])]) + "\n"


def add_broker_skill(home: Path | str | None, skill_ref: str) -> None:
    """Safely add '<workbench>/<skill>' to [security].broker_skills in kernel.toml."""
    cfg = KernelConfig.load(home)
    if skill_ref in cfg.security.broker_skills:
        return
    cfg_path = cfg.home / "kernel.toml"
    original = cfg_path.read_text(encoding="utf-8")
    new_list = [*cfg.security.broker_skills, skill_ref]
    entry = "broker_skills = " + json.dumps(new_list, ensure_ascii=False)
    hdr_pat = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    key_pat = re.compile(r"^\s*broker_skills\s*=")
    lines = original.splitlines()
    sec_idx, end_idx = None, -1
    for idx, line in enumerate(lines):
        if m := hdr_pat.match(line):
            if m.group(1).strip() == "security":
                sec_idx = idx
            elif sec_idx is not None:
                end_idx = idx
                break
    end_idx = len(lines) if end_idx < 0 else end_idx
    if sec_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(["[security]", entry])
    else:
        replaced = False
        i = sec_idx + 1
        while i < end_idx:
            if key_pat.match(lines[i]):
                # Handle single-line or multi-line array assignment cleanly.
                j = i
                bracket_balance = lines[j].count("[") - lines[j].count("]")
                while bracket_balance > 0 and j + 1 < end_idx:
                    j += 1
                    bracket_balance += lines[j].count("[") - lines[j].count("]")
                lines[i : j + 1] = [entry]
                replaced = True
                break
            i += 1
        if not replaced:
            lines.insert(end_idx, entry)
    updated = "\n".join(lines) + "\n"
    parsed = tomllib.loads(updated)
    if skill_ref not in _str_tuple(_as_table(parsed.get("security")).get("broker_skills")):
        raise RuntimeError("TOML broker_skills update verification failed")
    KernelConfig.from_dict(cfg.home, parsed)
    atomic_write_text(cfg_path, updated, mode=0o600)

def _upsert_mount_in_toml(raw_toml: str, wb_id: str, wb_root: Path) -> str:
    entry = f"{json.dumps(wb_id)} = {json.dumps(str(wb_root))}"
    key_pat = re.compile(rf'^\s*(?:{re.escape(wb_id)}|"{re.escape(wb_id)}")\s*=')
    hdr_pat = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    lines, m_idx, end_idx = raw_toml.splitlines(), None, -1
    for idx, line in enumerate(lines):
        if m := hdr_pat.match(line):
            if m.group(1).strip() == "mounts":
                m_idx = idx
            elif m_idx is not None:
                end_idx = idx
                break
    end_idx = len(lines) if end_idx < 0 else end_idx
    if m_idx is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(["[mounts]", entry])
    else:
        for i in range(m_idx + 1, end_idx):
            if key_pat.match(lines[i]):
                lines[i] = entry
                break
        else:
            lines.insert(end_idx, entry)
    return "\n".join(lines) + "\n"

def mount_workbench(home: Path | str | None, workbench_path: Path | str) -> WorkbenchManifest:
    cfg, mf = KernelConfig.load(home), WorkbenchManifest.load(workbench_path)
    if mf.root == cfg.home or mf.root.is_relative_to(cfg.home) or cfg.home.is_relative_to(mf.root):
        raise ValueError(f"Workbench {mf.root} must not overlap AGENTOS_HOME {cfg.home}")
    cfg_path = cfg.home / "kernel.toml"
    updated = _upsert_mount_in_toml(cfg_path.read_text(encoding="utf-8"), mf.id, mf.root)
    if Path(str(_as_table(tomllib.loads(updated).get("mounts")).get(mf.id, ""))).resolve() != mf.root:
        raise RuntimeError("TOML mount update verification failed")
    KernelConfig.from_dict(cfg.home, tomllib.loads(updated))
    atomic_write_text(cfg_path, updated, mode=0o600)
    atomic_write_text(cfg.home / "index.md", render_index_md(KernelConfig.load(cfg.home).mounts), mode=0o600)
    return mf

def init_agentos_home(home: Path | str | None = None) -> InitReport:
    root = resolve_agentos_home(home)
    for rel in ("", "identity", "global", "runtime", "runtime/sockets", "runtime/staging/skills",
                "runtime/staging/diffs", "runtime/tasks", "logs", "logs/epochs"):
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
    if not (index_path := root / "index.md").exists():
        atomic_write_text(index_path, render_index_md(cfg.mounts), mode=0o600)
        created.append(index_path)
    db_path = root / "runtime" / "kernel.sqlite"
    db_existed = db_path.exists()
    with KernelDB(db_path, ui_log_jsonl_path=root / "logs" / "ui_log.jsonl"):
        pass
    if not db_existed:
        created.append(db_path)
    return InitReport(root, db_path, tuple(created), {n: shutil.which(b) for n, b in KNOWN_WORKER_BINARIES})
