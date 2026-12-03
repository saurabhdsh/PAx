"""API-key authentication with roles.

Keys are never stored in plain text: the key file holds SHA-256 hashes.

    pax keys create --name ehr-gateway --roles pa:check >> keys.json   (see `pax keys --help`)

Key file (PAX_API_KEYS_FILE):

    {"keys": [{"name": "ehr-gateway", "sha256": "<hex>", "roles": ["pa:check"]},
              {"name": "dr-lee",      "sha256": "<hex>", "roles": ["policy:approve"]}]}

Callers send `Authorization: Bearer <key>` or `X-API-Key: <key>`.
The key's `name` is the identity recorded in the audit log and policy history,
so give each person or system its own key. OIDC/SAML SSO can replace this
module behind the same `Principal` interface.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

# Roles
PA_CHECK = "pa:check"              # run checks / requires (EHR gateway, UM platform, agents)
POLICY_AUTHOR = "policy:author"    # submit draft policy packs
POLICY_APPROVE = "policy:approve"  # approve / reject / retire (clinical policy committee)
AUDIT_READ = "audit:read"          # read decisions and verify the audit chain, CMS reports
PA_SUBMIT = "pa:submit"            # submit PA requests (PAS $submit/$inquire, X12 278) - creates cases
PA_INQUIRE = "pa:inquire"          # read PA status only (PAS $inquire)
UM_DECIDE = "um:decide"            # UM platform: read cases, record reviewer determinations
ADMIN = "admin"                    # everything
ROLES = (PA_CHECK, PA_SUBMIT, PA_INQUIRE, UM_DECIDE, POLICY_AUTHOR, POLICY_APPROVE, AUDIT_READ, ADMIN)


@dataclass(frozen=True)
class Principal:
    name: str
    roles: frozenset = field(default_factory=frozenset)

    def has(self, role: str) -> bool:
        return ADMIN in self.roles or role in self.roles


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key(name: str, roles: list[str]) -> tuple[str, dict]:
    bad = [r for r in roles if r not in ROLES]
    if bad:
        raise ValueError(f"unknown role(s): {', '.join(bad)}; valid: {', '.join(ROLES)}")
    key = "pax_" + secrets.token_urlsafe(32)
    return key, {"name": name, "sha256": hash_key(key), "roles": sorted(set(roles))}


class KeyStore:
    def __init__(self, entries: list[dict] | None = None):
        self._by_hash: dict[str, Principal] = {}
        for e in entries or []:
            roles = [r for r in e.get("roles", []) if r in ROLES]
            self._by_hash[e["sha256"].lower()] = Principal(e["name"], frozenset(roles))

    @classmethod
    def from_env(cls) -> "KeyStore":
        path = os.environ.get("PAX_API_KEYS_FILE")
        if path:
            return cls.from_file(path)
        raw = os.environ.get("PAX_API_KEYS_JSON")
        return cls(json.loads(raw).get("keys", [])) if raw else cls()

    @classmethod
    def from_file(cls, path: str | Path) -> "KeyStore":
        return cls(json.loads(Path(path).read_text()).get("keys", []))

    def __len__(self) -> int:
        return len(self._by_hash)

    def authenticate(self, key: str | None) -> Principal | None:
        if not key:
            return None
        h = hash_key(key.strip())
        for stored, principal in self._by_hash.items():  # constant-time compare against each
            if hmac.compare_digest(stored, h):
                return principal
        return None
