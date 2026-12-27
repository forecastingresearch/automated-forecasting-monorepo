"""Tests for general server-side shared forecast owner (`owner_id`) mapping across REST and MCP."""
from __future__ import annotations

import csv
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.parse

from fri_forecaster import eci
from fri_forecaster.service import (
    AccessJWTVerifier,
    AuthenticatedCaller,
    CallerRegistry,
    JWKSProvider,
    JobStore,
    MCPOAuthConfig,
    MCPOAuthService,
)
from fri_forecaster.service.auth import b64url_encode
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer
from fri_forecaster.service.store import PENDING_APPROVAL_STATUS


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


def _sample_workspace_spec(*, idempotency_key: str | None = "ws-batch-1") -> dict:
    spec = {
        "schema_version": "1",
        "project": "adhoc-forecast",
        "title": "Workspace simulation test",
        "mode": "workspace",
        "prompt": "Inspect data.csv and forecast q1.",
        "workspace": {
            "files": {"data.csv": "x,y\n1,2\n"},
            "allow_python": False,
        },
        "ensemble": {"rule": "rule_b", "require_all_keys": False},
        "research": {"backend": "exa", "min_research": 0},
        "execution": {"batch_mode": "batched"},
    }
    if idempotency_key:
        spec["idempotency_key"] = idempotency_key
    return spec


def _sample_large_questions_spec(*, count: int = 120, idempotency_key: str | None = None) -> dict:
    spec = _sample_questions_spec(idempotency_key=idempotency_key)
    spec["questions"] = [
        {
            "id": f"q_{i}",
            "question": f"Will event {i} occur before 2029?",
            "resolution_criteria": "Official announcement.",
            "answer_type": "binary",
            "horizons": ["2029-12-31"],
        }
        for i in range(count)
    ]
    return spec


class TestSharedOwnerRegistry(unittest.TestCase):
    def test_default_owner_is_isolated_caller_id(self) -> None:
        reg = CallerRegistry(data={
            "callers": {
                "svc-bot.access": {
                    "name": "svc-bot",
                    "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                    "max_concurrent_jobs": 2,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 500.0,
                },
                "*@example.org": {
                    "name": "staff",
                    "scopes": ["submit", "read_own", "cancel_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                },
            }
        })
        svc = reg.authorize_payload({"common_name": "svc-bot.access"})
        self.assertEqual(svc.owner_id, "svc-bot.access")
        self.assertEqual(svc.owner_caller_ids, frozenset({"svc-bot.access"}))

        staff = reg.authorize_payload({"email": "colleague@example.org"})
        self.assertEqual(staff.owner_id, "colleague@example.org")
        self.assertEqual(staff.owner_caller_ids, frozenset({"colleague@example.org"}))

    def test_exact_entries_with_matching_owner_id_share_symmetrically(self) -> None:
        reg = CallerRegistry(data={
            "callers": {
                "svc-bot.access": {
                    "name": "svc-bot",
                    "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                    "max_concurrent_jobs": 2,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 500.0,
                    "spend_approval_exempt": True,
                    "owner_id": "LEAD@EXAMPLE.ORG",
                },
                "lead@example.org": {
                    "name": "lead",
                    "scopes": ["submit", "read_own", "cancel_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                    "spend_approval_exempt": True,
                    "owner_id": "lead@example.org",
                },
                "other-svc.access": {
                    "name": "other-svc",
                    "scopes": ["submit", "read_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 100.0,
                },
                "*@example.org": {
                    "name": "staff",
                    "scopes": ["submit", "read_own", "cancel_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                },
            }
        })
        svc = reg.authorize_payload({"common_name": "svc-bot.access"})
        lead = reg.authorize_payload({"email": "lead@example.org"})
        other = reg.authorize_payload({"common_name": "other-svc.access"})
        colleague = reg.authorize_payload({"email": "colleague@example.org"})

        expected_group = frozenset({"svc-bot.access", "lead@example.org"})
        self.assertEqual(svc.owner_id, "lead@example.org")
        self.assertEqual(svc.owner_caller_ids, expected_group)
        self.assertEqual(lead.owner_id, "lead@example.org")
        self.assertEqual(lead.owner_caller_ids, expected_group)

        # Separate attribution, scopes, budgets, and concurrency preserved
        self.assertEqual(svc.caller_id, "svc-bot.access")
        self.assertEqual(lead.caller_id, "lead@example.org")
        self.assertIn("raw_prompt", svc.scopes)
        self.assertNotIn("raw_prompt", lead.scopes)
        self.assertEqual(svc.monthly_budget_usd, 500.0)
        self.assertEqual(lead.monthly_budget_usd, 200.0)
        self.assertEqual(svc.max_concurrent_jobs, 2)
        self.assertEqual(lead.max_concurrent_jobs, 1)

        # Colleagues & other exact entries stay completely isolated
        self.assertEqual(other.owner_id, "other-svc.access")
        self.assertEqual(other.owner_caller_ids, frozenset({"other-svc.access"}))
        self.assertEqual(colleague.owner_id, "colleague@example.org")
        self.assertEqual(colleague.owner_caller_ids, frozenset({"colleague@example.org"}))

    def test_invalid_owner_id_configurations_rejected(self) -> None:
        base_entry = {
            "name": "x",
            "scopes": ["submit", "read_own"],
            "max_concurrent_jobs": 1,
            "auto_approve_usd": 50.0,
            "monthly_budget_usd": 100.0,
        }

        # Wildcard pattern cannot set owner_id
        with self.assertRaises(ValueError):
            CallerRegistry(data={"callers": {"*@example.org": {**base_entry, "owner_id": "shared"}}})

        # Non-string / empty / wildcard / whitespace / malformed email owner_id rejected
        for bad in (True, 123, "", "   ", "a b", "*@example.org", "@example.org", "a@@example.org", "x" * 256):
            with self.assertRaises(ValueError, msg=f"expected rejection for {bad!r}"):
                CallerRegistry(data={"callers": {"svc-a": {**base_entry, "owner_id": bad}}})

        # Exact entry pointing to another exact entry that did NOT declare the same owner_id
        with self.assertRaises(ValueError):
            CallerRegistry(data={
                "callers": {
                    "svc-a": {**base_entry, "owner_id": "lead@example.org"},
                    "lead@example.org": {**base_entry},
                }
            })

        # Exact entry pointing to a wildcard-domain email without an explicit exact entry
        with self.assertRaises(ValueError):
            CallerRegistry(data={
                "callers": {
                    "svc-a": {**base_entry, "owner_id": "colleague@example.org"},
                    "*@example.org": {**base_entry},
                }
            })

    def test_authenticated_caller_direct_construction_defaults(self) -> None:
        caller = AuthenticatedCaller(
            caller_id="direct@example.org",
            name="direct",
            identity_kind="human",
            scopes=frozenset({"read_own"}),
            max_concurrent_jobs=1,
            auto_approve_usd=50.0,
            monthly_budget_usd=200.0,
            matched_pattern="direct@example.org",
        )
        self.assertEqual(caller.owner_id, "direct@example.org")
        self.assertEqual(caller.owner_caller_ids, frozenset({"direct@example.org"}))


class TestSharedOwnerEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.eci_dir = self.tmp / "eci"
        self.eci_dir.mkdir()
        _write_published_eci_snapshot(self.eci_dir)

        self.jobs_dir = self.tmp / "jobs"
        self.db_path = self.jobs_dir / "queue.db"
        self.now_val = [1_800_000_000.0]
        self.now_fn = lambda: self.now_val[0]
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
        self.oidc_key = _RSATestKey(self.tmp, kid="oidc-kid-1")
        self.callers_path = self.tmp / "callers.json"

        # Start UNLINKED so we can create pre-existing jobs before enabling shared owner_id
        self._write_callers(linked=False)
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
        self.next_oidc_email = ["lead@example.org"]

        def _fake_oidc_exchange(token_url, *, code, redirect_uri, client_id, client_secret):
            claims = {
                "iss": self.oidc_issuer,
                "aud": self.oidc_client_id,
                "exp": self.now_val[0] + 3600,
                "nbf": self.now_val[0] - 10,
                "sub": f"sub-{self.next_oidc_email[0]}",
                "email": self.next_oidc_email[0],
                "email_verified": True,
                "nonce": self._last_oidc_nonce,
            }
            return {"id_token": self.oidc_key.sign_jwt(claims), "access_token": "cf-at"}

        self._last_oidc_nonce = ""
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
        self._tmp.cleanup()

    def _write_callers(
        self,
        *,
        linked: bool,
        exempt: bool = True,
        extra_callers: dict | None = None,
    ) -> None:
        owner_extra = {"owner_id": "owner-alpha"} if linked else {}
        callers = {
            "svc-bot.access": {
                "name": "svc-bot",
                "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                "max_concurrent_jobs": 2,
                "auto_approve_usd": 50.0,
                "monthly_budget_usd": 500.0,
                "approver_email": "lead@example.org",
                "spend_approval_exempt": exempt,
                **owner_extra,
            },
            "lead@example.org": {
                "name": "lead",
                "scopes": ["submit", "read_own", "cancel_own"],
                "max_concurrent_jobs": 1,
                "auto_approve_usd": 50.0,
                "monthly_budget_usd": 200.0,
                "spend_approval_exempt": exempt,
                **owner_extra,
            },
            "other-svc.access": {
                "name": "other-svc",
                "scopes": ["submit", "read_own", "cancel_own"],
                "max_concurrent_jobs": 1,
                "auto_approve_usd": 50.0,
                "monthly_budget_usd": 100.0,
            },
            "other-group@example.org": {
                "name": "other-group",
                "scopes": ["submit", "read_own", "cancel_own"],
                "max_concurrent_jobs": 1,
                "auto_approve_usd": 50.0,
                "monthly_budget_usd": 200.0,
                "owner_id": "owner-beta",
            },
            "*@example.org": {
                "name": "staff",
                "scopes": ["submit", "read_own", "cancel_own"],
                "max_concurrent_jobs": 1,
                "auto_approve_usd": 50.0,
                "monthly_budget_usd": 200.0,
            },
        }
        if extra_callers:
            callers.update(extra_callers)
        self.callers_path.write_text(json.dumps({"callers": callers}), encoding="utf-8")
        # Bump mtime cleanly to guarantee hot-reload even within the same filesystem tick
        st = self.callers_path.stat()
        os.utime(self.callers_path, (st.st_atime + 2, st.st_mtime + 2))

    def _access_jwt(self, *, email: str | None = None, common_name: str | None = None) -> str:
        payload = {
            "iss": f"https://{self.access_team}",
            "aud": [self.access_aud],
            "exp": self.now_val[0] + 3600,
            "nbf": self.now_val[0] - 10,
        }
        if email:
            payload["email"] = email
        if common_name:
            payload["common_name"] = common_name
        return self.access_key.sign_jwt(payload)

    def _oauth_login(self, email: str) -> tuple[str, str]:
        """Run full OAuth 2.1 + PKCE flow and return (access_token, consent_html)."""
        self.next_oidc_email[0] = email
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/oauth/register",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/json"},
            body=json.dumps({
                "client_name": "Claude Desktop",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
                "token_endpoint_auth_method": "none",
            }).encode(),
        )
        self.assertEqual(code, 201)
        cid = json.loads(raw)["client_id"]
        verifier, challenge = _pkce_pair()
        qs = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-1",
        })
        code, hdrs, _ = _raw_http(self.port, "GET", f"/oauth/authorize?{qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 302)
        oq = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self._last_oidc_nonce = oq["nonce"][0]

        cb_qs = urllib.parse.urlencode({"code": "up-code", "state": oq["state"][0]})
        code, hdrs, raw = _raw_http(self.port, "GET", f"/oauth/callback?{cb_qs}", host="mcp.fri-edge.org")
        self.assertEqual(code, 200)
        consent_html = raw.decode("utf-8")
        m_csrf = re.search(r'name="csrf_token" value="([^"]+)"', consent_html)
        self.assertIsNotNone(m_csrf)
        cookie = hdrs["set-cookie"].split(";", 1)[0]

        code, hdrs, _ = _raw_http(
            self.port,
            "POST",
            "/oauth/consent",
            host="mcp.fri-edge.org",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
            body=urllib.parse.urlencode({"csrf_token": m_csrf.group(1), "decision": "approve"}).encode(),
        )
        self.assertEqual(code, 302)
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
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "client_id": cid,
                "code_verifier": verifier,
            }).encode(),
        )
        self.assertEqual(code, 200)
        return json.loads(raw)["access_token"], consent_html

    def _mcp_tool(self, access_token: str, tool_name: str, arguments: dict | None = None) -> tuple[bool, dict]:
        code, _, raw = _raw_http(
            self.port,
            "POST",
            "/mcp",
            host="mcp.fri-edge.org",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments or {}},
            }).encode(),
        )
        self.assertEqual(code, 200)
        res = json.loads(raw)["result"]
        return bool(res["isError"]), res["structuredContent"]

    def _rest(self, method: str, path: str, jwt: str, body: dict | None = None) -> tuple[int, bytes]:
        hdrs = {"Cf-Access-Jwt-Assertion": jwt}
        raw_body = None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode("utf-8")
        code, _, raw = _raw_http(self.port, method, path, host="forecast.fri-edge.org", headers=hdrs, body=raw_body)
        return code, raw

    def _finish_with_artifacts(self, job_id: str, *, include_workspace: bool = False) -> None:
        jdir = self.jobs_dir / job_id
        (jdir / "result.json").write_text(json.dumps({"job_id": job_id, "status": "succeeded", "items": [{"id": "q1"}]}), encoding="utf-8")
        (jdir / "result.csv").write_text(f"job_id,p\n{job_id},0.55\n", encoding="utf-8")
        (jdir / "evidence.json").write_text("[]", encoding="utf-8")
        (jdir / "events.jsonl").write_text("{}\n", encoding="utf-8")
        (jdir / "bundle.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        if include_workspace:
            (jdir / "workspace.tar.gz").write_bytes(b"\x1f\x8bworkspace-bytes")
        self.store.finish_job(job_id, status="succeeded")

    def test_bidirectional_existing_and_future_jobs_isolation_and_hot_unlink(self) -> None:
        svc_jwt = self._access_jwt(common_name="svc-bot.access")
        lead_jwt = self._access_jwt(email="lead@example.org")
        colleague_jwt = self._access_jwt(email="colleague@example.org")
        other_svc_jwt = self._access_jwt(common_name="other-svc.access")
        other_group_jwt = self._access_jwt(email="other-group@example.org")

        lead_at, unlinked_consent = self._oauth_login("lead@example.org")
        colleague_at, colleague_consent = self._oauth_login("colleague@example.org")
        other_group_at, _ = self._oauth_login("other-group@example.org")
        self.assertNotIn("Shared forecast owner", unlinked_consent)
        self.assertNotIn("Shared forecast owner", colleague_consent)

        # 1. Pre-existing jobs created BEFORE owner_id linking
        code, raw = self._rest("POST", "/v1/jobs", svc_jwt, _sample_workspace_spec(idempotency_key="pre-svc-ws"))
        self.assertEqual(code, 202, raw)
        pre_svc_job = json.loads(raw)["job_id"]
        self._finish_with_artifacts(pre_svc_job, include_workspace=True)

        is_err, sub = self._mcp_tool(lead_at, "submit_forecast", {
            "project": "lead-proj",
            "title": "Pre-existing lead job",
            "questions": [{"id": "q1", "question": "Test?", "answer_type": "binary"}],
        })
        self.assertFalse(is_err, sub)
        pre_lead_job = sub["job_id"]
        self._finish_with_artifacts(pre_lead_job, include_workspace=False)

        is_err, c_sub = self._mcp_tool(colleague_at, "submit_forecast", {
            "project": "colleague-proj",
            "title": "Colleague private job",
            "questions": [{"id": "q1", "question": "Private?", "answer_type": "binary"}],
        })
        self.assertFalse(is_err, c_sub)
        colleague_job = c_sub["job_id"]
        self._finish_with_artifacts(colleague_job, include_workspace=False)

        # Before linking: strictly isolated in both directions
        is_err, _ = self._mcp_tool(lead_at, "get_forecast_job", {"job_id": pre_svc_job})
        self.assertTrue(is_err)
        code, _ = self._rest("GET", f"/v1/jobs/{pre_lead_job}", svc_jwt)
        self.assertEqual(code, 404)

        # 2. Enable shared owner_id for ONLY svc-bot.access and lead@example.org (no DB migration!)
        self._write_callers(linked=True)

        # Consent page now surfaces shared forecast owner for lead only
        _, linked_consent = self._oauth_login("lead@example.org")
        _, colleague_consent2 = self._oauth_login("colleague@example.org")
        self.assertIn("Shared forecast owner:", linked_consent)
        self.assertIn("owner-alpha", linked_consent)
        self.assertNotIn("Shared forecast owner:", colleague_consent2)

        # 3. Direction A: lead@example.org (MCP + REST) sees & opens svc-bot's existing workspace job
        is_err, lst = self._mcp_tool(lead_at, "list_forecast_jobs", {})
        self.assertFalse(is_err)
        by_id = {j["job_id"]: j for j in lst["jobs"]}
        self.assertEqual(set(by_id), {pre_svc_job, pre_lead_job})
        self.assertEqual(by_id[pre_svc_job]["caller_id"], "svc-bot.access")
        self.assertEqual(by_id[pre_svc_job]["caller_name"], "svc-bot")
        self.assertEqual(by_id[pre_lead_job]["caller_id"], "lead@example.org")
        self.assertEqual(by_id[pre_lead_job]["caller_name"], "lead")

        is_err, detail = self._mcp_tool(lead_at, "get_forecast_job", {"job_id": pre_svc_job})
        self.assertFalse(is_err, detail)
        self.assertEqual(detail["caller_id"], "svc-bot.access")
        self.assertEqual(detail["mode"], "workspace")
        self.assertIn("workspace.tar.gz", detail["artifacts"])
        self.assertIn("workspace.tar.gz", detail["download_urls"])

        ws_dl_path = urllib.parse.urlsplit(detail["download_urls"]["workspace.tar.gz"]).path
        code, hdrs, raw = _raw_http(self.port, "GET", ws_dl_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 200)
        self.assertEqual(raw, b"\x1f\x8bworkspace-bytes")
        self.assertIn("application/gzip", hdrs["content-type"])

        is_err, res = self._mcp_tool(lead_at, "get_forecast_result", {"job_id": pre_svc_job})
        self.assertFalse(is_err, res)
        self.assertEqual(res["job_id"], pre_svc_job)
        csv_dl_path = urllib.parse.urlsplit(res["download_urls"]["result.csv"]).path
        code, _, raw = _raw_http(self.port, "GET", csv_dl_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 200)
        self.assertIn(pre_svc_job, raw.decode("utf-8"))

        # Lead via REST can also open svc-bot's workspace artifact, but STILL cannot submit workspace/raw_prompt!
        code, raw = self._rest("GET", f"/v1/jobs/{pre_svc_job}/artifacts/workspace.tar.gz", lead_jwt)
        self.assertEqual(code, 200)
        self.assertEqual(raw, b"\x1f\x8bworkspace-bytes")

        code, _ = self._rest("POST", "/v1/jobs", lead_jwt, _sample_workspace_spec(idempotency_key="lead-ws-denied"))
        self.assertEqual(code, 403)

        # 4. Direction B: svc-bot.access (REST) sees & opens lead's existing job & future jobs
        code, raw = self._rest("GET", "/v1/jobs", svc_jwt)
        self.assertEqual(code, 200)
        svc_ids = {j["job_id"]: j for j in json.loads(raw)["jobs"]}
        self.assertEqual(set(svc_ids), {pre_svc_job, pre_lead_job})
        self.assertEqual(svc_ids[pre_lead_job]["caller_id"], "lead@example.org")

        code, raw = self._rest("GET", f"/v1/jobs/{pre_lead_job}", svc_jwt)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["caller_id"], "lead@example.org")

        code, raw = self._rest("GET", f"/v1/jobs/{pre_lead_job}/result", svc_jwt)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["job_id"], pre_lead_job)

        code, raw = self._rest("GET", f"/v1/jobs/{pre_lead_job}/artifacts/result.csv", svc_jwt)
        self.assertEqual(code, 200)
        self.assertIn(pre_lead_job, raw.decode("utf-8"))

        # 5. Future jobs + cross-cancel in BOTH directions preserving attribution
        code, raw = self._rest("POST", "/v1/jobs", svc_jwt, _sample_questions_spec(idempotency_key="fut-svc"))
        self.assertEqual(code, 202)
        fut_svc_job = json.loads(raw)["job_id"]
        # plan.json keeps original caller_id and records owner_id
        plan = json.loads((self.jobs_dir / fut_svc_job / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["caller_id"], "svc-bot.access")
        self.assertEqual(plan["caller_name"], "svc-bot")
        self.assertEqual(plan["owner_id"], "owner-alpha")

        # Lead cancels svc-bot's queued job via MCP
        is_err, c_resp = self._mcp_tool(lead_at, "cancel_forecast_job", {"job_id": fut_svc_job})
        self.assertFalse(is_err, c_resp)
        self.assertEqual(c_resp["action"], "canceled")
        self.assertEqual(self.store.get_job(fut_svc_job)["caller_id"], "svc-bot.access")

        # Lead submits future job; svc-bot cancels it via REST
        is_err, fut_lead_sub = self._mcp_tool(lead_at, "submit_forecast", {
            "project": "lead-proj",
            "title": "Future lead job",
            "questions": [{"id": "q1", "question": "Future?", "answer_type": "binary"}],
        })
        self.assertFalse(is_err, fut_lead_sub)
        fut_lead_job = fut_lead_sub["job_id"]
        code, raw = self._rest("POST", f"/v1/jobs/{fut_lead_job}/cancel", svc_jwt)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["action"], "canceled")
        self.assertEqual(self.store.get_job(fut_lead_job)["caller_id"], "lead@example.org")

        # 6. Negative / Isolation cases: colleague, other-svc, other-group cannot see/open/download/cancel
        for unauth_jwt in (colleague_jwt, other_svc_jwt, other_group_jwt):
            for target in (pre_svc_job, pre_lead_job):
                code, _ = self._rest("GET", f"/v1/jobs/{target}", unauth_jwt)
                self.assertEqual(code, 404)
                code, _ = self._rest("GET", f"/v1/jobs/{target}/result", unauth_jwt)
                self.assertEqual(code, 404)
                code, _ = self._rest("GET", f"/v1/jobs/{target}/artifacts/result.csv", unauth_jwt)
                self.assertEqual(code, 404)
                code, _ = self._rest("POST", f"/v1/jobs/{target}/cancel", unauth_jwt)
                self.assertEqual(code, 404)

        for unauth_at in (colleague_at, other_group_at):
            is_err, ul = self._mcp_tool(unauth_at, "list_forecast_jobs", {})
            self.assertFalse(is_err)
            ul_ids = {j["job_id"] for j in ul["jobs"]}
            self.assertNotIn(pre_svc_job, ul_ids)
            self.assertNotIn(pre_lead_job, ul_ids)
            is_err, _ = self._mcp_tool(unauth_at, "get_forecast_job", {"job_id": pre_svc_job})
            self.assertTrue(is_err)
            is_err, _ = self._mcp_tool(unauth_at, "get_forecast_result", {"job_id": pre_svc_job})
            self.assertTrue(is_err)

        # Shared group CANNOT see colleague's private job either
        is_err, _ = self._mcp_tool(lead_at, "get_forecast_job", {"job_id": colleague_job})
        self.assertTrue(is_err)
        code, _ = self._rest("GET", f"/v1/jobs/{colleague_job}", svc_jwt)
        self.assertEqual(code, 404)

        # 7. Live hot-reload unlinking immediately revokes cross-access including existing signed /dl/ URLs
        self._write_callers(linked=False)
        is_err, _ = self._mcp_tool(lead_at, "get_forecast_job", {"job_id": pre_svc_job})
        self.assertTrue(is_err)
        code, _, _ = _raw_http(self.port, "GET", ws_dl_path, host="mcp.fri-edge.org")
        self.assertEqual(code, 404)
        code, _ = self._rest("GET", f"/v1/jobs/{pre_lead_job}", svc_jwt)
        self.assertEqual(code, 404)

    def test_budgets_concurrency_and_spend_approval_controls_preserved(self) -> None:
        # Link svc-bot ($500/mo, max_concurrent=2) and lead ($200/mo, max_concurrent=1)
        # PLUS a second human partner@example.org in the same owner group, all non-exempt
        self._write_callers(
            linked=True,
            exempt=False,
            extra_callers={
                "partner@example.org": {
                    "name": "partner",
                    "scopes": ["submit", "read_own", "cancel_own"],
                    "max_concurrent_jobs": 1,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 200.0,
                    "owner_id": "owner-alpha",
                }
            },
        )
        svc_jwt = self._access_jwt(common_name="svc-bot.access")
        lead_jwt = self._access_jwt(email="lead@example.org")
        partner_jwt = self._access_jwt(email="partner@example.org")
        lead_at, _ = self._oauth_login("lead@example.org")

        # Seed $450 of existing spend under svc-bot.access this month (over lead's $200 cap, under svc-bot's $500 cap)
        code, raw = self._rest("POST", "/v1/jobs", svc_jwt, _sample_questions_spec(idempotency_key="seed-spend"))
        self.assertEqual(code, 202)
        seed_job = json.loads(raw)["job_id"]
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE jobs SET status = 'succeeded', actual_cost_usd = 450.0 WHERE job_id = ?", (seed_job,))
            conn.commit()

        # 1. Usage reflects per-caller spend & budget while exposing shared owner_id
        code, raw = self._rest("GET", "/v1/usage", svc_jwt)
        self.assertEqual(code, 200)
        svc_usage = json.loads(raw)
        self.assertEqual(svc_usage["owner_id"], "owner-alpha")
        self.assertEqual(svc_usage["budget"]["committed_spend_usd"], 450.0)
        self.assertEqual(svc_usage["budget"]["remaining_budget_usd"], 50.0)

        is_err, lead_usage = self._mcp_tool(lead_at, "forecast_usage", {})
        self.assertFalse(is_err)
        self.assertEqual(lead_usage["caller_id"], "lead@example.org")
        self.assertEqual(lead_usage["owner_id"], "owner-alpha")
        self.assertEqual(lead_usage["budget"]["monthly_budget_usd"], 200.0)
        self.assertEqual(lead_usage["budget"]["committed_spend_usd"], 0.0)
        self.assertEqual(lead_usage["budget"]["remaining_budget_usd"], 200.0)

        # 2. Lead is NOT blocked by svc-bot's $450 spend when submitting a small job under lead's $200 cap
        is_err, sub_ok = self._mcp_tool(lead_at, "submit_forecast", {
            "project": "lead-proj",
            "title": "Small job under lead cap",
            "questions": [{"id": "q1", "question": "Ok?", "answer_type": "binary"}],
        })
        self.assertFalse(is_err, sub_ok)
        self.assertEqual(sub_ok["status"], "queued")

        # 3. Lead does NOT inherit svc-bot's $500 budget: >$200 estimate is rejected (402)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET actual_cost_usd = 199.5, status = 'succeeded' WHERE job_id = ?",
                (sub_ok["job_id"],),
            )
            conn.commit()
        code, raw = self._rest("POST", "/v1/jobs", lead_jwt, _sample_questions_spec(idempotency_key="over-lead-cap"))
        self.assertEqual(code, 402, raw)
        self.assertEqual(json.loads(raw)["error"], "monthly_budget_exceeded")

        # Reset lead's spend to $0 so we can test spend approval controls cleanly
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE jobs SET actual_cost_usd = 0.0 WHERE job_id = ?", (sub_ok["job_id"],))
            conn.commit()

        # 4. Spend approval >$50 still holds job in pending_approval; only designated approver can approve
        large_spec = _sample_large_questions_spec(count=60, idempotency_key="lead-over-50")
        code, raw = self._rest("POST", "/v1/jobs", lead_jwt, large_spec)
        self.assertEqual(code, 202, raw)
        pending = json.loads(raw)
        self.assertEqual(pending["status"], PENDING_APPROVAL_STATUS)
        approve_path = urllib.parse.urlsplit(pending["approve_url"]).path

        # Service token in same owner group CANNOT open /approve/<token> (403 human required)
        code, _ = self._rest("GET", approve_path, svc_jwt)
        self.assertEqual(code, 403)

        # Another human in same owner group CANNOT approve lead's spend (403 wrong account)
        code, _ = self._rest("GET", approve_path, partner_jwt)
        self.assertEqual(code, 403)

        # Lead CAN open its own approval page
        code, _ = self._rest("GET", approve_path, lead_jwt)
        self.assertEqual(code, 200)

        # If partner cancels the pending_approval job via cancel endpoint, decided_by records partner
        code, raw = self._rest("POST", f"/v1/jobs/{pending['job_id']}/cancel", partner_jwt)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["action"], "canceled")
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT decision, decided_by FROM job_approvals WHERE job_id = ?", (pending["job_id"],)).fetchone()
        self.assertEqual(row, ("canceled", "partner@example.org"))

        # 5. Per-caller concurrency caps remain independent (svc-bot=2, lead=1)
        self.now_val[0] += 1
        code, raw = self._rest("POST", "/v1/jobs", svc_jwt, _sample_questions_spec(idempotency_key="c-svc-1"))
        self.assertEqual(code, 202)
        self.now_val[0] += 1
        code, raw = self._rest("POST", "/v1/jobs", svc_jwt, _sample_questions_spec(idempotency_key="c-svc-2"))
        self.assertEqual(code, 202)
        self.now_val[0] += 1
        code, raw = self._rest("POST", "/v1/jobs", lead_jwt, _sample_questions_spec(idempotency_key="c-lead-1"))
        self.assertEqual(code, 202)
        self.now_val[0] += 1
        code, raw = self._rest("POST", "/v1/jobs", lead_jwt, _sample_questions_spec(idempotency_key="c-lead-2"))
        self.assertEqual(code, 202)

        def _limit(cid: str) -> int:
            pol = self.callers.policy_for_caller_id(cid)
            return pol.max_concurrent_jobs if pol else 1

        c1 = self.store.claim_next_job(global_max_concurrent=5, caller_max_concurrent_fn=_limit, worker_pid=1001)
        c2 = self.store.claim_next_job(global_max_concurrent=5, caller_max_concurrent_fn=_limit, worker_pid=1001)
        c3 = self.store.claim_next_job(global_max_concurrent=5, caller_max_concurrent_fn=_limit, worker_pid=1001)
        c4 = self.store.claim_next_job(global_max_concurrent=5, caller_max_concurrent_fn=_limit, worker_pid=1001)
        # svc-bot gets 2 slots, lead gets 1 slot, lead's 2nd job stays queued!
        self.assertEqual([c1["caller_id"], c2["caller_id"], c3["caller_id"]], ["svc-bot.access", "svc-bot.access", "lead@example.org"])
        self.assertIsNone(c4)

        # 6. Store methods fail closed when passed empty owner caller_ids
        self.assertEqual(self.store.list_jobs(caller_ids=()), [])
        self.assertIsNone(self.store.owned_job_status(c1["job_id"], caller_ids=()))
        self.assertIsNone(self.store.get_owned_job_detail(c1["job_id"], caller_ids=()))
        self.assertEqual(self.store.request_cancel(c1["job_id"], caller_id="lead@example.org", owner_caller_ids=()), (None, "not_found"))


if __name__ == "__main__":
    unittest.main()
