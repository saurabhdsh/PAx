"""Data sources: how PAx reads clinical facts from the *host's* systems.

PAx never owns patient data. A host plugs in one or more sources that return
FHIR R4 resources; the engine reads them in-process and keeps nothing.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol


class DataSource(Protocol):
    name: str

    def resources(self, patient_id: str, resource_type: str) -> list[dict[str, Any]]:
        """Return FHIR resources of `resource_type` belonging to the patient."""
        ...


def _patient_ref(res: dict[str, Any]) -> str | None:
    for key in ("subject", "patient", "beneficiary"):
        ref = (res.get(key) or {}).get("reference")
        if ref:
            return ref.split("/")[-1]
    return None


class InMemorySource:
    """Resources handed to the engine directly (e.g. by an agent or CDS prefetch)."""

    name = "in-memory"

    def __init__(self, resources: list[dict[str, Any]] | None = None):
        self._res = list(resources or [])

    def add_bundle(self, bundle: dict[str, Any]) -> None:
        if bundle.get("resourceType") == "Bundle":
            self._res.extend(e["resource"] for e in bundle.get("entry", []) if "resource" in e)
        else:
            self._res.append(bundle)

    def resources(self, patient_id: str, resource_type: str) -> list[dict[str, Any]]:
        out = []
        for r in self._res:
            if r.get("resourceType") != resource_type:
                continue
            if resource_type == "Patient":
                if r.get("id") == patient_id:
                    out.append(r)
            elif _patient_ref(r) == patient_id:
                out.append(r)
        return out


class FhirBundleSource(InMemorySource):
    """Reads FHIR Bundles (or single resources) from a file or directory."""

    def __init__(self, path: str | Path):
        super().__init__()
        path = Path(path)
        self.name = f"bundle:{path.name}"
        files = sorted(path.glob("**/*.json")) if path.is_dir() else [path]
        for f in files:
            self.add_bundle(json.loads(f.read_text()))


class FhirServerSource:
    """Reads from a FHIR R4 REST endpoint (EHR, payer clinical data repository).

    Uses only the standard library. Pass `token` for SMART Backend Services
    bearer auth; token acquisition stays with the host.
    """

    SEARCH_PARAM = {"Patient": "_id"}

    def __init__(self, base_url: str, token: str | None = None, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.name = f"fhir:{urllib.parse.urlparse(base_url).netloc}"

    def resources(self, patient_id: str, resource_type: str) -> list[dict[str, Any]]:
        param = self.SEARCH_PARAM.get(resource_type, "patient")
        url = f"{self.base_url}/{resource_type}?{urllib.parse.urlencode({param: patient_id, '_count': 200})}"
        out: list[dict[str, Any]] = []
        while url:
            req = urllib.request.Request(url, headers={"Accept": "application/fhir+json"})
            if self.token:
                req.add_header("Authorization", f"Bearer {self.token}")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                bundle = json.load(resp)
            out.extend(e["resource"] for e in bundle.get("entry", []) if "resource" in e)
            url = next((l["url"] for l in bundle.get("link", []) if l.get("relation") == "next"), None)
        return out
