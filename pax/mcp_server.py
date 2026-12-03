"""Expose PAx to AI agents as MCP tools (stdio).

Payer and provider agents call PAx the same way they call any other tool, so
the PA intelligence lands inside their reasoning loop without a new app layer.

    pip install "pax[mcp]"
    PAX_POLICIES=./policies PAX_DATA=./fhir python -m pax.mcp_server
"""
from __future__ import annotations

import json
import os

from .engine import Engine
from .explain import to_text
from .models import PARequest, Perspective
from .sources import InMemorySource


def build_engine() -> Engine:
    """Same configuration as the CLI and HTTP service (see pax.config for PAX_* variables)."""
    from .config import build_runtime
    return build_runtime().engine


def tool_requires_pa(engine: Engine, payer_id: str, service_code: str) -> dict:
    pack = engine.policies.lookup(payer_id, service_code)
    return {"requirement": engine.requires_pa(payer_id, service_code).value,
            "policy": f"{pack.policy_id} v{pack.version}" if pack else None}


def tool_check(engine: Engine, patient_id: str, service_code: str, payer_id: str,
               perspective: str = "provider", service_date: str | None = None,
               fhir_bundle: str | None = None) -> dict:
    sources = None
    if fhir_bundle:  # the agent may pass the evidence it already holds
        src = InMemorySource()
        src.add_bundle(json.loads(fhir_bundle))
        sources = [src]
    d = engine.check(PARequest(patient_id, service_code, payer_id, Perspective(perspective),
                               service_date=service_date), sources=sources)
    out = d.to_dict()
    out["explanation"] = to_text(d)
    return out


def tool_explain_policy(engine: Engine, payer_id: str, service_code: str) -> dict:
    pack = engine.policies.lookup(payer_id, service_code)
    if not pack:
        return {"error": "no policy pack for this payer/service"}
    return {"policy_id": pack.policy_id, "version": pack.version, "title": pack.title,
            "source": pack.source, "criteria": pack.criteria}


def main() -> None:
    try:  # mcp >= 2
        from mcp.server.mcpserver import MCPServer as Server
    except ImportError:
        try:  # mcp 1.x
            from mcp.server.fastmcp import FastMCP as Server
        except ImportError as exc:  # pragma: no cover
            raise SystemExit('MCP support needs the optional extra: pip install "pax[mcp]"') from exc

    engine = build_engine()
    mcp = Server("pax")

    @mcp.tool()
    def pax_requires_pa(payer_id: str, service_code: str) -> dict:
        """Is prior authorization required for this CPT/HCPCS code under this payer? No patient data used."""
        return tool_requires_pa(engine, payer_id, service_code)

    @mcp.tool()
    def pax_check(patient_id: str, service_code: str, payer_id: str, perspective: str = "provider",
                  service_date: str | None = None, fhir_bundle: str | None = None) -> dict:
        """Run full PA inference: requirement, criteria status, missing evidence, next action and a cited
        decision trace. perspective is 'provider' or 'payer'. Optionally pass a FHIR Bundle (JSON string)."""
        return tool_check(engine, patient_id, service_code, payer_id, perspective, service_date, fhir_bundle)

    @mcp.tool()
    def pax_explain_policy(payer_id: str, service_code: str) -> dict:
        """Return the computable criteria (with policy citations) that PAx evaluates for this service."""
        return tool_explain_policy(engine, payer_id, service_code)

    mcp.run()


if __name__ == "__main__":
    main()
