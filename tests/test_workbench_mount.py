"""Stage 2.1 tests: workbench.toml manifest parser, idempotent `entity workbench mount`, and Zone A immutability."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from entity.config import KernelConfig, WorkbenchManifest, init_agentos_home, mount_workbench
from entity.db import KernelDB
from entity.mmu import EpochMMU
from entity_adapters.cli import main as cli_main


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_workbench_manifest_parses_template_and_rejects_traversal(tmp_path: Path) -> None:
    wb = tmp_path / "acme-workbench"
    wb.mkdir(mode=0o700)
    template_toml = (_repo_root() / "templates" / "workbench.example.toml").read_text(encoding="utf-8")
    (wb / "workbench.toml").write_text(template_toml, encoding="utf-8")

    mf = WorkbenchManifest.load(wb)
    assert mf.id == "acme-corp"
    assert mf.name == "ACME Platform Engineering"
    assert mf.default_profile == "heavy_arch"
    assert mf.toolbox_allow == ("pdf-reader", "browser")
    assert mf.verifier_cmd == "./verifiers/run_checks.sh"
    assert mf.sandbox == "bwrap"
    assert mf.secrets_dir == ".creds"
    assert mf.egress_allowlist == ()

    # Reject path traversal in secrets_dir or invalid workbench ID
    bad_wb = tmp_path / "bad-wb"
    bad_wb.mkdir(mode=0o700)
    (bad_wb / "workbench.toml").write_text(
        '[workbench]\nid = "acme"\n[security]\nsecrets_dir = "../../outside"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="secrets_dir"):
        WorkbenchManifest.load(bad_wb)

    (bad_wb / "workbench.toml").write_text('[workbench]\nid = "../evil"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="workbench.id"):
        WorkbenchManifest.load(bad_wb)


def test_agentos_workbench_mount_updates_kernel_toml_and_index_without_mutating_active_zone_a(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "node-home"
    init_agentos_home(home)

    # Boot active Epoch 1 and capture frozen Zone A
    cfg0 = KernelConfig.load(home)
    with KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl") as db:
        mmu = EpochMMU(cfg0, db)
        mmu.append_user_turn("Initial turn before workbench mount")
        frozen_zone_a = mmu.zone_a

    wb = tmp_path / "ext" / "acme-workbench"
    wb.mkdir(parents=True, mode=0o700)
    (wb / "workbench.toml").write_text(
        '[workbench]\nid = "acme-corp"\nname = "ACME Core"\ndefault_profile = "surgical_code"\n'
        '[toolbox]\nallow = ["pdf-reader"]\n',
        encoding="utf-8",
    )

    monkeypatch.setattr("sys.stdout", io.StringIO())
    rc = cli_main(["workbench", "mount", str(wb), "--home", str(home)])
    assert rc == 0
    _ = capsys.readouterr()

    # Re-mounting a moved/same workbench is idempotent
    mf2 = mount_workbench(home, wb)
    assert mf2.id == "acme-corp"

    cfg1 = KernelConfig.load(home)
    assert cfg1.mounts["acme-corp"] == wb.resolve()
    index_text = (home / "index.md").read_text(encoding="utf-8")
    assert "`acme-corp` (ACME Core)" in index_text
    assert "toolbox=pdf-reader" in index_text

    # Active Epoch 1 MUST keep its byte-identical frozen Zone A; rotating to Epoch 2 picks up new index.md!
    with KernelDB(home / "runtime" / "kernel.sqlite", ui_log_jsonl_path=home / "logs" / "ui_log.jsonl") as db:
        mmu_active = EpochMMU(cfg1, db)
        assert mmu_active.zone_a == frozen_zone_a
        mmu_active.rotate_epoch("# Global\n- Mounted acme-corp.\n", note="mounted wb")
        assert "`acme-corp` (ACME Core)" in mmu_active.zone_a

    # Mounting AGENTOS_HOME itself or its parent directory must be forbidden (Contour 2/3 separation)
    (home / "workbench.toml").write_text('[workbench]\nid = "illegal"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="overlap AGENTOS_HOME"):
        mount_workbench(home, home)


def test_workbench_mount_approve_brokers_is_opt_in(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = init_agentos_home(tmp_path / "node-brokers").home
    wb = tmp_path / "ops-wb"
    (wb / "skills" / "read-api" / "scripts").mkdir(parents=True)
    (wb / "skills" / "read-api" / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
    (wb / "workbench.toml").write_text(
        '[workbench]\nid = "ops-wb"\nname = "Ops"\n[toolbox]\nbroker_skills = ["read-api"]\n',
        encoding="utf-8",
    )

    assert cli_main(["workbench", "mount", str(wb), "--home", str(home)]) == 0
    out1 = capsys.readouterr().out
    assert "not yet granted" in out1
    assert "ops-wb/read-api" not in KernelConfig.load(home).security.broker_skills

    assert cli_main(["workbench", "mount", str(wb), "--approve-brokers", "--home", str(home)]) == 0
    out2 = capsys.readouterr().out
    assert "Approved broker skills: ops-wb/read-api" in out2
    assert "ops-wb/read-api" in KernelConfig.load(home).security.broker_skills
