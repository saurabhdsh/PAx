"""Offline policy compilation: payer medical policy text -> draft policy pack.

This is the *only* place generative AI shapes criteria, and it happens before
runtime: the model drafts, `validate_tree` checks the grammar, and a clinical
policy owner approves the pack (status "draft" -> "approved") before it is
published. Runtime decisions never call a model to decide.
"""
from __future__ import annotations

import json
from typing import Callable

from .policy import LEAF_TYPES, PolicyError, validate_tree

PROMPT = """Convert the payer medical policy below into a PAx criteria tree (JSON).
Grammar: node = {{"id","description","citation", one of "all_of"|"any_of"|"not"|"check"}}.
Leaf check types: {types}. Every leaf must cite the policy section it came from.
Use ICD-10-CM prefixes, CPT/HCPCS, LOINC and RxNorm codes where the policy names them.
Return JSON only: {{"criteria": <root node>, "open_questions": [<ambiguities for the policy owner>]}}

POLICY ({policy_id} v{version}):
{text}
"""


def draft_pack(complete: Callable[[str], str], *, text: str, policy_id: str, version: str, title: str,
               payer_id: str, service_codes: list[str]) -> dict:
    raw = complete(PROMPT.format(types=", ".join(sorted(LEAF_TYPES)), policy_id=policy_id,
                                 version=version, text=text))
    data = json.loads(raw)
    validate_tree(data["criteria"], path=policy_id)  # raises PolicyError on bad structure
    return {
        "policy_id": policy_id, "version": version, "title": title, "payer_id": payer_id,
        "status": "draft", "applies_to": {"service_codes": service_codes}, "pa_required": True,
        "auto_approve_eligible": False,  # owners opt in explicitly after review
        "criteria": data["criteria"], "open_questions": data.get("open_questions", []),
    }


__all__ = ["draft_pack", "PolicyError"]
