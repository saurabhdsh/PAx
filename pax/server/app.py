"""PAx HTTP service (FastAPI).

A thin, stateless layer over the engine. Deploy it inside the payer's or
provider's own network; it holds no patient data except the audit log the host
configures (PAX_DB).

Endpoints (OpenAPI docs at /docs):

  GET  /health, /ready, /version, /metrics          liveness, readiness, build, Prometheus
  POST /v1/requires                                  is PA required?            [pa:check]
  POST /v1/check                                     full decision + trace      [pa:check]
  POST /v1/check/batch                               up to 100 checks           [pa:check]
  GET  /v1/policies                                  active policy packs        [pa:check]
  POST /v1/policies                                  submit a draft pack        [policy:author]
  GET  /v1/policies/{id}/versions[/{ver}]            versions, pack, history    [policy:author|approve]
  POST /v1/policies/{id}/versions/{ver}/approve|reject|retire                   [policy:approve]
  GET  /v1/decisions, /v1/decisions/{id}             audit index / decision     [audit:read]
  GET  /v1/audit/verify                              verify the hash chain      [audit:read]
  GET  /cds-services, POST /cds-services/pax-order-sign   CDS Hooks / Da Vinci CRD  [pa:check]
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections import Counter
from datetime import date
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .. import __version__
from ..adapters.cds_hooks import handle_hook
from ..config import Runtime, Settings, build_runtime
from ..explain import to_text
from ..models import PARequest, Perspective
from ..policy_store import WorkflowError
from ..sources import InMemorySource
from .auth import ADMIN, AUDIT_READ, PA_CHECK, POLICY_APPROVE, POLICY_AUTHOR, ROLES, KeyStore, Principal

log = logging.getLogger("pax.server")
access_log = logging.getLogger("pax.access")

MAX_BATCH = 100


# ------------------------------------------------------------------ schemas
class RequiresIn(BaseModel):
    payer_id: str = Field(min_length=1, max_length=64)
    service_code: str = Field(min_length=1, max_length=32)


class CheckIn(BaseModel):
    patient_id: str = Field(min_length=1, max_length=128)
    service_code: str = Field(min_length=1, max_length=32, description="CPT / HCPCS")
    payer_id: str = Field(min_length=1, max_length=64)
    perspective: Literal["provider", "payer"] = "provider"
    service_date: date | None = None
    plan_id: str | None = None
    diagnosis_codes: list[str] = Field(default_factory=list, max_length=50)
    bundle: dict[str, Any] | None = Field(
        default=None, description="Optional FHIR Bundle with evidence the caller already holds (e.g. CDS prefetch)")
    evidence: Literal["auto", "configured", "inline", "both"] = Field(
        default="auto", description="auto = inline bundle if given, else configured sources")
    include_text: bool = Field(default=False, description="also return the human-readable decision trace")


class BatchIn(BaseModel):
    requests: list[CheckIn] = Field(min_length=1, max_length=MAX_BATCH)


class PolicySubmitIn(BaseModel):
    pack: dict[str, Any]
    note: str | None = Field(default=None, max_length=2000)


class ReviewIn(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


# ------------------------------------------------------------------ app
class _Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = Counter()
        self.decisions = Counter()
        self.latency_sum = 0.0
        self.latency_n = 0

    def render(self) -> str:
        with self.lock:
            lines = ["# TYPE pax_http_requests_total counter"]
            lines += [f'pax_http_requests_total{{route="{r}",status="{s}"}} {n}' for (r, s), n in self.requests.items()]
            lines.append("# TYPE pax_decisions_total counter")
            lines += [f'pax_decisions_total{{action="{a}"}} {n}' for a, n in self.decisions.items()]
            lines += ["# TYPE pax_http_request_seconds summary",
                      f"pax_http_request_seconds_sum {self.latency_sum:.6f}",
                      f"pax_http_request_seconds_count {self.latency_n}"]
        return "\n".join(lines) + "\n"


def create_app(runtime: Runtime | None = None, keys: KeyStore | None = None, dev: bool | None = None) -> FastAPI:
    rt = runtime or build_runtime(Settings.from_env())
    keys = keys if keys is not None else KeyStore.from_env()
    dev = dev if dev is not None else os.environ.get("PAX_DEV", "").lower() in {"1", "true", "yes"}
    if not dev and len(keys) == 0:
        raise RuntimeError("No API keys configured. Set PAX_API_KEYS_FILE (see `pax keys create`) "
                           "or run with --dev for local development only.")
    if dev:
        log.warning("PAx server running in DEV mode: authentication disabled. Never use in production.")

    app = FastAPI(title="PAx — Prior Authorization Intelligence Runtime", version=__version__,
                  description="Embeddable PA inference engine. Decisions are deterministic, cited and never "
                              "auto-deny.")
    app.state.rt = rt
    metrics = _Metrics()
    policy_lock = threading.Lock()

    # -------------------------------------------------------------- middleware
    @app.middleware("http")
    async def _request_context(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = rid
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:
            log.exception("unhandled error request_id=%s", rid)
            response = JSONResponse({"error": "internal_error", "request_id": rid}, status_code=500)
        elapsed = time.perf_counter() - start
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        with metrics.lock:
            metrics.requests[(path, status)] += 1
            metrics.latency_sum += elapsed
            metrics.latency_n += 1
        response.headers["X-Request-ID"] = rid
        # No PHI in access logs: route template only, never bodies or query values.
        access_log.info(json.dumps({"request_id": rid, "method": request.method, "route": path, "status": status,
                                    "ms": round(elapsed * 1000, 1),
                                    "principal": getattr(request.state, "principal", None)}))
        return response

    # -------------------------------------------------------------- auth
    def principal(request: Request) -> Principal:
        if dev:
            name = request.headers.get("x-pax-user", "dev")  # lets you exercise four-eyes locally
            p = Principal(name, frozenset([ADMIN]))
        else:
            auth = request.headers.get("authorization", "")
            key = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-api-key")
            p = keys.authenticate(key)
            if p is None:
                raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})
        request.state.principal = p.name
        return p

    def require(*roles: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            if not any(p.has(r) for r in roles):
                raise HTTPException(403, f"requires role: {' or '.join(roles)}")
            return p
        return dep

    def _needs(component: Any, what: str):
        if component is None:
            raise HTTPException(503, f"{what} is not configured on this server (set PAX_DB)")
        return component

    # -------------------------------------------------------------- ops
    @app.get("/health", tags=["ops"])
    def health():
        return {"status": "ok"}

    @app.get("/ready", tags=["ops"])
    def ready():
        n = len(rt.engine.policies)
        checks = {"policies_loaded": n, "audit": rt.audit is not None, "policy_store": rt.policy_store is not None,
                  "eligibility": rt.engine.eligibility is not None,
                  "sources": [getattr(s, "name", type(s).__name__) for s in rt.engine.sources]}
        ok = n > 0
        return JSONResponse({"ready": ok, **checks}, status_code=200 if ok else 503)

    @app.get("/version", tags=["ops"])
    def version():
        return {"engine": __version__, "roles": list(ROLES)}

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    def prom():
        return metrics.render()

    # -------------------------------------------------------------- PA
    def _check(body: CheckIn, p: Principal, rid: str) -> dict:
        req = PARequest(body.patient_id, body.service_code, body.payer_id, Perspective(body.perspective),
                        plan_id=body.plan_id, diagnosis_codes=body.diagnosis_codes,
                        service_date=body.service_date.isoformat() if body.service_date else None,
                        context={"request_id": rid, "principal": p.name})
        sources = None
        mode = body.evidence
        if mode == "auto":
            mode = "inline" if body.bundle else "configured"
        if mode in ("inline", "both"):
            if not body.bundle:
                raise HTTPException(422, f"evidence='{body.evidence}' needs a 'bundle'")
            inline = InMemorySource()
            inline.add_bundle(body.bundle)
            sources = [inline] + (rt.engine.sources if mode == "both" else [])
        try:
            d = rt.engine.check(req, sources=sources)
        except ValueError as e:
            raise HTTPException(400, str(e))
        with metrics.lock:
            metrics.decisions[d.next_action.code.value] += 1
        out = d.to_dict()
        if body.include_text:
            out["text"] = to_text(d)
        return out

    @app.post("/v1/requires", tags=["prior-auth"])
    def requires(body: RequiresIn, p: Principal = Depends(require(PA_CHECK))):
        req = rt.engine.requires_pa(body.payer_id, body.service_code)
        pack = rt.engine.policies.lookup(body.payer_id, body.service_code)
        return {"requirement": req.value, "policy_id": pack.policy_id if pack else None,
                "policy_version": pack.version if pack else None, "policy_title": pack.title if pack else None}

    @app.post("/v1/check", tags=["prior-auth"])
    def check(body: CheckIn, request: Request, p: Principal = Depends(require(PA_CHECK))):
        return _check(body, p, request.state.request_id)

    @app.post("/v1/check/batch", tags=["prior-auth"])
    def check_batch(body: BatchIn, request: Request, p: Principal = Depends(require(PA_CHECK))):
        results = []
        for i, item in enumerate(body.requests):
            try:
                results.append({"index": i, "ok": True, "decision": _check(item, p, request.state.request_id)})
            except HTTPException as e:
                results.append({"index": i, "ok": False, "error": e.detail})
        return {"results": results}

    # -------------------------------------------------------------- policies
    def _pack_summary(pk) -> dict:
        return {"policy_id": pk.policy_id, "version": pk.version, "title": pk.title, "payer_id": pk.payer_id,
                "service_codes": pk.service_codes, "pa_required": pk.pa_required,
                "auto_approve_eligible": pk.auto_approve_eligible, "effective": pk.effective, "digest": pk.digest}

    @app.get("/v1/policies", tags=["policies"])
    def active_policies(p: Principal = Depends(require(PA_CHECK, POLICY_AUTHOR, POLICY_APPROVE))):
        seen, out = set(), []
        for pk in rt.engine.policies._index.values():
            if id(pk) not in seen:
                seen.add(id(pk))
                out.append(_pack_summary(pk))
        return {"active": sorted(out, key=lambda x: (x["payer_id"], x["policy_id"]))}

    @app.post("/v1/policies", tags=["policies"], status_code=201)
    def submit_policy(body: PolicySubmitIn, p: Principal = Depends(require(POLICY_AUTHOR))):
        store = _needs(rt.policy_store, "policy store")
        try:
            return store.submit(body.pack, p.name, body.note)
        except WorkflowError as e:
            raise HTTPException(409 if "already exists" in str(e) else 422, str(e))

    @app.get("/v1/policies/{policy_id}/versions", tags=["policies"])
    def policy_versions(policy_id: str, status: str | None = Query(default=None),
                        p: Principal = Depends(require(POLICY_AUTHOR, POLICY_APPROVE))):
        store = _needs(rt.policy_store, "policy store")
        return {"versions": store.list(status=status, policy_id=policy_id)}

    @app.get("/v1/policies/{policy_id}/versions/{version}", tags=["policies"])
    def policy_version(policy_id: str, version: str, p: Principal = Depends(require(POLICY_AUTHOR, POLICY_APPROVE))):
        store = _needs(rt.policy_store, "policy store")
        try:
            out = store.get(policy_id, version)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'"))
        out["history"] = store.history(policy_id, version)
        return out

    def _review(action: str):
        def handler(policy_id: str, version: str, body: ReviewIn | None = None,
                    p: Principal = Depends(require(POLICY_APPROVE))):
            store = _needs(rt.policy_store, "policy store")
            note = body.note if body else None
            try:
                with policy_lock:
                    result = getattr(store, action)(policy_id, version, p.name, note)
                    result["active_policies"] = rt.reload_policies()
                return result
            except KeyError as e:
                raise HTTPException(404, str(e).strip("'"))
            except WorkflowError as e:
                raise HTTPException(409, {"error": str(e), "tests": e.detail} if e.detail else str(e))
        handler.__name__ = f"{action}_policy"
        return handler

    for _action in ("approve", "reject", "retire"):
        app.post(f"/v1/policies/{{policy_id}}/versions/{{version}}/{_action}", tags=["policies"])(_review(_action))

    # -------------------------------------------------------------- audit
    @app.get("/v1/decisions", tags=["audit"])
    def decisions(limit: int = Query(50, ge=1, le=1000), payer_id: str | None = None, since: str | None = None,
                  action: str | None = None, p: Principal = Depends(require(AUDIT_READ))):
        audit = _needs(rt.audit, "audit log")
        return {"decisions": audit.list(limit, payer_id, since, action), "total": audit.count()}

    @app.get("/v1/decisions/{decision_id}", tags=["audit"])
    def decision(decision_id: str, p: Principal = Depends(require(AUDIT_READ))):
        audit = _needs(rt.audit, "audit log")
        d = audit.get(decision_id)
        if d is None:
            raise HTTPException(404, "decision not found")
        return d

    @app.get("/v1/audit/verify", tags=["audit"])
    def verify(p: Principal = Depends(require(AUDIT_READ))):
        return _needs(rt.audit, "audit log").verify()

    # -------------------------------------------------------------- CDS Hooks
    cds_payer = os.environ.get("PAX_CDS_PAYER_ID")

    @app.get("/cds-services", tags=["cds-hooks"])
    def cds_discovery():
        return {"services": [{
            "hook": "order-sign", "id": "pax-order-sign", "title": "PAx prior authorization check",
            "description": "Coverage requirements discovery (Da Vinci CRD): is PA required, and what is missing.",
            "prefetch": {
                "patient": "Patient/{{context.patientId}}",
                "conditions": "Condition?patient={{context.patientId}}",
                "observations": "Observation?patient={{context.patientId}}",
                "medications": "MedicationStatement?patient={{context.patientId}}",
                "procedures": "Procedure?patient={{context.patientId}}",
                "notes": "DocumentReference?patient={{context.patientId}}",
            }}]}

    @app.post("/cds-services/pax-order-sign", tags=["cds-hooks"])
    def cds_order_sign(hook: dict[str, Any], payer_id: str | None = Query(default=None),
                       p: Principal = Depends(require(PA_CHECK))):
        payer = payer_id or cds_payer
        if not payer:
            raise HTTPException(422, "payer_id query parameter (or PAX_CDS_PAYER_ID) is required")
        return handle_hook(rt.engine, hook, payer)

    return app


def app_from_env() -> FastAPI:
    """ASGI factory for `uvicorn pax.server.app:app_from_env --factory`."""
    return create_app()
