"""SMART on FHIR / OAuth 2.0 for the PAx service.

Resource server (always)
    PAx validates bearer JWT access tokens issued by the payer's authorization
    server (Okta, Entra ID, Ping, the FHIR platform's own, or the built-in one
    below). Signature via the issuer's JWKS, plus iss, aud, exp/nbf, an algorithm
    allow-list and key rotation (unknown `kid` triggers a JWKS refresh).
    The same path gives staff single sign-on: roles come from a claim
    (e.g. Entra `roles`, Okta `groups`) or from scopes.

Scope -> role mapping (SMART v1 and v2 syntax; `system/` and `user/` contexts)
    Claim.c | Claim.write | Claim.*                -> pa:submit   ($submit, X12 278)
    Claim.r/s | ClaimResponse.r/s | *.read          -> pa:inquire  ($inquire)
    Questionnaire.r/s | QuestionnaireResponse.r/s  -> pa:check    (DTR, CRD, checks)
    A PAx role name used directly as a scope (e.g. `um:decide`) grants that role.
    `patient/` scopes grant nothing: these are payer-to-provider system APIs.

Built-in authorization server (optional, for pilots and conformance testing)
    SMART Backend Services: client_credentials with a private_key_jwt client
    assertion (RS384 / ES384), registered client public keys (JWKS inline or
    by URL), allowed scopes per client, jti replay protection, 5-minute tokens.
    Production deployments normally point PAx at the payer's own server instead.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from .auth import PA_CHECK, PA_INQUIRE, PA_SUBMIT, ROLES, Principal

TOKEN_ALGS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512")
ASSERTION_ALGS = ("RS384", "ES384")  # what SMART Backend Services clients sign with
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
TOKEN_TTL_S = 300
LEEWAY_S = 60


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401, oauth_error: str = "invalid_token"):
        super().__init__(message)
        self.status, self.oauth_error = status, oauth_error


# ===================================================================== scopes
def scopes_to_roles(scopes: list[str]) -> set[str]:
    roles: set[str] = set()
    for sc in scopes:
        if sc in ROLES:
            roles.add(sc)
            continue
        ctx, _, rest = sc.partition("/")
        if ctx not in ("system", "user") or "." not in rest:
            continue
        resource, _, perms = rest.partition(".")
        perms = perms.split("?")[0]  # v2 allows ?param=value constraints
        if perms in ("*", "write", "read"):
            can_create = perms in ("*", "write")
            can_read = perms in ("*", "read")
        else:  # SMART v2 cruds
            can_create = "c" in perms
            can_read = "r" in perms or "s" in perms
        if resource in ("Claim", "*") and can_create:
            roles.add(PA_SUBMIT)
        if resource in ("Claim", "ClaimResponse", "*") and can_read:
            roles.add(PA_INQUIRE)
        if resource in ("Questionnaire", "QuestionnaireResponse", "*") and can_read:
            roles.add(PA_CHECK)
    return roles


def _scope_list(claims: dict[str, Any]) -> list[str]:
    raw = claims.get("scope", claims.get("scp", ""))
    return raw.split() if isinstance(raw, str) else [str(s) for s in raw or []]


# ===================================================================== keys
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def public_jwk(key) -> dict[str, Any]:
    """Public JWK (with RFC 7638 thumbprint as kid) for an EC or RSA key."""
    pub = key.public_key() if hasattr(key, "private_bytes") else key
    jwk = (ECAlgorithm if isinstance(pub, ec.EllipticCurvePublicKey) else RSAAlgorithm).to_jwk(pub, as_dict=True)
    required = {k: jwk[k] for k in (("crv", "kty", "x", "y") if jwk["kty"] == "EC" else ("e", "kty", "n"))}
    jwk["kid"] = _b64(hashlib.sha256(json.dumps(required, separators=(",", ":"), sort_keys=True).encode()).digest())
    jwk["use"] = "sig"
    return jwk


def _alg_for(key) -> str:
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return {256: "ES256", 384: "ES384", 521: "ES512"}[key.curve.key_size]
    return "RS256"


def load_private_key(path: str | Path):
    from cryptography.hazmat.primitives import serialization
    return serialization.load_pem_private_key(Path(path).read_bytes(), password=None)


def generate_private_key(kind: str = "ec384"):
    from cryptography.hazmat.primitives.asymmetric import rsa
    if kind == "rsa":
        return rsa.generate_private_key(public_exponent=65537, key_size=3072)
    return ec.generate_private_key(ec.SECP384R1() if kind == "ec384" else ec.SECP256R1())


def private_pem(key) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


# ===================================================================== JWKS cache
class JwksCache:
    """Fetches and caches a JWKS. Unknown kids trigger at most one refresh per 30 s."""

    def __init__(self, url: str | None = None, keys: dict[str, Any] | None = None, ttl_s: int = 300):
        self.url, self.ttl_s = url, ttl_s
        self._static = keys
        self._keys: dict[str, Any] = {}
        self._fetched = 0.0
        self._lock = threading.Lock()

    def _load(self, jwks: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for k in jwks.get("keys", []):
            try:
                out[k.get("kid") or "_default"] = jwt.PyJWK(k)
            except Exception:
                continue  # skip keys we cannot use (e.g. encryption keys)
        return out

    def _fetch(self) -> None:
        if self._static is not None:
            self._keys = self._load(self._static)
        else:
            req = urllib.request.Request(self.url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                self._keys = self._load(json.load(resp))
        self._fetched = time.time()

    def get(self, kid: str | None):
        with self._lock:
            stale = time.time() - self._fetched > self.ttl_s
            if not self._keys or stale or (kid and kid not in self._keys and time.time() - self._fetched > 30):
                try:
                    self._fetch()
                except Exception as e:
                    if not self._keys:
                        raise AuthError(f"cannot load signing keys: {e}", 503, "temporarily_unavailable")
            if kid:
                return self._keys.get(kid)
            return next(iter(self._keys.values()), None) if len(self._keys) == 1 else None


# ===================================================================== resource server
@dataclass
class Issuer:
    issuer: str
    jwks: JwksCache
    audience: str | None = None
    roles_claim: str | None = None   # e.g. "roles" (Entra), "groups" (Okta)
    name_claim: str | None = None    # e.g. "preferred_username"


class TokenValidator:
    def __init__(self, issuers: list[Issuer], default_audience: str | None):
        self.issuers = {i.issuer: i for i in issuers}
        self.default_audience = default_audience

    def validate(self, token: str) -> tuple[Principal, list[str]]:
        try:
            header = jwt.get_unverified_header(token)
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise AuthError("malformed access token")
        alg = header.get("alg")
        if alg not in TOKEN_ALGS:
            raise AuthError(f"token algorithm {alg!r} not allowed")
        iss = self.issuers.get(unverified.get("iss"))
        if iss is None:
            raise AuthError("token issuer is not trusted")
        key = iss.jwks.get(header.get("kid"))
        if key is None:
            raise AuthError("token signing key not found in issuer JWKS")
        audience = iss.audience or self.default_audience
        try:
            claims = jwt.decode(token, key.key, algorithms=[alg], issuer=iss.issuer, audience=audience,
                                leeway=LEEWAY_S, options={"require": ["exp", "iss"], "verify_aud": bool(audience)})
        except jwt.ExpiredSignatureError:
            raise AuthError("access token expired")
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid access token: {e}")
        scopes = _scope_list(claims)
        roles = scopes_to_roles(scopes)
        if iss.roles_claim:
            raw = claims.get(iss.roles_claim) or []
            roles |= {r for r in ([raw] if isinstance(raw, str) else raw) if r in ROLES}
        name = next((str(claims[c]) for c in (iss.name_claim, "preferred_username", "email", "client_id", "azp",
                                               "sub") if c and claims.get(c)), "unknown")
        return Principal(name, frozenset(roles)), scopes


# ===================================================================== built-in authorization server
@dataclass
class Client:
    client_id: str
    scopes: list[str]
    jwks: JwksCache


class BackendServicesServer:
    """Minimal SMART Backend Services token endpoint (client_credentials + private_key_jwt)."""

    def __init__(self, issuer: str, token_url: str, audience: str, signing_key, clients: list[Client]):
        self.issuer, self.token_url, self.audience = issuer, token_url, audience
        self.signing_key = signing_key
        self.alg = _alg_for(signing_key)
        self.jwk = public_jwk(signing_key)
        self.clients = {c.client_id: c for c in clients}
        self._seen_jti: dict[str, float] = {}
        self._lock = threading.Lock()

    @classmethod
    def load_clients(cls, path: str | Path) -> list[Client]:
        data = json.loads(Path(path).read_text())
        out = []
        for c in data.get("clients", []):
            cache = JwksCache(url=c["jwks_uri"]) if c.get("jwks_uri") else JwksCache(keys=c.get("jwks") or {"keys": []})
            out.append(Client(c["client_id"], list(c.get("scopes", [])), cache))
        return out

    def jwks(self) -> dict[str, Any]:
        return {"keys": [self.jwk]}

    def local_jwks_cache(self) -> JwksCache:
        return JwksCache(keys=self.jwks())

    def _replay(self, jti: str, exp: float) -> bool:
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._seen_jti.items() if v < now]:
                del self._seen_jti[k]
            if jti in self._seen_jti:
                return True
            self._seen_jti[jti] = exp + LEEWAY_S
            return False

    def token(self, form: dict[str, str]) -> dict[str, Any]:
        if form.get("grant_type") != "client_credentials":
            raise AuthError("only client_credentials is supported", 400, "unsupported_grant_type")
        if form.get("client_assertion_type") != ASSERTION_TYPE or not form.get("client_assertion"):
            raise AuthError("client_assertion (private_key_jwt) is required", 400, "invalid_request")
        assertion = form["client_assertion"]
        try:
            header = jwt.get_unverified_header(assertion)
            unverified = jwt.decode(assertion, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise AuthError("malformed client assertion", 401, "invalid_client")
        client = self.clients.get(unverified.get("iss"))
        if client is None or unverified.get("sub") != client.client_id:
            raise AuthError("unknown client or iss != sub", 401, "invalid_client")
        if header.get("alg") not in ASSERTION_ALGS:
            raise AuthError(f"client assertion must be signed with {' or '.join(ASSERTION_ALGS)}", 401,
                            "invalid_client")
        key = client.jwks.get(header.get("kid"))
        if key is None:
            raise AuthError("client key not found (kid)", 401, "invalid_client")
        try:
            claims = jwt.decode(assertion, key.key, algorithms=[header["alg"]], audience=self.token_url,
                                leeway=LEEWAY_S, options={"require": ["exp", "jti", "iss", "sub", "aud"]})
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid client assertion: {e}", 401, "invalid_client")
        if claims["exp"] > time.time() + TOKEN_TTL_S + LEEWAY_S:
            raise AuthError("client assertion exp must be at most 5 minutes ahead", 401, "invalid_client")
        if self._replay(str(claims["jti"]), float(claims["exp"])):
            raise AuthError("client assertion jti already used", 401, "invalid_client")
        requested = (form.get("scope") or "").split()
        granted = [s for s in requested if s in client.scopes] if requested else list(client.scopes)
        if not granted:
            raise AuthError("none of the requested scopes are allowed for this client", 400, "invalid_scope")
        now = int(time.time())
        access = jwt.encode({"iss": self.issuer, "sub": client.client_id, "aud": self.audience,
                             "client_id": client.client_id, "scope": " ".join(granted), "iat": now,
                             "exp": now + TOKEN_TTL_S, "jti": uuid.uuid4().hex},
                            self.signing_key, algorithm=self.alg, headers={"kid": self.jwk["kid"]})
        return {"access_token": access, "token_type": "bearer", "expires_in": TOKEN_TTL_S,
                "scope": " ".join(granted)}


def client_assertion(client_id: str, private_key, token_url: str, kid: str | None = None) -> str:
    """For clients and tests: a SMART Backend Services client assertion."""
    alg = "ES384" if isinstance(private_key, ec.EllipticCurvePrivateKey) else "RS384"
    kid = kid or public_jwk(private_key)["kid"]
    now = int(time.time())
    return jwt.encode({"iss": client_id, "sub": client_id, "aud": token_url, "exp": now + 240,
                       "jti": uuid.uuid4().hex}, private_key, algorithm=alg, headers={"kid": kid, "typ": "JWT"})


# ===================================================================== configuration
@dataclass
class SmartSettings:
    """From environment:

    PAX_PUBLIC_BASE_URL        externally visible base URL, e.g. https://pax.payer.example
    PAX_OAUTH_AUDIENCE         expected `aud` (default: <base>/fhir)
    PAX_OAUTH_ISSUER           trusted external issuer
    PAX_OAUTH_JWKS_URL         its JWKS URL
    PAX_OAUTH_ROLES_CLAIM      claim carrying PAx role names (staff SSO), e.g. roles / groups
    PAX_OAUTH_NAME_CLAIM       claim used as the identity in audit logs
    PAX_SMART_AUTHORIZE_URL    advertised authorization endpoint (user-facing apps)
    PAX_SMART_TOKEN_URL        advertised token endpoint (default: built-in when enabled)
    PAX_SMART_BUILTIN          "1" enables the built-in Backend Services token endpoint
    PAX_SMART_SIGNING_KEY      PEM private key for built-in tokens (generated per process if unset)
    PAX_SMART_CLIENTS          JSON file of registered clients (client_id, jwks|jwks_uri, scopes)
    PAX_CORS_ORIGINS           comma-separated origins allowed for browser-based SMART apps
    """
    base_url: str = "http://127.0.0.1:8080"
    audience: str | None = None
    issuer: str | None = None
    jwks_url: str | None = None
    roles_claim: str | None = None
    name_claim: str | None = None
    authorize_url: str | None = None
    token_url: str | None = None
    builtin: bool = False
    signing_key: str | None = None
    clients_file: str | None = None
    cors_origins: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "SmartSettings":
        e = os.environ.get
        base = (e("PAX_PUBLIC_BASE_URL") or "http://127.0.0.1:8080").rstrip("/")
        return cls(base_url=base, audience=e("PAX_OAUTH_AUDIENCE") or f"{base}/fhir", issuer=e("PAX_OAUTH_ISSUER"),
                   jwks_url=e("PAX_OAUTH_JWKS_URL"), roles_claim=e("PAX_OAUTH_ROLES_CLAIM"),
                   name_claim=e("PAX_OAUTH_NAME_CLAIM"), authorize_url=e("PAX_SMART_AUTHORIZE_URL"),
                   token_url=e("PAX_SMART_TOKEN_URL"),
                   builtin=(e("PAX_SMART_BUILTIN") or "").lower() in {"1", "true", "yes"},
                   signing_key=e("PAX_SMART_SIGNING_KEY"), clients_file=e("PAX_SMART_CLIENTS"),
                   cors_origins=[o.strip() for o in (e("PAX_CORS_ORIGINS") or "").split(",") if o.strip()])

    @property
    def enabled(self) -> bool:
        return bool(self.issuer or self.builtin)


@dataclass
class SmartRuntime:
    settings: SmartSettings
    validator: TokenValidator | None
    server: BackendServicesServer | None

    @property
    def token_url(self) -> str | None:
        return self.settings.token_url or (self.server.token_url if self.server else None)

    def smart_configuration(self) -> dict[str, Any]:
        s = self.settings
        conf: dict[str, Any] = {
            "issuer": s.issuer or (self.server.issuer if self.server else None),
            "jwks_uri": s.jwks_url or (f"{s.base_url}/oauth/jwks" if self.server else None),
            "token_endpoint": self.token_url,
            "grant_types_supported": ["client_credentials"] + (["authorization_code"] if s.authorize_url else []),
            "token_endpoint_auth_methods_supported": ["private_key_jwt"],
            "token_endpoint_auth_signing_alg_values_supported": list(ASSERTION_ALGS),
            "scopes_supported": ["system/Claim.c", "system/Claim.r", "system/ClaimResponse.r",
                                 "system/Questionnaire.r", "user/Claim.c", "user/Claim.r",
                                 "user/Questionnaire.r"] + list(ROLES),
            "capabilities": ["client-confidential-asymmetric", "permission-v1", "permission-v2"]
            + (["launch-ehr", "context-ehr-patient"] if s.authorize_url else []),
        }
        if s.authorize_url:
            conf["authorization_endpoint"] = s.authorize_url
            conf["code_challenge_methods_supported"] = ["S256"]
        return {k: v for k, v in conf.items() if v is not None}


def build_smart(settings: SmartSettings | None = None) -> SmartRuntime:
    s = settings or SmartSettings.from_env()
    if not s.enabled:
        return SmartRuntime(s, None, None)
    issuers, server = [], None
    if s.builtin:
        key = load_private_key(s.signing_key) if s.signing_key else generate_private_key("ec256")
        clients = BackendServicesServer.load_clients(s.clients_file) if s.clients_file else []
        server = BackendServicesServer(issuer=s.base_url, token_url=f"{s.base_url}/oauth/token",
                                       audience=s.audience or f"{s.base_url}/fhir", signing_key=key, clients=clients)
        issuers.append(Issuer(server.issuer, server.local_jwks_cache()))
    if s.issuer:
        if not s.jwks_url:
            raise RuntimeError("PAX_OAUTH_ISSUER needs PAX_OAUTH_JWKS_URL")
        issuers.append(Issuer(s.issuer, JwksCache(url=s.jwks_url), s.audience, s.roles_claim, s.name_claim))
    return SmartRuntime(s, TokenValidator(issuers, s.audience), server)
