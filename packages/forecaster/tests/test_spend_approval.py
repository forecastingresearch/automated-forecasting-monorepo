"""Comprehensive tests for the server-side spend approval guard (`/approve/<token>`).

Covers:
- <=$50 (including exact threshold boundary) starts immediately (`queued`), no approval link
- >$50 is held in `pending_approval`, returns `approve_url`, cannot be claimed by worker
- Browser GET renders iA Writer page (questions, cost, remaining budget) and NEVER approves
- Browser POST with valid submitter Access JWT + CSRF starts job (`queued`) or cancels (`canceled`)
- Different authenticated identity rejected (403) without leaking job details
- Service token identity rejected (403) on browser approval endpoints
- Missing / invalid / expired / wrong-aud / bad-sig Access JWT (and MCP Bearer token) rejected
- Host isolation: `/approve/<token>` on MCP host returns 404
- CSRF protection: missing/bad cookie, missing/bad form token, cross-job token, cross-origin Origin
- 15-minute expiry transitions held jobs to `expired` and rejects GET/POST with 410
- `confirm_over_budget` removed from MCP schema and rejected on both MCP and REST API
- Monthly budget cap enforced atomically at both submit and approve time
- Legacy v1 SQLite DB migration preserves existing rows & FKs and enables `pending_approval`/`expired`
"""
from __future__ import annotations

import base64
import csv
from datetime import datetime, timezone
from email.message import Message
import hashlib
import http.client
import io
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode
import urllib.parse

from fri_forecaster import eci
from fri_forecaster.service import (
    AccessJWTVerifier,
    CallerRegistry,
    JWKSProvider,
    JobStore,
    MCPOAuthConfig,
    MCPOAuthService,
    MCP_TOOLS,
    estimate_job_cost,
    validate_job_spec,
)
from fri_forecaster.service.auth import b64url_encode, extract_jwt_from_headers
from fri_forecaster.service.oauth import _extract_cookie
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer, main as server_main
from fri_forecaster.service.worker import ForecastWorker, execute_job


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


def _make_questions(n: int, *, prefix: str = "q") -> list[dict]:
    return [
        {
            "id": f"{prefix}{i}",
            "question": f"Will milestone {prefix}-{i} happen before 2028?",
            "resolution_criteria": f"Official publication for {prefix}-{i}.",
            "answer_type": "binary",
            "horizons": ["2028-12-31"],
        }
        for i in range(n)
    ]


def _make_spec(n_questions: int, *, idempotency_key: str | None = None, title: str = "Spend guard batch") -> dict:
    spec = {
        "schema_version": "1",
        "project": "spend-guard",
        "title": title,
        "mode": "questions",
        "questions": _make_questions(n_questions),
        "ensemble": {"rule": "rule_b", "require_all_keys": False},
        "research": {"backend": "exa", "min_research": 0},
        "execution": {"batch_mode": "batched"},
    }
    if idempotency_key:
        spec["idempotency_key"] = idempotency_key
    return spec


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    host: str = "forecast.fri-edge.org",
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


class SpendApprovalGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.eci_dir = self.tmp / "eci"
        self.eci_dir.mkdir()
        _write_published_eci_snapshot(self.eci_dir)

        self.now_val = [1_800_000_000.0]
        self.now_fn = lambda: self.now_val[0]

        self.jobs_dir = self.tmp / "jobs"
        self.db_path = self.jobs_dir / "queue.db"
        self.store = JobStore(self.db_path, now_fn=self.now_fn)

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
        self.other_key = _RSATestKey(self.tmp, kid="wrong-kid")
        self.oidc_key = _RSATestKey(self.tmp, kid="oidc-kid-1")

        self.callers_path = self.tmp / "callers.json"
        self.callers_path.write_text(
            json.dumps({
                "callers": {
                    "cos-main-token.access": {
                        "name": "cos-main",
                        "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                        "max_concurrent_jobs": 2,
                        "auto_approve_usd": 50.0,
                        "monthly_budget_usd": 500.0,
                        "approver_email": "approver@forecastingresearch.org",
                    },
                    "unmapped-svc-token.access": {
                        "name": "unmapped-svc",
                        "scopes": ["submit", "read_own", "cancel_own"],
                        "max_concurrent_jobs": 1,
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
                    "exact50@forecastingresearch.org": {
                        "name": "exact-boundary",
                        "scopes": ["submit", "read_own", "cancel_own"],
                        "max_concurrent_jobs": 1,
                        "auto_approve_usd": 8.0,
                        "monthly_budget_usd": 200.0,
                    },
                }
            }),
            encoding="utf-8",
        )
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
        self.oidc_issuer = f"https://{self.access_team}/cdn-cgi/access/sso/oidc/{self.oidc_client_id}"
        self.oidc_config = MCPOAuthConfig(
            public_url="https://mcp.fri-edge.org",
            oidc_issuer=self.oidc_issuer,
            oidc_auth_url=f"{self.oidc_issuer}/authorization",
            oidc_token_url=f"{self.oidc_issuer}/token",
            oidc_jwks_url=f"{self.oidc_issuer}/jwks",
            oidc_client_id=self.oidc_client_id,
            oidc_client_secret="cf-oidc-secret-xyz",
            signing_secret="test-signing-secret-32-bytes-minimum-value",
        )
        self.mcp_oauth = MCPOAuthService(
            db_path=self.db_path,
            config=self.oidc_config,
            callers=self.callers,
            oidc_verifier=AccessJWTVerifier(
                team_domain="",
                expected_aud=self.oidc_client_id,
                expected_iss=self.oidc_issuer,
                jwks_provider=JWKSProvider("", jwks_url=self.oidc_config.oidc_jwks_url, fetcher=lambda _u: {"keys": [self.oidc_key.jwk]}),
                now_fn=self.now_fn,
            ),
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
            public_url="https://forecast.fri-edge.org",
            now_fn=self.now_fn,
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

    def _access_jwt(
        self,
        *,
        email: str | None = None,
        common_name: str | None = None,
        aud: str | None = None,
        exp_offset: float = 3600.0,
        key: _RSATestKey | None = None,
    ) -> str:
        payload: dict[str, object] = {
            "iss": f"https://{self.access_team}",
            "aud": [aud if aud is not None else self.access_aud],
            "exp": self.now_val[0] + exp_offset,
            "nbf": self.now_val[0] - 5,
        }
        if email:
            payload["email"] = email
        elif common_name:
            payload["common_name"] = common_name
        return (key or self.access_key).sign_jwt(payload)

    def _issue_mcp_bearer(self, email: str) -> str:
        with self.mcp_oauth._tx() as conn:
            at, _rt = self.mcp_oauth._issue_token_pair_in_tx(
                conn,
                family_id="fam-" + email,
                client_id="fri_mcp_testclient",
                email=email,
                scope="forecast:read forecast:write",
                resource="https://mcp.fri-edge.org/mcp",
                now=self.now_val[0],
            )
        return at

    def _mcp_call(self, access_token: str, method: str, params: dict) -> tuple[int, dict]:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/mcp",
            host="mcp.fri-edge.org",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            body=json.dumps(payload).encode("utf-8"),
        )
        return code, json.loads(raw.decode("utf-8"))

    def _submit_over_50_via_mcp(self, email: str = "alice@forecastingresearch.org", *, n_questions: int = 60, title: str = "Big Policy Survey", idempotency_key: str | None = None) -> dict:
        at = self._issue_mcp_bearer(email)
        args: dict = {"project": "bio-survey", "title": title, "questions": _make_questions(n_questions)}
        if idempotency_key:
            args["idempotency_key"] = idempotency_key
        code, resp = self._mcp_call(at, "tools/call", {"name": "submit_forecast", "arguments": args})
        self.assertEqual(code, 200)
        self.assertFalse(resp["result"]["isError"], resp)
        return resp["result"]["structuredContent"]

    @staticmethod
    def _extract_csrf(headers: dict[str, str], html_bytes: bytes) -> tuple[str, str]:
        cookie_hdr = headers.get("set-cookie", "")
        cookie_pair = cookie_hdr.split(";", 1)[0]
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_bytes.decode("utf-8"))
        assert m is not None, f"CSRF input not found in HTML: {html_bytes[:400]!r}"
        return cookie_pair, m.group(1)

    # ------------------------------------------------------------------
    # 1. Threshold behavior: <=$50 starts immediately; >$50 is held
    # ------------------------------------------------------------------

    def test_at_or_under_threshold_starts_immediately(self) -> None:
        # 57 questions * 4 models: 4 * (0.85 + 57*0.20 + 0.15) = $49.60 <= $50 -> queued immediately
        at = self._issue_mcp_bearer("alice@forecastingresearch.org")
        code, resp = self._mcp_call(
            at,
            "tools/call",
            {
                "name": "submit_forecast",
                "arguments": {"project": "small", "title": "Under 50", "questions": _make_questions(57)},
            },
        )
        self.assertEqual(code, 200)
        self.assertFalse(resp["result"]["isError"])
        sc = resp["result"]["structuredContent"]
        self.assertEqual(sc["estimated_cost_usd"], 49.6)
        self.assertEqual(sc["status"], "queued")
        self.assertEqual(sc["queue_position"], 1)
        self.assertNotIn("approve_url", sc)
        self.assertNotIn("requires_approval", sc)

        # Exact boundary check: 5 questions -> 4 * (0.85 + 5*0.20 + 0.15) = $8.00 == $8.00 auto_approve_usd
        at_exact = self._issue_mcp_bearer("exact50@forecastingresearch.org")
        code, resp_exact = self._mcp_call(
            at_exact,
            "tools/call",
            {
                "name": "submit_forecast",
                "arguments": {"project": "exact", "title": "Exact boundary", "questions": _make_questions(5)},
            },
        )
        self.assertEqual(code, 200)
        sc_exact = resp_exact["result"]["structuredContent"]
        self.assertEqual(sc_exact["estimated_cost_usd"], 8.0)
        self.assertEqual(sc_exact["status"], "queued")
        self.assertNotIn("approve_url", sc_exact)

        # 6 questions -> $8.80 > $8.00 auto_approve_usd -> held pending_approval
        code, resp_over = self._mcp_call(
            at_exact,
            "tools/call",
            {
                "name": "submit_forecast",
                "arguments": {"project": "exact", "title": "Just over boundary", "questions": _make_questions(6)},
            },
        )
        self.assertEqual(code, 200)
        sc_over = resp_over["result"]["structuredContent"]
        self.assertEqual(sc_over["estimated_cost_usd"], 8.8)
        self.assertEqual(sc_over["status"], "pending_approval")
        self.assertTrue(sc_over["approve_url"].startswith("https://forecast.fri-edge.org/approve/"))

    def test_over_50_is_held_returns_approve_url_and_worker_cannot_claim(self) -> None:
        # 60 questions -> 4 * (0.85 + 60*0.20 + 0.15) = $52.00 > $50
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org", n_questions=60)
        self.assertEqual(sc["estimated_cost_usd"], 52.0)
        self.assertEqual(sc["status"], "pending_approval")
        self.assertTrue(sc["requires_approval"])
        self.assertIsNone(sc["queue_position"])
        self.assertEqual(sc["approval_ttl_sec"], 900)
        self.assertTrue(sc["approve_url"].startswith("https://forecast.fri-edge.org/approve/"))
        self.assertIn(f"Approve $52.00 here: {sc['approve_url']}", sc["next_step"])

        # Worker MUST NOT claim a pending_approval job
        claimed = self.store.claim_next_job(
            global_max_concurrent=4,
            caller_max_concurrent_fn=lambda _c: 4,
            worker_pid=12345,
        )
        self.assertIsNone(claimed)

        # get_forecast_job shows pending_approval + expiry, but NEVER exposes plaintext approve_url
        at = self._issue_mcp_bearer("alice@forecastingresearch.org")
        _, r_get = self._mcp_call(at, "tools/call", {"name": "get_forecast_job", "arguments": {"job_id": sc["job_id"]}})
        detail = r_get["result"]["structuredContent"]
        self.assertEqual(detail["status"], "pending_approval")
        self.assertTrue(detail["requires_approval"])
        self.assertIn("approval_expires_at", detail)
        self.assertNotIn("approve_url", detail)

        # Plaintext approval token MUST NOT exist anywhere in SQLite queue.db (only SHA-256 hash)
        raw_token = sc["approve_url"].rsplit("/", 1)[-1]
        conn = sqlite3.connect(self.db_path)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(job_approvals)").fetchall()]
            self.assertNotIn("approval_token", cols)
            row = conn.execute("SELECT token_hash FROM job_approvals WHERE job_id = ?", (sc["job_id"],)).fetchone()
            self.assertEqual(row[0], hashlib.sha256(raw_token.encode("utf-8")).hexdigest())
        finally:
            conn.close()
        self.assertNotIn(raw_token.encode("utf-8"), self.db_path.read_bytes())

    # ------------------------------------------------------------------
    # 2. Browser GET (read-only) & POST approve / cancel by submitter
    # ------------------------------------------------------------------

    def test_get_renders_ia_writer_page_and_never_approves_then_post_approves(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Climate <Survey> & Policy")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")

        # GET even with ?decision=approve MUST NOT approve
        code, hdrs, raw = _raw_http(
            self.port,
            "GET",
            f"{approve_path}?decision=approve",
            headers={"Cf-Access-Jwt-Assertion": alice_jwt},
        )
        self.assertEqual(code, 200)
        body = raw.decode("utf-8")
        # iA Writer styleguide tokens & security headers
        self.assertIn("#f7f7f7", body)
        self.assertIn("#191919", body)
        self.assertIn("#1a1a1a", body)
        self.assertIn("#cdcdcd", body)
        self.assertIn("#44beff", body)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))
        self.assertIn("__Host-fri_approve_csrf=", hdrs.get("set-cookie", ""))
        self.assertIn("HttpOnly", hdrs.get("set-cookie", ""))
        self.assertIn("SameSite=Lax", hdrs.get("set-cookie", ""))
        self.assertIn("Secure", hdrs.get("set-cookie", ""))
        # Content: escaped title, questions, cost, remaining monthly budget, Approve & Cancel buttons
        self.assertIn("Climate &lt;Survey&gt; &amp; Policy", body)
        self.assertIn("$52.00", body)
        self.assertIn("$200.00", body)
        self.assertIn("Will milestone q-0 happen before 2028?", body)
        self.assertIn('value="approve"', body)
        self.assertIn('value="cancel"', body)

        # Still pending_approval after GET!
        self.assertEqual(self.store.get_job(job_id)["status"], "pending_approval")

        # POST approve by submitter with CSRF cookie + form token starts the job
        cookie_pair, csrf_tok = self._extract_csrf(hdrs, raw)
        code, post_hdrs, post_raw = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
                "Origin": "https://forecast.fri-edge.org",
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code, 200)
        self.assertIn("Forecast queued to run", post_raw.decode("utf-8"))
        self.assertIn("Max-Age=0", post_hdrs.get("set-cookie", ""))
        self.assertEqual(self.store.get_job(job_id)["status"], "queued")

        # Worker can now claim the approved job!
        claimed = self.store.claim_next_job(
            global_max_concurrent=4,
            caller_max_concurrent_fn=lambda _c: 4,
            worker_pid=55555,
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["job_id"], job_id)

        # Replaying POST fails (409 already decided)
        code_rep, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_rep, 409)

        # Revisiting GET shows already approved without any Approve form
        code_reget, _, reget_raw = _raw_http(
            self.port,
            "GET",
            approve_path,
            headers={"Cf-Access-Jwt-Assertion": alice_jwt},
        )
        self.assertEqual(code_reget, 200)
        self.assertIn("already approved", reget_raw.decode("utf-8").lower())
        self.assertNotIn('value="approve"', reget_raw.decode("utf-8"))

    def test_post_cancel_discards_job_and_prevents_execution(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")

        code, hdrs, raw = _raw_http(
            self.port,
            "GET",
            approve_path,
            headers={"Cf-Access-Jwt-Assertion": alice_jwt},
        )
        self.assertEqual(code, 200)
        cookie_pair, csrf_tok = self._extract_csrf(hdrs, raw)

        code, _, post_raw = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "cancel"}).encode("utf-8"),
        )
        self.assertEqual(code, 200)
        self.assertIn("Forecast canceled", post_raw.decode("utf-8"))
        self.assertEqual(self.store.get_job(job_id)["status"], "canceled")

        # Worker never claims canceled job
        self.assertIsNone(
            self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=1)
        )

    # ------------------------------------------------------------------
    # 3. Identity binding & authentication enforcement
    # ------------------------------------------------------------------

    def test_different_identity_rejected_without_leaking_job_details(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Secret Alice Forecast")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        bob_jwt = self._access_jwt(email="bob@forecastingresearch.org")

        # Alice opens page (obtaining a valid CSRF pair)
        code, hdrs, raw = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        self.assertEqual(code, 200)
        alice_cookie, alice_csrf = self._extract_csrf(hdrs, raw)

        # Bob GETs Alice's link -> 403 and no title/question leak
        code_b, _, raw_b = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": bob_jwt})
        self.assertEqual(code_b, 403)
        self.assertNotIn("Secret Alice Forecast", raw_b.decode("utf-8"))
        self.assertNotIn("Will milestone q-0", raw_b.decode("utf-8"))
        self.assertNotIn("alice@forecastingresearch.org", raw_b.decode("utf-8"))

        # Bob POSTs even if he somehow stole Alice's CSRF token -> 403, job stays pending_approval
        code_bp, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": bob_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": alice_cookie,
            },
            body=urllib.parse.urlencode({"csrf_token": alice_csrf, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_bp, 403)
        self.assertEqual(self.store.get_job(job_id)["status"], "pending_approval")

    def test_service_token_cannot_approve_and_routes_to_configured_human_approver(self) -> None:
        # 1) Service token WITH configured approver_email: held with approve_url for that named human
        svc_jwt = self._access_jwt(common_name="cos-main-token.access")
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(_make_spec(60, title="COS Batch")).encode("utf-8"),
        )
        self.assertEqual(code, 202)
        created = json.loads(raw.decode("utf-8"))
        self.assertEqual(created["status"], "pending_approval")
        self.assertEqual(created["approver_email"], "approver@forecastingresearch.org")
        approve_path = urllib.parse.urlsplit(created["approve_url"]).path

        # Service token itself CANNOT GET or POST /approve/*
        code_g, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": svc_jwt})
        self.assertEqual(code_g, 403)
        code_p, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/x-www-form-urlencoded"},
            body=b"decision=approve",
        )
        self.assertEqual(code_p, 403)

        # A different human (bob@) CANNOT approve cos-main's job
        bob_jwt = self._access_jwt(email="bob@forecastingresearch.org")
        code_bob, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": bob_jwt})
        self.assertEqual(code_bob, 403)

        # Configured human approver (approver@) sees cos-main's $500 budget and CAN approve
        approver_jwt = self._access_jwt(email="approver@forecastingresearch.org")
        code_a, hdrs_a, raw_a = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": approver_jwt})
        self.assertEqual(code_a, 200)
        body_a = raw_a.decode("utf-8")
        self.assertIn("cos-main", body_a)
        self.assertIn("$500.00", body_a)
        cookie_a, csrf_a = self._extract_csrf(hdrs_a, raw_a)
        code_ok, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": approver_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_a,
                "Origin": "https://forecast.fri-edge.org",
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_a, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_ok, 200)
        self.assertEqual(self.store.get_job(created["job_id"])["status"], "queued")
        # Spend is booked against the service token's budget, NOT approver@'s personal budget!
        self.assertEqual(self.store.monthly_spend("cos-main-token.access"), 52.0)
        self.assertEqual(self.store.monthly_spend("approver@forecastingresearch.org"), 0.0)

        # 2) Service token WITHOUT approver_email: rejected immediately at submit (403, never held)
        unmapped_jwt = self._access_jwt(common_name="unmapped-svc-token.access")
        code_u, _, raw_u = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": unmapped_jwt, "Content-Type": "application/json"},
            body=json.dumps(_make_spec(60, title="Dead-end batch")).encode("utf-8"),
        )
        self.assertEqual(code_u, 403)
        err_u = json.loads(raw_u.decode("utf-8"))
        self.assertEqual(err_u["error"], "approver_not_configured")
        self.assertEqual(self.store.list_jobs(caller_id="unmapped-svc-token.access"), [])

    def test_missing_or_invalid_access_jwt_and_bearer_token_rejected(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_bearer = self._issue_mcp_bearer("alice@forecastingresearch.org")

        # Missing JWT -> 401
        code, _, _ = _raw_http(self.port, "GET", approve_path)
        self.assertEqual(code, 401)
        code, _, _ = _raw_http(self.port, "POST", approve_path, body=b"decision=approve")
        self.assertEqual(code, 401)

        # MCP OAuth Bearer token is NOT accepted on /approve/ -> 401
        code, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Authorization": f"Bearer {alice_bearer}"})
        self.assertEqual(code, 401)

        # Malformed / expired / wrong-aud / wrong-key JWTs -> 403
        bad_jwts = [
            "not.a.jwt",
            self._access_jwt(email="alice@forecastingresearch.org", exp_offset=-10.0),
            self._access_jwt(email="alice@forecastingresearch.org", aud="wrong-aud"),
            self._access_jwt(email="alice@forecastingresearch.org", key=self.other_key),
            self._access_jwt(email="outsider@evil.example"),
        ]
        for bad in bad_jwts:
            code_g, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": bad})
            self.assertEqual(code_g, 403)
            code_p, _, _ = _raw_http(
                self.port,
                "POST",
                approve_path,
                headers={"Cf-Access-Jwt-Assertion": bad, "Content-Type": "application/x-www-form-urlencoded"},
                body=b"decision=approve",
            )
            self.assertEqual(code_p, 403)

        # Host isolation: /approve/ on MCP host returns 404
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        code_h, _, _ = _raw_http(
            self.port,
            "GET",
            approve_path,
            host="mcp.fri-edge.org",
            headers={"Cf-Access-Jwt-Assertion": alice_jwt},
        )
        self.assertEqual(code_h, 404)
        self.assertEqual(self.store.get_job(job_id)["status"], "pending_approval")

    # ------------------------------------------------------------------
    # 4. CSRF & Origin protection
    # ------------------------------------------------------------------

    def test_csrf_and_origin_protection(self) -> None:
        sc1 = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Job 1")
        sc2 = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Job 2")
        path1 = urllib.parse.urlsplit(sc1["approve_url"]).path
        path2 = urllib.parse.urlsplit(sc2["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")

        _, hdrs1, raw1 = _raw_http(self.port, "GET", path1, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        cookie1, csrf1 = self._extract_csrf(hdrs1, raw1)
        _, hdrs2, raw2 = _raw_http(self.port, "GET", path2, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        cookie2, csrf2 = self._extract_csrf(hdrs2, raw2)

        # Missing CSRF cookie -> 403
        code, _, _ = _raw_http(
            self.port,
            "POST",
            path1,
            headers={"Cf-Access-Jwt-Assertion": alice_jwt, "Content-Type": "application/x-www-form-urlencoded"},
            body=urllib.parse.urlencode({"csrf_token": csrf1, "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 403)

        # Missing form csrf_token -> 403
        code, _, _ = _raw_http(
            self.port,
            "POST",
            path1,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie1,
            },
            body=urllib.parse.urlencode({"decision": "approve"}).encode(),
        )
        self.assertEqual(code, 403)

        # Cross-job CSRF pair (Job 2's cookie+token posted to Job 1) -> 403
        code, _, _ = _raw_http(
            self.port,
            "POST",
            path1,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie2,
            },
            body=urllib.parse.urlencode({"csrf_token": csrf2, "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 403)

        # Cross-origin Origin header -> 403 even with fresh valid CSRF pair
        _, hdrs1b, raw1b = _raw_http(self.port, "GET", path1, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        cookie1b, csrf1b = self._extract_csrf(hdrs1b, raw1b)
        code, _, _ = _raw_http(
            self.port,
            "POST",
            path1,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie1b,
                "Origin": "https://evil.example",
            },
            body=urllib.parse.urlencode({"csrf_token": csrf1b, "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 403)

        # Both jobs remain pending_approval
        self.assertEqual(self.store.get_job(sc1["job_id"])["status"], "pending_approval")
        self.assertEqual(self.store.get_job(sc2["job_id"])["status"], "pending_approval")

    # ------------------------------------------------------------------
    # 5. 15-minute expiry
    # ------------------------------------------------------------------

    def test_pending_approval_expires_after_15_minutes(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")

        # User opens page at t=0
        code, hdrs, raw = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        self.assertEqual(code, 200)
        cookie_pair, csrf_tok = self._extract_csrf(hdrs, raw)

        # Advance clock past 15 minutes (901 seconds)
        self.now_val[0] += 901.0
        alice_jwt_later = self._access_jwt(email="alice@forecastingresearch.org")

        # POST after expiry -> 410 Gone, job marked expired and NEVER queued
        code_p, _, raw_p = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt_later,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "approve"}).encode(),
        )
        self.assertEqual(code_p, 410)
        self.assertIn("expired", raw_p.decode("utf-8").lower())
        self.assertEqual(self.store.get_job(job_id)["status"], "expired")

        # GET after expiry -> 410 Gone
        code_g, _, raw_g = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt_later})
        self.assertEqual(code_g, 410)
        self.assertIn("expired", raw_g.decode("utf-8").lower())

        # Worker never claims expired job
        self.assertIsNone(
            self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=1)
        )

    # ------------------------------------------------------------------
    # 6. confirm_over_budget removed & rejected everywhere
    # ------------------------------------------------------------------

    def test_confirm_over_budget_removed_and_rejected_everywhere(self) -> None:
        submit_tool = next(t for t in MCP_TOOLS if t["name"] == "submit_forecast")
        self.assertNotIn("confirm_over_budget", submit_tool["inputSchema"]["properties"])

        # MCP rejects confirm_over_budget=True and False
        at = self._issue_mcp_bearer("alice@forecastingresearch.org")
        for flag_val in (True, False):
            code, resp = self._mcp_call(
                at,
                "tools/call",
                {
                    "name": "submit_forecast",
                    "arguments": {
                        "project": "bio",
                        "title": "Flag test",
                        "questions": _make_questions(60),
                        "confirm_over_budget": flag_val,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(resp["result"]["isError"])
            self.assertEqual(resp["result"]["structuredContent"]["error"], "invalid_arguments")

        # Direct REST POST /v1/jobs rejects execution.confirm_over_budget=True and False
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        for flag_val in (True, False):
            spec = _make_spec(60)
            spec["execution"]["confirm_over_budget"] = flag_val
            code, _, raw = _raw_http(
                self.port,
                "POST",
                "/v1/jobs",
                headers={"Cf-Access-Jwt-Assertion": alice_jwt, "Content-Type": "application/json"},
                body=json.dumps(spec).encode("utf-8"),
            )
            self.assertEqual(code, 400)
            err = json.loads(raw.decode("utf-8"))
            self.assertEqual(err["error"], "invalid_spec")
            self.assertTrue(any("confirm_over_budget" in e for e in err["errors"]))

    # ------------------------------------------------------------------
    # 7. Monthly budget cap enforced at submit AND atomically at approve
    # ------------------------------------------------------------------

    def test_monthly_budget_cap_enforced_at_submit_and_approve(self) -> None:
        # 140 questions -> 4 * (0.85 + 140*0.20 + 0.15) = $116.00 (fits $200 alone, 2x = $232 > $200)
        sc1 = self._submit_over_50_via_mcp("alice@forecastingresearch.org", n_questions=140, title="Big 1")
        sc2 = self._submit_over_50_via_mcp("alice@forecastingresearch.org", n_questions=140, title="Big 2")
        self.assertEqual(sc1["estimated_cost_usd"], 116.0)
        self.assertEqual(sc2["estimated_cost_usd"], 116.0)

        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        path1 = urllib.parse.urlsplit(sc1["approve_url"]).path
        path2 = urllib.parse.urlsplit(sc2["approve_url"]).path

        # Open both approval pages before approving either
        _, h1, r1 = _raw_http(self.port, "GET", path1, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        c1, t1 = self._extract_csrf(h1, r1)
        _, h2, r2 = _raw_http(self.port, "GET", path2, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        c2, t2 = self._extract_csrf(h2, r2)

        # Approving Big 1 succeeds ($116 <= $200)
        code1, _, _ = _raw_http(
            self.port,
            "POST",
            path1,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": c1,
            },
            body=urllib.parse.urlencode({"csrf_token": t1, "decision": "approve"}).encode(),
        )
        self.assertEqual(code1, 200)
        self.assertEqual(self.store.get_job(sc1["job_id"])["status"], "queued")

        # Approving Big 2 atomically hits monthly cap ($116 + $116 = $232 > $200) -> 402
        code2, _, raw2 = _raw_http(
            self.port,
            "POST",
            path2,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": c2,
            },
            body=urllib.parse.urlencode({"csrf_token": t2, "decision": "approve"}).encode(),
        )
        self.assertEqual(code2, 402)
        self.assertIn("Monthly budget exceeded", raw2.decode("utf-8"))
        self.assertEqual(self.store.get_job(sc2["job_id"])["status"], "pending_approval")

    # ------------------------------------------------------------------
    # 8. Cancel via MCP while pending_approval invalidates approve link
    # ------------------------------------------------------------------

    def test_mcp_cancel_while_pending_approval(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        job_id = sc["job_id"]
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path

        at = self._issue_mcp_bearer("alice@forecastingresearch.org")
        code, resp = self._mcp_call(at, "tools/call", {"name": "cancel_forecast_job", "arguments": {"job_id": job_id}})
        self.assertEqual(code, 200)
        self.assertEqual(resp["result"]["structuredContent"]["status"], "canceled")
        self.assertEqual(resp["result"]["structuredContent"]["action"], "canceled")

        # Visiting approve link shows Canceled with no Approve form
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        code_g, _, raw_g = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        self.assertEqual(code_g, 200)
        self.assertIn("Forecast canceled", raw_g.decode("utf-8"))
        self.assertNotIn('value="approve"', raw_g.decode("utf-8"))

    # ------------------------------------------------------------------
    # 9. Legacy v1 SQLite database migration
    # ------------------------------------------------------------------

    def test_legacy_v1_sqlite_migration_preserves_rows_and_enables_approvals(self) -> None:
        legacy_db = self.tmp / "legacy_queue.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                caller_id TEXT NOT NULL,
                caller_name TEXT NOT NULL,
                project TEXT NOT NULL,
                title TEXT NOT NULL,
                mode TEXT NOT NULL,
                idempotency_key TEXT,
                spec_json TEXT NOT NULL,
                panel_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'partial', 'failed', 'canceled')),
                estimated_cost_usd REAL NOT NULL,
                actual_cost_usd REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                month_utc TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                worker_pid INTEGER,
                job_pgid INTEGER,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 2,
                error TEXT,
                archived_uri TEXT,
                UNIQUE (caller_id, idempotency_key)
            );
            CREATE TABLE job_models (
                job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                model_key TEXT NOT NULL,
                epoch_name TEXT NOT NULL,
                lab TEXT NOT NULL,
                pi_model TEXT NOT NULL,
                eci REAL,
                weight REAL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'canceled')),
                attempts INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                finished_at TEXT,
                elapsed_sec REAL NOT NULL DEFAULT 0.0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                research_cost_usd REAL NOT NULL DEFAULT 0.0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                PRIMARY KEY (job_id, model_key)
            );
            CREATE TABLE usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                month_utc TEXT NOT NULL,
                caller_id TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                model_key TEXT NOT NULL,
                source TEXT NOT NULL,
                cost_usd REAL NOT NULL,
                UNIQUE (job_id, model_key, source)
            );
            INSERT INTO jobs (
                job_id, caller_id, caller_name, project, title, mode, idempotency_key,
                spec_json, panel_json, status, estimated_cost_usd, actual_cost_usd,
                created_at, month_utc
            ) VALUES (
                'job_20261209T120000Z_abcdef1234', 'alice@forecastingresearch.org', 'fri-staff',
                'airo', 'Legacy Run', 'questions', 'legacy-1',
                '{"mode":"questions"}', '{"members":[]}', 'succeeded', 4.0, 3.25,
                '2026-12-09T12:00:00+00:00', '2026-12'
            );
            INSERT INTO job_models (job_id, model_key, epoch_name, lab, pi_model, status, cost_usd)
            VALUES ('job_20261209T120000Z_abcdef1234', 'anthropic_claude', 'Claude', 'Anthropic', 'anthropic/claude', 'succeeded', 3.25);
            INSERT INTO usage_ledger (recorded_at, month_utc, caller_id, job_id, model_key, source, cost_usd)
            VALUES ('2026-12-09T12:05:00+00:00', '2026-12', 'alice@forecastingresearch.org', 'job_20261209T120000Z_abcdef1234', 'anthropic_claude', 'model', 3.25);
        """)
        conn.commit()
        conn.close()

        # Opening with updated JobStore migrates seamlessly
        migrated = JobStore(legacy_db, now_fn=self.now_fn)
        legacy_job = migrated.get_job("job_20261209T120000Z_abcdef1234")
        self.assertIsNotNone(legacy_job)
        self.assertEqual(legacy_job["title"], "Legacy Run")
        self.assertEqual(legacy_job["actual_cost_usd"], 3.25)
        self.assertEqual(len(legacy_job["models"]), 1)

        # New pending_approval job inserts cleanly into migrated DB
        new_job, dedup = migrated.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=_make_spec(60),
            panel_info={"members": [{"key": "m1", "epoch_name": "M1", "lab": "L1", "pi_model": "l1/m1", "eci": 160.0, "weight": 1.0}]},
            estimated_cost_usd=52.0,
            monthly_budget_usd=200.0,
            initial_status="pending_approval",
        )
        self.assertFalse(dedup)
        self.assertEqual(new_job["status"], "pending_approval")
        self.assertTrue(new_job["approval_token"])

    # ------------------------------------------------------------------
    # 10. Estimate scaling (max_turns / max_retries / prompt size) & worker runtime cap
    # ------------------------------------------------------------------

    def test_estimate_scales_with_max_turns_max_retries_and_prompt_size(self) -> None:
        base_spec = {
            "schema_version": "1",
            "project": "raw-test",
            "title": "Raw prompt test",
            "mode": "raw_prompt",
            "prompt": "Forecast these cells.",
            "cell_schema": {"type": "object"},
            "key_fields": ["id"],
            "allowed_keys": [f"c{i}" for i in range(10)],
            "ensemble": {"rule": "rule_b", "require_all_keys": False},
            "research": {"backend": "exa", "min_research": 0},
            "execution": {"batch_mode": "batched", "max_turns": 100, "max_retries": 2},
        }
        est_default = estimate_job_cost(base_spec, panel_size=4)
        self.assertEqual(est_default["breakdown"]["turn_scale"], 1.0)
        self.assertEqual(est_default["breakdown"]["retry_scale"], 1.0)
        self.assertLess(est_default["estimated_cost_usd"], 50.0)

        # Dialing max_turns=500 (5x) and max_retries=5 (2x) scales estimate 10x -> forces approval >$50!
        heavy_spec = json.loads(json.dumps(base_spec))
        heavy_spec["execution"]["max_turns"] = 500
        heavy_spec["execution"]["max_retries"] = 5
        est_heavy = estimate_job_cost(heavy_spec, panel_size=4)
        self.assertEqual(est_heavy["breakdown"]["turn_scale"], 5.0)
        self.assertEqual(est_heavy["breakdown"]["retry_scale"], 2.0)
        self.assertAlmostEqual(est_heavy["estimated_cost_usd"], est_default["estimated_cost_usd"] * 10.0, places=2)
        self.assertGreater(est_heavy["estimated_cost_usd"], 50.0)

        # Submitting heavy raw_prompt via REST API is held in pending_approval instead of sneaking under $50
        svc_jwt = self._access_jwt(common_name="cos-main-token.access")
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(heavy_spec).encode("utf-8"),
        )
        self.assertEqual(code, 202)
        resp = json.loads(raw.decode("utf-8"))
        self.assertEqual(resp["status"], "pending_approval")
        self.assertGreater(resp["estimated_cost_usd"], 50.0)

        # Workspace mode also scales with max_turns above 150 and workspace seed payloads above 100 KB
        ws_base_spec = {
            "schema_version": "1",
            "project": "ws-test",
            "title": "Workspace test",
            "mode": "workspace",
            "prompt": "Run analysis.",
            "workspace": {"files": {"data.txt": "x" * 100}},
            "execution": {"batch_mode": "batched", "max_turns": 150, "max_retries": 2},
        }
        est_ws_base = estimate_job_cost(ws_base_spec, panel_size=4)
        self.assertEqual(est_ws_base["breakdown"]["turn_scale"], 1.0)

        # Raw prompt payload threshold (20_000 chars): exact boundary adds $0, >20_000 chars scales upward
        raw_at_threshold = json.loads(json.dumps(base_spec))
        raw_at_threshold["prompt"] = "p" * 20_000
        est_raw_at = estimate_job_cost(raw_at_threshold, panel_size=4)
        self.assertEqual(est_raw_at["estimated_cost_usd"], est_default["estimated_cost_usd"])

        raw_oversized = json.loads(json.dumps(base_spec))
        raw_oversized["prompt"] = "p" * 120_000  # +100_000 chars -> +$1.50/model -> +$6.00 for panel_size=4
        est_raw_big = estimate_job_cost(raw_oversized, panel_size=4)
        self.assertGreater(est_raw_big["estimated_cost_usd"], est_default["estimated_cost_usd"])
        self.assertAlmostEqual(
            est_raw_big["estimated_cost_usd"] - est_default["estimated_cost_usd"],
            6.0,
            places=2,
        )

        # Workspace seed payload threshold (100_000 bytes): exact boundary adds $0, >100_000 bytes scales upward
        ws_at_threshold = json.loads(json.dumps(ws_base_spec))
        ws_at_threshold["workspace"]["files"]["data.txt"] = "x" * 100_000
        est_ws_at = estimate_job_cost(ws_at_threshold, panel_size=4)
        self.assertEqual(est_ws_at["estimated_cost_usd"], est_ws_base["estimated_cost_usd"])

        ws_oversized = json.loads(json.dumps(ws_base_spec))
        ws_oversized["workspace"]["files"]["data.txt"] = "x" * 300_000  # +200 KB -> +$1.00/model -> +$4.00 for panel_size=4
        est_ws_big = estimate_job_cost(ws_oversized, panel_size=4)
        self.assertGreater(est_ws_big["estimated_cost_usd"], est_ws_base["estimated_cost_usd"])
        self.assertAlmostEqual(
            est_ws_big["estimated_cost_usd"] - est_ws_base["estimated_cost_usd"],
            4.0,
            places=2,
        )

        # Base64-encoded workspace seed crossing 100 KB also scales upward
        ws_b64_oversized = json.loads(json.dumps(ws_base_spec))
        ws_b64_oversized["workspace"]["files"]["blob.bin"] = {
            "encoding": "base64",
            "content": base64.b64encode(b"z" * 300_000).decode("ascii"),
        }
        est_ws_b64 = estimate_job_cost(ws_b64_oversized, panel_size=4)
        self.assertGreater(est_ws_b64["estimated_cost_usd"], est_ws_base["estimated_cost_usd"])

        # Combining workspace max_turns=450 (3x) with default or oversized seed forces approval >$50
        ws_spec = json.loads(json.dumps(ws_base_spec))
        ws_spec["execution"]["max_turns"] = 450
        est_ws = estimate_job_cost(ws_spec, panel_size=4)
        self.assertEqual(est_ws["breakdown"]["turn_scale"], 3.0)
        self.assertGreater(est_ws["estimated_cost_usd"], 50.0)

        # Values above the old 500 cap (e.g. 600) are valid and scale above the reference baseline
        ws_high = json.loads(json.dumps(ws_base_spec))
        ws_high["execution"]["max_turns"] = 600
        norm_ws_high = validate_job_spec(ws_high)
        self.assertEqual(norm_ws_high["execution"]["max_turns"], 600)
        est_ws_high = estimate_job_cost(norm_ws_high, panel_size=4)
        self.assertEqual(est_ws_high["breakdown"]["turn_scale"], 4.0)
        self.assertAlmostEqual(est_ws_high["estimated_cost_usd"], est_ws_base["estimated_cost_usd"] * 4.0, places=2)

    def test_unlimited_max_turns_estimates_approval_threshold_and_runtime_cap(self) -> None:
        # 1. Unlimited (unset max_turns) stays at turn_scale=1.0 and under $50 for ordinary 4-model jobs in every mode
        typical_specs = {
            "questions": (
                validate_job_spec({
                    "schema_version": "1",
                    "project": "u-q",
                    "title": "Typical 5-question batch",
                    "mode": "questions",
                    "questions": [
                        {"id": f"q{i}", "question": f"Will event {i} occur?", "answer_type": "binary"}
                        for i in range(5)
                    ],
                }),
                100,
                8.00,
            ),
            "raw_prompt": (
                validate_job_spec({
                    "schema_version": "1",
                    "project": "u-raw",
                    "title": "Typical 10-cell raw prompt",
                    "mode": "raw_prompt",
                    "prompt": "Forecast 10 cells.",
                    "cell_schema": {"type": "object"},
                    "key_fields": ["id"],
                    "allowed_keys": [f"c{i}" for i in range(10)],
                }),
                100,
                12.00,
            ),
            "workspace": (
                validate_job_spec({
                    "schema_version": "1",
                    "project": "u-ws",
                    "title": "Typical workspace job",
                    "mode": "workspace",
                    "prompt": "Analyze and forecast.",
                    "workspace": {"files": {"README.md": "instructions"}},
                }),
                150,
                33.20,
            ),
            "quorum": (
                validate_job_spec({
                    "schema_version": "1",
                    "project": "u-qrm",
                    "title": "Typical quorum survey",
                    "mode": "quorum",
                    "quorum": {"url": "https://quorumapp.com/?sid=42"},
                }),
                120,
                27.00,
            ),
        }
        for mode, (spec, ref_turns, expected_usd) in typical_specs.items():
            with self.subTest(mode=mode):
                self.assertIsNone(spec["execution"]["max_turns"])
                est = estimate_job_cost(spec, panel_size=4)
                self.assertIsNone(est["breakdown"]["max_turns"])
                self.assertEqual(est["breakdown"]["reference_turns"], ref_turns)
                self.assertEqual(est["breakdown"]["turn_scale"], 1.0)
                self.assertAlmostEqual(est["estimated_cost_usd"], expected_usd, places=2)
                self.assertLess(est["estimated_cost_usd"], 50.0)

        # 2. Approval threshold (>$50) still works for unlimited jobs:
        #    normal unlimited questions job queues immediately; large unlimited batch is held in pending_approval
        svc_jwt = self._access_jwt(common_name="cos-main-token.access")
        small_q = {
            "schema_version": "1",
            "project": "u-small",
            "title": "Small unlimited batch",
            "mode": "questions",
            "questions": [{"id": "q1", "question": "Will X happen?", "answer_type": "binary"}],
        }
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(small_q).encode("utf-8"),
        )
        self.assertEqual(code, 202)
        small_resp = json.loads(raw.decode("utf-8"))
        self.assertEqual(small_resp["status"], "queued")
        self.assertLess(small_resp["estimated_cost_usd"], 50.0)

        big_q = {
            "schema_version": "1",
            "project": "u-big",
            "title": "Large unlimited batch over $50",
            "mode": "questions",
            "questions": [
                {"id": f"q{i}", "question": f"Will event {i} happen?", "answer_type": "binary"}
                for i in range(60)
            ],
        }
        code2, _, raw2 = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_q).encode("utf-8"),
        )
        self.assertEqual(code2, 202)
        big_resp = json.loads(raw2.decode("utf-8"))
        self.assertEqual(big_resp["status"], "pending_approval")
        self.assertGreater(big_resp["estimated_cost_usd"], 50.0)
        self.assertTrue(big_resp.get("approve_url"))

        # 3. Worker running-cost cancel (1.5x with $50 floor -> $75 cap) still allows a long unlimited job
        #    spending $40 and cancels a runaway unlimited job exceeding $75.
        ws_ok_spec = validate_job_spec({
            "schema_version": "1",
            "project": "u-ws-ok",
            "title": "Long unlimited workspace job",
            "mode": "workspace",
            "prompt": "Analyze.",
            "workspace": {"files": {"README.md": "ok"}, "allow_python": False},
        })
        ws_est = estimate_job_cost(ws_ok_spec, panel_size=4)["estimated_cost_usd"]
        job_ok, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=ws_ok_spec,
            panel_info=self._panel_members(4),
            estimated_cost_usd=ws_est,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=77701)
        seen_mt_ok: list[int] = []

        def fake_long_ok(_model_id, *_args, **kwargs):
            seen_mt_ok.append(kwargs["max_turns"])
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 180, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 10.0},
                "evidence": [],
                "cells": {},
                "answer": {"rationale": "long run complete"},
            }

        st_ok = execute_job(
            job_ok["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_long_ok,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(st_ok, "succeeded")
        self.assertEqual(seen_mt_ok, [0, 0, 0, 0])

        # Runaway unlimited per-question job exceeding $75 cap gets canceled before remaining calls
        pq_spec = validate_job_spec({
            "schema_version": "1",
            "project": "u-runaway",
            "title": "Runaway unlimited job",
            "mode": "questions",
            "questions": [
                {"id": f"q{i}", "question": f"Q{i}?", "answer_type": "binary"}
                for i in range(4)
            ],
            "execution": {"batch_mode": "per_question"},
        })
        self.assertIsNone(pq_spec["execution"]["max_turns"])
        job_runaway, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=pq_spec,
            panel_info=self._panel_members(1),
            estimated_cost_usd=estimate_job_cost(pq_spec, panel_size=1)["estimated_cost_usd"],
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=77702)
        runaway_calls: list[int] = []

        def fake_runaway(_model_id, *_args, **kwargs):
            runaway_calls.append(kwargs["max_turns"])
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 200, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 40.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        st_runaway = execute_job(
            job_runaway["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_runaway,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(st_runaway, "canceled")
        self.assertEqual(runaway_calls, [0, 0])
        done_runaway = self.store.get_job(job_runaway["job_id"])
        self.assertIn("Runtime cost cap exceeded", done_runaway["error"] or "")

    @staticmethod
    def _panel_members(count: int = 4) -> dict:
        all_members = [
            {
                "key": "anthropic_opus",
                "label": "Claude",
                "epoch_name": "Claude Opus 5.5",
                "lab": "Anthropic",
                "pi_model": "anthropic/claude-opus-5-5",
                "model": "anthropic/claude-opus-5-5",
                "eci": 168.0,
                "weight": 0.25,
            },
            {
                "key": "openai_gpt6",
                "label": "GPT",
                "epoch_name": "GPT-6 Astra",
                "lab": "OpenAI",
                "pi_model": "openai/gpt-6-astra",
                "model": "openai/gpt-6-astra",
                "eci": 166.0,
                "weight": 0.25,
            },
            {
                "key": "google_gemini",
                "label": "Gemini",
                "epoch_name": "Gemini 3.1 Pro",
                "lab": "Google DeepMind",
                "pi_model": "google/gemini-3-1-pro",
                "model": "google/gemini-3-1-pro",
                "eci": 162.0,
                "weight": 0.25,
            },
            {
                "key": "xai_grok",
                "label": "Grok",
                "epoch_name": "Grok 4.20",
                "lab": "xAI",
                "pi_model": "xai/grok-4-20",
                "model": "xai/grok-4-20",
                "eci": 158.0,
                "weight": 0.25,
            },
        ]
        chosen = all_members[:count]
        w = round(1.0 / len(chosen), 6)
        return {
            "rule": "rule_b",
            "members": [{**m, "weight": w} for m in chosen],
        }

    def test_worker_runtime_cost_cap_allows_normal_small_jobs_under_auto_approve_floor(self) -> None:
        # Normal 1-question (est $4.80) and 3-question (est $6.40) default 4-model jobs
        # spending $8-$12 total MUST complete (floor at $50 auto_approve_usd -> $75 cap).
        panel_info = self._panel_members(4)
        for n_questions, cost_per_model, expected_total in [(1, 2.5, 10.0), (3, 3.0, 12.0)]:
            spec = validate_job_spec(_make_spec(n_questions, title=f"Normal {n_questions}-q forecast"))
            est = estimate_job_cost(spec, panel_size=4)["estimated_cost_usd"]
            self.assertLess(est, 10.0)
            self.assertGreater(expected_total, est * 1.5)  # would have been canceled without floor!

            job, _ = self.store.create_job(
                caller_id="alice@forecastingresearch.org",
                caller_name="fri-staff",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=est,
                monthly_budget_usd=200.0,
                initial_status="queued",
            )
            claimed = self.store.claim_next_job(
                global_max_concurrent=2,
                caller_max_concurrent_fn=lambda _c: 2,
                worker_pid=10100 + n_questions,
            )
            self.assertIsNotNone(claimed)

            calls = []

            def fake_normal_run(model_id, *_args, _cost=cost_per_model, **kwargs):
                calls.append(model_id)
                cells = {}
                for key in kwargs["allowed_keys"]:
                    qid, _, horizon = key.partition("|")
                    cells[key] = {"question_id": qid, "horizon": horizon, "probability": 0.6}
                return {
                    "rc": 0,
                    "seconds": 0.01,
                    "usage": {"turns": 4, "input_tokens": 1000, "output_tokens": 500, "cost_usd": _cost},
                    "evidence": [],
                    "cells": cells,
                    "answer": {},
                }

            final_status = execute_job(
                job["job_id"],
                store=self.store,
                jobs_dir=self.jobs_dir,
                env_file=self.env_file,
                eci_dir=self.eci_dir,
                baseline_runner=fake_normal_run,
                runtime_cost_cap_multiplier=1.5,
                callers=self.callers,
            )
            self.assertEqual(final_status, "succeeded")
            self.assertEqual(len(calls), 4)
            done = self.store.get_job(job["job_id"])
            self.assertEqual(done["status"], "succeeded")
            self.assertIsNone(done["error"])
            self.assertAlmostEqual(done["actual_cost_usd"], expected_total, places=4)
            result = json.loads((self.jobs_dir / job["job_id"] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(len(result["items"]), n_questions)
            for item in result["items"]:
                self.assertEqual(len(item["models_reporting"]), 4)
                self.assertAlmostEqual(item["aggregate"]["probability"], 0.6, places=4)

    def test_worker_runtime_cost_cap_cancels_runaway_job_and_blocks_requeue(self) -> None:
        # Sub-$50 job (est $10.00, default auto_approve_usd=$50.00) -> 1.5x runtime cap = $75.00
        spec = validate_job_spec(_make_spec(4, title="Runaway sub-50 per-question job"))
        spec["execution"]["batch_mode"] = "per_question"
        panel_1 = self._panel_members(1)
        job, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_1,
            estimated_cost_usd=10.0,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        claimed = self.store.claim_next_job(
            global_max_concurrent=2,
            caller_max_concurrent_fn=lambda _c: 2,
            worker_pid=11111,
        )
        self.assertIsNotNone(claimed)

        # Each question call costs $40.00: call 1 ($40 <= $75) runs, call 2 ($80 > $75) trips cap, calls 3 & 4 never run!
        call_count = [0]

        def fake_expensive_run(*_args, **kwargs):
            call_count[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 5, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 40.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        final_status = execute_job(
            job["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_expensive_run,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(final_status, "canceled")
        self.assertEqual(call_count[0], 2)  # Aborted after 2nd call ($80 > $75 cap), skipped calls 3 & 4!
        done = self.store.get_job(job["job_id"])
        self.assertEqual(done["status"], "canceled")
        self.assertIn("Runtime cost cap exceeded", done["error"])
        self.assertIn("$75.00 cap", done["error"])

        # Crash reconciliation with 2-model panel:
        # (a) unfinished sub-$50 job with $18.50 spent (<= $75 floor) is requeued (not canceled)
        panel_2 = self._panel_members(2)
        job_under, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_2,
            estimated_cost_usd=10.0,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=22221)
        ckpt_dir_u = self.jobs_dir / job_under["job_id"] / "models"
        ckpt_dir_u.mkdir(parents=True, exist_ok=True)
        (ckpt_dir_u / "anthropic_opus.json").write_text(
            json.dumps({
                "model_key": "anthropic_opus",
                "status": "succeeded",
                "cost_usd": 18.5,
                "research_cost_usd": 0.0,
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "cells": {},
            }),
            encoding="utf-8",
        )
        actions_u = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
            caller_auto_approve_fn=lambda cid: self.callers.policy_for_caller_id(cid).auto_approve_usd,
        )
        self.assertEqual(actions_u[0]["action"], "requeued")
        self.assertEqual(self.store.get_job(job_under["job_id"])["status"], "queued")
        self.store.request_cancel(job_under["job_id"], caller_id="alice@forecastingresearch.org")

        # (b) unfinished sub-$50 job with $80.00 spent (> $75 cap) is canceled and NOT requeued
        job2, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_2,
            estimated_cost_usd=10.0,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=22222)
        ckpt_dir = self.jobs_dir / job2["job_id"] / "models"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        (ckpt_dir / "anthropic_opus.json").write_text(
            json.dumps({
                "model_key": "anthropic_opus",
                "status": "succeeded",
                "cost_usd": 80.0,
                "research_cost_usd": 0.0,
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "cells": {},
            }),
            encoding="utf-8",
        )
        actions = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions[0]["action"], "canceled")
        done2 = self.store.get_job(job2["job_id"])
        self.assertEqual(done2["status"], "canceled")
        self.assertIn("Runtime cost cap exceeded", done2["error"])

        # (c) Caller with custom auto_approve_usd=$8.00 gets max($4.80, $8.00) * 1.5 = $12.00 cap
        job_low, _ = self.store.create_job(
            caller_id="exact50@forecastingresearch.org",
            caller_name="exact-boundary",
            spec=spec,
            panel_info=panel_1,
            estimated_cost_usd=4.8,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        # Verify ForecastWorker passes caller's --auto-approve-usd to the job subprocess
        worker = ForecastWorker(
            store=self.store,
            jobs_dir=self.jobs_dir,
            callers=self.callers,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
        )
        captured_cmd: list[str] = []

        class _DummyProc:
            pid = 88881

            def poll(self):
                return None

        orig_popen = subprocess.Popen
        try:
            def _capture_popen(cmd, **_kw):
                captured_cmd.extend(cmd)
                return _DummyProc()

            subprocess.Popen = _capture_popen  # type: ignore[assignment]
            worker._spawn_job_subprocess(job_low["job_id"])
        finally:
            subprocess.Popen = orig_popen  # type: ignore[assignment]
        self.assertIn("--auto-approve-usd", captured_cmd)
        idx_flag = captured_cmd.index("--auto-approve-usd")
        self.assertEqual(float(captured_cmd[idx_flag + 1]), 8.0)

        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=22223)
        low_calls = [0]

        def fake_low_cap_run(*_args, **kwargs):
            low_calls[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 3, "input_tokens": 500, "output_tokens": 200, "cost_usd": 7.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        low_status = execute_job(
            job_low["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_low_cap_run,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(low_status, "canceled")
        self.assertEqual(low_calls[0], 2)  # $7 <= $12, $14 > $12 cap -> skipped calls 3 & 4
        self.assertIn("$12.00 cap", self.store.get_job(job_low["job_id"])["error"])

    def test_worker_runtime_cost_cap_enforces_multiplier_for_approved_over_50_job(self) -> None:
        # Approved >$50 job (est $100.00, auto_approve_usd=$50.00) keeps 1.5x estimate = $150.00 cap
        spec = validate_job_spec(_make_spec(4, title="Approved $100 job"))
        spec["execution"]["batch_mode"] = "per_question"
        panel_1 = self._panel_members(1)
        job, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_1,
            estimated_cost_usd=100.0,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=33331)

        # $60/call: call 1 ($60 <= $150), call 2 ($120 <= $150; NOT stopped at $75!), call 3 ($180 > $150) stops call 4
        call_count = [0]

        def fake_large_run(*_args, **kwargs):
            call_count[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 10, "input_tokens": 2000, "output_tokens": 1000, "cost_usd": 60.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        status = execute_job(
            job["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_large_run,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(status, "canceled")
        self.assertEqual(call_count[0], 3)
        done = self.store.get_job(job["job_id"])
        self.assertIn("Runtime cost cap exceeded", done["error"])
        self.assertIn("$150.00 cap", done["error"])
        self.assertIn("1.5x estimate $100.00", done["error"])

        # Reconcile dead running $100-estimate job: $100 spent requeues, $155 spent cancels
        panel_2 = self._panel_members(2)
        job_ok, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_2,
            estimated_cost_usd=100.0,
            monthly_budget_usd=1000.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=33332)
        ckpt_ok = self.jobs_dir / job_ok["job_id"] / "models"
        ckpt_ok.mkdir(parents=True, exist_ok=True)
        (ckpt_ok / "anthropic_opus.json").write_text(
            json.dumps({
                "model_key": "anthropic_opus",
                "status": "succeeded",
                "cost_usd": 100.0,
                "research_cost_usd": 0.0,
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "cells": {},
            }),
            encoding="utf-8",
        )
        actions_ok = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions_ok[0]["action"], "requeued")
        self.store.request_cancel(job_ok["job_id"], caller_id="alice@forecastingresearch.org")

        job_over, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_2,
            estimated_cost_usd=100.0,
            monthly_budget_usd=1000.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=33333)
        ckpt_over = self.jobs_dir / job_over["job_id"] / "models"
        ckpt_over.mkdir(parents=True, exist_ok=True)
        (ckpt_over / "anthropic_opus.json").write_text(
            json.dumps({
                "model_key": "anthropic_opus",
                "status": "succeeded",
                "cost_usd": 155.0,
                "research_cost_usd": 0.0,
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "cells": {},
            }),
            encoding="utf-8",
        )
        actions_over = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions_over[0]["action"], "canceled")
        self.assertIn("$150.00 cap", self.store.get_job(job_over["job_id"])["error"])

    def test_worker_runtime_cost_cap_preserves_already_completed_final_call(self) -> None:
        # Case A: Single-model batched job (1 call total) whose sole call spends $80 (> $75 cap)
        # MUST NOT be discarded or canceled — no further calls remain.
        spec_1 = validate_job_spec(_make_spec(1, title="Single-call final over cap"))
        panel_1 = self._panel_members(1)
        job_a, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_1,
            panel_info=panel_1,
            estimated_cost_usd=4.8,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44441)

        def fake_single_expensive(*_args, **kwargs):
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 10, "input_tokens": 2000, "output_tokens": 1000, "cost_usd": 80.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.73}},
                "answer": {},
            }

        status_a = execute_job(
            job_a["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_single_expensive,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_a, "succeeded")
        done_a = self.store.get_job(job_a["job_id"])
        self.assertEqual(done_a["status"], "succeeded")
        self.assertIsNone(done_a["error"])
        self.assertFalse(done_a["cancel_requested"])
        res_a = json.loads((self.jobs_dir / job_a["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(res_a["items"][0]["aggregate"]["probability"], 0.73, places=4)

        # Case B: Single-model 4-question per_question job where calls 1..3 spend $20 each ($60 <= $75)
        # and the 4th (final) call spends $20 ($80 > $75) -> keeps all 4 results, status == succeeded!
        spec_4 = validate_job_spec(_make_spec(4, title="Per-question final call over cap"))
        spec_4["execution"]["batch_mode"] = "per_question"
        job_b, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_4,
            panel_info=panel_1,
            estimated_cost_usd=10.0,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44442)
        b_calls = [0]

        def fake_per_q_final_over(*_args, **kwargs):
            b_calls[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 5, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 20.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.65}},
                "answer": {},
            }

        status_b = execute_job(
            job_b["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_per_q_final_over,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_b, "succeeded")
        self.assertEqual(b_calls[0], 4)
        res_b = json.loads((self.jobs_dir / job_b["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(res_b["items"]), 4)
        for item in res_b["items"]:
            self.assertAlmostEqual(item["aggregate"]["probability"], 0.65, places=4)

        # Case C: 4-model batched job where first 3 models spend $20 each ($60) and the 4th (final)
        # model spends $20 ($80 > $75) -> keeps all 4 models' results, status == succeeded!
        panel_4 = self._panel_members(4)
        job_c, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_1,
            panel_info=panel_4,
            estimated_cost_usd=4.8,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44443)
        c_first3_done = threading.Event()
        c_lock = threading.Lock()
        c_done_n = [0]

        def fake_4model_last_over(model_id, *_args, **kwargs):
            if "grok" in model_id:
                c_first3_done.wait(timeout=5.0)
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            res = {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 5, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 20.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.55}},
                "answer": {},
            }
            if "grok" not in model_id:
                with c_lock:
                    c_done_n[0] += 1
                    if c_done_n[0] == 3:
                        c_first3_done.set()
            return res

        status_c = execute_job(
            job_c["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_4model_last_over,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_c, "succeeded")
        res_c = json.loads((self.jobs_dir / job_c["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(res_c["items"][0]["models_reporting"]), 4)
        self.assertAlmostEqual(res_c["items"][0]["aggregate"]["probability"], 0.55, places=4)

        # Case D: 2-model batched job where model 1 finishes at $80 (> $75) while model 2 is still running:
        # model 1's completed cells are KEPT (status=succeeded), model 2 is canceled, job status=canceled.
        panel_2 = self._panel_members(2)
        job_d, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_1,
            panel_info=panel_2,
            estimated_cost_usd=4.8,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44444)
        cancel_ev_d = threading.Event()
        m2_started = threading.Event()

        def fake_2model_mid_cap(model_id, *_args, **kwargs):
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            if "anthropic" in model_id:
                m2_started.wait(timeout=5.0)
                return {
                    "rc": 0,
                    "seconds": 0.01,
                    "usage": {"turns": 8, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 80.0},
                    "evidence": [],
                    "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.81}},
                    "answer": {},
                }
            m2_started.set()
            cancel_ev_d.wait(timeout=5.0)
            return {
                "rc": -15,
                "seconds": 0.05,
                "usage": {"turns": 1, "cost_usd": 0.0},
                "evidence": [],
                "cells": {},
                "answer": {},
            }

        status_d = execute_job(
            job_d["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_2model_mid_cap,
            cancel_event=cancel_ev_d,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_d, "canceled")
        ckpt_m1 = json.loads((self.jobs_dir / job_d["job_id"] / "models" / "anthropic_opus.json").read_text(encoding="utf-8"))
        self.assertEqual(ckpt_m1["status"], "succeeded")
        self.assertIn("q0|2028-12-31", ckpt_m1["cells"])
        res_d = json.loads((self.jobs_dir / job_d["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res_d["items"][0]["models_reporting"], ["anthropic_opus"])
        self.assertAlmostEqual(res_d["items"][0]["aggregate"]["probability"], 0.81, places=4)

        # Case E: reconcile_dead_running_jobs does NOT cancel a dead job whose models ALL already succeeded
        # on disk even when reconciled cost exceeds the cap.
        job_e, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_1,
            panel_info=panel_1,
            estimated_cost_usd=4.8,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44445)
        ckpt_e = self.jobs_dir / job_e["job_id"] / "models"
        ckpt_e.mkdir(parents=True, exist_ok=True)
        (ckpt_e / "anthropic_opus.json").write_text(
            json.dumps({
                "model_key": "anthropic_opus",
                "label": "Claude",
                "epoch_name": "Claude Opus 5.5",
                "lab": "Anthropic",
                "pi_model": "anthropic/claude-opus-5-5",
                "eci": 168.0,
                "weight": 1.0,
                "status": "succeeded",
                "cost_usd": 82.0,
                "research_cost_usd": 0.0,
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "cells": {"q0|2028-12-31": {"question_id": "q0", "horizon": "2028-12-31", "probability": 0.42}},
            }),
            encoding="utf-8",
        )
        actions_e = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions_e[0]["action"], "requeued")
        self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=44446)
        invoked_e = []
        status_e = execute_job(
            job_e["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=lambda *a, **kw: invoked_e.append(a),
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_e, "succeeded")
        self.assertEqual(invoked_e, [])  # 0 new calls made; finished result preserved!
        res_e = json.loads((self.jobs_dir / job_e["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(res_e["items"][0]["aggregate"]["probability"], 0.42, places=4)

    # ------------------------------------------------------------------
    # 11. Require public_url in prod (never build approve_url from Host header)
    # ------------------------------------------------------------------

    def test_public_url_required_and_host_header_never_used_for_approve_url(self) -> None:
        # App without public_url and without mcp_oauth MUST fail closed (503), never trusting Host header!
        no_pub_app = ForecastApp(
            store=self.store,
            jobs_dir=self.jobs_dir,
            callers=self.callers,
            verifier=self.access_verifier,
            eci_dir=self.eci_dir,
            env_file=self.env_file,
            mcp_oauth=None,
            public_url=None,
            now_fn=self.now_fn,
        )
        no_pub_srv = ForecastHTTPServer(("127.0.0.1", 0), no_pub_app)
        no_pub_port = no_pub_srv.server_address[1]
        t = threading.Thread(target=no_pub_srv.serve_forever, daemon=True)
        t.start()
        try:
            alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
            code, _, raw = _raw_http(
                no_pub_port,
                "POST",
                "/v1/jobs",
                host="evil.example",
                headers={"Cf-Access-Jwt-Assertion": alice_jwt, "Content-Type": "application/json"},
                body=json.dumps(_make_spec(60)).encode("utf-8"),
            )
            self.assertEqual(code, 503)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "approval_url_not_configured")
        finally:
            no_pub_srv.shutdown()
            no_pub_srv.server_close()
            t.join(timeout=5)

        # Production startup via server_main() without public_url (and without mcp_env_file) refuses to start (exit 2)
        rc = server_main([
            "--config", str(self.tmp / "nonexistent.json"),
            "--jobs-dir", str(self.jobs_dir),
            "--db", str(self.db_path),
            "--callers", str(self.callers_path),
            "--access-team-domain", self.access_team,
            "--access-aud", self.access_aud,
        ])
        self.assertEqual(rc, 2)

    # ------------------------------------------------------------------
    # 12. Minor review hardening: Origin scheme check, month rollover display, split Cookie headers
    # ------------------------------------------------------------------

    def test_origin_scheme_mismatch_month_rollover_display_and_split_cookie_headers(self) -> None:
        # 1) Origin scheme mismatch: http://forecast.fri-edge.org MUST NOT match https://forecast.fri-edge.org
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        _, hdrs, raw = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
        cookie_pair, csrf_tok = self._extract_csrf(hdrs, raw)

        code_http_orig, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": alice_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
                "Origin": "http://forecast.fri-edge.org",
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_http_orig, 403)
        self.assertEqual(self.store.get_job(sc["job_id"])["status"], "pending_approval")

        # 2) Month-rollover display consistency in handle_approval_get:
        # Hold job on Nov 30 23:55, advance to Dec 1 00:05 with $120 already committed in December ->
        # GET /approve/<token> must display December's remaining budget ($80.00), matching decide_approval!
        self.now_val[0] = datetime(2026, 11, 30, 23, 55, tzinfo=timezone.utc).timestamp()
        sc_roll = self._submit_over_50_via_mcp("bob@forecastingresearch.org", n_questions=60, title="Rollover Job")
        roll_path = urllib.parse.urlsplit(sc_roll["approve_url"]).path

        self.now_val[0] = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp()
        self.store.create_job(
            caller_id="bob@forecastingresearch.org",
            caller_name="fri-staff",
            spec=_make_spec(10, title="Dec committed"),
            panel_info={"members": [{"key": "m1", "epoch_name": "M1", "lab": "L1", "pi_model": "l1/m1", "eci": 160.0, "weight": 1.0}]},
            estimated_cost_usd=120.0,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        self.now_val[0] = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc).timestamp()
        bob_jwt = self._access_jwt(email="bob@forecastingresearch.org")
        code_r, _, raw_r = _raw_http(self.port, "GET", roll_path, headers={"Cf-Access-Jwt-Assertion": bob_jwt})
        self.assertEqual(code_r, 200)
        self.assertIn("$80.00 / $200.00", raw_r.decode("utf-8"))

        # 3) Multi-header Cookie parsing (HTTP/2 / proxy split Cookie headers)
        msg = Message()
        msg.add_header("Cookie", "other=1")
        msg.add_header("Cookie", "CF_Authorization=jwt-from-second-header")
        msg.add_header("Cookie", "__Host-fri_approve_csrf=csrf-from-third-header")
        self.assertEqual(extract_jwt_from_headers(msg), "jwt-from-second-header")
        self.assertEqual(_extract_cookie(msg, "__Host-fri_approve_csrf"), "csrf-from-third-header")

    # ------------------------------------------------------------------
    # 13. Optional separate Cloudflare Access AUD for /approve/*
    # ------------------------------------------------------------------

    def test_optional_separate_approval_access_aud(self) -> None:
        approval_aud = "separate-approval-app-aud"
        self.app.approval_verifier = AccessJWTVerifier(
            self.access_team,
            approval_aud,
            jwks_provider=self.access_verifier.jwks,
            now_fn=self.now_fn,
        )
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org")
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path

        api_jwt = self._access_jwt(email="alice@forecastingresearch.org", aud=self.access_aud)
        approval_jwt = self._access_jwt(email="alice@forecastingresearch.org", aud=approval_aud)

        # API JWT works on /v1/health, but is REJECTED (403) on /approve/*
        code_h1, _, _ = _raw_http(self.port, "GET", "/v1/health", headers={"Cf-Access-Jwt-Assertion": api_jwt})
        self.assertEqual(code_h1, 200)
        code_ag1, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": api_jwt})
        self.assertEqual(code_ag1, 403)

        # Approval JWT is REJECTED (403) on /v1/health, and ACCEPTED on GET + POST /approve/*
        code_h2, _, _ = _raw_http(self.port, "GET", "/v1/health", headers={"Cf-Access-Jwt-Assertion": approval_jwt})
        self.assertEqual(code_h2, 403)
        code_ag2, hdrs, raw = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": approval_jwt})
        self.assertEqual(code_ag2, 200)
        cookie_pair, csrf_tok = self._extract_csrf(hdrs, raw)
        code_ap, _, _ = _raw_http(
            self.port,
            "POST",
            approve_path,
            headers={
                "Cf-Access-Jwt-Assertion": approval_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_pair,
                "Origin": "https://forecast.fri-edge.org",
            },
            body=urllib.parse.urlencode({"csrf_token": csrf_tok, "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_ap, 200)
        self.assertEqual(self.store.get_job(sc["job_id"])["status"], "queued")

    # ------------------------------------------------------------------
    # 14. Defensive migration for earlier job_approvals schema (plaintext token -> approver_id)
    # ------------------------------------------------------------------

    def test_legacy_job_approvals_migration_adds_approver_id_and_scrubs_plaintext_token(self) -> None:
        old_db = self.tmp / "old_approvals_queue.db"
        raw_secret = "plaintext_approval_token_must_be_scrubbed_123456"
        tok_hash = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
        now_ep = self.now_val[0]
        conn = sqlite3.connect(old_db)
        conn.executescript(f"""
            PRAGMA foreign_keys=ON;
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                caller_id TEXT NOT NULL,
                caller_name TEXT NOT NULL,
                project TEXT NOT NULL,
                title TEXT NOT NULL,
                mode TEXT NOT NULL,
                idempotency_key TEXT,
                spec_json TEXT NOT NULL,
                panel_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending_approval', 'queued', 'running', 'succeeded', 'partial', 'failed', 'canceled', 'expired')),
                estimated_cost_usd REAL NOT NULL,
                actual_cost_usd REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                month_utc TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                worker_pid INTEGER,
                job_pgid INTEGER,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 2,
                error TEXT,
                archived_uri TEXT,
                approval_expires_at TEXT,
                UNIQUE (caller_id, idempotency_key)
            );
            CREATE TABLE job_models (
                job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                model_key TEXT NOT NULL,
                epoch_name TEXT NOT NULL,
                lab TEXT NOT NULL,
                pi_model TEXT NOT NULL,
                eci REAL,
                weight REAL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'canceled')),
                attempts INTEGER NOT NULL DEFAULT 0,
                started_at TEXT,
                finished_at TEXT,
                elapsed_sec REAL NOT NULL DEFAULT 0.0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                research_cost_usd REAL NOT NULL DEFAULT 0.0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                PRIMARY KEY (job_id, model_key)
            );
            CREATE TABLE usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                month_utc TEXT NOT NULL,
                caller_id TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                model_key TEXT NOT NULL,
                source TEXT NOT NULL,
                cost_usd REAL NOT NULL,
                UNIQUE (job_id, model_key, source)
            );
            CREATE TABLE job_approvals (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                approval_token TEXT,
                caller_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                decided_at REAL,
                decision TEXT CHECK (decision IN ('approved', 'canceled', 'expired')),
                decided_by TEXT
            );
            INSERT INTO jobs (
                job_id, caller_id, caller_name, project, title, mode,
                spec_json, panel_json, status, estimated_cost_usd, actual_cost_usd,
                created_at, month_utc, approval_expires_at
            ) VALUES (
                'job_20261210T120000Z_oldappr001', 'alice@forecastingresearch.org', 'fri-staff',
                'bio', 'Old Approval Row', 'questions',
                '{{"mode":"questions"}}', '{{"members":[]}}', 'pending_approval', 60.0, 0.0,
                '2026-12-10T12:00:00+00:00', '2026-12', '2026-12-10T12:15:00+00:00'
            );
            INSERT INTO job_approvals (
                job_id, token_hash, approval_token, caller_id, created_at, expires_at
            ) VALUES (
                'job_20261210T120000Z_oldappr001', '{tok_hash}', '{raw_secret}',
                'alice@forecastingresearch.org', {now_ep}, {now_ep + 900.0}
            );
        """)
        conn.commit()
        conn.close()

        # Opening with JobStore migrates job_approvals: adds approver_id and drops/scrubs approval_token.
        migrated = JobStore(old_db, now_fn=self.now_fn)
        check_conn = sqlite3.connect(old_db)
        cols = {r[1] for r in check_conn.execute("PRAGMA table_info(job_approvals)").fetchall()}
        check_conn.close()
        self.assertIn("approver_id", cols)
        self.assertNotIn("approval_token", cols)

        # Pre-existing row still resolves by token hash and backfills approver_id = caller_id.
        approval, job = migrated.get_approval_by_token(raw_secret)
        self.assertIsNotNone(approval)
        self.assertIsNotNone(job)
        self.assertEqual(approval["approver_id"], "alice@forecastingresearch.org")
        self.assertNotIn("approval_token", approval)

        # Plaintext token bytes are scrubbed from the migrated SQLite file.
        self.assertNotIn(raw_secret.encode("utf-8"), old_db.read_bytes())

        # New pending_approval inserts (with explicit approver_id) succeed cleanly.
        new_job, _ = migrated.create_job(
            caller_id="cos-main-token.access",
            caller_name="cos-main",
            approver_id="approver@forecastingresearch.org",
            spec=_make_spec(60),
            panel_info={"members": [{"key": "m1", "epoch_name": "M1", "lab": "L1", "pi_model": "l1/m1", "eci": 160.0, "weight": 1.0}]},
            estimated_cost_usd=52.0,
            monthly_budget_usd=500.0,
            initial_status="pending_approval",
        )
        self.assertEqual(new_job["status"], "pending_approval")
        new_appr, _ = migrated.get_approval_by_token(new_job["approval_token"])
        self.assertEqual(new_appr["approver_id"], "approver@forecastingresearch.org")

        # Stale-precheck race simulation: re-checking columns under write lock leaves rows intact.
        real_check = JobStore._job_approvals_is_current
        seen = []

        def stale_then_real(c):
            if not seen:
                seen.append(c)
                return False
            return real_check(c)

        with mock.patch.object(JobStore, "_job_approvals_is_current", staticmethod(stale_then_real)):
            c2 = migrated._connect()
            try:
                migrated._migrate_job_approvals_table_if_needed(c2)
            finally:
                c2.close()
        after_appr, _ = migrated.get_approval_by_token(new_job["approval_token"])
        self.assertEqual(after_appr["approver_id"], "approver@forecastingresearch.org")

    # ------------------------------------------------------------------
    # 15. Parallel budget reservation, last-call completion preservation, and crash spend persistence
    # ------------------------------------------------------------------

    def test_parallel_budget_reservation_bounds_overshoot_and_preserves_completed_last_call(self) -> None:
        def _four_member_panel() -> dict:
            return {
                "rule": "rule_b",
                "members": [
                    {
                        "key": f"m{i}",
                        "label": f"Model {i}",
                        "epoch_name": f"Model {i}",
                        "lab": f"Lab {i}",
                        "pi_model": f"lab{i}/m{i}",
                        "model": f"lab{i}/m{i}",
                        "eci": 168.0 - i,
                        "weight": 0.25,
                    }
                    for i in range(1, 5)
                ],
            }

        # Case A: 4 parallel models x 3 per-question calls; default $50 auto-approve floor -> $75 cap (1.5x).
        # Once m1's q0 call costs $30 (observed avg=$30), budget reservation prevents m1 from launching q1
        # while m2..m4 are still in-flight on q0 ($30 + 4*$30 = $150 > $75), so no model launches q1/q2
        # once the q0 wave pushes total spend past the $75 cap.
        spec_pq = _make_spec(3, title="Parallel per-question cap test")
        spec_pq["execution"]["batch_mode"] = "per_question"
        spec_pq["execution"]["max_turns"] = 100
        spec_pq["execution"]["max_retries"] = 2
        spec_pq["execution"]["per_call_timeout_sec"] = 10800
        job_pq, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_pq,
            panel_info=_four_member_panel(),
            estimated_cost_usd=12.0,  # floored at $50 auto_approve_usd -> 1.5x cap = $75.00
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=33333)

        all_q1_started = threading.Event()
        release_others = threading.Event()
        q1_started_lock = threading.Lock()
        q1_started_count = [0]
        calls_launched: list[tuple[str, str]] = []

        def fake_parallel_pq(model_id, _prompt, **kwargs):
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            with q1_started_lock:
                calls_launched.append((model_id, key))
                if qid == "q0":
                    q1_started_count[0] += 1
                    if q1_started_count[0] == 4:
                        all_q1_started.set()
            if qid == "q0":
                all_q1_started.wait(timeout=5.0)
                if model_id == "lab1/m1":
                    # Finish m1 q0 quickly; keep m2..m4 held briefly so without reservation m1 would jump to q1!
                    threading.Timer(0.15, release_others.set).start()
                else:
                    release_others.wait(timeout=5.0)
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 3, "input_tokens": 100, "output_tokens": 50, "cost_usd": 30.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        status_pq = execute_job(
            job_pq["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_parallel_pq,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_pq, "canceled")
        # Only the initial 4 q0 calls ran; NO model launched q1 or q2!
        self.assertEqual(len(calls_launched), 4)
        self.assertTrue(all(k.startswith("q0|") for _, k in calls_launched))

        # Case B: 4 parallel single-call models (est $60 -> 1.5x cap = $90) where m1 already spent $70 (checkpoint).
        # Budget reservation allows only ONE of {m2, m3, m4} to run at a time; when that model finishes
        # its last (only) call cleanly at $25 ($95 > $90 cap), the other 2 models NEVER start, AND the
        # model that completed its last call is marked 'succeeded' (NOT 'canceled'), preserving its cells!
        spec_b = _make_spec(1, title="Parallel single-call tight cap")
        spec_b["execution"]["batch_mode"] = "batched"
        spec_b["execution"]["max_turns"] = 100
        spec_b["execution"]["max_retries"] = 2
        spec_b["execution"]["per_call_timeout_sec"] = 10800
        job_b, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec_b,
            panel_info=_four_member_panel(),
            estimated_cost_usd=60.0,  # 1.5x cap = $90.00
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=44444)
        ckpt_dir = self.jobs_dir / job_b["job_id"] / "models"
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        (ckpt_dir / "m1.json").write_text(
            json.dumps({
                "model_key": "m1",
                "label": "Model 1",
                "epoch_name": "Model 1",
                "lab": "Lab 1",
                "pi_model": "lab1/m1",
                "eci": 167.0,
                "weight": 0.25,
                "status": "succeeded",
                "elapsed_sec": 1.0,
                "cost_usd": 70.0,
                "research_cost_usd": 0.0,
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 70.0},
                "cells": {"q0|2028-12-31": {"question_id": "q0", "horizon": "2028-12-31", "probability": 0.4}},
                "answer": {},
                "evidence": [],
                "trace_files": [],
                "error": None,
            }),
            encoding="utf-8",
        )

        launched_models: list[str] = []
        launch_lock = threading.Lock()

        def fake_single_call(model_id, _prompt, **kwargs):
            with launch_lock:
                launched_models.append(model_id)
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.02,
                "usage": {"turns": 2, "input_tokens": 200, "output_tokens": 100, "cost_usd": 25.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.8}},
                "answer": {},
            }

        status_b = execute_job(
            job_b["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_single_call,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(status_b, "canceled")
        # Only 1 of the 3 remaining models ran; the other 2 waited on budget reservation and were canceled before start!
        self.assertEqual(len(launched_models), 1)
        done_b = self.store.get_job(job_b["job_id"])
        models_by_key = {m["model_key"]: m for m in done_b["models"]}
        completed_mk = launched_models[0].split("/", 1)[1]
        self.assertEqual(models_by_key["m1"]["status"], "succeeded")
        self.assertEqual(models_by_key[completed_mk]["status"], "succeeded")
        canceled_mks = [mk for mk, m in models_by_key.items() if m["status"] == "canceled"]
        self.assertEqual(len(canceled_mks), 2)
        # Completed model's cells are preserved in result.json (2 models reporting: m1 + completed_mk).
        res_b = json.loads((self.jobs_dir / job_b["job_id"] / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(res_b["items"]), 1)
        self.assertEqual(res_b["items"][0]["models_reporting"], sorted(["m1", completed_mk]))
        self.assertIn(completed_mk, res_b["items"][0]["per_model"])

    def test_crash_before_receipt_write_persists_spend_and_blocks_over_cap_requeue(self) -> None:
        spec = _make_spec(2, title="Crash before receipt write")
        spec["execution"]["batch_mode"] = "per_question"
        spec["execution"]["max_turns"] = 100
        spec["execution"]["max_retries"] = 2
        spec["execution"]["per_call_timeout_sec"] = 10800
        panel_info = {
            "rule": "rule_b",
            "members": [
                {
                    "key": "anthropic_opus",
                    "label": "Claude",
                    "epoch_name": "Claude Opus 5.5",
                    "lab": "Anthropic",
                    "pi_model": "anthropic/claude-opus-5-5",
                    "model": "anthropic/claude-opus-5-5",
                    "eci": 168.0,
                    "weight": 1.0,
                }
            ],
        }

        # 1) Crash right after Call 1 spends $80 (> $75 cap from $50 floor), BEFORE any receipt file is written.
        job1, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_info,
            estimated_cost_usd=10.0,  # floored at $50 -> 1.5x cap = $75.00
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=55555)

        class _SimulatedCrash(BaseException):
            pass

        def fake_over_cap_run(*_args, **kwargs):
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 4, "input_tokens": 500, "output_tokens": 250, "cost_usd": 80.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.6}},
                "answer": {},
            }

        with mock.patch("fri_forecaster.service.worker.write_json_atomic", side_effect=_SimulatedCrash("killed before receipt")):
            with self.assertRaises(_SimulatedCrash):
                execute_job(
                    job1["job_id"],
                    store=self.store,
                    jobs_dir=self.jobs_dir,
                    env_file=self.env_file,
                    eci_dir=self.eci_dir,
                    baseline_runner=fake_over_cap_run,
                    runtime_cost_cap_multiplier=1.5,
                )

        # No receipt file was written, yet SQLite durably recorded the $80 spend!
        self.assertFalse((self.jobs_dir / job1["job_id"] / "models" / "anthropic_opus.json").exists())
        crashed = self.store.get_job(job1["job_id"])
        self.assertEqual(crashed["status"], "running")
        self.assertEqual(crashed["actual_cost_usd"], 80.0)

        # Even if cancel_requested had not been flushed yet (e.g. kill right after add_model_spend),
        # reconcile_dead_running_jobs sees the persisted $80 spend and refuses to requeue!
        with self.store._tx() as conn:
            conn.execute("UPDATE jobs SET cancel_requested = 0, error = NULL WHERE job_id = ?", (job1["job_id"],))
        actions = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions[0]["action"], "canceled")
        reconciled = self.store.get_job(job1["job_id"])
        self.assertEqual(reconciled["status"], "canceled")
        self.assertEqual(reconciled["actual_cost_usd"], 80.0)
        self.assertIn("Runtime cost cap exceeded", reconciled["error"])

        # 2) Crash mid-model under cap ($45 on Call 1, crash during Call 2 before receipt):
        # recovery requeues while preserving the $45 prior spend so retry accounts for it against the $75 cap!
        job2, _ = self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=spec,
            panel_info=panel_info,
            estimated_cost_usd=10.0,  # floored at $50 -> 1.5x cap = $75.00
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=66666)
        attempt1_calls = [0]

        def fake_crash_on_call2(*_args, **kwargs):
            attempt1_calls[0] += 1
            if attempt1_calls[0] == 2:
                raise _SimulatedCrash("killed during call 2")
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 2, "input_tokens": 300, "output_tokens": 100, "cost_usd": 45.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        with self.assertRaises(_SimulatedCrash):
            execute_job(
                job2["job_id"],
                store=self.store,
                jobs_dir=self.jobs_dir,
                env_file=self.env_file,
                eci_dir=self.eci_dir,
                baseline_runner=fake_crash_on_call2,
                runtime_cost_cap_multiplier=1.5,
            )
        self.assertFalse((self.jobs_dir / job2["job_id"] / "models" / "anthropic_opus.json").exists())
        self.assertEqual(self.store.get_job(job2["job_id"])["actual_cost_usd"], 45.0)

        actions2 = self.store.reconcile_dead_running_jobs(
            jobs_dir=self.jobs_dir,
            pid_alive_fn=lambda _pid: False,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(actions2[0]["action"], "requeued")
        self.assertEqual(self.store.get_job(job2["job_id"])["actual_cost_usd"], 45.0)

        # Claim retry: Call 1 on retry costs $35 -> cumulative $45 + $35 = $80 > $75 cap -> trips immediately!
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=77777)
        retry_calls = [0]

        def fake_retry_call(*_args, **kwargs):
            retry_calls[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 2, "input_tokens": 300, "output_tokens": 100, "cost_usd": 35.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        retry_status = execute_job(
            job2["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_retry_call,
            runtime_cost_cap_multiplier=1.5,
        )
        self.assertEqual(retry_status, "canceled")
        self.assertEqual(retry_calls[0], 1)  # Stopped after Call 1 ($45 prior + $35 retry = $80 > $75 cap)!
        self.assertEqual(self.store.get_job(job2["job_id"])["actual_cost_usd"], 80.0)

    # ------------------------------------------------------------------
    # 16. Approval tokens are redacted from access logs and unhandled error logs
    # ------------------------------------------------------------------

    def test_approval_token_redacted_in_access_and_error_logs(self) -> None:
        sc = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Log redaction check")
        approve_path = urllib.parse.urlsplit(sc["approve_url"]).path
        secret_token = approve_path.removeprefix("/approve/")
        self.assertGreater(len(secret_token), 16)
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")

        log_buf = io.StringIO()
        with mock.patch("sys.stderr", log_buf):
            # 1) Normal GET /approve/<token> access log
            code_g, hdrs_g, raw_g = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
            self.assertEqual(code_g, 200)
            cookie_g, csrf_g = self._extract_csrf(hdrs_g, raw_g)

            # 2) Unhandled exception during GET /approve/<token> (even if exception message includes path/token)
            with mock.patch.object(
                self.app,
                "handle_approval_get",
                side_effect=RuntimeError(f"db glitch on {approve_path} token={secret_token}"),
            ):
                code_err, _, _ = _raw_http(self.port, "GET", approve_path, headers={"Cf-Access-Jwt-Assertion": alice_jwt})
                self.assertEqual(code_err, 500)

            # 3) Normal POST /approve/<token> access log
            code_p, _, _ = _raw_http(
                self.port,
                "POST",
                approve_path,
                headers={
                    "Cf-Access-Jwt-Assertion": alice_jwt,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": cookie_g,
                    "Origin": "https://forecast.fri-edge.org",
                },
                body=urllib.parse.urlencode({"csrf_token": csrf_g, "decision": "approve"}).encode("utf-8"),
            )
            self.assertEqual(code_p, 200)

        logged = log_buf.getvalue()
        self.assertNotIn(secret_token, logged)
        self.assertIn("GET /approve/<redacted>", logged)
        self.assertIn("POST /approve/<redacted>", logged)
        self.assertIn("unhandled error on GET /approve/<redacted>", logged)

    # ------------------------------------------------------------------
    # 17. Per-caller spend_approval_exempt policy flag
    # ------------------------------------------------------------------

    def test_spend_approval_exempt_policy_parsing_and_default(self) -> None:
        reg = CallerRegistry(
            data={
                "callers": {
                    "default@forecastingresearch.org": {
                        "name": "default-caller",
                        "scopes": ["submit", "read_own"],
                    },
                    "exempt@forecastingresearch.org": {
                        "name": "exempt-caller",
                        "scopes": ["submit", "read_own"],
                        "spend_approval_exempt": True,
                    },
                    "explicit-false@forecastingresearch.org": {
                        "name": "false-caller",
                        "scopes": ["submit", "read_own"],
                        "spend_approval_exempt": False,
                    },
                }
            }
        )
        self.assertFalse(reg.authorize_payload({"email": "default@forecastingresearch.org"}).spend_approval_exempt)
        self.assertTrue(reg.authorize_payload({"email": "exempt@forecastingresearch.org"}).spend_approval_exempt)
        self.assertFalse(reg.authorize_payload({"email": "explicit-false@forecastingresearch.org"}).spend_approval_exempt)

        for bad_val in ("true", "false", 1, 0, None):
            with self.assertRaises(ValueError):
                CallerRegistry(
                    data={
                        "callers": {
                            "bad@forecastingresearch.org": {
                                "name": "bad",
                                "scopes": ["submit"],
                                "spend_approval_exempt": bad_val,
                            }
                        }
                    }
                )

    def _add_exempt_callers(self) -> None:
        raw = json.loads(self.callers_path.read_text(encoding="utf-8"))
        raw["callers"]["exempt-svc.access"] = {
            "name": "exempt-svc",
            "scopes": ["submit", "read_own", "cancel_own", "raw_prompt", "workspace"],
            "max_concurrent_jobs": 2,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": 500.0,
            "spend_approval_exempt": True,
        }
        raw["callers"]["exempt-lead@forecastingresearch.org"] = {
            "name": "exempt-lead",
            "scopes": ["submit", "read_own", "cancel_own"],
            "max_concurrent_jobs": 1,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": 200.0,
            "spend_approval_exempt": True,
        }
        raw["callers"]["exempt-tight-cap@forecastingresearch.org"] = {
            "name": "exempt-tight-cap",
            "scopes": ["submit", "read_own", "cancel_own"],
            "max_concurrent_jobs": 1,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": 60.0,
            "spend_approval_exempt": True,
        }
        self.callers_path.write_text(json.dumps(raw), encoding="utf-8")
        # Force reload even if filesystem mtime granularity matches the prior write.
        self.callers._mtime = None
        self.callers.reload()

    def test_spend_approval_exempt_skips_approval_while_non_exempt_is_held(self) -> None:
        self._add_exempt_callers()
        big_spec = _make_spec(60, title="Over-50 exempt test")  # $52.00 > $50.00

        # 1) Exempt service token (even without approver_email): usage, estimate, and submit go straight to queued.
        svc_jwt = self._access_jwt(common_name="exempt-svc.access")
        code_u, _, raw_u = _raw_http(self.port, "GET", "/v1/usage", headers={"Cf-Access-Jwt-Assertion": svc_jwt})
        self.assertEqual(code_u, 200)
        usage_svc = json.loads(raw_u.decode("utf-8"))
        self.assertTrue(usage_svc["budget"]["spend_approval_exempt"])
        self.assertEqual(usage_svc["budget"]["auto_approve_usd"], 50.0)

        code_e, _, raw_e = _raw_http(
            self.port,
            "POST",
            "/v1/jobs/estimate",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_spec).encode("utf-8"),
        )
        self.assertEqual(code_e, 200)
        est_svc = json.loads(raw_e.decode("utf-8"))
        self.assertGreater(est_svc["estimated_cost_usd"], 50.0)
        self.assertTrue(est_svc["budget"]["spend_approval_exempt"])
        self.assertFalse(est_svc["budget"]["requires_confirmation"])
        self.assertFalse(est_svc["budget"]["requires_browser_approval"])
        self.assertEqual(est_svc["budget"]["auto_approve_usd"], 50.0)

        code_s, _, raw_s = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_spec).encode("utf-8"),
        )
        self.assertEqual(code_s, 202)
        sub_svc = json.loads(raw_s.decode("utf-8"))
        self.assertEqual(sub_svc["status"], "queued")
        self.assertEqual(sub_svc["queue_position"], 1)
        self.assertNotIn("approve_url", sub_svc)
        self.assertNotIn("requires_approval", sub_svc)

        # Also verify another mode (raw_prompt >$50 via max_turns scaling) goes straight to queued.
        raw_prompt_spec = {
            "schema_version": "1",
            "project": "spend-guard",
            "title": "Over-50 raw prompt exempt",
            "mode": "raw_prompt",
            "prompt": "Forecast these cells.",
            "cell_schema": {"type": "object", "properties": {"id": {"type": "string"}, "p": {"type": "number"}}},
            "key_fields": ["id"],
            "allowed_keys": [f"c{i}" for i in range(60)],
            "ensemble": {"rule": "rule_b", "require_all_keys": False},
            "research": {"backend": "exa", "min_research": 0},
            "execution": {"batch_mode": "batched", "max_turns": 400},
        }
        code_rp, _, raw_rp = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(raw_prompt_spec).encode("utf-8"),
        )
        self.assertEqual(code_rp, 202, raw_rp)
        sub_rp = json.loads(raw_rp.decode("utf-8"))
        self.assertGreater(sub_rp["estimated_cost_usd"], 50.0)
        self.assertEqual(sub_rp["status"], "queued")
        self.assertNotIn("approve_url", sub_rp)

        # 2) Exempt human caller via MCP OAuth bearer token (overrides *@forecastingresearch.org wildcard).
        lead_at = self._issue_mcp_bearer("exempt-lead@forecastingresearch.org")
        code_mu, resp_mu = self._mcp_call(lead_at, "tools/call", {"name": "forecast_usage", "arguments": {}})
        self.assertEqual(code_mu, 200)
        self.assertTrue(resp_mu["result"]["structuredContent"]["budget"]["spend_approval_exempt"])

        code_me, resp_me = self._mcp_call(
            lead_at,
            "tools/call",
            {
                "name": "estimate_forecast",
                "arguments": {"project": "bio-survey", "title": "Exempt MCP est", "questions": _make_questions(60)},
            },
        )
        self.assertEqual(code_me, 200)
        est_lead = resp_me["result"]["structuredContent"]
        self.assertGreater(est_lead["estimated_cost_usd"], 50.0)
        self.assertTrue(est_lead["budget"]["spend_approval_exempt"])
        self.assertFalse(est_lead["budget"]["requires_confirmation"])
        self.assertFalse(est_lead["budget"]["requires_browser_approval"])

        sub_lead = self._submit_over_50_via_mcp("exempt-lead@forecastingresearch.org", title="Exempt MCP submit")
        self.assertEqual(sub_lead["status"], "queued")
        self.assertNotIn("approve_url", sub_lead)
        self.assertNotIn("requires_approval", sub_lead)
        self.assertIn("running asynchronously", sub_lead["next_step"])

        # 3) Non-exempt human under *@forecastingresearch.org is STILL held in pending_approval.
        alice_at = self._issue_mcp_bearer("alice@forecastingresearch.org")
        code_ae, resp_ae = self._mcp_call(
            alice_at,
            "tools/call",
            {
                "name": "estimate_forecast",
                "arguments": {"project": "bio-survey", "title": "Non-exempt MCP est", "questions": _make_questions(60)},
            },
        )
        self.assertEqual(code_ae, 200)
        est_alice = resp_ae["result"]["structuredContent"]
        self.assertFalse(est_alice["budget"]["spend_approval_exempt"])
        self.assertTrue(est_alice["budget"]["requires_confirmation"])
        self.assertTrue(est_alice["budget"]["requires_browser_approval"])

        sub_alice = self._submit_over_50_via_mcp("alice@forecastingresearch.org", title="Non-exempt MCP submit")
        self.assertEqual(sub_alice["status"], "pending_approval")
        self.assertTrue(sub_alice["requires_approval"])
        self.assertIn("approve_url", sub_alice)

    def test_spend_approval_exempt_oauth_consent_text(self) -> None:
        self._add_exempt_callers()
        for email, expect_exempt in (
            ("exempt-lead@forecastingresearch.org", True),
            ("alice@forecastingresearch.org", False),
        ):
            state = f"state-{email}"
            nonce = f"nonce-{email}"
            with self.mcp_oauth._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO oauth_pending_auth (
                        state_hash, client_id, redirect_uri, client_state, code_challenge,
                        scope, resource, oidc_nonce, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hashlib.sha256(state.encode("utf-8")).hexdigest(),
                        "fri_mcp_testclient",
                        "http://127.0.0.1:9999/cb",
                        "cstate",
                        "challenge123",
                        "forecast:read forecast:write",
                        "https://mcp.fri-edge.org/mcp",
                        nonce,
                        self.now_val[0],
                        self.now_val[0] + 600,
                    ),
                )
            id_token = self.oidc_key.sign_jwt(
                {
                    "iss": self.oidc_issuer,
                    "aud": self.oidc_client_id,
                    "exp": self.now_val[0] + 3600,
                    "nbf": self.now_val[0] - 5,
                    "nonce": nonce,
                    "email": email,
                    "email_verified": True,
                }
            )
            with mock.patch.object(self.mcp_oauth, "_oidc_exchange", return_value={"id_token": id_token}):
                resp = self.mcp_oauth.handle_oidc_callback({"state": [state], "code": ["oidc-code"]})
            self.assertEqual(resp.status, 200)
            html_body = resp.html_body or ""
            if expect_exempt:
                self.assertIn("Spend approval:", html_body)
                self.assertIn("Exempt (up to monthly budget cap)", html_body)
                self.assertNotIn("Auto-approve limit:", html_body)
            else:
                self.assertIn("Auto-approve limit:", html_body)
                self.assertIn("$50 per job", html_body)

    def test_spend_approval_exempt_still_enforces_monthly_budget_cap(self) -> None:
        self._add_exempt_callers()
        # 100 questions -> $84.00 > $60.00 monthly_budget_usd for exempt-tight-cap
        over_cap_spec = _make_spec(100, title="Over monthly cap for exempt caller")
        jwt = self._access_jwt(email="exempt-tight-cap@forecastingresearch.org")

        code_e, _, raw_e = _raw_http(
            self.port,
            "POST",
            "/v1/jobs/estimate",
            headers={"Cf-Access-Jwt-Assertion": jwt, "Content-Type": "application/json"},
            body=json.dumps(over_cap_spec).encode("utf-8"),
        )
        self.assertEqual(code_e, 200)
        est = json.loads(raw_e.decode("utf-8"))
        self.assertFalse(est["ok"])
        self.assertFalse(est["budget"]["within_monthly_budget"])
        self.assertTrue(est["budget"]["spend_approval_exempt"])
        self.assertFalse(est["budget"]["requires_confirmation"])
        self.assertFalse(est["budget"]["requires_browser_approval"])

        code_s, _, raw_s = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": jwt, "Content-Type": "application/json"},
            body=json.dumps(over_cap_spec).encode("utf-8"),
        )
        self.assertEqual(code_s, 402)
        err = json.loads(raw_s.decode("utf-8"))
        self.assertEqual(err["error"], "monthly_budget_exceeded")

        # Also rejected via MCP
        at = self._issue_mcp_bearer("exempt-tight-cap@forecastingresearch.org")
        code_m, resp_m = self._mcp_call(
            at,
            "tools/call",
            {
                "name": "submit_forecast",
                "arguments": {"project": "bio-survey", "title": "Over cap MCP", "questions": _make_questions(100)},
            },
        )
        self.assertEqual(code_m, 200)
        self.assertTrue(resp_m["result"]["isError"])
        self.assertEqual(resp_m["result"]["structuredContent"]["error"], "monthly_budget_exceeded")

    def test_spend_approval_exempt_runtime_cost_cap_unchanged(self) -> None:
        self._add_exempt_callers()
        worker = ForecastWorker(store=self.store, jobs_dir=self.jobs_dir, callers=self.callers)
        self.assertEqual(worker._caller_auto_approve_usd("exempt-svc.access"), 50.0)
        self.assertEqual(worker._caller_auto_approve_usd("exempt-lead@forecastingresearch.org"), 50.0)

        panel_info = {
            "rule": "rule_b",
            "members": [
                {
                    "key": "anthropic_opus",
                    "label": "Claude",
                    "epoch_name": "Claude Opus 5.5",
                    "lab": "Anthropic",
                    "pi_model": "anthropic/claude-opus-5-5",
                    "model": "anthropic/claude-opus-5-5",
                    "eci": 168.0,
                    "weight": 1.0,
                }
            ],
        }
        spec = _make_spec(2, title="Exempt runtime stop check")
        spec["execution"]["batch_mode"] = "per_question"
        spec["execution"]["max_turns"] = 100
        spec["execution"]["max_retries"] = 2
        spec["execution"]["per_call_timeout_sec"] = 10800

        # Case A: $5 job for exempt caller still enforces $50 auto_approve floor -> $75 runtime stop.
        job_small, _ = self.store.create_job(
            caller_id="exempt-svc.access",
            caller_name="exempt-svc",
            spec=spec,
            panel_info=panel_info,
            estimated_cost_usd=5.0,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=81111)
        small_calls = [0]

        def fake_small_run(*_args, **kwargs):
            small_calls[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 80.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        status_small = execute_job(
            job_small["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_small_run,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(status_small, "canceled")
        self.assertEqual(small_calls[0], 1)
        done_small = self.store.get_job(job_small["job_id"])
        self.assertIn("Runtime cost cap exceeded ($80.00 > $75.00 cap", done_small["error"])

        # Case B: $100 job for exempt caller still enforces 1.5x estimate -> $150 runtime stop.
        job_large, _ = self.store.create_job(
            caller_id="exempt-lead@forecastingresearch.org",
            caller_name="exempt-lead",
            spec=spec,
            panel_info=panel_info,
            estimated_cost_usd=100.0,
            monthly_budget_usd=500.0,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 4, worker_pid=81112)
        large_calls = [0]

        def fake_large_run(*_args, **kwargs):
            large_calls[0] += 1
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 160.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        status_large = execute_job(
            job_large["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_large_run,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(status_large, "canceled")
        self.assertEqual(large_calls[0], 1)
        done_large = self.store.get_job(job_large["job_id"])
        self.assertIn("Runtime cost cap exceeded ($160.00 > $150.00 cap", done_large["error"])

    # ------------------------------------------------------------------
    # 18. Per-caller uncapped (tracking-only) monthly_budget_usd = None
    # ------------------------------------------------------------------

    def test_uncapped_monthly_budget_policy_parsing_and_guardrails(self) -> None:
        reg = CallerRegistry(
            data={
                "callers": {
                    "uncapped-svc.access": {
                        "name": "uncapped-svc",
                        "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                        "max_concurrent_jobs": 2,
                        "auto_approve_usd": 50.0,
                        "monthly_budget_usd": None,
                        "spend_approval_exempt": True,
                    },
                    "owner@forecastingresearch.org": {
                        "name": "owner",
                        "scopes": ["submit", "read_own", "cancel_own"],
                        "max_concurrent_jobs": 1,
                        "auto_approve_usd": 50.0,
                        "monthly_budget_usd": None,
                        "spend_approval_exempt": True,
                    },
                    "omitted@forecastingresearch.org": {
                        "name": "omitted-default",
                        "scopes": ["submit", "read_own"],
                    },
                    "*@forecastingresearch.org": {
                        "name": "fri-staff",
                        "scopes": ["submit", "read_own", "cancel_own"],
                        "max_concurrent_jobs": 1,
                        "auto_approve_usd": 50.0,
                        "monthly_budget_usd": 200.0,
                    },
                }
            }
        )
        svc = reg.authorize_payload({"common_name": "uncapped-svc.access"})
        self.assertIsNone(svc.monthly_budget_usd)
        self.assertTrue(svc.monthly_budget_uncapped)
        self.assertTrue(svc.spend_approval_exempt)
        self.assertEqual(svc.auto_approve_usd, 50.0)

        owner = reg.authorize_payload({"email": "owner@forecastingresearch.org"})
        self.assertIsNone(owner.monthly_budget_usd)
        self.assertTrue(owner.monthly_budget_uncapped)

        # Omitted monthly_budget_usd stays fail-closed at $200.0
        omitted = reg.authorize_payload({"email": "omitted@forecastingresearch.org"})
        self.assertEqual(omitted.monthly_budget_usd, 200.0)
        self.assertFalse(omitted.monthly_budget_uncapped)

        # Wildcard coworker stays capped
        coworker = reg.authorize_payload({"email": "alice@forecastingresearch.org"})
        self.assertEqual(coworker.monthly_budget_usd, 200.0)
        self.assertFalse(coworker.monthly_budget_uncapped)

        # Wildcard entries must reject null monthly_budget_usd
        with self.assertRaises(ValueError):
            CallerRegistry(
                data={
                    "callers": {
                        "*@forecastingresearch.org": {
                            "name": "fri-staff",
                            "scopes": ["submit", "read_own"],
                            "monthly_budget_usd": None,
                        }
                    }
                }
            )

        # Invalid values (bool, negative, non-finite, non-numeric) are rejected
        for bad_val in (True, False, -1.0, float("inf"), float("nan"), "unlimited"):
            with self.assertRaises((ValueError, TypeError)):
                CallerRegistry(
                    data={
                        "callers": {
                            "bad@forecastingresearch.org": {
                                "name": "bad",
                                "scopes": ["submit", "read_own"],
                                "monthly_budget_usd": bad_val,
                            }
                        }
                    }
                )
        for bad_auto in (True, False, -5.0, float("inf")):
            with self.assertRaises(ValueError):
                CallerRegistry(
                    data={
                        "callers": {
                            "bad@forecastingresearch.org": {
                                "name": "bad",
                                "scopes": ["submit", "read_own"],
                                "auto_approve_usd": bad_auto,
                            }
                        }
                    }
                )

    def _add_uncapped_callers(self) -> None:
        cfg = json.loads(self.callers_path.read_text(encoding="utf-8"))
        cfg["callers"]["uncapped-svc.access"] = {
            "name": "uncapped-svc",
            "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
            "max_concurrent_jobs": 2,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": None,
            "approver_email": "owner@forecastingresearch.org",
            "spend_approval_exempt": True,
            "owner_id": "owner@forecastingresearch.org",
        }
        cfg["callers"]["owner@forecastingresearch.org"] = {
            "name": "owner",
            "scopes": ["submit", "read_own", "cancel_own"],
            "max_concurrent_jobs": 1,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": None,
            "spend_approval_exempt": True,
            "owner_id": "owner@forecastingresearch.org",
        }
        cfg["callers"]["uncapped-gated@forecastingresearch.org"] = {
            "name": "uncapped-gated",
            "scopes": ["submit", "read_own", "cancel_own"],
            "max_concurrent_jobs": 1,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": None,
            "spend_approval_exempt": False,
        }
        self.callers_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.callers._mtime = None
        self.callers.reload()

    def test_uncapped_tracks_spend_without_cap_and_preserves_coworker_isolation(self) -> None:
        self._add_uncapped_callers()
        panel_info = {
            "rule": "rule_b",
            "members": [
                {
                    "key": "anthropic_opus",
                    "label": "Claude",
                    "epoch_name": "Claude Opus 5.5",
                    "lab": "Anthropic",
                    "pi_model": "anthropic/claude-opus-5-5",
                    "model": "anthropic/claude-opus-5-5",
                    "eci": 168.0,
                    "weight": 1.0,
                }
            ],
        }
        # Seed heavy prior spend ($5,000) for uncapped-svc in the current month
        seed_spec = _make_spec(2, title="Prior large run")
        seed_job, _ = self.store.create_job(
            caller_id="uncapped-svc.access",
            caller_name="uncapped-svc",
            spec=seed_spec,
            panel_info=panel_info,
            estimated_cost_usd=5000.0,
            monthly_budget_usd=None,
            initial_status="queued",
        )
        self.store.record_model_result(
            seed_job["job_id"],
            "anthropic_opus",
            status="succeeded",
            elapsed_sec=12.0,
            cost_usd=4800.0,
            research_cost_usd=200.0,
        )
        self.store.finish_job(seed_job["job_id"], status="succeeded")

        svc_jwt = self._access_jwt(common_name="uncapped-svc.access")
        code_u, _, raw_u = _raw_http(
            self.port, "GET", "/v1/usage", headers={"Cf-Access-Jwt-Assertion": svc_jwt}
        )
        self.assertEqual(code_u, 200)
        usage_svc = json.loads(raw_u.decode("utf-8"))
        self.assertIsNone(usage_svc["budget"]["monthly_budget_usd"])
        self.assertTrue(usage_svc["budget"]["monthly_budget_uncapped"])
        self.assertIsNone(usage_svc["budget"]["remaining_budget_usd"])
        self.assertTrue(usage_svc["budget"]["spend_approval_exempt"])
        self.assertAlmostEqual(usage_svc["budget"]["actual_spend_usd"], 5000.0, places=4)
        self.assertAlmostEqual(usage_svc["budget"]["committed_spend_usd"], 5000.0, places=4)
        self.assertEqual(usage_svc["jobs_this_month"], 1)

        # Estimate a >$50 job ($84 for 100q): ok=True, within_monthly_budget=True, no approval
        big_spec = _make_spec(100, title="Uncapped large run", idempotency_key="uncapped-idem-1")
        code_e, _, raw_e = _raw_http(
            self.port,
            "POST",
            "/v1/jobs/estimate",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_spec).encode("utf-8"),
        )
        self.assertEqual(code_e, 200)
        est = json.loads(raw_e.decode("utf-8"))
        self.assertTrue(est["ok"])
        self.assertIsNone(est["budget"]["monthly_budget_usd"])
        self.assertTrue(est["budget"]["monthly_budget_uncapped"])
        self.assertTrue(est["budget"]["within_monthly_budget"])
        self.assertFalse(est["budget"]["requires_browser_approval"])
        self.assertAlmostEqual(est["budget"]["month_spend_usd"], 5000.0, places=4)

        # Submit queues immediately, updates committed/in-flight spend, and deduplicates on retry
        code_s, _, raw_s = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_spec).encode("utf-8"),
        )
        self.assertEqual(code_s, 202)
        sub = json.loads(raw_s.decode("utf-8"))
        self.assertEqual(sub["status"], "queued")
        self.assertFalse(sub["deduplicated"])
        self.assertNotIn("approve_url", sub)

        # Duplicate submission with same idempotency_key deduplicates cleanly
        code_dup, _, raw_dup = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": svc_jwt, "Content-Type": "application/json"},
            body=json.dumps(big_spec).encode("utf-8"),
        )
        self.assertEqual(code_dup, 202)
        dup = json.loads(raw_dup.decode("utf-8"))
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(dup["job_id"], sub["job_id"])

        # Usage now tracks both completed $5,000 and in-flight reserved estimate
        code_u2, _, raw_u2 = _raw_http(
            self.port, "GET", "/v1/usage", headers={"Cf-Access-Jwt-Assertion": svc_jwt}
        )
        self.assertEqual(code_u2, 200)
        usage_svc2 = json.loads(raw_u2.decode("utf-8"))
        self.assertAlmostEqual(usage_svc2["budget"]["actual_spend_usd"], 5000.0, places=4)
        self.assertAlmostEqual(usage_svc2["budget"]["in_flight_reserved_usd"], est["estimated_cost_usd"], places=4)
        self.assertAlmostEqual(
            usage_svc2["budget"]["committed_spend_usd"],
            5000.0 + est["estimated_cost_usd"],
            places=4,
        )
        self.assertIsNone(usage_svc2["budget"]["remaining_budget_usd"])

        # MCP usage, estimate, and submit for uncapped exact human owner
        owner_at = self._issue_mcp_bearer("owner@forecastingresearch.org")
        code_mu, resp_mu = self._mcp_call(owner_at, "tools/call", {"name": "forecast_usage", "arguments": {}})
        self.assertEqual(code_mu, 200)
        sc_mu = resp_mu["result"]["structuredContent"]
        self.assertIsNone(sc_mu["budget"]["monthly_budget_usd"])
        self.assertTrue(sc_mu["budget"]["monthly_budget_uncapped"])
        self.assertIsNone(sc_mu["budget"]["remaining_budget_usd"])
        self.assertTrue(sc_mu["budget"]["spend_approval_exempt"])

        # Submit a $168 (200q) job via MCP for owner — exceeds $200 if combined with prior spend, still queues
        code_ms, resp_ms = self._mcp_call(
            owner_at,
            "tools/call",
            {
                "name": "submit_forecast",
                "arguments": {"project": "bio-survey", "title": "Owner uncapped MCP", "questions": _make_questions(200)},
            },
        )
        self.assertEqual(code_ms, 200)
        self.assertFalse(resp_ms["result"].get("isError", False))
        self.assertEqual(resp_ms["result"]["structuredContent"]["status"], "queued")

        # Coworker (wildcard *@forecastingresearch.org) remains strictly capped, approval-gated, and isolated
        alice_jwt = self._access_jwt(email="alice@forecastingresearch.org")
        code_au, _, raw_au = _raw_http(
            self.port, "GET", "/v1/usage", headers={"Cf-Access-Jwt-Assertion": alice_jwt}
        )
        self.assertEqual(code_au, 200)
        usage_alice = json.loads(raw_au.decode("utf-8"))
        self.assertEqual(usage_alice["budget"]["monthly_budget_usd"], 200.0)
        self.assertFalse(usage_alice["budget"]["monthly_budget_uncapped"])
        self.assertEqual(usage_alice["budget"]["remaining_budget_usd"], 200.0)
        self.assertFalse(usage_alice["budget"]["spend_approval_exempt"])

        # Coworker >$50 job is held in pending_approval
        code_as, _, raw_as = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": alice_jwt, "Content-Type": "application/json"},
            body=json.dumps(_make_spec(100, title="Alice over auto-approve")).encode("utf-8"),
        )
        self.assertEqual(code_as, 202)
        sub_alice = json.loads(raw_as.decode("utf-8"))
        self.assertEqual(sub_alice["status"], "pending_approval")
        self.assertIn("approve_url", sub_alice)

        # Coworker exceeding $200 monthly cap is rejected with 402
        # Seed $195 prior spend for Alice
        self.store.create_job(
            caller_id="alice@forecastingresearch.org",
            caller_name="fri-staff",
            spec=_make_spec(1, title="Alice prior"),
            panel_info=panel_info,
            estimated_cost_usd=195.0,
            monthly_budget_usd=200.0,
            initial_status="queued",
        )
        code_a402, _, raw_a402 = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": alice_jwt, "Content-Type": "application/json"},
            body=json.dumps(_make_spec(10, title="Alice over monthly cap")).encode("utf-8"),
        )
        self.assertEqual(code_a402, 402)
        self.assertEqual(json.loads(raw_a402.decode("utf-8"))["error"], "monthly_budget_exceeded")

        # Coworker cannot read uncapped owner's job
        code_iso, _, _ = _raw_http(
            self.port,
            "GET",
            f"/v1/jobs/{sub['job_id']}",
            headers={"Cf-Access-Jwt-Assertion": alice_jwt},
        )
        self.assertEqual(code_iso, 404)

    def test_uncapped_oauth_consent_and_approval_page_rendering(self) -> None:
        self._add_uncapped_callers()

        # 1. OAuth consent page renders cleanly for uncapped exempt caller vs capped coworker
        for email, is_uncapped in (
            ("owner@forecastingresearch.org", True),
            ("alice@forecastingresearch.org", False),
        ):
            state = f"uncapped-state-{email}"
            nonce = f"uncapped-nonce-{email}"
            with self.mcp_oauth._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO oauth_pending_auth (
                        state_hash, client_id, redirect_uri, client_state, code_challenge,
                        scope, resource, oidc_nonce, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hashlib.sha256(state.encode("utf-8")).hexdigest(),
                        "fri_mcp_testclient",
                        "http://127.0.0.1:9999/cb",
                        "cstate",
                        "challenge123",
                        "forecast:read forecast:write",
                        "https://mcp.fri-edge.org/mcp",
                        nonce,
                        self.now_val[0],
                        self.now_val[0] + 600,
                    ),
                )
            id_token = self.oidc_key.sign_jwt(
                {
                    "iss": self.oidc_issuer,
                    "aud": self.oidc_client_id,
                    "exp": self.now_val[0] + 3600,
                    "nbf": self.now_val[0] - 5,
                    "nonce": nonce,
                    "email": email,
                    "email_verified": True,
                }
            )
            with mock.patch.object(self.mcp_oauth, "_oidc_exchange", return_value={"id_token": id_token}):
                resp = self.mcp_oauth.handle_oidc_callback({"state": [state], "code": ["oidc-code"]})
            self.assertEqual(resp.status, 200)
            html_body = resp.html_body or ""
            if is_uncapped:
                self.assertIn("Tracking only (no monthly cap)", html_body)
                self.assertIn("Exempt (tracking only, no monthly cap)", html_body)
            else:
                self.assertIn("$200 / month", html_body)
                self.assertIn("$50 per job", html_body)

        # 2. Hypothetical uncapped non-exempt caller: approval GET & POST work cleanly without monthly cap error
        gated_jwt = self._access_jwt(email="uncapped-gated@forecastingresearch.org")
        code_s, _, raw_s = _raw_http(
            self.port,
            "POST",
            "/v1/jobs",
            headers={"Cf-Access-Jwt-Assertion": gated_jwt, "Content-Type": "application/json"},
            body=json.dumps(_make_spec(100, title="Uncapped gated approval check")).encode("utf-8"),
        )
        self.assertEqual(code_s, 202)
        sub = json.loads(raw_s.decode("utf-8"))
        self.assertEqual(sub["status"], "pending_approval")
        token = sub["approve_url"].rsplit("/", 1)[-1]

        code_g, hdrs_g, raw_g = _raw_http(
            self.port,
            "GET",
            f"/approve/{token}",
            headers={"Cf-Access-Jwt-Assertion": gated_jwt},
        )
        self.assertEqual(code_g, 200)
        page_html = raw_g.decode("utf-8")
        self.assertIn("Month-to-date spend", page_html)
        self.assertIn("(no monthly cap)", page_html)
        self.assertNotIn("Monthly budget exceeded", page_html)

        csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page_html)
        self.assertIsNotNone(csrf_match)
        cookie_hdr = next(v for k, v in hdrs_g.items() if k.lower() == "set-cookie").split(";", 1)[0]
        code_p, _, _ = _raw_http(
            self.port,
            "POST",
            f"/approve/{token}",
            headers={
                "Cf-Access-Jwt-Assertion": gated_jwt,
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": cookie_hdr,
                "Origin": "https://forecast.fri-edge.org",
            },
            body=urlencode({"csrf_token": csrf_match.group(1), "decision": "approve"}).encode("utf-8"),
        )
        self.assertEqual(code_p, 200)
        self.assertEqual(self.store.get_job(sub["job_id"])["status"], "queued")

    def test_uncapped_runtime_cost_cap_and_concurrency_still_enforced(self) -> None:
        self._add_uncapped_callers()
        worker = ForecastWorker(store=self.store, jobs_dir=self.jobs_dir, callers=self.callers)
        self.assertEqual(worker._caller_auto_approve_usd("uncapped-svc.access"), 50.0)

        panel_info = {
            "rule": "rule_b",
            "members": [
                {
                    "key": "anthropic_opus",
                    "label": "Claude",
                    "epoch_name": "Claude Opus 5.5",
                    "lab": "Anthropic",
                    "pi_model": "anthropic/claude-opus-5-5",
                    "model": "anthropic/claude-opus-5-5",
                    "eci": 168.0,
                    "weight": 1.0,
                }
            ],
        }
        spec = _make_spec(2, title="Uncapped runtime stop check")
        spec["execution"]["batch_mode"] = "per_question"
        spec["execution"]["max_turns"] = 100
        spec["execution"]["max_retries"] = 2
        spec["execution"]["per_call_timeout_sec"] = 10800

        job_runaway, _ = self.store.create_job(
            caller_id="uncapped-svc.access",
            caller_name="uncapped-svc",
            spec=spec,
            panel_info=panel_info,
            estimated_cost_usd=5.0,
            monthly_budget_usd=None,
            initial_status="queued",
        )
        self.store.claim_next_job(global_max_concurrent=4, caller_max_concurrent_fn=lambda _c: 2, worker_pid=81120)

        def fake_runaway(*_args, **kwargs):
            key = kwargs["allowed_keys"][0]
            qid, _, horizon = key.partition("|")
            return {
                "rc": 0,
                "seconds": 0.01,
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 80.0},
                "evidence": [],
                "cells": {key: {"question_id": qid, "horizon": horizon, "probability": 0.5}},
                "answer": {},
            }

        status_r = execute_job(
            job_runaway["job_id"],
            store=self.store,
            jobs_dir=self.jobs_dir,
            env_file=self.env_file,
            eci_dir=self.eci_dir,
            baseline_runner=fake_runaway,
            runtime_cost_cap_multiplier=1.5,
            callers=self.callers,
        )
        self.assertEqual(status_r, "canceled")
        self.assertIn("Runtime cost cap exceeded ($80.00 > $75.00 cap", self.store.get_job(job_runaway["job_id"])["error"])

        # Per-caller concurrency cap (1 for owner@forecastingresearch.org) still enforced
        j1, _ = self.store.create_job(
            caller_id="owner@forecastingresearch.org",
            caller_name="owner",
            spec=_make_spec(1, title="Owner conc 1"),
            panel_info=panel_info,
            estimated_cost_usd=10.0,
            monthly_budget_usd=None,
            initial_status="queued",
        )
        j2, _ = self.store.create_job(
            caller_id="owner@forecastingresearch.org",
            caller_name="owner",
            spec=_make_spec(1, title="Owner conc 2"),
            panel_info=panel_info,
            estimated_cost_usd=10.0,
            monthly_budget_usd=None,
            initial_status="queued",
        )
        claimed1 = self.store.claim_next_job(
            global_max_concurrent=4,
            caller_max_concurrent_fn=lambda cid: self.callers.policy_for_caller_id(cid).max_concurrent_jobs,
            worker_pid=81121,
        )
        self.assertIsNotNone(claimed1)
        self.assertIn(claimed1["job_id"], {j1["job_id"], j2["job_id"]})
        other_id = j2["job_id"] if claimed1["job_id"] == j1["job_id"] else j1["job_id"]
        claimed2 = self.store.claim_next_job(
            global_max_concurrent=4,
            caller_max_concurrent_fn=lambda cid: self.callers.policy_for_caller_id(cid).max_concurrent_jobs,
            worker_pid=81122,
        )
        self.assertIsNone(claimed2)
        self.assertEqual(self.store.get_job(other_id)["status"], "queued")



if __name__ == "__main__":
    unittest.main()
