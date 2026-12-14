"""One foreground AgentOS owner with an opt-in loopback console and named local P3 triggers."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import queue
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentos import __version__
from agentos.config import KernelConfig, atomic_write_text, resolve_agentos_home
from agentos.ctl import BrokerError, _open_unix_addr, rpc_call
from agentos.daemon import KernelRuntime
from agentos.db import KernelDB
from agentos.model import LLMError
from agentos_adapters import memory
from agentos_adapters.operator import run_service
from scripts import continuity
from scripts.continuity import require
from scripts.vault import ERRORS, SLUG, Vault, private
from toolbox import control
from toolbox.memory import Ledger, Row, field
from toolbox.reflection import questions, reflect, respond

WEB = Path(__file__).with_name("web")
STATIC = {"/": ("index.html", "text/html"), "/console.js": ("console.js", "text/javascript"),
          "/console.css": ("console.css", "text/css")}
FAILURES = (*ERRORS, KeyError, TypeError, AttributeError, RuntimeError, subprocess.CalledProcessError,
            RecursionError, OverflowError, LLMError)


def trigger_path(home: Path) -> Path:
    return home / "runtime/cron.sock"


def triggers(rt: KernelRuntime, listener: socket.socket, stop: threading.Event) -> None:
    """No prompts, priority, destinations or approval operations supplied by the caller."""
    config = rt.config.home / "triggers.toml"
    while not stop.is_set():
        try:
            client, _ = listener.accept()
        except TimeoutError:
            continue
        with client:
            client.settimeout(2)
            try:
                creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                require(struct.unpack("3i", creds)[1] == os.getuid(), "Wrong operator")
                with client.makefile("rb") as stream:
                    line = stream.readline(512)
                require(line.endswith(b"\n"), "Expected one complete request")
                request = json.loads(line)
                require(isinstance(request, dict) and request.keys() == {"name"}, "Invalid trigger")
                name = request["name"]
                require(bool(SLUG.fullmatch(name)), "Invalid name")
                private(config)
                prompt = field(tomllib.loads(config.read_text())["triggers"][name], 4000)
                with KernelDB(rt.db.db_path, initialize=False, scrub_fn=rt.scrubber.scrub) as db:
                    source = "cron:" + name
                    require(not db.conn.execute(
                        "SELECT 1 FROM inbox_queue WHERE source=? AND status IN ('PENDING','PROCESSING','DISPATCHING')",
                        (source,)).fetchone(), "Already pending")
                    eid = db.enqueue_inbox(priority=3, event_type="trigger", source=source,
                                           payload=json.dumps({"trigger": name, "text": rt.scrubber.scrub(prompt)},
                                                              ensure_ascii=False))
                reply: Row = {"ok": True, "id": eid}
            except FAILURES:
                reply = {"ok": False, "error": "Trigger unavailable or already pending"}
            try:
                client.sendall((json.dumps(reply) + "\n").encode())
            except OSError:
                continue  # The committed event belongs to the owner, not the client connection.


def observe(cfg: KernelConfig, db: sqlite3.Connection) -> Row:
    active = json.loads((cfg.home / "runtime/active_epoch.json").read_bytes())
    epoch = active["epoch_id"]
    messages = [dict(r) for r in db.execute("SELECT * FROM ui_log ORDER BY id DESC LIMIT 100")]
    inbox = [dict(r) for r in db.execute(
        "SELECT d.event_id,d.body,q.source FROM deliveries d JOIN inbox_queue q ON q.id=d.event_id "
        "WHERE d.target IN ('web','cli') AND (q.priority>1 OR d.body LIKE '[kernel:%' "
        "OR d.body LIKE 'Turn interrupted%') ORDER BY d.event_id DESC LIMIT 20")]
    hold = db.execute("SELECT value FROM kernel_meta WHERE key='approval_hold'").fetchone()
    grant = db.execute("SELECT value FROM kernel_meta WHERE key=?", (f"focus:{epoch}",)).fetchone()
    pending = db.execute("SELECT COUNT(*) FROM inbox_queue WHERE status IN ('PENDING','PROCESSING','DISPATCHING')")
    return dict(version=__version__, node=cfg.node.name, model=cfg.root.model, epoch=epoch, ctx=active["last_ctx_pct"],
                hit=active["last_kv_hit_pct"], messages=messages[::-1], inbox=inbox, hold=hold[0] if hold else "",
                pending=pending.fetchone()[0], private=memory.seen(cfg.home, epoch).exists(),
                focus=grant[0].partition(":")[0] if grant else "")


class Panel:
    def __init__(self, rt: KernelRuntime, *, schedule: bool = False, remember: bool = False) -> None:
        self.rt, self.cfg = rt, rt.config
        require(not self.cfg.security.trusted_local_workers and self.cfg.security.bash_mode != "host_unsandboxed",
                "Mission Control requires isolated workers and no host shell")
        self.stop = threading.Event()
        self.token = secrets.token_urlsafe(32)
        self.tickets: dict[str, float] = {}
        self.lock = threading.Lock()
        self.queue: queue.Queue[tuple[Future[Any], Callable[[], Any]]] = queue.Queue(16)
        self.schedule, self.remember = schedule, remember
        self.health: dict[str, str] = {}

    def tick(self) -> None:
        """Called only by the owner, between complete turns."""
        for _ in range(4):
            try:
                future, fn = self.queue.get_nowait()
            except queue.Empty:
                return
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn())
                except Exception as exc:
                    future.set_exception(exc)

    def call[T](self, fn: Callable[[], T]) -> T:
        future: Future[T] = Future()
        try:
            self.queue.put_nowait((future, fn))
        except queue.Full:
            raise ValueError("Owner busy") from None
        try:
            return future.result(timeout=150)
        except TimeoutError:
            future.cancel()
            raise

    def capture(self, path: Path, benches: tuple[str, ...]) -> dict[str, object]:
        def snapshot() -> dict[str, object]:
            db = self.rt.db.conn
            require(not db.execute("SELECT 1 FROM proc_table WHERE state IN ('RUNNING','VERIFYING')").fetchone(),
                    "Wait for idle workers")
            return continuity._capture(self.cfg.home, path, benches, db)
        return self.call(snapshot)

    def state(self) -> Row:
        cfg = self.cfg
        with closing(sqlite3.connect(self.rt.db.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            state = observe(cfg, db)
            state.update(control.processes(cfg, db), paused=self.rt.procmgr.paused())
            rows = memory.read_history(cfg.home, db)
        vault: Row = {}
        if (cfg.home / "continuity.toml").exists():
            try:
                vault = Vault(cfg.home).health()
            except FAILURES:
                vault = {"error": "Check continuity.toml and enrollment"}
        state.update(identity={name: control.identity(cfg, name) for name in control.IDENTITY},
                     engine=control.engine(KernelConfig.load(cfg.home)),
                     skills=control.quarantine(cfg, self.rt.scrubber),
                     vault=vault, maintenance=self.health.copy(), questions=questions(rows),
                     history=rows[-150:], scopes=["global", *cfg.mounts], recovered=memory.recovered(cfg.home))
        return state

    def action(self, data: Row) -> object:
        rt, cfg, cmd = self.rt, self.cfg, data["action"]
        if cmd == "stream":
            ticket = secrets.token_urlsafe(24)
            with self.lock:
                now = time.monotonic()
                self.tickets = {k: t for k, t in self.tickets.items() if t > now}
                self.tickets[ticket] = now + 10
            return ticket
        if cmd == "state":
            return self.state()
        if cmd == "message":
            text = field(data["text"], 16000)
            with KernelDB(rt.db.db_path, initialize=False, scrub_fn=rt.scrubber.scrub) as db:
                return db.enqueue_inbox(priority=1, source="operator", event_type="message",
                                        payload=json.dumps({"channel": "web", "text": rt.scrubber.scrub(text)},
                                                           ensure_ascii=False))
        if cmd in {"steer", "pause", "continue", "kill", "review", "resume", "approve"}:
            pid = field(data["pid"], 128)
            answer = data.get("answer", "")
            return self.call(lambda: rt.procmgr.control(pid, cmd, answer, operator=True))
        if cmd == "dismiss":
            return self.call(lambda: rt.db.set_meta("approval_hold", ""))
        if cmd == "identity":
            return self.call(lambda: control.save(rt, data))
        if cmd == "history":
            return control.log(cfg, data["name"])
        if cmd == "engine":
            return self.call(lambda: control.configure(cfg, data))
        if cmd == "probe" and data.get("confirmed") is True:
            return self.call(lambda: control.probe(rt))
        if cmd == "backup":
            return Vault(cfg.home).backup(owner=self.capture, pin=data.get("pin", ""))
        if cmd == "drill":
            return Vault(cfg.home).drill(data["target"], data.get("generation", ""))
        if cmd in {"focus", "revoke", "rotate"}:
            def consent() -> int:
                # Check on the owner thread, not before waiting for a turn which might rotate.
                epoch = rt.mmu.epoch_id
                require(type(data["epoch"]) is int and data["epoch"] == epoch == rt.db.current_epoch_id(),
                        "Epoch changed; refresh")
                if cmd == "rotate":
                    require(data.get("confirmed") is True, "Confirm rotation")
                    return rt.mmu.rotate_epoch("", note="Pilot rotation", reason="p0_hot_rotate").new_epoch_id
                if cmd == "revoke":
                    require(not memory.seen(cfg.home, epoch).exists(), "Already recalled; rotate instead")
                    rt.db.set_meta(f"focus:{epoch}", "")
                else:
                    Ledger(cfg, rt.db).focus(data["scope"])
                return epoch
            return self.call(consent)
        if cmd in {"respond", "episode", "reflect"}:
            with KernelDB(rt.db.db_path, initialize=False) as db:
                ledger = Ledger(cfg, db)
                if cmd == "respond":
                    return respond(ledger, data["thread"], data["decision"], data.get("text", ""))
                if cmd == "episode":
                    event = ledger.episode(data["scope"], data["episode"])
                    ledger.reindex()
                    return event["id"]
                updates = reflect(ledger)
                ledger.reindex()
                return len(updates)
        raise ValueError("Unknown action or missing confirmation")

    def maintain(self) -> None:
        backup_at = index_at = 0.0
        stamp: object = None
        while not self.stop.wait(2):
            now = time.monotonic()
            if self.schedule and now >= backup_at:
                try:
                    Vault(self.cfg.home).scheduled(self.capture)
                    self.health["backup"] = "Scheduled checks enabled"
                except FAILURES as exc:
                    self.health["backup"] = f"Delayed: {type(exc).__name__}"
                backup_at = now + 60
            if not self.remember or now < index_at or not memory.recovered(self.cfg.home):
                continue
            index_at = now + 10
            try:
                with KernelDB(self.rt.db.db_path, initialize=False) as db:
                    if db.conn.execute("SELECT 1 FROM inbox_queue WHERE status IN "
                                       "('PENDING','PROCESSING','DISPATCHING')").fetchone():
                        continue
                    paths = [root / p for root in self.cfg.mounts.values() for p in (*memory.PUBLIC, "workbench.toml")]
                    current = (memory.fingerprint(self.cfg.home), [p.stat().st_mtime_ns if p.exists() else 0
                                                                  for p in paths])
                    if current == stamp:
                        continue
                    ledger = Ledger(self.cfg, db)
                    try:
                        reflect(ledger)
                    finally:
                        ledger.reindex()
                    stamp = current
                    self.health["memory"] = "Index up to date"
            except FAILURES as exc:
                self.health["memory"] = f"Delayed: {type(exc).__name__}"


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:
        # Never put tickets, prompts, credentials or URLs in access logs.
        return

    def headers_for(self, mime: str, size: int | None = None, digest: str = "") -> None:
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        if size is not None:
            self.send_header("Content-Length", str(size))
        if digest:
            self.send_header("X-Capsule-SHA256", digest)
        self.end_headers()

    def valid(self) -> bool:
        host = f"127.0.0.1:{self.server.server_port}"
        return (self.headers.get_all("Host") == [host] and self.headers.get_all("Origin") in (None, ["http://" + host])
                and self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin"))

    def do_GET(self) -> None:
        if not self.valid():
            self.send_error(403)
            return
        if self.path in STATIC:
            name, mime = STATIC[self.path]
            body = (WEB / name).read_bytes()
            self.headers_for(mime + "; charset=utf-8", len(body))
            self.wfile.write(body)
            return
        app = self.server.app
        with app.lock:
            if not self.path.startswith("/events/") or app.tickets.pop(self.path[8:], 0) <= time.monotonic():
                self.send_error(403)
                return
        self.headers_for("text/event-stream")
        home = app.cfg.home
        last: object = None
        try:
            while not app.stop.is_set():
                paths = ("runtime/active_epoch.json", "runtime/kernel.sqlite-wal", "runtime/continuity.json",
                         "memory/history-v1.jsonl", "kernel.toml", "identity/SOUL.md", "identity/USER.md")
                stamp = (int(time.time() // 30), [(home / p).stat().st_mtime_ns if (home / p).exists() else 0
                                                  for p in paths])
                self.wfile.write(b"data: refresh\n\n" if last != stamp else b": keepalive\n\n")
                self.wfile.flush()
                last = stamp
                app.stop.wait(1)
        except OSError:
            return  # Disconnected streams have no replayable actions.

    def do_POST(self) -> None:
        app = self.server.app
        expected = b"Bearer " + app.token.encode()
        if (not self.valid() or self.path != "/api" or self.headers.get_content_type() != "application/json"
                or not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected)
                or self.headers.get_all("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1):
            self.send_error(403)
            return
        try:
            length = int(self.headers["Content-Length"])
            require(0 < length <= 65536, "Invalid request length")
            data = json.loads(self.rfile.read(length))
            require(isinstance(data, dict), "Expected an action")
            if data["action"] == "export":
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    receipt = Vault(app.cfg.home).seal(root, app.capture)
                    with (root / "sealed").open("rb") as stream:
                        self.headers_for("application/octet-stream", os.fstat(stream.fileno()).st_size,
                                         receipt["sha256"])
                        shutil.copyfileobj(stream, self.wfile)
                return
            result = app.action(data)
            body = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        except FAILURES as exc:
            body = json.dumps({"error": type(exc).__name__}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
        else:
            self.headers_for("application/json", len(body))
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    def __init__(self, app: Panel, port: int) -> None:
        self.app = app
        super().__init__(("127.0.0.1", port), Handler)


@contextmanager
def serve(rt: KernelRuntime, *, schedule: bool = False, remember: bool = False,
          vec: Path | None = None) -> Iterator[Callable[[], None]]:
    cfg = rt.config
    host, _, port = cfg.node.listen.rpartition(":")
    require(host == "127.0.0.1", "Only loopback is supported")
    if vec:
        require(vec.is_absolute() and vec.resolve() == vec and vec.is_file(), "Expected an absolute vec library")
        rt.db.conn.enable_load_extension(True)
        try:
            rt.db.conn.load_extension(str(vec))
        finally:
            rt.db.conn.enable_load_extension(False)
    app = Panel(rt, schedule=schedule, remember=remember)
    path, token = trigger_path(cfg.home), cfg.home / "runtime/mission.token"
    with ExitStack() as stack:
        web = stack.enter_context(Server(app, int(port)))
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        if path.is_socket():
            path.unlink()
        address, fd = _open_unix_addr(path)
        try:
            listener.bind(address)
        finally:
            if fd is not None:
                os.close(fd)
        stack.callback(path.unlink, missing_ok=True)
        path.chmod(0o600)
        listener.listen(8)
        listener.settimeout(0.25)
        atomic_write_text(token, app.token)
        stack.callback(token.unlink, missing_ok=True)
        threads = [threading.Thread(target=web.serve_forever, daemon=True),
                   threading.Thread(target=triggers, args=(rt, listener, app.stop), daemon=True)]
        if schedule or remember:
            threads.append(threading.Thread(target=app.maintain, daemon=True))
        for thread in threads:
            thread.start()
        print(f"Mission Control http://127.0.0.1:{web.server_port} · token in runtime/mission.token", flush=True)
        try:
            yield app.tick
        finally:
            app.stop.set()
            web.shutdown()
            for thread in threads:
                thread.join(timeout=3)


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home")
    parser.add_argument("--memory", action="store_true", help="Reflect and rebuild the index when idle")
    parser.add_argument("--schedule", action="store_true", help="Check configured backups and monthly drills")
    parser.add_argument("--vec", type=Path, help="Trusted absolute sqlite-vec extension path")
    parser.add_argument("--trigger", help="Send a named P3 trigger to an existing owner, then exit")
    args = parser.parse_args()
    try:
        if args.trigger:
            reply = rpc_call(trigger_path(resolve_agentos_home(args.home)), {"name": args.trigger}, timeout_sec=4)
            print(json.dumps(reply))
            return int(not reply.get("ok"))
        return run_service(args.home, console=lambda rt: serve(rt, schedule=args.schedule,
                                                               remember=args.memory, vec=args.vec))
    except (*FAILURES, BrokerError) as exc:
        print(f"Mission Control: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
