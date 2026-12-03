"""Policy packs: payer medical policy compiled into a computable criteria tree.

A policy pack is versioned JSON that a clinical policy team owns. It is the
*only* source of truth the engine decides against. LLMs may help draft a pack
from a policy PDF (see `pax.compile`), but a human approves it before it is
published to the registry, so runtime decisions stay deterministic.

Criteria tree grammar
---------------------
node      := composite | leaf
composite := {id, description, citation?, all_of | any_of: [node, ...]}
           | {id, description, citation?, not: node}
leaf      := {id, description, citation, check: {type, ...}, hint?}

Leaf check types (see `pax.evidence` for semantics):
  condition        codes[] (ICD-10 prefixes)
  observation      code, comparator (>=,<=,>,<,==), value, within_days?
  medication_trial codes[] (RxNorm) or names[], min_days
  document         keywords[], within_days?
  no_procedure     codes[] (CPT/HCPCS), within_days
  age              min?, max?
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

LEAF_TYPES = {"condition", "observation", "medication_trial", "document", "no_procedure", "age"}


class PolicyError(ValueError):
    pass


@dataclass
class PolicyPack:
    policy_id: str
    version: str
    title: str
    payer_id: str
    service_codes: list[str]
    pa_required: bool
    criteria: dict[str, Any]
    auto_approve_eligible: bool = False
    effective: str | None = None
    source: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.raw, sort_keys=True).encode()).hexdigest()[:16]

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "PolicyPack":
        try:
            pack = cls(
                policy_id=d["policy_id"],
                version=str(d["version"]),
                title=d["title"],
                payer_id=d["payer_id"],
                service_codes=list(d["applies_to"]["service_codes"]),
                pa_required=bool(d.get("pa_required", True)),
                criteria=d.get("criteria") or {},
                auto_approve_eligible=bool(d.get("auto_approve_eligible", False)),
                effective=d.get("effective"),
                source=d.get("source", {}),
                raw=d,
            )
        except KeyError as exc:  # pragma: no cover - message is the point
            raise PolicyError(f"policy pack missing field: {exc}") from exc
        if pack.pa_required:
            validate_tree(pack.criteria, path=pack.policy_id)
        return pack


def validate_tree(node: dict[str, Any], path: str = "") -> None:
    if not isinstance(node, dict) or "id" not in node:
        raise PolicyError(f"{path}: every node needs an 'id'")
    here = f"{path}/{node['id']}"
    keys = {"all_of", "any_of", "not", "check"} & node.keys()
    if len(keys) != 1:
        raise PolicyError(f"{here}: node must have exactly one of all_of/any_of/not/check")
    key = keys.pop()
    if key in ("all_of", "any_of"):
        if not node[key]:
            raise PolicyError(f"{here}: {key} is empty")
        for child in node[key]:
            validate_tree(child, here)
    elif key == "not":
        validate_tree(node["not"], here)
    else:
        ctype = node["check"].get("type")
        if ctype not in LEAF_TYPES:
            raise PolicyError(f"{here}: unknown check type {ctype!r}")
        if not node.get("citation"):
            raise PolicyError(f"{here}: leaf criteria must cite the policy section")


def _vkey(version: str) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in version.split("."))


class PolicyRegistry:
    """In-process index of policy packs keyed by (payer, service code)."""

    def __init__(self, packs: Iterable[PolicyPack] = ()):
        self._index: dict[tuple[str, str], PolicyPack] = {}
        self._payers: set[str] = set()
        for p in packs:
            self.add(p)

    def add(self, pack: PolicyPack) -> None:
        self._payers.add(pack.payer_id.upper())
        for code in pack.service_codes:
            key = (pack.payer_id.upper(), code)
            existing = self._index.get(key)
            if existing and _vkey(existing.version) >= _vkey(pack.version):
                continue
            self._index[key] = pack

    def lookup(self, payer_id: str, service_code: str) -> PolicyPack | None:
        return self._index.get((payer_id.upper(), service_code))

    def knows_payer(self, payer_id: str) -> bool:
        return payer_id.upper() in self._payers

    def __len__(self) -> int:
        return len({id(p) for p in self._index.values()})

    @classmethod
    def from_path(cls, path: str | Path) -> "PolicyRegistry":
        path = Path(path)
        files = sorted(path.glob("**/*.json")) if path.is_dir() else [path]
        packs = []
        for f in files:
            packs.append(PolicyPack.from_dict(json.loads(f.read_text())))
        return cls(packs)
