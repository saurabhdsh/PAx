"""Explain every decision: render the decision trace for humans or machines."""
from __future__ import annotations

import json

from .models import CriterionResult, Decision, Requirement, Status

MARK = {Status.MET: "✔", Status.NOT_MET: "✘", Status.UNKNOWN: "?"}


def to_json(decision: Decision, indent: int | None = 2) -> str:
    return json.dumps(decision.to_dict(), indent=indent, ensure_ascii=False)


def _tree(c: CriterionResult, depth: int, lines: list[str]) -> None:
    pad = "  " * depth
    cite = f"  [{c.citation}]" if c.citation else ""
    lines.append(f"{pad}{MARK[c.status]} {c.description}{cite}")
    lines.append(f"{pad}    {c.reason}")
    for e in c.evidence:
        when = f" ({e.date})" if e.date else ""
        lines.append(f"{pad}    ↳ {e.resource_type}/{e.resource_id}: {e.summary}{when}")
        if e.excerpt:
            lines.append(f'{pad}      "{e.excerpt}"  — via {e.extractor}')
    for k in c.children:
        _tree(k, depth + 1, lines)


def to_text(decision: Decision) -> str:
    r = decision.request
    req = decision.requirement.value
    if decision.requirement == Requirement.REQUIRED:
        req = f"Prior Authorization: REQUIRED"
    lines = [
        f"pax> check --patient {r.patient_id} --procedure {r.service_code} --payer {r.payer_id} "
        f"--perspective {r.perspective.value}",
        "",
        req if decision.requirement == Requirement.REQUIRED else f"Prior Authorization: {req}",
    ]
    if decision.policy_id:
        lines.append(f"Policy   {decision.policy_id} (v{decision.policy_version}) — {decision.policy_title}")
    if decision.eligibility:
        e = decision.eligibility
        plan = f", plan {e['plan_id']}" if e.get("plan_id") else ""
        lines.append(f"Coverage {e['status']}{plan} — {e['reason']}")
    if decision.missing:
        lines.append(f"Missing  {'; '.join(decision.missing)}")
    lines += ["", f"Next action: {decision.next_action.code.value}", f"  {decision.next_action.summary}"]
    for item in decision.next_action.items:
        lines.append(f"  • {item}")
    if decision.criteria:
        lines += ["", "Decision trace:"]
        _tree(decision.criteria, 1, lines)
    lines += ["", f"decision {decision.decision_id} · fingerprint {decision.fingerprint[:16]} · engine {decision.engine_version}"]
    return "\n".join(lines)


def to_markdown(decision: Decision) -> str:
    return "```\n" + to_text(decision) + "\n```"
