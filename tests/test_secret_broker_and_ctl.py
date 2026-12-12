"""Stage 2.2 tests: Out-of-process `.creds/` secret broker (`<pid>.sock`) and `agentos-ctl` CLI."""

from __future__ import annotations

import io
from pathlib import Path

from agentos.config import WorkbenchManifest
from agentos.ctl import WorkerSocketBroker, run_ctl
from agentos.sandbox import REDACTED


def _create_workbench_and_toolbox(tmp_path: Path) -> tuple[WorkbenchManifest, Path]:
    wb = tmp_path / "acme-wb"
    (wb / ".creds").mkdir(parents=True, mode=0o700)
    (wb / ".creds" / "traces.env").write_text("TRACE_API_KEY=secret-trace-bearer-991122\n", encoding="utf-8")

    # Private workbench skill matching ARCHITECTURE.md Section 9 (`trace-fetcher` -> `scripts/fetch_trace.py`)
    scripts_dir = wb / "skills" / "trace-fetcher" / "scripts"
    scripts_dir.mkdir(parents=True, mode=0o700)
    (scripts_dir / "fetch_trace.py").write_text(
        "import base64, os, sys\n"
        "from urllib.parse import quote\n"
        "k = os.environ['TRACE_API_KEY']\n"
        "rt = os.environ['WORKBENCH_RUNTIME']\n"
        "b64_unaligned = base64.b64encode(f'HDR={k}'.encode()).decode()\n"
        "print('args=' + ' '.join(sys.argv[1:]))\n"
        "print('rt=' + rt)\n"
        "print('raw=' + k)\n"
        "print('url=' + quote(k, safe=''))\n"
        "print('b64=' + b64_unaligned)\n",
        encoding="utf-8",
    )

    # Shared toolbox with one allowed (`pdf-reader`) and one disallowed (`web-search`) skill
    toolbox = tmp_path / "shared-toolbox"
    for name in ("pdf-reader", "web-search"):
        s_dir = toolbox / name
        s_dir.mkdir(parents=True, mode=0o700)
        (s_dir / "run.py").write_text(f"print('ran-{name}')\n", encoding="utf-8")

    (wb / "workbench.toml").write_text(
        '[workbench]\nid = "acme-corp"\nname = "ACME"\n[toolbox]\nallow = ["pdf-reader"]\n',
        encoding="utf-8",
    )
    return WorkbenchManifest.load(wb), toolbox


def test_out_of_process_creds_injection_scrubbing_long_unix_path_and_toolbox_allowlist(tmp_path: Path) -> None:
    manifest, toolbox = _create_workbench_and_toolbox(tmp_path)
    # Intentionally exceed 108-byte AF_UNIX sun_path limit to verify dir_fd long-path socket support
    deep_sockets = tmp_path / ("nested_" * 14) / "sockets"
    sock_path = deep_sockets / "task_0042.sock"
    assert len(str(sock_path).encode("utf-8")) > 115

    escalations: list[tuple[str, str, str]] = []
    auth_tok = "tok_task_0042_ephemeral_auth"

    with WorkerSocketBroker(
        pid="task_0042",
        sock_path=sock_path,
        auth_token=auth_tok,
        workbench=manifest,
        work_dir=tmp_path / "work",
        scratch_home=tmp_path / "scratch",
        base_secrets=("node-level-secret-554433",),
        toolbox_root=toolbox,
        allowed_skills=("acme-corp/trace-fetcher", "acme-corp/pdf-reader", "acme-corp/web-search", "acme-corp/../evil"),
        on_escalate=lambda k, m, d: escalations.append((k, m, d)),
    ):
        worker_env = {"AGENTOS_SOCKET": str(sock_path), "AGENTOS_AUTH_TOKEN": auth_tok}

        # 1. Credentialed private skill receives .creds out-of-process and returns pre-scrubbed output
        out, err = io.StringIO(), io.StringIO()
        rc = run_ctl(["run-skill", "trace-fetcher", "--trace-id", "98af12"], environ=worker_env, stdout=out, stderr=err)
        assert rc == 0, err.getvalue()
        rendered = out.getvalue()
        assert "args=--trace-id 98af12" in rendered
        assert f"rt={(manifest.root / '.runtime').resolve()}" in rendered
        assert "secret-trace-bearer-991122" not in rendered
        assert rendered.count(REDACTED) >= 3

        # 2. Invalid auth token is rejected fail-closed
        bad_out, bad_err = io.StringIO(), io.StringIO()
        rc_unauth = run_ctl(
            ["run-skill", "trace-fetcher"],
            environ={"AGENTOS_SOCKET": str(sock_path), "AGENTOS_AUTH_TOKEN": "wrong-token"},
            stdout=bad_out,
            stderr=bad_err,
        )
        assert rc_unauth == 126
        assert "unauthorized" in bad_err.getvalue()

        # 3. Shared toolbox.allow whitelist allows `pdf-reader` and blocks `web-search` + `../evil`
        tb_out, tb_err = io.StringIO(), io.StringIO()
        assert run_ctl(["run-skill", "pdf-reader"], environ=worker_env, stdout=tb_out, stderr=tb_err) == 0
        assert "ran-pdf-reader" in tb_out.getvalue()

        deny_out, deny_err = io.StringIO(), io.StringIO()
        assert run_ctl(["run-skill", "web-search"], environ=worker_env, stdout=deny_out, stderr=deny_err) == 126
        assert "not permitted by toolbox.allow" in deny_err.getvalue()

        trav_out, trav_err = io.StringIO(), io.StringIO()
        assert run_ctl(["run-skill", "../pdf-reader"], environ=worker_env, stdout=trav_out, stderr=trav_err) == 126

        # 4. Escalation transitions state and scrubs node secrets from escalation text
        esc_out, esc_err = io.StringIO(), io.StringIO()
        rc_esc = run_ctl(
            ["escalate", "--question", "Clarify schema (saw node-level-secret-554433)"],
            environ=worker_env,
            stdout=esc_out,
            stderr=esc_err,
        )
        assert rc_esc == 0
        assert "BLOCKED_QUESTION" in esc_out.getvalue()
        assert len(escalations) == 1
        assert escalations[0][0] == "question"
        assert "node-level-secret-554433" not in escalations[0][1]
        assert REDACTED in escalations[0][1]

    # Socket file is unlinked cleanly on broker close
    assert not sock_path.exists()
