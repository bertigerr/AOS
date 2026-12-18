"""One-shot returns are independent of epoch tails and do not require a live model."""

from pathlib import Path

import pytest
from test_release import Offline

from entity.config import init_agentos_home, mount_workbench
from entity.daemon import KernelRuntime
from entity.model import ToolCall
from entity_adapters.cli import main


def test_five_cases_survive_rotation_and_return_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "home").home
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    wb = tmp_path / "cases"
    wb.mkdir()
    (wb / "workbench.toml").write_text('[workbench]\nid="cases"\n')
    mount_workbench(home, wb)
    with KernelRuntime.open(home, llm=Offline()) as rt:
        for index in range(7):
            (wb / f"{index}.txt").write_text("pending")
            assert main(["watch", "add", "cases", f"{index}.txt", "--reason", f"answer-{index}",
                         "--decision", f"draft-{index}", "--next-step", f"review-{index}"]) == 0
        assert main(["watch", "cancel", "6"]) == 0
        rt.mmu.rotate_epoch("Empty summary", note="handoff")
    for index in range(6):
        (wb / f"{index}.txt").write_text(f"reply-{index}")
    (wb / "6.txt").unlink()
    with KernelRuntime.open(home, llm=Offline()) as rt:
        for _ in range(2):
            with rt.db.conn:
                rt.db.conn.execute("UPDATE watches SET next_check=0")
            rt.pump()
        reports = [r[0] for r in rt.db.conn.execute("SELECT body FROM deliveries")]
        assert len(reports) == 6
        for index in range(5):
            body = next(report for report in reports if f"cases/{index}.txt" in report)
            assert all(value in body for value in (f"answer-{index}", f"draft-{index}", f"review-{index}",
                                                   "-pending", f"+reply-{index}"))
        assert sum("unavailable" in body for body in reports) == 1
        assert all("cases/5.txt" not in body for body in reports)
        call = ToolCall("list", "watch_list", {"workbench": "cases"})
        result, _ = rt._execute_syscall(call, reply_channel="cli", closing_text="")
        assert "draft-4" in result.output and "CANCELLED" in result.output
        (wb / "6.txt").write_text("restored")
        with rt.db.conn:
            rt.db.conn.execute("UPDATE watches SET next_check=0")
        rt.pump()
        assert "restored" in rt.db.conn.execute("SELECT body FROM deliveries ORDER BY event_id DESC").fetchone()[0]


def test_watches_fail_closed_for_private_or_oversized_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = init_agentos_home(tmp_path / "home").home
    monkeypatch.setenv("AGENTOS_HOME", str(home))
    wb = tmp_path / "wb"
    (wb / "private").mkdir(parents=True)
    (wb / "private/id").write_text("should not be seen")
    (wb / "alias").symlink_to(wb / "private/id")
    (wb / "long").write_text("a" * 16001)
    (wb / "workbench.toml").write_text('[workbench]\nid="wb"\n[security]\nsecrets_dir="private"\n')
    mount_workbench(home, wb)
    for path in ("alias", "long", "private/id", str(Path("..") / "home" / "kernel.toml")):
        assert main(["watch", "add", "wb", path, "--reason", "x", "--decision", "y", "--next-step", "z"]) == 1
