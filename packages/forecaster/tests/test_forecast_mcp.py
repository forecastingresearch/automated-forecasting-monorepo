"""Comprehensive unit & end-to-end tests for /v1/usage, OAuth 2.1 + Cloudflare Access OIDC, and Remote MCP."""
from __future__ import annotations

import csv
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse

from fri_forecaster import eci
from fri_forecaster.service import (
    AccessJWTVerifier,
    CallerRegistry,
    JWKSProvider,
    JobStore,
    MCPOAuthConfig,
    MCPOAuthService,
    validate_redirect_uri,
)
from fri_forecaster.service.auth import b64url_encode
from fri_forecaster.service.client import ForecastClient
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer


class _RSATestKey:
    def __init__(self, tmpdir: Path, kid: str = "test-kid-1"):
        self.kid = kid
        self.priv_pem = tmpdir / f"{kid}.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(self.priv_pem)],
            check=True,
            capture_output=True,
        )
        mod_out = subprocess.check_output(
            ["openssl", "rsa", "-in", str(self.priv_pem), "-modulus", "-noout"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        n_bytes = bytes.fromhex(mod_out.split("=", 1)[1].strip())
        e_bytes = (65537).to_bytes(3, "big")
        self.jwk = {
            "kty": "RSA",
            "alg": "RS256",
            "use": "sig",
            "kid": kid,
            "n": b64url_encode(n_bytes),
            "e": b64url_encode(e_bytes),
        }

    def sign_jwt(self, payload: dict) -> str:
        header = {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        h_b64 = b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        p_b64 = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        sig = subprocess.check_output(
            ["openssl", "dgst", "-sha256", "-sign", str(self.priv_pem)],
            input=signing_input,
            stderr=subprocess.DEVNULL,
        )
        return f"{h_b64}.{p_b64}.{b64url_encode(sig)}"


def _write_published_eci_snapshot(eci_dir: Path, day: str = "2026-12-07") -> Path:
    rows = [
        ("Claude Opus 5.5", 168.0, "Anthropic"),
        ("Claude Sonnet 5.5", 166.5, "Anthropic"),
        ("GPT-6 Astra", 166.0, "OpenAI"),
        ("Gemini 3.1 Pro", 162.0, "Google DeepMind"),
        ("Grok 4.20", 158.0, "xAI"),
    ]
    p = eci_dir / f"{eci.SNAPSHOT_PREFIX}{day}.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Model", "eci", "eci_ci_low", "eci_ci_high", "date", "Organization", "Country (of organization)"])
        for model_name, score, org in rows:
            w.writerow([model_name, score, score - 2, score + 2, day, org, "United States of America"])
    return p


def _sample_questions_spec(*, idempotency_key: str | None = "batch-1") -> dict:
    spec = {
        "schema_version": "1",
        "project": "policy-pareto",
        "title": "Bio-policy test batch",
        "mode": "questions",
        "questions": [
            {
                "id": "q_bin",
                "question": "Will policy X pass before 2028?",
                "resolution_criteria": "Official statutory enactment.",
                "background": "Bill introduced in Q4.",
                "answer_type": "binary",
                "horizons": ["2028-12-31"],
            }
        ],
        "ensemble": {"rule": "rule_b", "require_all_keys": False},
        "research": {"backend": "exa", "min_research": 0},
        "execution": {"batch_mode": "batched"},
    }
    if idempotency_key:
        spec["idempotency_key"] = idempotency_key
    return spec


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    host: str,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers = {"Host": host}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


class ForecastMCPTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.eci_dir = self.tmp / "eci"
        self.eci_dir.mkdir()
        _write_published_eci_snapshot(self.eci_dir)

        self.jobs_dir = self.tmp / "jobs"
        self.db_path = self.jobs_dir / "queue.db"
        self.store = JobStore(self.db_path)

        self.env_file = self.tmp / "env"
        self.env_file.write_text(
            "ANTHROPIC_API_KEY=sk-ant-test\n"
            "OPENAI_API_KEY=sk-oai-test\n"
            "GEMINI_API_KEY=gem-test\n"
            "XAI_API_KEY=xai-test\n"
            "EXA_API_KEY=exa-test\n",
            encoding="utf-8",
        )

        self.access_key = _RSATestKey(self.tmp, kid="access-kid-1")
        self.oidc_key = _RSATestKey(self.tmp, kid="oidc-kid-1")

        self.now_val = [1_800_000_000.0]
        self.now_fn = lambda: self.now_val[0]

        self.callers_path = self.tmp / "callers.json"
        self._write_callers({
            "callers": {
                "cos-main-token.access": {
                    "name": "cos-main",
                    "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                    "max_concurrent_jobs": 2,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 500.0,
                },
                "*@forecastingresearch.org": {
                    "name": "fri-staff",
                    "scopes": ["submit", "read_own", "cancel_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                },
                "nick@forecastingresearch.org": {
                    "name": "nick",
                    "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                    "max_concurrent_jobs": 2,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                },
            }
        })
        self.callers = CallerRegistry(self.callers_path)

        self.access_team = "fri-test.cloudflareaccess.com"
        self.access_aud = "test-access-aud"
        self.access_verifier = AccessJWTVerifier(
            self.access_team,
            self.access_aud,
            jwks_provider=JWKSProvider(self.access_team, fetcher=lambda _u: {"keys": [self.access_key.jwk]}),
            now_fn=self.now_fn,
        )

        self.oidc_client_id = "cf-oidc-client-123"
        self.oidc_client_secret = "cf-oidc-secret-xyz"
        self.oidc_issuer = f"https://{self.access_team}/cdn-cgi/access/sso/oidc/{self.oidc_client_id}"
        self.oidc_config = MCPOAuthConfig(
            public_url="https://mcp.fri-edge.org",
            oidc_issuer=self.oidc_issuer,
            oidc_auth_url=f"{self.oidc_issuer}/authorization",
            oidc_token_url=f"{self.oidc_issuer}/token",
            oidc_jwks_url=f"{self.oidc_issuer}/jwks",
            oidc_client_id=self.oidc_client_id,
            oidc_client_secret=self.oidc_client_secret,
            signing_secret="test-signing-secret-32-bytes-minimum-value",
        )
        self.next_oidc_claims: dict[str, object] = {}

        def _fake_oidc_exchange(token_url, *, code, redirect_uri, client_id, client_secret):
            assert token_url == self.oidc_config.oidc_token_url
            assert client_id == self.oidc_client_id
            assert client_secret == self.oidc_client_secret
            assert redirect_uri == "https://mcp.fri-edge.org/oauth/callback"
            claims = {
                "iss": self.oidc_issuer,
                "aud": self.oidc_client_id,
                "exp": self.now_val[0] + 3600,
                "nbf": self.now_val[0] - 10,
                "sub": "user-sub-1",
                "email": "otto@forecastingresearch.org",
                "email_verified": True,
            }
            claims.update(self.next_oidc_claims)
            return {"id_token": self.oidc_key.sign_jwt(claims), "access_token": "cf-at"}

        self.oidc_verifier = AccessJWTVerifier(
            team_domain="",
            expected_aud=self.oidc_client_id,
            expected_iss=self.oidc_issuer,
            jwks_provider=JWKSProvider("", jwks_url=self.oidc_config.oidc_jwks_url, fetcher=lambda _u: {"keys": [self.oidc_key.jwk]}),
            now_fn=self.now_fn,
        )

        self.mcp_oauth = MCPOAuthService(
            db_path=self.db_path,
            config=self.oidc_config,
            callers=self.callers,
            oidc_verifier=self.oidc_verifier,
            oidc_exchange_fn=_fake_oidc_exchange,
            now_fn=self.now_fn,
        )

        self.app = ForecastApp(
            store=self.store,
            jobs_dir=self.jobs_dir,
            callers=self.callers,
            verifier=self.access_verifier,
            eci_dir=self.eci_dir,
            env_file=self.env_file,
            mcp_oauth=self.mcp_oauth,
        )
        self.server = ForecastHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self._tmp.cleanup()

    def _write_callers(self, obj: dict) -> None:
        self.callers_path.write_text(json.dumps(obj), encoding="utf-8")
        # Force mtime bump so CallerRegistry reloads immediately on fast filesystems.
        st = self.callers_path.stat()
        new_mtime = st.st_mtime + 2.0
        import os
        os.utime(self.callers_path, (new_mtime, new_mtime))

    def _access_jwt(self, *, common_name: str | None = "cos-main-token.access", email: str | None = None) -> str:
        payload: dict[str, object] = {
            "iss": f"https://{self.access_team}",
            "aud": [self.access_aud],
            "exp": self.now_val[0] + 3600,
            "nbf": self.now_val[0] - 5,
        }
        if email:
            payload["email"] = email
        elif common_name:
            payload["common_name"] = common_name
        return self.access_key.sign_jwt(payload)

    def _oauth_login_flow(
        self,
        *,
        email: str = "otto@forecastingresearch.org",
        redirect_uri: str = "https://claude.ai/api/mcp/auth_callback",
        client_name: str = "Claude Desktop",
        auth_method: str = "none",
    ) -> dict:
        # 1. Dynamic client registration
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/register",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/json"},
            body=json.dumps({
                "client_name": client_name,
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": auth_method,
            }).encode("utf-8"),
        )
        self.assertEqual(code, 201, raw.decode())
        reg = json.loads(raw)
        client_id = reg["client_id"]
        client_secret = reg.get("client_secret")

        # 2. Authorize -> redirects to Cloudflare Access OIDC
        verifier, challenge = _pkce_pair()
        qs = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "client-state-42",
            "resource": "https://mcp.fri-edge.org/mcp",
        })
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 302)
        loc = urllib.parse.urlsplit(hdrs["location"])
        self.assertTrue(hdrs["location"].startswith(self.oidc_config.oidc_auth_url))
        oidc_q = urllib.parse.parse_qs(loc.query)
        upstream_state = oidc_q["state"][0]
        oidc_nonce = oidc_q["nonce"][0]

        # 3. OIDC callback -> consent HTML + cookie + CSRF
        self.next_oidc_claims = {"email": email, "nonce": oidc_nonce}
        cb_qs = urllib.parse.urlencode({"code": "cf-code-abc", "state": upstream_state})
        code, hdrs, raw = _raw_http(self.port, "GET", f"/oauth/callback?{cb_qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 200, raw.decode())
        consent_html = raw.decode("utf-8")
        self.assertIn("Check ensemble health", consent_html)
        self.assertNotIn("Rule B", consent_html)
        self.assertIn("default-src 'none'", hdrs["content-security-policy"])
        self.assertEqual(hdrs["x-frame-options"], "DENY")
        cookie_val = hdrs["set-cookie"].split(";", 1)[0]
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', raw.decode("utf-8"))
        self.assertIsNotNone(m)
        csrf_token = m.group(1)

        # 4. Consent approval -> redirect back to client with auth code
        form = urllib.parse.urlencode({"csrf_token": csrf_token, "decision": "approve"}).encode("utf-8")
        code, hdrs, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/consent",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie_val},
            body=form,
        )
        self.assertEqual(code, 302)
        self.assertTrue(hdrs["location"].startswith(redirect_uri))
        ret_q = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.assertEqual(ret_q["state"][0], "client-state-42")
        auth_code = ret_q["code"][0]

        # 5. Token exchange with PKCE verifier
        token_params = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        if client_secret:
            token_params["client_secret"] = client_secret
        code, hdrs, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/token",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urllib.parse.urlencode(token_params).encode("utf-8"),
        )
        self.assertEqual(code, 200, raw.decode())
        self.assertEqual(hdrs.get("pragma"), "no-cache")
        tok = json.loads(raw)
        tok["client_id"] = client_id
        tok["client_secret"] = client_secret
        tok["auth_code"] = auth_code
        tok["code_verifier"] = verifier
        tok["redirect_uri"] = redirect_uri
        return tok

    def _mcp_call(self, access_token: str, payload: dict) -> tuple[int, dict[str, str], dict | None]:
        code, hdrs, raw = _raw_http(
            self.port,
            "POST",
            "/mcp",
            host="mcp.fri-edge.org",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            body=json.dumps(payload).encode("utf-8"),
        )
        return code, hdrs, (json.loads(raw) if raw.strip() else None)

    # ── Tests ─────────────────────────────────────────────────────────────────

    def test_redirect_uri_validation(self) -> None:
        self.assertEqual(validate_redirect_uri("https://claude.ai/api/mcp/auth_callback"), "https://claude.ai/api/mcp/auth_callback")
        self.assertEqual(validate_redirect_uri("https://claude.com/api/mcp/auth_callback"), "https://claude.com/api/mcp/auth_callback")
        self.assertEqual(validate_redirect_uri("http://127.0.0.1:54321/callback"), "http://127.0.0.1:54321/callback")
        self.assertEqual(validate_redirect_uri("http://localhost:8080/cb"), "http://localhost:8080/cb")
        self.assertEqual(validate_redirect_uri("cursor://anysphere.cursor/oauth"), "cursor://anysphere.cursor/oauth")

        for bad in (
            "https://evil.example/callback",
            "http://example.com/callback",
            "javascript:alert(1)",
            "https://claude.ai/api/mcp/auth_callback#frag",
            "http://user:pass@127.0.0.1:8000/cb",
            "data:text/html,hi",
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad}"):
                validate_redirect_uri(bad)

    def test_host_isolation_between_forecast_and_mcp_planes(self) -> None:
        # On mcp.fri-edge.org: /v1/* is strictly blocked (404)
        code, _, _ = _raw_http(
            self.port,
            "GET",
            "/v1/health",
            host="mcp.fri-edge.org",
            headers={"Cf-Access-Jwt-Assertion": self._access_jwt()},
        )
        self.assertEqual(code, 404)

        # On forecast.fri-edge.org: MCP & OAuth endpoints are strictly blocked (404 even with valid Access JWT)
        for path in ("/.well-known/oauth-protected-resource", "/oauth/register", "/mcp"):
            code, _, _ = _raw_http(
                self.port,
                "GET",
                path,
                host="forecast.fri-edge.org",
                headers={"Cf-Access-Jwt-Assertion": self._access_jwt()},
            )
            self.assertEqual(code, 404, f"forecast.fri-edge.org should not serve {path}")

        # Local loopback health probe still hits /v1/health -> 401 missing_token
        code, _, raw = _raw_http(self.port, "GET", "/v1/health", host=f"127.0.0.1:{self.port}")
        self.assertEqual(code, 401)
        self.assertEqual(json.loads(raw)["error"], "missing_token")

    def test_v1_usage_endpoint_and_client(self) -> None:
        client = ForecastClient(f"http://127.0.0.1:{self.port}", jwt_assertion=self._access_jwt())
        u0 = client.usage()
        self.assertEqual(u0["caller_id"], "cos-main-token.access")
        self.assertEqual(u0["budget"]["monthly_budget_usd"], 500.0)
        self.assertEqual(u0["budget"]["committed_spend_usd"], 0.0)
        self.assertEqual(u0["budget"]["remaining_budget_usd"], 500.0)
        self.assertEqual(u0["concurrency"]["active_jobs"], 0)

        # Submit one job -> committed & reserved spend update immediately
        sub = client.submit(_sample_questions_spec(idempotency_key="u-1"))
        u1 = client.usage()
        self.assertEqual(u1["concurrency"]["active_jobs"], 1)
        self.assertEqual(u1["concurrency"]["queued_jobs"], 1)
        self.assertAlmostEqual(u1["budget"]["committed_spend_usd"], sub["estimated_cost_usd"], places=5)
        self.assertAlmostEqual(u1["budget"]["in_flight_reserved_usd"], sub["estimated_cost_usd"], places=5)
        self.assertEqual(len(u1["by_project"]), 1)
        self.assertEqual(u1["by_project"][0]["project"], "policy-pareto")

        # Invalid month query returns 400
        code, _, raw = _raw_http(
            self.port,
            "GET",
            "/v1/usage?month=bad",
            host=f"127.0.0.1:{self.port}",
            headers={"Cf-Access-Jwt-Assertion": self._access_jwt()},
        )
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(raw)["error"], "invalid_query")

    def test_discovery_cors_and_unauth_www_authenticate(self) -> None:
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            code, hdrs, raw = _raw_http(
                self.port,
                "GET",
                path,
                host="mcp.fri-edge.org",
                headers={"Origin": "https://claude.ai"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("access-control-allow-origin"), "https://claude.ai")
            doc = json.loads(raw)
            self.assertEqual(doc["resource"], "https://mcp.fri-edge.org/mcp")
            self.assertEqual(doc["authorization_servers"], ["https://mcp.fri-edge.org"])

        # Untrusted origin is NOT reflected in CORS
        code, hdrs, _ = _raw_http(
            self.port,
            "GET",
            "/.well-known/oauth-authorization-server",
            host="mcp.fri-edge.org",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(code, 200)
        self.assertNotIn("access-control-allow-origin", hdrs)

        # Unauthenticated POST /mcp returns 401 with RFC 9728 WWW-Authenticate
        code, hdrs, _ = _raw_http(
            self.port,
            "POST",
            "/mcp",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/json"},
            body=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
        )
        self.assertEqual(code, 401)
        self.assertIn('resource_metadata="https://mcp.fri-edge.org/.well-known/oauth-protected-resource"', hdrs["www-authenticate"])

    def test_oauth_security_controls_and_token_family_revocation(self) -> None:
        # Non-FRI email is rejected at OIDC callback before consent
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/register",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"client_name": "Test", "redirect_uris": ["http://127.0.0.1:9999/cb"]}).encode(),
        )
        cid = json.loads(raw)["client_id"]
        _, challenge = _pkce_pair()
        qs = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": "http://127.0.0.1:9999/cb",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        _, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs}", host="mcp.fri-edge.org")
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.next_oidc_claims = {"email": "outsider@gmail.com", "nonce": oq["nonce"][0]}
        cb = urllib.parse.urlencode({"code": "x", "state": oq["state"][0]})
        code, _, _ = _raw_http(self.port, "GET", f"/oauth/callback?{cb}", host="mcp.fri-edge.org")
        self.assertEqual(code, 403)

        # Full valid login -> test auth code replay & refresh token reuse family revocation
        tok = self._oauth_login_flow(email="otto@forecastingresearch.org")

        # 1. Auth code replay revokes the issued access token immediately!
        replay_body = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": tok["auth_code"],
            "redirect_uri": tok["redirect_uri"],
            "client_id": tok["client_id"],
            "code_verifier": tok["code_verifier"],
        }).encode()
        code, _, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/token",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=replay_body,
        )
        self.assertEqual(code, 400)
        mcp_code, _, _ = self._mcp_call(tok["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(mcp_code, 401)

        # 2. Fresh login -> refresh rotation works; replaying old refresh token revokes new tokens!
        tok2 = self._oauth_login_flow(email="otto@forecastingresearch.org")
        ref_body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": tok2["refresh_token"],
            "client_id": tok2["client_id"],
        }).encode()
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/token",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=ref_body,
        )
        self.assertEqual(code, 200, raw.decode())
        tok3 = json.loads(raw)
        self.assertNotEqual(tok3["refresh_token"], tok2["refresh_token"])

        # New access token works
        mcp_code, _, _ = self._mcp_call(tok3["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(mcp_code, 200)

        # Replaying old refresh token fails AND revokes tok3's access token!
        code, _, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/token",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=ref_body,
        )
        self.assertEqual(code, 400)
        mcp_code, _, _ = self._mcp_call(tok3["access_token"], {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(mcp_code, 401)

    def test_end_to_end_mcp_workflow_and_signed_artifact_downloads(self) -> None:
        tok_otto = self._oauth_login_flow(email="otto@forecastingresearch.org")
        tok_nadja = self._oauth_login_flow(email="nadja@forecastingresearch.org")
        at = tok_otto["access_token"]

        # Streamable HTTP lifecycle: initialize, notifications/initialized (202), GET (405), DELETE (204)
        code, _, resp = self._mcp_call(at, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "1.0"}},
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("estimate_forecast", resp["result"]["instructions"])
        self.assertIn("block_domains", resp["result"]["instructions"])
        self.assertNotIn("Rule B", resp["result"]["instructions"])

        code, _, resp = self._mcp_call(at, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(code, 202)
        self.assertIsNone(resp)

        code, hdrs, _ = _raw_http(self.port, "GET", "/mcp", host="mcp.fri-edge.org", headers={"Authorization": f"Bearer {at}"})
        self.assertEqual(code, 405)
        self.assertIn("POST", hdrs["allow"])

        code, _, _ = _raw_http(self.port, "DELETE", "/mcp", host="mcp.fri-edge.org", headers={"Authorization": f"Bearer {at}"})
        self.assertEqual(code, 204)

        # tools/list + prompts/list + prompts/get
        code, _, resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(code, 200)
        tools_by_name = {t["name"]: t for t in resp["result"]["tools"]}
        self.assertNotIn("batch_mode", tools_by_name["estimate_forecast"]["inputSchema"]["properties"])
        self.assertNotIn("batch_mode", tools_by_name["submit_forecast"]["inputSchema"]["properties"])
        for t in resp["result"]["tools"]:
            self.assertNotIn("Rule B", t["description"])
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "forecast_health",
                "forecast_usage",
                "estimate_forecast",
                "submit_forecast",
                "list_forecast_jobs",
                "get_forecast_job",
                "cancel_forecast_job",
                "get_forecast_result",
            ],
        )

        code, _, resp = self._mcp_call(at, {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "prompts/get",
            "params": {"name": "forecast_instrument", "arguments": {"project": "eeai"}},
        })
        self.assertEqual(code, 200)
        self.assertIn("eeai", resp["result"]["messages"][0]["content"]["text"])

        # forecast_health & forecast_usage
        _, _, h_resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "forecast_health", "arguments": {}}})
        self.assertFalse(h_resp["result"]["isError"])
        self.assertEqual(h_resp["result"]["structuredContent"]["status"], "ok")

        _, _, u_resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "forecast_usage", "arguments": {}}})
        self.assertFalse(u_resp["result"]["isError"])
        u_data = u_resp["result"]["structuredContent"]
        self.assertEqual(u_data["caller_id"], "otto@forecastingresearch.org")
        self.assertEqual(u_data["budget"]["auto_approve_usd"], 50.0)
        self.assertEqual(u_data["budget"]["monthly_budget_usd"], 200.0)
        self.assertEqual(u_data["concurrency"]["max_concurrent_jobs"], 1)

        # estimate_forecast -> submit_forecast
        q_args = {
            "project": "eeai-pilot",
            "title": "Otto MCP pilot",
            "questions": [
                {"id": "q1", "question": "Will US GDP exceed 3% in 2027?", "answer_type": "binary", "horizons": ["2027-12-31"]}
            ],
        }
        _, _, est_resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "estimate_forecast", "arguments": q_args}})
        self.assertFalse(est_resp["result"]["isError"])
        self.assertTrue(est_resp["result"]["structuredContent"]["ok"])
        self.assertIsNone(est_resp["result"]["structuredContent"]["cost_breakdown"]["max_turns"])
        self.assertEqual(est_resp["result"]["structuredContent"]["cost_breakdown"]["turn_scale"], 1.0)

        _, _, sub_resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "submit_forecast", "arguments": q_args}})
        self.assertFalse(sub_resp["result"]["isError"])
        self.assertIn("do NOT sleep or poll", sub_resp["result"]["structuredContent"]["next_step"])
        job_id = sub_resp["result"]["structuredContent"]["job_id"]
        stored_job = self.store.get_job(job_id)
        self.assertIsNotNone(stored_job)
        self.assertIsNone(stored_job["spec"]["execution"]["max_turns"])

        # Owner isolation: Nadja cannot see Otto's job
        _, _, n_list = self._mcp_call(tok_nadja["access_token"], {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "list_forecast_jobs", "arguments": {}}})
        self.assertEqual(n_list["result"]["structuredContent"]["jobs"], [])
        _, _, n_get = self._mcp_call(tok_nadja["access_token"], {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_forecast_job", "arguments": {"job_id": job_id}}})
        self.assertTrue(n_get["result"]["isError"])

        # Simulate finished job with artifacts -> verify get_forecast_result + signed download URLs
        job_dir = self.jobs_dir / job_id
        (job_dir / "result.json").write_text(json.dumps({"job_id": job_id, "aggregate": {"q1": {"p": 0.42}}}), encoding="utf-8")
        (job_dir / "result.csv").write_text("id,p\nq1,0.42\n", encoding="utf-8")
        self.store.finish_job(job_id, status="succeeded")

        _, _, res_resp = self._mcp_call(at, {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "get_forecast_result", "arguments": {"job_id": job_id}}})
        self.assertFalse(res_resp["result"]["isError"])
        res_data = res_resp["result"]["structuredContent"]
        self.assertEqual(res_data["aggregate"]["q1"]["p"], 0.42)
        dl_url = res_data["download_urls"]["result.csv"]
        dl_path = urllib.parse.urlsplit(dl_url).path

        # Download succeeds via signed URL without Bearer token
        code, hdrs, raw = _raw_http(self.port, "GET", dl_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 200)
        self.assertIn("text/csv", hdrs["content-type"])
        self.assertEqual(raw.decode("utf-8"), "id,p\nq1,0.42\n")

        # Tampering artifact name fails (403)
        bad_name_path = dl_path.rsplit("/", 1)[0] + "/evidence.json"
        code, _, _ = _raw_http(self.port, "GET", bad_name_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 403)

        # Expired download link fails (403)
        self.now_val[0] += 1000
        code, _, _ = _raw_http(self.port, "GET", dl_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 403)

    def test_mcp_strips_raw_prompt_and_respects_live_caller_revocation(self) -> None:
        tok = self._oauth_login_flow(email="nick@forecastingresearch.org")
        caller = self.mcp_oauth.authenticate_bearer({"Authorization": f"Bearer {tok['access_token']}"})
        self.assertNotIn("raw_prompt", caller.scopes)
        self.assertIn("submit", caller.scopes)

        # Removing nick and wildcard from callers.json immediately revokes bearer access
        self._write_callers({"callers": {"cos-main-token.access": {"name": "cos-main", "scopes": ["submit", "read_own"]}}})
        code, _, _ = self._mcp_call(tok["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(code, 403)

    def test_loopback_dynamic_port_pkce_nonce_csrf_deny_and_large_result_truncation(self) -> None:
        # 1. RFC 8252 §7.3 loopback dynamic port match: register without port, authorize with ephemeral port
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/register",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/json"},
            body=json.dumps({
                "client_name": "Claude Code CLI",
                "redirect_uris": ["http://127.0.0.1/callback"],
                "token_endpoint_auth_method": "none",
            }).encode(),
        )
        self.assertEqual(code, 201)
        cid = json.loads(raw)["client_id"]
        verifier, challenge = _pkce_pair()

        # Different path must fail
        qs_bad = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": "http://127.0.0.1:54321/other",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        code, _, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs_bad}", host="mcp.fri-edge.org")
        self.assertEqual(code, 400)

        # Same path with dynamic port succeeds
        dyn_uri = "http://127.0.0.1:54321/callback"
        qs_ok = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": dyn_uri,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s-dyn",
        })
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs_ok}", host="mcp.fri-edge.org")
        self.assertEqual(code, 302)
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)

        # Bad OIDC nonce is rejected (403)
        self.next_oidc_claims = {"email": "otto@forecastingresearch.org", "nonce": "wrong-nonce"}
        cb_qs = urllib.parse.urlencode({"code": "c1", "state": oq["state"][0]})
        code, _, _ = _raw_http(self.port, "GET", f"/oauth/callback?{cb_qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 403)

        # Consent deny redirects with error=access_denied
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs_ok}", host="mcp.fri-edge.org")
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.next_oidc_claims = {"email": "otto@forecastingresearch.org", "nonce": oq["nonce"][0]}
        cb_qs = urllib.parse.urlencode({"code": "c2", "state": oq["state"][0]})
        code, hdrs, raw = _raw_http(self.port, "GET", f"/oauth/callback?{cb_qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 200)
        cookie_val = hdrs["set-cookie"].split(";", 1)[0]
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', raw.decode()).group(1)

        code, hdrs, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/consent",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie_val},
            body=urllib.parse.urlencode({"csrf_token": csrf, "decision": "deny"}).encode(),
        )
        self.assertEqual(code, 302)
        self.assertIn("error=access_denied", hdrs["location"])

        # Bad CSRF token is rejected (403)
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs_ok}", host="mcp.fri-edge.org")
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.next_oidc_claims = {"email": "otto@forecastingresearch.org", "nonce": oq["nonce"][0]}
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/callback?{urllib.parse.urlencode({'code': 'c3', 'state': oq['state'][0]})}", host="mcp.fri-edge.org")
        cookie_val = hdrs["set-cookie"].split(";", 1)[0]
        code, _, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/consent",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie_val},
            body=urllib.parse.urlencode({"csrf_token": "wrong-csrf", "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 403)

        # Wrong PKCE verifier is rejected (400 invalid_grant)
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs_ok}", host="mcp.fri-edge.org")
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.next_oidc_claims = {"email": "otto@forecastingresearch.org", "nonce": oq["nonce"][0]}
        code, hdrs, raw = _raw_http(self.port, "GET", f"/oauth/callback?{urllib.parse.urlencode({'code': 'c4', 'state': oq['state'][0]})}", host="mcp.fri-edge.org")
        cookie_val = hdrs["set-cookie"].split(";", 1)[0]
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', raw.decode()).group(1)
        code, hdrs, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/consent",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie_val},
            body=urllib.parse.urlencode({"csrf_token": csrf, "decision": "approve"}).encode(),
        )
        auth_code = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)["code"][0]
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/token",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urllib.parse.urlencode({
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": dyn_uri,
                "client_id": cid,
                "code_verifier": "a" * 64,
            }).encode(),
        )
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(raw)["error"], "invalid_grant")

        # 2. Over-budget $50 server-side browser approval guard & large result context truncation
        tok = self._oauth_login_flow(email="otto@forecastingresearch.org")
        at = tok["access_token"]
        big_questions = [
            {"id": f"q{i}", "question": f"Will event {i} happen by 2028?", "answer_type": "binary", "horizons": ["2028-12-31"]}
            for i in range(60)
        ]

        # Model-settable confirm_over_budget flag is rejected on MCP tool call
        _, _, r_flag = self._mcp_call(at, {
            "jsonrpc": "2.0",
            "id": 19,
            "method": "tools/call",
            "params": {
                "name": "submit_forecast",
                "arguments": {"project": "big", "title": "Big batch", "questions": big_questions, "confirm_over_budget": True},
            },
        })
        self.assertTrue(r_flag["result"]["isError"])
        self.assertEqual(r_flag["result"]["structuredContent"]["error"], "invalid_arguments")

        # Submitting >$50 holds job in pending_approval and returns approve_url on forecast.fri-edge.org
        _, _, r_held = self._mcp_call(at, {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "submit_forecast", "arguments": {"project": "big", "title": "Big batch", "questions": big_questions}},
        })
        self.assertFalse(r_held["result"]["isError"])
        held_sc = r_held["result"]["structuredContent"]
        self.assertEqual(held_sc["status"], "pending_approval")
        self.assertTrue(held_sc["requires_approval"])
        self.assertTrue(held_sc["approve_url"].startswith("https://forecast.fri-edge.org/approve/"))
        self.assertIn(held_sc["approve_url"], held_sc["next_step"])
        big_job_id = held_sc["job_id"]

        # Browser GET -> POST approval by otto under Cloudflare Access JWT starts the job
        approve_path = urllib.parse.urlsplit(held_sc["approve_url"]).path
        otto_jwt = self._access_jwt(common_name=None, email="otto@forecastingresearch.org")
        code, hdrs, raw = _raw_http(
            self.port,
            "GET",
            approve_path,
            host="forecast.fri-edge.org",
            headers={"Cf-Access-Jwt-Assertion": otto_jwt},
        )
        self.assertEqual(code, 200)
        approve_cookie = hdrs["set-cookie"].split(";", 1)[0]
        approve_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', raw.decode()).group(1)
        code, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            host="forecast.fri-edge.org",
            headers={
                "Cf-Access-Jwt-Assertion": otto_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": approve_cookie,
                "Origin": "https://forecast.fri-edge.org",
            },
            body=urllib.parse.urlencode({"csrf_token": approve_csrf, "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 200)
        self.assertEqual(self.store.get_job(big_job_id)["status"], "queued")

        # Write a >120 KB result.json and verify truncation safeguard preserves aggregate + download_urls
        jdir = self.jobs_dir / big_job_id
        huge_result = {
            "job_id": big_job_id,
            "aggregate": {"q0": {"p": 0.55}},
            "models": [{"model_key": "m1", "status": "succeeded", "cost_usd": 1.2, "cells": {"blob": "x" * 150_000}}],
        }
        (jdir / "result.json").write_text(json.dumps(huge_result), encoding="utf-8")
        (jdir / "result.csv").write_text("id,p\nq0,0.55\n", encoding="utf-8")
        self.store.finish_job(big_job_id, status="succeeded")

        _, _, r_big = self._mcp_call(at, {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "get_forecast_result", "arguments": {"job_id": big_job_id}},
        })
        self.assertFalse(r_big["result"]["isError"])
        sc = r_big["result"]["structuredContent"]
        self.assertTrue(sc["truncated_for_context"])
        self.assertEqual(sc["aggregate"]["q0"]["p"], 0.55)
        self.assertIn("result.csv", sc["download_urls"])
        self.assertNotIn("cells", sc["models"][0])

        # Traversal attempts on /dl/ return 404
        for bad_dl in ("/dl/tok/../spec.json", "/dl/tok/result.csv%2f.."):
            code, _, _ = _raw_http(self.port, "GET", bad_dl, host="mcp.fri-edge.org")
            self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main()
