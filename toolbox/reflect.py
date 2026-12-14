"""Pure reflection over a minimal, scoped projection. Runs with no node, tools, network or credentials."""
from __future__ import annotations

import json
import sys
from collections import Counter
from typing import Any

type Row = dict[str, Any]


def evaluate(episodes: list[Row]) -> Row | None:
    choices = [e for e in episodes if e["basis"] == "choice" and e["model"] != "unknown" and not e["exposed"]]
    if not choices:
        return None
    model = choices[-1]["model"]
    cohort = [e for e in choices if e["model"] == model]
    hypothesis = cohort[0]["choice"]
    # Reconsider the first explanation only on direct comparisons. A tie may
    # retire it, but never establishes the competing claim.
    votes: Counter[str] = Counter(e["choice"] for e in cohort if hypothesis in e["alternatives"])
    for candidate, count in votes.items():
        if count >= 2 and count * 2 > votes.total():
            hypothesis = candidate
            break
    support: list[str] = []
    contrary: list[str] = []
    for e in cohort:
        if e["choice"] == hypothesis:
            support.append(e["id"])
        elif hypothesis in e["alternatives"]:
            contrary.append(e["id"])
    if len(contrary) >= max(2, len(support)):
        status, reason = "retired", "Repeated independent counterexamples outweigh or match the evidence."
    elif len(support) < 2:
        status, reason = "open", "Not enough independent choices on this model."
    elif contrary:
        status, reason = "weakened", "A different choice was made with the original option still available."
    else:
        status, reason = "active", "Independent choices recur with alternatives and no counterexample."
    return dict(model=model, choice=hypothesis, status=status, reason=reason, support=support, contrary=contrary)


if __name__ == "__main__":
    print(json.dumps(evaluate(json.load(sys.stdin))))
