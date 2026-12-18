"""Provider setup for the desktop onboarding: API key or ChatGPT plan sign-in.

Runs inside the desktop bridge process before any KernelRuntime exists, so it takes the
node lock itself, never mutates an active epoch and never exposes a secret to a caller
other than the private bridge pipe.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from entity.config import (
    KernelConfig,
    atomic_write_text,
    edit_root_settings,
    init_agentos_home,
    resolve_secret_ref,
)
from entity.daemon import ContextDenied, HomeRuntimeLock, RuntimeBusyError
from entity.db import KernelDB
from entity.model import LLMError
from entity_adapters import http
from entity_adapters.bug_report import crash_enabled, inbox_url, set_crash_enabled
from entity_adapters.onboarding import (
    ADDRESS,
    GENDER,
    GOALS,
    GREETING,
    SOUL,
    STYLE,
    USER,
    WORK,
    preferences,
)
from entity_adapters.onboarding import (
    save as save_preferences,
)
from entity_adapters.runtime import open_runtime

Transport = Callable[[str, str, Mapping[str, str], bytes, float], tuple[int, bytes]]

API_PROVIDERS: tuple[str, ...] = ("anthropic", "openai_compat", "gemini")
DEFAULT_BASE_URL = {
    "anthropic": "https://api.anthropic.com",
    "openai_compat": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com",
}
MAX_MODEL_ID = 200
MAX_MODELS = 400
ANTHROPIC_API_VERSION = "2023-06-01"

_CHATGPT_LOCK = threading.Lock()
_CHATGPT: dict[str, Any] = {"thread": None, "url": "", "models": None, "session": None, "error": ""}


class SetupError(ValueError):
    """Operator-facing failure code; the webview only ever sees this short code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _endpoint_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or any(ch.isspace() for ch in cleaned)):
        raise SetupError("invalid")
    return cleaned


def _models_candidates(provider: str, base_url: str) -> list[str]:
    base = _endpoint_url(base_url) or DEFAULT_BASE_URL[provider]
    if provider == "anthropic":
        if base.endswith("/messages"):
            base = base.removesuffix("/messages")
        return [f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"]
    if provider == "openai_compat":
        if base.endswith("/chat/completions"):
            base = base.removesuffix("/chat/completions")
        if base.endswith("/v1"):
            return [f"{base}/models"]
        return [f"{base}/models", f"{base}/v1/models"]
    return [f"{base}/models" if base.endswith("/v1beta") else f"{base}/v1beta/models"]


def _headers(provider: str, api_key: str) -> dict[str, str]:
    if provider == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_API_VERSION}
    if provider == "openai_compat":
        return {"authorization": f"Bearer {api_key}"}
    return {"x-goog-api-key": api_key}


def _model_rows(provider: str, payload: object) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get("models") if provider == "gemini" else payload.get("data")
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        if provider == "gemini":
            ident = str(item.get("name") or "").removeprefix("models/").strip()
            label = item.get("displayName")
        else:
            ident = str(item.get("id") or "").strip()
            label = item.get("display_name") or item.get("name")
        if not ident or len(ident) > MAX_MODEL_ID or ident in seen:
            continue
        seen.add(ident)
        text = label.strip()[:120] if isinstance(label, str) and label.strip() else ident
        rows.append({"id": ident, "label": text})
        if len(rows) >= MAX_MODELS:
            break
    return rows


def list_models(provider: str, base_url: str, api_key: str, *,
                transport: Transport) -> list[dict[str, str]]:
    """Ask the provider which models this credential may use."""
    if provider not in API_PROVIDERS or not api_key or not api_key.isprintable():
        raise SetupError("invalid")
    failure = "network"
    for url in _models_candidates(provider, base_url):
        try:
            status, raw = transport("GET", url, _headers(provider, api_key), b"", 20.0)
        except (LLMError, ValueError, OSError):
            failure = "network"
            continue
        if status in {401, 403}:
            failure = "auth"
            continue
        if status == 404:
            failure = "not_found"
            continue
        if status != 200:
            failure = "provider"
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            failure = "provider"
            continue
        rows = _model_rows(provider, payload)
        if not rows:
            failure = "empty"
            continue
        return rows
    raise SetupError(failure)


def _completion_probe_url(provider: str, base_url: str) -> str:
    base = base_url.rstrip("/")
    if provider == "anthropic":
        if base.endswith("/messages"):
            return base
        return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"


def _protocol_available(provider: str, base_url: str, api_key: str, *,
                        transport: Transport) -> bool:
    """A custom endpoint answers only some protocols: an empty POST must not be 404/405."""
    if provider == "gemini":
        return True
    url = _completion_probe_url(provider, base_url)
    headers = {**_headers(provider, api_key), "content-type": "application/json"}
    try:
        status, _ = transport("POST", url, headers, b"{}", 20.0)
    except (LLMError, ValueError, OSError):
        return False
    return status not in {404, 405}


def detect_models(base_url: str, api_key: str, *,
                  transport: Transport) -> tuple[str, list[dict[str, str]]]:
    """Try each supported wire protocol until the endpoint answers with a model list."""
    endpoint = _endpoint_url(base_url)
    if not endpoint:
        raise SetupError("invalid")
    last = SetupError("invalid")
    for provider in API_PROVIDERS:
        try:
            rows = list_models(provider, endpoint, api_key, transport=transport)
        except SetupError as exc:
            last = exc
            continue
        if _protocol_available(provider, endpoint, api_key, transport=transport):
            return provider, rows
        last = SetupError("not_found")
    raise last


def _context_proof(cfg: KernelConfig) -> str:
    """Return an operator approval string when the stored context belongs to another recipient."""
    db_path = cfg.home / "runtime" / "kernel.sqlite"
    if not db_path.is_file():
        return ""
    with KernelDB(db_path, initialize=False) as db:
        stored = db.get_meta("recipient")
        epoch = db.current_epoch_id()
    if not stored or stored == cfg.recipient():
        return ""
    return f"{epoch}:{cfg.recipient()}"


def _intro_pending(home: Path) -> bool:
    """True while the node has no Entity identity and the operator has not skipped the brief."""
    soul = home / "identity" / "SOUL.md"
    if soul.is_file() and preferences(soul, SOUL):
        return False
    db_path = home / "runtime" / "kernel.sqlite"
    if db_path.is_file():
        with KernelDB(db_path, initialize=False) as db:
            if db.get_meta("onboarding_skipped"):
                return False
    return True


def _op_state(home: Path) -> dict[str, object]:
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    cfg = KernelConfig.load(home)
    root = cfg.root
    if root.chatgpt_session is not None:
        try:
            connected = bool(http.registration(root.chatgpt_session).get("refresh_token"))
        except (ValueError, OSError):
            connected = False
    else:
        connected = bool(resolve_secret_ref(root.api_key_ref, required=False))
    out: dict[str, object] = {
        "connected": connected,
        "provider": root.provider,
        "provider_kind": "chatgpt" if root.chatgpt_session is not None else "api",
        "model": root.model,
        "base_url": root.base_url,
        "context_held": False,
        "intro_needed": _intro_pending(home),
    }
    if proof := _context_proof(cfg):
        out["context_held"] = True
        out["proof"] = proof
    return out


def _op_models(payload: dict[str, Any], *, transport: Transport) -> dict[str, object]:
    provider = str(payload.get("provider") or "").strip()
    base_url = str(payload.get("base_url") or "")
    api_key = str(payload.get("api_key") or "").strip()
    if not api_key or len(api_key) > 4096 or not api_key.isprintable():
        raise SetupError("invalid")
    if provider == "custom":
        protocol, rows = detect_models(base_url, api_key, transport=transport)
    else:
        rows = list_models(provider, base_url, api_key, transport=transport)
        protocol = provider
    return {"protocol": protocol, "models": rows}


def _op_save(home: Path, payload: dict[str, Any]) -> dict[str, object]:
    provider = str(payload.get("provider") or "").strip()
    model = str(payload.get("model") or "").strip()
    base_url = _endpoint_url(str(payload.get("base_url") or ""))
    api_key = str(payload.get("api_key") or "").strip()
    if provider not in API_PROVIDERS or not model or len(model) > MAX_MODEL_ID or not model.isprintable():
        raise SetupError("invalid")
    if not api_key or len(api_key) > 4096 or not api_key.isprintable():
        raise SetupError("invalid")
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    lock = HomeRuntimeLock.acquire(home, owner="setup")
    try:
        config = home / "kernel.toml"
        original = config.read_text(encoding="utf-8")
        key_path = home / "runtime" / (secrets.token_hex(16) + ".key")
        atomic_write_text(key_path, api_key)
        text = edit_root_settings(home, original, {
            "provider": provider,
            "model": model,
            "base_url": base_url,
            "chatgpt_account": "",
            "api_key_ref": "file://" + str(key_path),
        })
        if config.read_text(encoding="utf-8") != original:
            raise SetupError("changed")
        atomic_write_text(config, text)
    finally:
        lock.release()
    return _op_state(home)


def _op_authorize(home: Path, payload: dict[str, Any]) -> dict[str, object]:
    proof = str(payload.get("proof") or "").strip()
    if not proof:
        raise SetupError("invalid")
    with open_runtime(home, owner="cli:chat") as rt:
        try:
            rt.mmu.authorize(proof)
        except ValueError:
            raise SetupError("stale") from None
    return _op_state(home)


def _op_chatgpt_start(home: Path, payload: dict[str, Any]) -> dict[str, object]:
    from entity_adapters.cli import _authorize  # local: the CLI module pulls in the adapters package

    with _CHATGPT_LOCK:
        running = _CHATGPT.get("thread")
        if isinstance(running, threading.Thread) and running.is_alive():
            return {"url": str(_CHATGPT.get("url") or "")}
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    http.openssl()
    directory = home / "runtime" / "chatgpt"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    host_file = directory / "host"
    if not host_file.exists():
        atomic_write_text(host_file, uuid.uuid4().urn)
    host = host_file.read_text(encoding="utf-8")
    with _CHATGPT_LOCK:
        _CHATGPT.update(thread=None, url="", models=None, session=None, error="")
    announced = threading.Event()

    def on_url(url: str) -> None:
        with _CHATGPT_LOCK:
            _CHATGPT["url"] = url
        announced.set()

    def run() -> None:
        try:
            client, nonce, grant = _authorize(host, {}, on_url=on_url)
            path = http.exchange(directory, {}, client, nonce, grant, http.stdlib_http_transport)
            rows = _chatgpt_rows(path)
            with _CHATGPT_LOCK:
                _CHATGPT["models"] = rows
                _CHATGPT["session"] = path
        except (ValueError, LLMError, OSError):
            with _CHATGPT_LOCK:
                _CHATGPT["error"] = "auth"
        finally:
            announced.set()

    thread = threading.Thread(target=run, name="chatgpt-signin", daemon=True)
    with _CHATGPT_LOCK:
        _CHATGPT["thread"] = thread
    thread.start()
    announced.wait(timeout=10)
    with _CHATGPT_LOCK:
        if error := str(_CHATGPT.get("error") or ""):
            _CHATGPT["thread"] = None
            raise SetupError(error)
        url_out = str(_CHATGPT.get("url") or "")
        if not url_out:
            _CHATGPT["thread"] = None
            raise SetupError("network")
        return {"url": url_out}


def _chatgpt_rows(session: Path) -> list[dict[str, str]]:
    from entity_adapters.cli import _chatgpt_catalog  # local: avoids an import cycle at module load

    catalog = _chatgpt_catalog(session)
    return [{"id": slug, "label": label} for slug, label in catalog.items()][:MAX_MODELS]


def _op_chatgpt_poll(home: Path, payload: dict[str, Any]) -> dict[str, object]:
    with _CHATGPT_LOCK:
        if error := str(_CHATGPT.get("error") or ""):
            _CHATGPT["thread"] = None
            return {"status": "failed", "error": error}
        running = _CHATGPT.get("thread")
        if isinstance(running, threading.Thread) and running.is_alive():
            return {"status": "pending", "url": str(_CHATGPT.get("url") or "")}
        rows = _CHATGPT.get("models")
        if isinstance(rows, list) and rows:
            return {"status": "models", "models": rows}
        return {"status": "idle"}


def _op_chatgpt_finish(home: Path, payload: dict[str, Any]) -> dict[str, object]:
    model = str(payload.get("model") or "").strip()
    with _CHATGPT_LOCK:
        rows = _CHATGPT.get("models")
        session = _CHATGPT.get("session")
    if not isinstance(session, Path) or not isinstance(rows, list) or not rows or not model:
        raise SetupError("invalid")
    if model not in {row["id"] for row in rows if isinstance(row, dict)}:
        raise SetupError("invalid")
    lock = HomeRuntimeLock.acquire(home, owner="setup")
    try:
        config = home / "kernel.toml"
        original = config.read_text(encoding="utf-8")
        text = edit_root_settings(home, original, {
            "provider": "chatgpt",
            "model": model,
            "chatgpt_account": session.stem,
            "base_url": "",
            "api_key_ref": "",
        })
        atomic_write_text(config, text)
    finally:
        lock.release()
    with _CHATGPT_LOCK:
        _CHATGPT.update(thread=None, url="", models=None, session=None, error="")
    return _op_state(home)


def _op_intro_state(home: Path) -> dict[str, object]:
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    soul, user = home / "identity" / "SOUL.md", home / "identity" / "USER.md"
    return {
        "needed": _intro_pending(home),
        "identity": preferences(soul, SOUL) if soul.is_file() else {},
        "profile": preferences(user, USER) if user.is_file() else {},
        "options": {
            "gender": list(GENDER),
            "address": list(ADDRESS),
            "work": list(WORK),
            "goals": list(GOALS),
            "style": list(STYLE),
        },
        "crash": {"available": bool(inbox_url()), "enabled": crash_enabled(home)},
    }


def _clean_identity(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise SetupError("invalid")
    gender = str(raw.get("gender") or "").strip()
    name = str(raw.get("name") or "").strip()
    if gender not in GENDER or not re.fullmatch(r"[A-Za-z][A-Za-z-]{0,7}", name) or name.endswith("-"):
        raise SetupError("invalid")
    return {"language": "EN", "gender": gender, "name": name}


def _clean_goal_list(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, list):
        items = [str(part).strip() for part in raw]
    else:
        raise SetupError("invalid")
    goals = [item for item in items if item]
    if any(goal not in GOALS for goal in goals):
        raise SetupError("invalid")
    return goals


def _clean_profile(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise SetupError("invalid")
    out: dict[str, str] = {}
    nickname = str(raw.get("nickname") or "").strip()
    if nickname:
        if len(nickname) > 48 or not nickname.isprintable():
            raise SetupError("invalid")
        out["nickname"] = nickname
    for field, allowed in (("address", ADDRESS), ("occupation", WORK), ("style", STYLE)):
        value = str(raw.get(field) or "").strip()
        if value:
            if value not in allowed:
                raise SetupError("invalid")
            out[field] = value
    goals = _clean_goal_list(raw.get("goals"))
    if goals:
        out["goals"] = ", ".join(goal for goal in GOALS if goal in goals)
    return out


def _op_intro_save(home: Path, payload: dict[str, Any], *, llm: Any = None) -> dict[str, object]:
    identity = _clean_identity(payload.get("identity"))
    profile = _clean_profile(payload.get("profile"))
    crash = payload.get("crash")
    if crash is not None and not isinstance(crash, bool):
        raise SetupError("invalid")
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    with open_runtime(home, llm=llm, owner="cli:chat") as rt:
        soul, user = rt.config.home / "identity" / "SOUL.md", rt.config.home / "identity" / "USER.md"
        old_identity, old_profile = preferences(soul, SOUL), preferences(user, USER)
        if profile != old_profile or identity != old_identity:
            rt.check_recipient()
            if profile != old_profile or not old_profile:
                save_preferences(user, USER, profile)
            if identity != old_identity:
                save_preferences(soul, SOUL, identity)
            rt.mmu.rotate_epoch("", reason="identity_setup")
        if isinstance(crash, bool) and inbox_url():
            set_crash_enabled(rt.config.home, crash)
        greeting = ""
        try:
            greeting = rt.handle_user_message(GREETING, channel="intro").reply_text
        except (LLMError, ValueError):
            greeting = ""
    return {"greeting": greeting, "identity": identity, "profile": profile, "intro_needed": False}


def _op_intro_skip(home: Path) -> dict[str, object]:
    if not (home / "kernel.toml").is_file():
        init_agentos_home(home)
    with KernelDB(home / "runtime" / "kernel.sqlite", initialize=False) as db:
        db.set_meta("onboarding_skipped", "1")
    return _op_state(home)


def dispatch_setup(home: Path, payload: dict[str, Any], *,
                   transport: Transport | None = None, llm: Any = None) -> dict[str, Any]:
    """Handle one `setup_*` bridge op. Unknown ops and bad input map to short error codes."""
    send = transport or http.stdlib_http_transport
    op = payload.get("op")
    try:
        if op == "setup_state":
            return _op_state(home)
        if op == "setup_models":
            return _op_models(payload, transport=send)
        if op == "setup_save":
            return _op_save(home, payload)
        if op == "setup_authorize":
            return _op_authorize(home, payload)
        if op == "setup_chatgpt_start":
            return _op_chatgpt_start(home, payload)
        if op == "setup_chatgpt_poll":
            return _op_chatgpt_poll(home, payload)
        if op == "setup_chatgpt_finish":
            return _op_chatgpt_finish(home, payload)
        if op == "setup_intro_state":
            return _op_intro_state(home)
        if op == "setup_intro_save":
            return _op_intro_save(home, payload, llm=llm)
        if op == "setup_intro_skip":
            return _op_intro_skip(home)
    except SetupError as exc:
        return {"error": exc.code}
    except ContextDenied:
        return {"error": "context"}
    except RuntimeBusyError:
        return {"error": "busy"}
    except OSError:
        return {"error": "runtime"}
    return {"error": "invalid"}
