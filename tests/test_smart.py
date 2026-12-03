"""SMART on FHIR / OAuth 2.0: scope mapping, built-in Backend Services, external issuers, server wiring."""
import contextlib
import io
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path

try:
    import jwt
    from fastapi.testclient import TestClient

    from pax.server import smart as S
    HAVE = True
except ImportError:  # pragma: no cover
    HAVE = False

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"
TOKEN_URL = "https://pax.test/oauth/token"


@unittest.skipUnless(HAVE, 'pip install -e ".[test]" to run SMART tests')
class ScopeTests(unittest.TestCase):
    def test_mapping(self):
        m = S.scopes_to_roles
        self.assertEqual(m(["system/Claim.c"]), {"pa:submit"})
        self.assertEqual(m(["system/Claim.write"]), {"pa:submit"})
        self.assertEqual(m(["system/Claim.rs", "system/ClaimResponse.r"]), {"pa:inquire"})
        self.assertEqual(m(["user/Questionnaire.read"]), {"pa:check"})
        self.assertEqual(m(["system/*.cruds"]), {"pa:submit", "pa:inquire", "pa:check"})
        self.assertEqual(m(["system/Claim.c?status=active"]), {"pa:submit"})
        self.assertEqual(m(["patient/Claim.c", "patient/*.read", "openid", "fhirUser"]), set())
        self.assertEqual(m(["um:decide", "bogus:role"]), {"um:decide"})


def _client_setup(scopes, kind="ec384"):
    key = S.generate_private_key(kind)
    jwk = S.public_jwk(key)
    client = S.Client("ehr-1", scopes, S.JwksCache(keys={"keys": [jwk]}))
    server = S.BackendServicesServer("https://pax.test", TOKEN_URL, "https://pax.test/fhir",
                                     S.generate_private_key("ec256"), [client])
    return key, server


def _assertion(key, **over):
    now = int(time.time())
    claims = {"iss": "ehr-1", "sub": "ehr-1", "aud": TOKEN_URL, "exp": now + 240, "jti": uuid.uuid4().hex}
    claims.update(over.pop("claims", {}))
    alg = over.pop("alg", "ES384")
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": S.public_jwk(key)["kid"]})


def _form(assertion, scope="system/Claim.c system/Claim.r"):
    return {"grant_type": "client_credentials", "client_assertion_type": S.ASSERTION_TYPE,
            "client_assertion": assertion, "scope": scope}


@unittest.skipUnless(HAVE, 'pip install -e ".[test]" to run SMART tests')
class BackendServicesTests(unittest.TestCase):
    def setUp(self):
        self.key, self.server = _client_setup(["system/Claim.c", "system/Claim.r"])
        self.validator = S.TokenValidator([S.Issuer(self.server.issuer, self.server.local_jwks_cache())],
                                          "https://pax.test/fhir")

    def test_token_issued_and_validates(self):
        out = self.server.token(_form(S.client_assertion("ehr-1", self.key, TOKEN_URL)))
        self.assertEqual((out["token_type"], out["expires_in"]), ("bearer", 300))
        principal, scopes = self.validator.validate(out["access_token"])
        self.assertEqual(principal.name, "ehr-1")
        self.assertEqual(set(principal.roles), {"pa:submit", "pa:inquire"})

    def test_scope_narrowing_and_refusal(self):
        out = self.server.token(_form(_assertion(self.key), "system/Claim.r system/*.cruds"))
        self.assertEqual(out["scope"], "system/Claim.r")
        with self.assertRaises(S.AuthError) as e:
            self.server.token(_form(_assertion(self.key), "system/*.cruds"))
        self.assertEqual(e.exception.oauth_error, "invalid_scope")

    def test_assertion_attacks_rejected(self):
        cases = {
            "replayed jti": None,
            "wrong audience": _assertion(self.key, claims={"aud": "https://evil/token"}),
            "expired": _assertion(self.key, claims={"exp": int(time.time()) - 600}),
            "exp too far ahead": _assertion(self.key, claims={"exp": int(time.time()) + 3600}),
            "iss != sub": _assertion(self.key, claims={"sub": "other"}),
            "unknown client": _assertion(self.key, claims={"iss": "nobody", "sub": "nobody"}),
            "weak alg": jwt.encode({"iss": "ehr-1", "sub": "ehr-1", "aud": TOKEN_URL, "exp": int(time.time()) + 60,
                                    "jti": "x"}, "secret", algorithm="HS256"),
            "forged signature": _assertion(S.generate_private_key("ec384")),
        }
        first = _assertion(self.key)
        self.server.token(_form(first))
        cases["replayed jti"] = first
        for name, assertion in cases.items():
            with self.subTest(name), self.assertRaises(S.AuthError) as e:
                self.server.token(_form(assertion))
            self.assertEqual(e.exception.oauth_error, "invalid_client", name)
        with self.assertRaises(S.AuthError) as e:
            self.server.token({"grant_type": "password"})
        self.assertEqual(e.exception.oauth_error, "unsupported_grant_type")

    def test_rsa_client(self):
        key, server = _client_setup(["system/Claim.c"], "rsa")
        self.assertIn("access_token", server.token(_form(S.client_assertion("ehr-1", key, TOKEN_URL), "")))


@unittest.skipUnless(HAVE, 'pip install -e ".[test]" to run SMART tests')
class ExternalIssuerTests(unittest.TestCase):
    """A payer IdP (e.g. Entra / Okta) issuing tokens; roles from a claim for staff SSO."""

    def setUp(self):
        self.idp_key = S.generate_private_key("rsa")
        self.jwks = {"keys": [S.public_jwk(self.idp_key)]}
        self.cache = S.JwksCache(keys=self.jwks)
        self.validator = S.TokenValidator([S.Issuer("https://login.payer.example", self.cache,
                                                    roles_claim="roles", name_claim="preferred_username")],
                                          "api://pax")

    def token(self, key=None, alg="RS256", **claims):
        now = int(time.time())
        body = {"iss": "https://login.payer.example", "aud": "api://pax", "sub": "u-1", "exp": now + 600,
                "preferred_username": "dr.lee@payer.example", "roles": ["um:decide", "Payer.Admin"]}
        body.update(claims)
        k = key or self.idp_key
        return jwt.encode(body, k, algorithm=alg, headers={"kid": S.public_jwk(k)["kid"]})

    def test_staff_sso_roles_from_claim(self):
        p, _ = self.validator.validate(self.token())
        self.assertEqual((p.name, set(p.roles)), ("dr.lee@payer.example", {"um:decide"}))

    def test_rejections(self):
        bad = {
            "wrong audience": self.token(aud="api://other"),
            "expired": self.token(exp=int(time.time()) - 3600),
            "untrusted issuer": self.token(iss="https://evil.example"),
            "unknown key": self.token(key=S.generate_private_key("rsa")),
            "alg none": jwt.encode({"iss": "https://login.payer.example", "aud": "api://pax",
                                    "exp": int(time.time()) + 60}, None, algorithm="none"),
            "garbage": "a.b.c",
        }
        for name, tok in bad.items():
            with self.subTest(name), self.assertRaises(S.AuthError):
                self.validator.validate(tok)

    def test_key_rotation_refreshes_jwks(self):
        new_key = S.generate_private_key("rsa")
        self.cache.get(None)  # initial load
        self.cache._static = {"keys": self.jwks["keys"] + [S.public_jwk(new_key)]}  # IdP rotates
        self.cache._fetched -= 31  # past the refresh rate limit
        p, _ = self.validator.validate(self.token(key=new_key))
        self.assertEqual(p.name, "dr.lee@payer.example")


@unittest.skipUnless(HAVE, 'pip install -e ".[test]" to run SMART tests')
class SmartServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pax.config import Settings, build_runtime
        from pax.server import create_app
        from pax.server.auth import KeyStore
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.client_key = S.generate_private_key("ec384")
        (d / "clients.json").write_text(json.dumps({"clients": [
            {"client_id": "ehr-1", "jwks": {"keys": [S.public_jwk(cls.client_key)]},
             "scopes": ["system/Claim.c", "system/Claim.r", "system/Questionnaire.r"]}]}))
        settings = S.SmartSettings(base_url="https://pax.test", audience="https://pax.test/fhir", builtin=True,
                                   clients_file=str(d / "clients.json"))
        cls.smart = S.build_smart(settings)
        cls.rt = build_runtime(Settings(policies=str(EX / "policies"), data=str(EX / "fhir"), db=str(d / "pax.db")))
        cls.c = TestClient(create_app(cls.rt, KeyStore([]), dev=False, smart=cls.smart))

    @classmethod
    def tearDownClass(cls):
        for s in (cls.rt.audit, cls.rt.policy_store, cls.rt.cases):
            s.close()
        cls.tmp.cleanup()

    def get_token(self, scope):
        r = self.c.post("/oauth/token", data={"grant_type": "client_credentials",
                                              "client_assertion_type": S.ASSERTION_TYPE, "scope": scope,
                                              "client_assertion": S.client_assertion(
                                                  "ehr-1", self.client_key, "https://pax.test/oauth/token")})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["cache-control"], "no-store")
        return r.json()["access_token"]

    def test_discovery(self):
        conf = self.c.get("/.well-known/smart-configuration").json()
        self.assertEqual(conf["token_endpoint"], "https://pax.test/oauth/token")
        self.assertIn("private_key_jwt", conf["token_endpoint_auth_methods_supported"])
        self.assertEqual(self.c.get("/fhir/.well-known/smart-configuration").json(), conf)
        cap = self.c.get("/fhir/metadata").json()
        self.assertEqual((cap["resourceType"], cap["fhirVersion"]), ("CapabilityStatement", "4.0.1"))
        sec = cap["rest"][0]["security"]
        self.assertEqual(sec["service"][0]["coding"][0]["code"], "SMART-on-FHIR")
        self.assertNotIn("extension", sec)  # oauth-uris needs authorize too; backend-only uses .well-known
        jwks = self.c.get("/oauth/jwks").json()
        self.assertEqual(jwks["keys"][0]["kty"], "EC")
        self.assertNotIn("d", jwks["keys"][0])  # never the private part

    def test_full_backend_services_flow(self):
        tok = self.get_token("system/Claim.c system/Claim.r")
        bundle = (EX / "pas/submit-12345-initial.json").read_text()
        h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/fhir+json"}
        r = self.c.post("/fhir/Claim/$submit", content=bundle, headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.c.post("/fhir/Claim/$inquire", content=bundle, headers=h).status_code, 200)

    def test_scope_enforcement(self):
        read_only = {"Authorization": f"Bearer {self.get_token('system/Claim.r')}",
                     "Content-Type": "application/fhir+json"}
        bundle = (EX / "pas/submit-12345-initial.json").read_text()
        r = self.c.post("/fhir/Claim/$submit", content=bundle, headers=read_only)
        self.assertEqual(r.status_code, 403)
        self.assertIn('error="insufficient_scope"', r.headers["www-authenticate"])
        r = self.c.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"}, headers=read_only)
        self.assertEqual(r.status_code, 403)
        dtr = {"Authorization": f"Bearer {self.get_token('system/Questionnaire.r')}"}
        self.assertEqual(self.c.post("/v1/requires", json={"payer_id": "ACME", "service_code": "70553"},
                                     headers=dtr).status_code, 200)

    def test_bad_tokens_and_token_endpoint_errors(self):
        r = self.c.post("/v1/requires", json={"payer_id": "A", "service_code": "1"},
                        headers={"Authorization": "Bearer a.b.c"})
        self.assertEqual(r.status_code, 401)
        self.assertIn('error="invalid_token"', r.headers["www-authenticate"])
        self.assertEqual(self.c.post("/v1/requires", json={}).status_code, 401)
        r = self.c.post("/oauth/token", data={"grant_type": "client_credentials"})
        self.assertEqual(r.json()["error"], "invalid_request")
        r = self.c.post("/oauth/token", json={"grant_type": "client_credentials"})
        self.assertEqual(r.status_code, 400)

    def test_refuses_to_start_without_any_auth(self):
        from pax.server import create_app
        from pax.server.auth import KeyStore
        with self.assertRaises(RuntimeError):
            create_app(self.rt, KeyStore([]), dev=False, smart=S.build_smart(S.SmartSettings()))


@unittest.skipUnless(HAVE, 'pip install -e ".[test]" to run SMART tests')
class SmartCliTests(unittest.TestCase):
    def test_keygen_and_register(self):
        from pax.cli import main
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["smart", "keygen", "--out", f"{d}/c.pem", "--jwks-out", f"{d}/c.jwks"]), 0)
            self.assertEqual(oct(Path(f"{d}/c.pem").stat().st_mode & 0o777), "0o600")
            self.assertEqual(main(["smart", "register", "--clients", f"{d}/clients.json", "--client-id", "x",
                                   "--jwks-file", f"{d}/c.jwks", "--scopes", "system/Claim.c"]), 0)
            reg = json.loads(Path(f"{d}/clients.json").read_text())["clients"][0]
            self.assertEqual((reg["client_id"], reg["scopes"]), ("x", ["system/Claim.c"]))
            self.assertNotIn("d", reg["jwks"]["keys"][0])


if __name__ == "__main__":
    unittest.main()
