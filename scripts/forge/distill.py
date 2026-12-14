"""Proposal only: no code execution, installation, or access to personal memory."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from .outcomes import Sample


@dataclass(frozen=True)
class Finding:
    sample: Sample
    criterion: str  # operator-assigned SHA-256 of the failure criterion
    evidence: str  # SHA-256 of a sanitized reproduction
    confirmed: bool = False


@dataclass(frozen=True)
class Trial:
    """Observed exits of one candidate verifier on two operator-selected fixtures."""
    criterion: str
    verifier: str  # SHA-256 of the exact verifier bytes
    bad_exit: int
    fixed_exit: int


@dataclass(frozen=True)
class Proposal:
    kind: str
    cohort: str
    criterion: str
    evidence: tuple[str, ...]
    verifier: str | None
    benefit: str
    rollback: str
    requires: tuple[str, ...] = ("independent review", "operator approval")


def propose(findings: Iterable[Finding], *, trial: Trial | None = None,
            requires_judgment: bool = False) -> Proposal | None:
    """Consider only one operator-classified failure in one scope. Retries are not new incidents."""
    refs: dict[str, str] = {}
    group = None
    for finding in findings:
        sample = finding.sample
        if (finding.confirmed is not True or not sample.audit
                or not (sample.audit.defects or sample.audit.regressions)):
            continue
        if not all(re.fullmatch("[0-9a-f]{64}", s) for s in (finding.criterion, finding.evidence)):
            raise ValueError("Only sanitized digest references are allowed")
        key = sample.cohort, finding.criterion
        if group and group != key:
            return None
        group = key
        # Pick a stable representative per incident; a copied proof is not new evidence.
        refs[sample.incident] = min(refs.get(sample.incident, finding.evidence), finding.evidence)
    links = tuple(sorted(set(refs.values())))
    if not group or len(links) < 2:
        return None
    scope, criterion = group
    if trial:
        if (trial.criterion != criterion or not re.fullmatch("[0-9a-f]{64}", trial.verifier)
                or type(trial.bad_exit) is not int or type(trial.fixed_exit) is not int
                or (trial.bad_exit, trial.fixed_exit) != (1, 0)):
            return None
        return Proposal("verifier", scope, criterion, links, trial.verifier,
                        f"Detect a repeated failure before handoff ({len(links)} independent incidents).",
                        "Restore the prior workbench verifier binding.")
    if requires_judgment is True:
        return Proposal("quarantined skill", scope, criterion, links, None,
                        f"Reuse a manual review procedure for {len(links)} independent incidents.",
                        "Discard the proposal or restore the previous workbench skill.")
    return None
