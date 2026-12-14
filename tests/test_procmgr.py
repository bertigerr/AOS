"""Stage 2.3 tests: Declarative CLI ProcessManager, VERIFYING auto-retry, escalation/resume, and broker."""

from __future__ import annotations

import json
import stat
import sys
from collections import deque
from pathlib import Path

from agentos.config import atomic_write_text, init_agentos_home, mount_workbench
from agentos.daemon import KernelRuntime
from agentos.llm import LLMRequest, LLMResponse, ToolCall, UsageStats
from agentos.sandbox import REDACTED


class _ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses: deque[LLMResponse] = deque(responses)
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        return self._responses.popleft()


def _setup_worker_node(tmp_path: Path, *, allow_resume: bool = True) -> tuple[Path, Path, Path]:
    home = tmp_path / "node-home"
    init_agentos_home(home)

    # Create fake declarative CLI harness (emulates headless NDJSON stream like claude_code / codex / pi)
    fake_cli = tmp_path / "fake_harness.py"
    fake_cli.write_text(
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = 'sid_initial_01'\n"
        "if '--resume' in args:\n"
        "    idx = args.index('--resume')\n"
        "    sid = args[idx + 1]\n"
        "prompt = args[-1]\n"
        "# Prove SOUL.md and .creds/ are absent in worker work_dir & env\n"
        "assert not Path('SOUL.md').exists(), 'SOUL.md leaked into worker!'\n"
        "assert not Path('.creds').exists(), '.creds leaked into worker!'\n"
        "assert 'INTERNAL_DB_KEY' not in os.environ, 'secret leaked in worker env!'\n"
        "# Mode 1: Escalation test\n"
        "if 'NEED_CLARIFICATION' in prompt and 'Pilot/ROOT answer:' not in prompt:\n"
        "    print(json.dumps({'session_id': sid, 'usage': {'input_tokens': 50, 'output_tokens': 10}}), flush=True)\n"
        "    subprocess.run(['agentos-ctl', 'escalate', '--question', 'Use v1 or v2 token?'], check=False)\n"
        "    sys.exit(0)\n"
        "# Mode 2: Credentialed skill call + verifier auto-retry test\n"
        "cmd_s = ['agentos-ctl', 'run-skill', 'db-check']\n"
        "skill_run = subprocess.run(cmd_s, capture_output=True, text=True, check=False)\n"
        "if 'Verifier' not in prompt and 'Pilot/ROOT answer:' not in prompt:\n"
        "    # Attempt 1 writes broken output so verifier_cmd fails and triggers resume_cmd!\n"
        "    Path('answer.txt').write_text('draft_v0\\n', encoding='utf-8')\n"
        "    ev1 = {'session_id': sid, 'usage': {'input_tokens': 100, 'output_tokens': 30}, "
        "'cost_usd': 0.02, 'result': 'Draft: ' + skill_run.stdout.strip()}\n"
        "    print(json.dumps(ev1), flush=True)\n"
        "    sys.exit(0)\n"
        "# Resumed attempt writes passing output!\n"
        "Path('answer.txt').write_text('verified_v2\\n', encoding='utf-8')\n"
        "ev2 = {'session_id': sid, 'usage': {'input_tokens': 120, 'output_tokens': 40}, "
        "'cost_usd': 0.03, 'result': f'Fixed on resume({sid}): ' + skill_run.stdout.strip()}\n"
        "print(json.dumps(ev2), flush=True)\n",
        encoding="utf-8",
    )

    wb = tmp_path / "acme-wb"
    (wb / ".creds").mkdir(parents=True, mode=0o700)
    (wb / ".creds" / "db.env").write_text("INTERNAL_DB_KEY=top_secret_db_998877\n", encoding="utf-8")
    (wb / "AGENTS.md").write_text("# ACME Agents Guide\nRun checks.\n", encoding="utf-8")
    (wb / "state.md").write_text("# ACME Local State\nActive migration.\n", encoding="utf-8")

    # Private credentialed skill
    sk_dir = wb / "skills" / "db-check" / "scripts"
    sk_dir.mkdir(parents=True, mode=0o700)
    (sk_dir / "run.py").write_text(
        "import os\nprint('db_auth=' + os.environ['INTERNAL_DB_KEY'])\n",
        encoding="utf-8",
    )

    # Deterministic verifier script requiring `verified_v2` in `answer.txt`
    ver_dir = wb / "verifiers"
    ver_dir.mkdir(parents=True, mode=0o700)
    ver_script = ver_dir / "verify.py"
    ver_script.write_text(
        "import sys\nfrom pathlib import Path\n"
        "txt = Path('answer.txt').read_text(encoding='utf-8').strip() if Path('answer.txt').is_file() else ''\n"
        "if txt != 'verified_v2':\n"
        "    sys.stderr.write(f'Contract failed: expected verified_v2, got {txt!r}\\n')\n"
        "    sys.exit(1)\n"
        "print('Verifier OK')\n",
        encoding="utf-8",
    )

    (wb / "workbench.toml").write_text(
        '[workbench]\nid = "acme-corp"\nname = "ACME"\ndefault_profile = "test_worker"\n'
        '[security]\nsandbox = "local"\n'
        f'[verification]\nverifier_cmd = "{sys.executable} verifiers/verify.py"\n',
        encoding="utf-8",
    )
    mount_workbench(home, wb)

    # Register declarative test harness in kernel.toml
    cfg_p = home / "kernel.toml"
    resume = f'resume_cmd = ["{sys.executable}", "{fake_cli}", "--resume", "{{sid}}", "{{prompt}}"]\n'
    extra_toml = (
        f'\n[harnesses.fake_cli]\nenabled = true\n'
        f'cmd = ["{sys.executable}", "{fake_cli}", "{{prompt}}"]\n'
        f'{resume if allow_resume else ""}'
        f'\n[profiles.test_worker]\nharness = "fake_cli"\nmax_cost_usd = 1.0\ntimeout_sec = 30\n'
    )
    config = cfg_p.read_text().replace(
        "[security]", '[security]\ntrusted_local_workers = ["acme-corp"]\nbroker_skills = ["acme-corp/db-check"]'
    )
    atomic_write_text(cfg_p, config + extra_toml)
    return home, wb, fake_cli


def test_async_proc_spawn_ro_mounts_verifying_retry_and_out_of_process_skill_brokering(tmp_path: Path) -> None:
    home, _wb, _cli = _setup_worker_node(tmp_path)
    usage = UsageStats.compute(input_tokens=1_000, cached_tokens=800, output_tokens=60, context_window_tokens=200_000)

    llm = _ScriptedLLM(
        [
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall("sp1", "proc_spawn", {"workbench": "acme-corp", "brief": "Implement verified_v2"}),
                ),
                usage=usage,
            ),
            LLMResponse(text="Spawned background worker task_0001.", tool_calls=(), usage=usage),
            LLMResponse(text="Background task_0001 verified and complete.", tool_calls=(), usage=usage),
        ]
    )

    with KernelRuntime.open(home, llm=llm) as rt:
        turn1 = rt.handle_user_message("Launch migration worker")
        assert "task_0001" in turn1.reply_text
        assert rt.procmgr.wait("task_0001", timeout=10.0)

        # Verify task sandbox invariants: RO AGENTS.md + state.md, ui_log pointer in brief.md, scrubbed result.md
        task_dir = home / "runtime" / "tasks" / "task_0001"
        brief_md = (task_dir / "brief.md").read_text(encoding="utf-8")
        assert "Source UI Log: logs/ui_log.jsonl (lines 1..1)" in brief_md
        ro_agents_mode = stat.S_IMODE((task_dir / "work" / "AGENTS.md").stat().st_mode)
        ro_state_mode = stat.S_IMODE((task_dir / "work" / "state.md").stat().st_mode)
        assert ro_agents_mode == 0o444
        assert ro_state_mode == 0o444
        assert not (task_dir / "work" / "SOUL.md").exists()
        assert not (task_dir / "work" / ".creds").exists()

        status = json.loads(rt.procmgr.control("task_0001", "status"))
        assert status["state"] == "DONE"
        assert status["harness_sid"] == "sid_initial_01"
        assert status["tokens_used"] == 290  # 130 (attempt 1) + 160 (resumed attempt 2)

        result_md = (task_dir / "result.md").read_text(encoding="utf-8")
        assert "Fixed on resume(sid_initial_01)" in result_md
        assert "top_secret_db_998877" not in result_md
        assert REDACTED in result_md

        # Process the P2 task_done event queued in inbox_queue -> ROOT receives 3-line summary + result_path only!
        turn2 = rt.process_next_turn()
        assert turn2 is not None
        assert "verified and complete" in turn2.reply_text
        p2_prompt = llm.requests[-1].messages[-1].content
        assert "<inbox_events>" in p2_prompt
        assert '"event_type"' not in p2_prompt  # concise XML wrapper
        assert "result.md" in p2_prompt
        assert "top_secret_db_998877" not in p2_prompt


def test_worker_escalation_pause_and_proc_ctl_steer_resume_and_kill(tmp_path: Path) -> None:
    home, _wb, _cli = _setup_worker_node(tmp_path)
    usage = UsageStats.compute(input_tokens=500, cached_tokens=0, output_tokens=30, context_window_tokens=100_000)

    with KernelRuntime.open(home, llm=_ScriptedLLM([LLMResponse("", (), usage)])) as rt:
        pid = rt.procmgr.spawn(
            workbench_id="acme-corp",
            brief_text="NEED_CLARIFICATION on auth token format",
            parent_epoch=1,
        )
        assert rt.procmgr.wait(pid, timeout=10.0)

        st_blocked = json.loads(rt.procmgr.control(pid, "status"))
        assert st_blocked["state"] == "BLOCKED_QUESTION"
        assert "v1 or v2" in st_blocked["blocked_reason"]

        # Steer and resume via proc_ctl
        rt.procmgr.control(pid, "steer", "Keep backward compatibility notes.")
        rt.procmgr.control(pid, "resume", "Use v2 token format.")
        assert rt.procmgr.wait(pid, timeout=10.0)

        st_done = json.loads(rt.procmgr.control(pid, "status"))
        assert st_done["state"] == "DONE"
        inbox_notes = (home / "runtime" / "tasks" / pid / "inbox.md").read_text(encoding="utf-8")
        assert "STEER: Keep backward compatibility" in inbox_notes
        assert "RESUME: Use v2 token format." in inbox_notes
