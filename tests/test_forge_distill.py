"""Regression proposals consume audited evidence, not comments or executable model output."""
from __future__ import annotations

import hashlib
import json
import time
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from test_forge_outcomes import receipt
from test_forge_reservations import pair as pair
from test_forge_runner import isolated as isolated

from scripts.forge import runner
from scripts.forge.distill import Finding, Trial, propose
from scripts.forge.outcomes import Audit, Sample, cohort
from scripts.forge.pairing import Pair

CRITERION = hashlib.sha256(b"resume must use the exact session").hexdigest()


def incident(pair: Pair, n: int) -> Finding:
    job, _ = receipt(pair, n)
    sample = Sample(f"{n:064x}", f"{n + 10:064x}", cohort(job.area, pair), "operator",
                    5, 2, 20, None, None, Audit(1, 0, 0))
    return Finding(sample, CRITERION, f"{100 + n:064x}", True)


def test_retries_duplicate_evidence_and_unconfirmed_comments_never_count_twice(pair: Pair) -> None:
    a, b = incident(pair, 1), incident(pair, 2)
    retry = replace(a, sample=replace(a.sample, key="a" * 64), evidence="b" * 64)
    for unproven in (a, retry, replace(b, confirmed=False), replace(b, evidence=a.evidence),
                     replace(b, criterion="e" * 64), replace(b, sample=replace(b.sample, cohort="d" * 64)),
                     replace(b, sample=replace(b.sample, audit=Audit(0, 4, 0)))):
        assert propose([a, retry, unproven], requires_judgment=True) is None
    with pytest.raises(ValueError):
        propose([a, replace(b, evidence="raw trace")], requires_judgment=True)
    assert propose([a, b]) is None
    skill = propose([a, retry, b], requires_judgment=True)
    assert skill and skill.kind == "quarantined skill" and skill.verifier is None
    assert propose([b, retry, a], requires_judgment=True) == skill
    assert len(skill.evidence) == 2 and skill.rollback and skill.requires == ("independent review", "operator approval")


def test_failed_or_unrelated_trial_never_installs_or_falls_back_to_a_skill(pair: Pair) -> None:
    cases = [incident(pair, n) for n in (1, 2)]
    trial = Trial(CRITERION, "f" * 64, 1, 0)
    for bad in (replace(trial, criterion="a" * 64), replace(trial, bad_exit=0), replace(trial, bad_exit=2),
                replace(trial, fixed_exit=1), replace(trial, verifier="untrusted code")):
        assert propose(cases, trial=bad, requires_judgment=True) is None
    proposal = propose(cases, trial=trial, requires_judgment=True)
    assert proposal and proposal.kind == "verifier" and proposal.verifier == trial.verifier


def test_candidate_rejects_bad_resume_and_accepts_corrected_fixture(pair: Pair, isolated: None) -> None:
    code = b"""import json
from pathlib import Path
args = json.loads(Path("resume.json").read_bytes())
valid = args == ["pi", "--print", "--mode", "json", "--session", "{sid}", "--", "{prompt}"]
raise SystemExit(0 if valid else 1)
"""

    def check(data: bytes) -> int:
        return runner.run(["python3", "-I", "check.py"], role="check", deadline=time.monotonic() + 30,
                          workspace={"check.py": runner.File(code), "resume.json": runner.File(data)}).code

    template = Path(__file__).resolve().parents[1] / "templates/kernel.example.toml"
    resume = tomllib.loads(template.read_text())["harnesses"]["pi"]["resume_cmd"]
    bad = check(b'["pi", "--continue", "--print", "--json", "{prompt}"]')
    fixed = check(json.dumps(resume).encode())
    trial = Trial(CRITERION, hashlib.sha256(code).hexdigest(), bad, fixed)
    result = propose([incident(pair, 1), incident(pair, 2)], trial=trial)
    assert (bad, fixed) == (1, 0)
    assert result and result.verifier == trial.verifier and result.benefit and result.rollback
    assert result.requires == ("independent review", "operator approval")
