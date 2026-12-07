"""Comprehensive unit and end-to-end tests for the shared forecast-prod job service."""
from __future__ import annotations

import csv
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile

from fri_forecaster import eci
from fri_forecaster.service import (
    AccessJWTVerifier,
    AuthError,
    CallerRegistry,
    JWKSProvider,
    JobStore,
    MissingKeyError,
    SpecValidationError,
    aggregate_job_results,
    eci_weights,
    estimate_job_cost,
    resolve_rule_b_panel,
    validate_job_spec,
    weighted_mean,
)
from fri_forecaster.service.auth import b64url_encode
from fri_forecaster.service.client import ClientAPIError, ForecastClient, main as client_main
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer
from fri_forecaster.service.worker import ForecastWorker, build_isolated_env, execute_job


# ── Real RSA-2048 JWT test helper using system openssl ────────────────────────

class _RSATestKey:
    """Generates a real RSA-2048 keypair via openssl for authentic RS256 JWT tests."""

    def __init__(self, tmpdir: Path, kid: str = "test-kid-1"):
        self.kid = kid
        self.priv_pem = tmpdir / f"{kid}.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(self.priv_pem)],
            check=True,
            capture_output=True,
        )
        # Extract modulus (n) and public exponent (e) via openssl text output
        mod_out = subprocess.check_output(
            ["openssl", "rsa", "-in", str(self.priv_pem), "-modulus", "-noout"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        n_hex = mod_out.split("=", 1)[1].strip()
        n_bytes = bytes.fromhex(n_hex)
        e_bytes = (65537).to_bytes(3, "big")
        self.jwk = {
            "kty": "RSA",
            "alg": "RS256",
            "use": "sig",
            "kid": kid,
            "n": b64url_encode(n_bytes),
            "e": b64url_encode(e_bytes),
        }

    def sign_jwt(self, payload: dict, *, header_overrides: dict | None = None) -> str:
        header = {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        if header_overrides:
            header.update(header_overrides)
        h_b64 = b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        p_b64 = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        sig = subprocess.check_output(
            ["openssl", "dgst", "-sha256", "-sign", str(self.priv_pem)],
            input=signing_input,
            stderr=subprocess.DEVNULL,
        )
        return f"{h_b64}.{p_b64}.{b64url_encode(sig)}"


def _write_published_eci_snapshot(eci_dir: Path, day: str = "2026-12-07", rows: list[tuple] | None = None) -> Path:
    """Write a published-format Epoch ECI snapshot."""
    if rows is None:
        rows = [
            ("Claude Opus 5.5", 168.0, "Anthropic"),
            ("Claude Sonnet 5.5", 166.5, "Anthropic"),        # Same lab -> skipped by Rule B!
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


def _sample_questions_spec(*, idempotency_key: str | None = "batch-1", confirm_over_budget: bool = False, extra_questions: int = 0) -> dict:
    questions = [
        {
            "id": "q_bin",
            "question": "Will policy X pass before 2028?",
            "resolution_criteria": "Official statutory enactment.",
            "background": "Bill introduced in Q4.",
            "answer_type": "binary",
            "horizons": ["2028-12-31"],
        },
        {
            "id": "q_num",
            "question": "What will GDP growth be in 2027?",
            "answer_type": "numeric",
            "unit": "percent",
            "horizons": ["2027-12-31"],
        },
        {
            "id": "q_pct",
            "question": "What will benchmark score be in 2027?",
            "answer_type": "percentile",
            "quantiles": [0.1, 0.5, 0.9],
            "horizons": ["2027-12-31"],
        },
        {
            "id": "q_cat",
            "question": "Which lab leads ECI at end of 2027?",
            "answer_type": "categorical",
            "options": ["LabA", "LabB", "Other"],
            "horizons": ["2027-12-31"],
        },
    ]
    for i in range(extra_questions):
        questions.append({
            "id": f"q_extra_{i}",
            "question": f"Extra question {i}?",
            "answer_type": "binary",
            "horizons": ["2028-12-31"],
        })
    spec = {
        "schema_version": "1",
        "project": "policy-pareto",
        "title": "Bio-policy test batch",
        "mode": "questions",
        "questions": questions,
        "ensemble": {"rule": "rule_b", "require_all_keys": True},
        "research": {"backend": "exa", "min_research": 0, "block_url_patterns": [], "block_domains": []},
        "execution": {
            "batch_mode": "batched",
            "max_turns": 100,
            "per_call_timeout_sec": 10800,
            "max_retries": 2,
            "confirm_over_budget": confirm_over_budget,
        },
    }
    if idempotency_key is not None:
        spec["idempotency_key"] = idempotency_key
    return spec


def _sample_callers_config() -> dict:
    return {
        "callers": {
            "cos-main-svc-token-id": {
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
            "low-budget-svc": {
                "name": "low-budget",
                "scopes": ["submit", "read_own", "cancel_own"],
                "max_concurrent_jobs": 1,
                "auto_approve_usd": 5.0,
                "monthly_budget_usd": 12.0,
            },
        }
    }


def _http_request(url: str, *, method: str = "GET", headers: dict | None = None, body: dict | None = None) -> tuple[int, dict | bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except ValueError:
            return exc.code, raw


# ── 1. JWT & Caller Auth Tests ────────────────────────────────────────────────

class TestAccessAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.key1 = _RSATestKey(cls.tmp, "kid-1")
        cls.key2 = _RSATestKey(cls.tmp, "kid-2")
        cls.team = "fri-test.cloudflareaccess.com"
        cls.aud = "aud-tag-123456"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _verifier(self, jwks_keys=None, *, now=1_800_000_000.0, fetches=None):
        current_keys = list(jwks_keys if jwks_keys is not None else [self.key1.jwk])

        def fetcher(url):
            if fetches is not None:
                fetches.append(url)
            return {"keys": list(current_keys)}

        provider = JWKSProvider(self.team, ttl_seconds=300, min_refresh_interval=0, fetcher=fetcher)
        return AccessJWTVerifier(self.team, self.aud, jwks_provider=provider, now_fn=lambda: now), current_keys

    def _valid_payload(self, **overrides):
        base = {
            "iss": f"https://{self.team}",
            "aud": [self.aud],
            "exp": 1_800_003_600,
            "nbf": 1_799_999_900,
            "common_name": "cos-main-svc-token-id",
        }
        base.update(overrides)
        return base

    def test_valid_rs256_jwt_verifies_and_authorizes_service_token_and_human_wildcard(self):
        verifier, _ = self._verifier()
        reg = CallerRegistry(data=_sample_callers_config())

        # Service token
        tok = self.key1.sign_jwt(self._valid_payload())
        payload = verifier.verify(tok)
        caller = reg.authorize_payload(payload)
        self.assertEqual(caller.caller_id, "cos-main-svc-token-id")
        self.assertEqual(caller.name, "cos-main")
        self.assertEqual(caller.identity_kind, "service_token")
        self.assertTrue(caller.has_scope("raw_prompt"))
        self.assertEqual(caller.auto_approve_usd, 50.0)
        self.assertEqual(caller.monthly_budget_usd, 500.0)

        # Human wildcard gives distinct caller_id per email
        tok_alice = self.key1.sign_jwt(self._valid_payload(common_name=None, email="Alice@ForecastingResearch.org"))
        caller_alice = reg.authorize_payload(verifier.verify(tok_alice))
        self.assertEqual(caller_alice.caller_id, "alice@forecastingresearch.org")
        self.assertEqual(caller_alice.name, "fri-staff")
        self.assertFalse(caller_alice.has_scope("raw_prompt"))

        # Unknown domain rejected
        tok_evil = self.key1.sign_jwt(self._valid_payload(common_name=None, email="evil@example.com"))
        with self.assertRaises(AuthError) as ctx:
            reg.authorize_payload(verifier.verify(tok_evil))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_jwt_rejects_bad_sig_aud_iss_exp_nbf_alg_and_missing(self):
        verifier, _ = self._verifier()

        # Missing token -> 401
        with self.assertRaises(AuthError) as ctx:
            verifier.verify("")
        self.assertEqual(ctx.exception.status_code, 401)

        # Tampered payload -> 403 invalid_signature
        good = self.key1.sign_jwt(self._valid_payload())
        h, p, s = good.split(".")
        tampered_p = b64url_encode(json.dumps(self._valid_payload(common_name="other")).encode())
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(f"{h}.{tampered_p}.{s}")
        self.assertEqual(ctx.exception.code, "invalid_signature")

        # Signed by wrong RSA key claiming kid-1 -> 403 invalid_signature
        wrong_sig = self.key2.sign_jwt(self._valid_payload(), header_overrides={"kid": "kid-1"})
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(wrong_sig)
        self.assertEqual(ctx.exception.code, "invalid_signature")

        # Wrong aud -> 403 invalid_audience
        bad_aud = self.key1.sign_jwt(self._valid_payload(aud=["wrong-aud"]))
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(bad_aud)
        self.assertEqual(ctx.exception.code, "invalid_audience")

        # Wrong iss -> 403 invalid_issuer
        bad_iss = self.key1.sign_jwt(self._valid_payload(iss="https://other.cloudflareaccess.com"))
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(bad_iss)
        self.assertEqual(ctx.exception.code, "invalid_issuer")

        # Expired -> 403 token_expired
        expired = self.key1.sign_jwt(self._valid_payload(exp=1_799_999_000))
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(expired)
        self.assertEqual(ctx.exception.code, "token_expired")

        # Future nbf (>30s) -> 403 token_not_yet_valid
        future_nbf = self.key1.sign_jwt(self._valid_payload(nbf=1_800_000_120))
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(future_nbf)
        self.assertEqual(ctx.exception.code, "token_not_yet_valid")

        # Non-RS256 alg -> 403 invalid_alg
        bad_alg = self.key1.sign_jwt(self._valid_payload(), header_overrides={"alg": "HS256"})
        with self.assertRaises(AuthError) as ctx:
            verifier.verify(bad_alg)
        self.assertEqual(ctx.exception.code, "invalid_alg")

    def test_jwks_refreshes_on_kid_miss(self):
        fetches = []
        verifier, live_keys = self._verifier([self.key1.jwk], fetches=fetches)
        tok1 = self.key1.sign_jwt(self._valid_payload())
        verifier.verify(tok1)
        self.assertEqual(len(fetches), 1)
        # Cached hit does not refetch
        verifier.verify(tok1)
        self.assertEqual(len(fetches), 1)
        # Key rotates to kid-2
        live_keys.append(self.key2.jwk)
        tok2 = self.key2.sign_jwt(self._valid_payload())
        verifier.verify(tok2)
        self.assertEqual(len(fetches), 2)


# ── 2. Rule B Panel Resolution & Schema Validation Tests ──────────────────────

class TestRuleBAndSchema(unittest.TestCase):
    def test_rule_b_selection_h5_weights_and_direct_only_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            eci_dir = Path(tmp)
            _write_published_eci_snapshot(eci_dir)
            full_env = {
                "ANTHROPIC_API_KEY": "sk-ant-test",
                "OPENAI_API_KEY": "sk-oai-test",
                "GEMINI_API_KEY": "sk-gem-test",
                "XAI_API_KEY": "sk-xai-test",
                "EXA_API_KEY": "exa-test",
            }
            check = resolve_rule_b_panel(snapshot_dir=eci_dir, env=full_env, require_all_keys=True)
            self.assertTrue(check["ok"])
            # Skips Claude Sonnet 5.5 (second Anthropic model) -> seats 4 distinct labs
            self.assertEqual(
                [m["epoch_name"] for m in check["members"]],
                ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro", "Grok 4.20"],
            )
            self.assertEqual(
                [m["lab"] for m in check["members"]],
                ["Anthropic", "OpenAI", "Google DeepMind", "xAI"],
            )
            expected_ws = eci_weights([168.0, 166.0, 162.0, 158.0], half_life=5.0)
            for m, w in zip(check["members"], expected_ws):
                self.assertAlmostEqual(m["weight"], w, places=5)
            # Secret values never appear in check output
            serialized = json.dumps(check)
            for secret in full_env.values():
                self.assertNotIn(secret, serialized)

    def test_missing_direct_key_raises_and_alerts_without_recommending_openrouter(self):
        with tempfile.TemporaryDirectory() as tmp:
            eci_dir = Path(tmp)
            _write_published_eci_snapshot(
                eci_dir,
                rows=[
                    ("Claude Opus 5.5", 168.0, "Anthropic"),
                    ("GPT-6 Astra", 166.0, "OpenAI"),
                    ("Gemini 3.1 Pro", 162.0, "Google DeepMind"),
                    ("Muse Wonder", 160.0, "Meta AI"),
                ],
            )
            partial_env = {
                "ANTHROPIC_API_KEY": "sk-ant",
                "OPENAI_API_KEY": "sk-oai",
                "GEMINI_API_KEY": "sk-gem",
                "OPENROUTER_API_KEY": "sk-or-must-not-satisfy",
                "EXA_API_KEY": "exa-test",
            }
            ledger = Path(tmp) / "alerts.jsonl"
            old_alerts_file = os.environ.get("FRI_ALERTS_FILE")
            old_ledger = os.environ.get("FRI_ALERT_LEDGER")
            try:
                os.environ["FRI_ALERTS_FILE"] = str(Path(tmp) / "nonexistent-alerts.json")
                os.environ["FRI_ALERT_LEDGER"] = str(ledger)
                with self.assertRaises(MissingKeyError) as ctx:
                    resolve_rule_b_panel(
                        snapshot_dir=eci_dir,
                        env=partial_env,
                        require_all_keys=True,
                        alert_deployment="forecast-service",
                    )
            finally:
                if old_alerts_file is None:
                    os.environ.pop("FRI_ALERTS_FILE", None)
                else:
                    os.environ["FRI_ALERTS_FILE"] = old_alerts_file
                if old_ledger is None:
                    os.environ.pop("FRI_ALERT_LEDGER", None)
                else:
                    os.environ["FRI_ALERT_LEDGER"] = old_ledger

            self.assertEqual(len(ctx.exception.missing_keys), 1)
            self.assertEqual(ctx.exception.missing_keys[0]["env_var"], "META_API_KEY")
            self.assertNotIn("OPENROUTER", str(ctx.exception))
            self.assertTrue(ledger.is_file())
            entry = json.loads(ledger.read_text().splitlines()[0])
            self.assertEqual(entry["deployment"], "forecast-service")
            self.assertEqual(entry["severity"], "page")

    def test_schema_validation_accepts_long_timeouts_and_rejects_openrouter(self):
        spec = _sample_questions_spec()
        spec["execution"]["per_call_timeout_sec"] = 21600  # 6 hours allowed
        norm = validate_job_spec(spec)
        self.assertEqual(norm["execution"]["per_call_timeout_sec"], 21600)

        bad = _sample_questions_spec()
        bad["ensemble"]["allow_openrouter"] = True
        with self.assertRaises(SpecValidationError):
            validate_job_spec(bad)

        bad_q = _sample_questions_spec()
        bad_q["questions"][0]["answer_type"] = "invalid_type"
        with self.assertRaises(SpecValidationError):
            validate_job_spec(bad_q)


# ── 3. HTTP Daemon, Security, Isolation, Budget & Thin CLI End-to-End Tests ──

class TestForecastDaemonAndClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._key_tmp = tempfile.TemporaryDirectory()
        cls.rsa = _RSATestKey(Path(cls._key_tmp.name), "srv-kid")
        cls.team = "fri-test.cloudflareaccess.com"
        cls.aud = "aud-forecast-prod"

    @classmethod
    def tearDownClass(cls):
        cls._key_tmp.cleanup()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.eci_dir = self.tmp / "eci"
        self.eci_dir.mkdir()
        self.jobs_dir = self.tmp / "jobs"
        self.jobs_dir.mkdir()
        _write_published_eci_snapshot(self.eci_dir)

        self.env_override = {
            "ANTHROPIC_API_KEY": "sk-ant-secret-value-never-leak",
            "OPENAI_API_KEY": "sk-oai-secret-value-never-leak",
            "GEMINI_API_KEY": "sk-gem-secret-value-never-leak",
            "XAI_API_KEY": "sk-xai-secret-value-never-leak",
            "EXA_API_KEY": "exa-secret-value-never-leak",
        }
        self.store = JobStore(self.jobs_dir / "queue.db")
        self.callers = CallerRegistry(data=_sample_callers_config())
        self.jwks = JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
        self.verifier = AccessJWTVerifier(self.team, self.aud, jwks_provider=self.jwks)
        self.signaled_pgids: list[int] = []
        self.app = ForecastApp(
            store=self.store,
            jobs_dir=self.jobs_dir,
            callers=self.callers,
            verifier=self.verifier,
            eci_dir=self.eci_dir,
            env_override=self.env_override,
            alert_deployment=None,
            signal_pgid_fn=lambda pgid: (self.signaled_pgids.append(pgid) or True),
        )
        self.server = ForecastHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self._tmp.cleanup()

    def _headers_for(self, *, common_name: str | None = None, email: str | None = None) -> dict:
        now = int(time.time())
        payload = {"iss": f"https://{self.team}", "aud": [self.aud], "exp": now + 3600, "nbf": now - 10}
        if email:
            payload["email"] = email
        else:
            payload["common_name"] = common_name or "cos-main-svc-token-id"
        return {"Cf-Access-Jwt-Assertion": self.rsa.sign_jwt(payload)}

    def test_refuses_non_loopback_bind_by_default(self):
        with self.assertRaises(ValueError):
            ForecastHTTPServer(("0.0.0.0", 0), self.app)

    def test_health_never_leaks_secrets_and_requires_auth(self):
        code, _ = _http_request(f"{self.base_url}/v1/health")
        self.assertEqual(code, 401)

        code, data = _http_request(f"{self.base_url}/v1/health", headers=self._headers_for())
        self.assertEqual(code, 200)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(len(data["panel"]["roster"]), 4)
        self.assertIn("ANTHROPIC_API_KEY", data["keys"]["present_names"])
        text = json.dumps(data)
        self.assertNotIn("secret-value-never-leak", text)

    def test_owner_scoping_and_isolation_across_callers(self):
        hdr_a = self._headers_for(email="alice@forecastingresearch.org")
        hdr_b = self._headers_for(email="bob@forecastingresearch.org")

        code, created = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_a, body=_sample_questions_spec())
        self.assertEqual(code, 202)
        job_id = created["job_id"]

        # Alice sees her job
        code, lst_a = _http_request(f"{self.base_url}/v1/jobs", headers=hdr_a)
        self.assertEqual(code, 200)
        self.assertEqual([j["job_id"] for j in lst_a["jobs"]], [job_id])

        # Bob cannot list, read, cancel, get result, or download artifacts for Alice's job
        code, lst_b = _http_request(f"{self.base_url}/v1/jobs", headers=hdr_b)
        self.assertEqual(code, 200)
        self.assertEqual(lst_b["jobs"], [])

        for method, path in [
            ("GET", f"/v1/jobs/{job_id}"),
            ("POST", f"/v1/jobs/{job_id}/cancel"),
            ("GET", f"/v1/jobs/{job_id}/result"),
            ("GET", f"/v1/jobs/{job_id}/artifacts/result.csv"),
        ]:
            code, _ = _http_request(f"{self.base_url}{path}", method=method, headers=hdr_b)
            self.assertEqual(code, 404, f"Bob should get 404 on {method} {path}")

        # raw_prompt is denied for fri-staff (403), allowed for cos-main (202)
        raw_spec = {
            "schema_version": "1",
            "project": "leap-wave",
            "title": "LEAP raw prompt",
            "mode": "raw_prompt",
            "prompt": "Forecast these cells.",
            "cell_schema": {"type": "object", "properties": {"id": {"type": "string"}, "p": {"type": "number"}}},
            "key_fields": ["id"],
            "allowed_keys": ["cell1"],
        }
        code, _ = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_a, body=raw_spec)
        self.assertEqual(code, 403)
        code, resp_cos = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=self._headers_for(), body=raw_spec)
        self.assertEqual(code, 202)
        self.assertIn("job_id", resp_cos)

    def test_idempotency_budget_402_confirm_over_budget_and_monthly_cap(self):
        hdr = self._headers_for(common_name="low-budget-svc")  # auto_approve=$5, monthly=$12
        # 4 questions -> est ~$7.20 (> $5 auto_approve, < $12 monthly)
        spec_over = _sample_questions_spec(idempotency_key="idem-over-1", confirm_over_budget=False)

        # Estimate shows requires_confirmation=True
        code, est = _http_request(f"{self.base_url}/v1/jobs/estimate", method="POST", headers=hdr, body=spec_over)
        self.assertEqual(code, 200)
        self.assertTrue(est["budget"]["requires_confirmation"])
        self.assertTrue(est["budget"]["within_monthly_budget"])

        # Without confirm_over_budget -> 402
        code, err = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=spec_over)
        self.assertEqual(code, 402)
        self.assertEqual(err["error"], "over_auto_approve_budget")

        # With confirm_over_budget=True -> 202
        spec_over["execution"]["confirm_over_budget"] = True
        code, j1 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=spec_over)
        self.assertEqual(code, 202)
        self.assertFalse(j1["deduplicated"])

        # Retry with same idempotency_key -> deduplicated 202, same job_id!
        code, j1_dup = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=spec_over)
        self.assertEqual(code, 202)
        self.assertTrue(j1_dup["deduplicated"])
        self.assertEqual(j1_dup["job_id"], j1["job_id"])

        # Second distinct job pushes total past $12 monthly cap -> 402 monthly_budget_exceeded
        spec_second = _sample_questions_spec(idempotency_key="idem-over-2", confirm_over_budget=True)
        code, err2 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=spec_second)
        self.assertEqual(code, 402)
        self.assertEqual(err2["error"], "monthly_budget_exceeded")

    def test_missing_key_returns_503_with_structured_payload(self):
        self.app.env_override = {k: v for k, v in self.env_override.items() if k != "XAI_API_KEY"}
        code, data = _http_request(
            f"{self.base_url}/v1/jobs",
            method="POST",
            headers=self._headers_for(),
            body=_sample_questions_spec(idempotency_key="missing-key-test"),
        )
        self.assertEqual(code, 503)
        self.assertEqual(data["error"], "missing_api_key")
        self.assertEqual(data["missing_keys"][0]["env_var"], "XAI_API_KEY")

    def test_artifact_path_traversal_and_symlink_rejection(self):
        hdr = self._headers_for()
        code, created = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=_sample_questions_spec(idempotency_key="art-test"))
        self.assertEqual(code, 202)
        job_id = created["job_id"]
        job_dir = self.jobs_dir / job_id
        (job_dir / "result.csv").write_text("question_id,horizon\nq1,2028\n", encoding="utf-8")

        # Valid download succeeds
        code, raw = _http_request(f"{self.base_url}/v1/jobs/{job_id}/artifacts/result.csv", headers=hdr)
        self.assertEqual(code, 200)
        self.assertIn(b"q1,2028", raw)

        # Traversal attempts & non-allowlisted names -> 400
        for bad in ("../../etc/passwd", "..%2F..%2Fetc%2Fpasswd", "spec.json", "models/a.json", "foo\\bar"):
            code, _ = _http_request(f"{self.base_url}/v1/jobs/{job_id}/artifacts/{bad}", headers=hdr)
            self.assertEqual(code, 400, f"Expected 400 for artifact {bad!r}, got {code}")

        # Symlink inside job dir refused with 400
        secret_file = self.tmp / "outside.txt"
        secret_file.write_text("secret", encoding="utf-8")
        (job_dir / "evidence.json").symlink_to(secret_file)
        code, _ = _http_request(f"{self.base_url}/v1/jobs/{job_id}/artifacts/evidence.json", headers=hdr)
        self.assertEqual(code, 400)

    def test_cancel_queued_job_and_running_job_signal(self):
        hdr = self._headers_for()
        # Queued job cancels immediately
        code, j1 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=_sample_questions_spec(idempotency_key="can-q"))
        self.assertEqual(code, 202)
        code, c1 = _http_request(f"{self.base_url}/v1/jobs/{j1['job_id']}/cancel", method="POST", headers=hdr)
        self.assertEqual(code, 200)
        self.assertEqual(c1["status"], "canceled")
        self.assertEqual(c1["action"], "canceled")

        # Running job marks cancel_requested and signals job_pgid
        code, j2 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr, body=_sample_questions_spec(idempotency_key="can-r"))
        claimed = self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
        self.assertEqual(claimed["job_id"], j2["job_id"])
        self.store.set_job_pgid(j2["job_id"], 42424)
        code, c2 = _http_request(f"{self.base_url}/v1/jobs/{j2['job_id']}/cancel", method="POST", headers=hdr)
        self.assertEqual(code, 200)
        self.assertEqual(c2["action"], "canceling")
        self.assertTrue(c2["signaled"])
        self.assertEqual(self.signaled_pgids, [42424])

    def test_thin_cli_end_to_end_and_backoff_resilience(self):
        hdr = self._headers_for()
        env_file = self.tmp / "client.env"
        env_file.write_text(
            f"FORECAST_API_URL={self.base_url}\n"
            f"CF_ACCESS_CLIENT_ID=dummy-id\n"
            f"CF_ACCESS_CLIENT_SECRET=dummy-secret\n"
            f"CF_ACCESS_JWT_ASSERTION={hdr['Cf-Access-Jwt-Assertion']}\n",
            encoding="utf-8",
        )
        spec_file = self.tmp / "spec.json"
        spec_file.write_text(json.dumps(_sample_questions_spec(idempotency_key="cli-e2e")), encoding="utf-8")

        # Run client.py completely standalone with empty PYTHONPATH (stdlib-only check!)
        client_script = Path(__file__).resolve().parents[1] / "fri_forecaster" / "service" / "client.py"
        clean_env = {"PATH": os.environ.get("PATH", ""), "FRI_FORECAST_CLIENT_ENV": str(env_file)}
        res_health = subprocess.run(
            [sys.executable, str(client_script), "health"],
            env=clean_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(res_health.stdout)["status"], "ok")

        res_est = subprocess.run(
            [sys.executable, str(client_script), "estimate", str(spec_file)],
            env=clean_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(json.loads(res_est.stdout)["ok"])

        # Submit with --wait while a background thread executes the job!
        def _fake_baseline(model, prompt, **kw):
            trace = Path(kw["workdir"]) / "events.jsonl"
            trace.write_text(json.dumps({"type": "done", "model": model}) + "\n", encoding="utf-8")
            p = 0.8 if "anthropic" in model else 0.4
            return {
                "rc": 0,
                "seconds": 0.1,
                "usage": {"turns": 2, "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.25},
                "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.012}}],
                "cells": {
                    "q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": p},
                    "q_num|2027-12-31": {"question_id": "q_num", "horizon": "2027-12-31", "value": 2.5},
                    "q_pct|2027-12-31": {"question_id": "q_pct", "horizon": "2027-12-31", "percentiles": {"0.1": 10, "0.5": 20, "0.9": 30}},
                    "q_cat|2027-12-31": {"question_id": "q_cat", "horizon": "2027-12-31", "probabilities": {"LabA": 0.6, "LabB": 0.3, "Other": 0.1}},
                },
                "answer": {"summary": f"forecast by {model}"},
                "trace": str(trace),
            }

        def _bg_worker():
            deadline = time.time() + 10
            while time.time() < deadline:
                claimed = self.store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
                if claimed:
                    execute_job(
                        claimed["job_id"],
                        store=self.store,
                        jobs_dir=self.jobs_dir,
                        baseline_runner=_fake_baseline,
                    )
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_bg_worker, daemon=True)
        t.start()

        out_json = self.tmp / "cli-result.json"
        res_sub = subprocess.run(
            [sys.executable, str(client_script), "submit", str(spec_file), "--wait", "--poll-interval", "0.05", "--out", str(out_json)],
            env=clean_env,
            capture_output=True,
            text=True,
            check=True,
        )
        t.join(timeout=5)
        self.assertEqual(res_sub.returncode, 0)
        result_data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(result_data["status"], "succeeded")
        self.assertEqual(result_data["aggregation"]["method"], "eci_weighted_mean")
        self.assertAlmostEqual(result_data["usage"]["llm_cost_usd"], 1.0, places=4)
        self.assertAlmostEqual(result_data["usage"]["research_cost_usd"], 0.048, places=4)

        # Download bundle.zip via CLI
        out_zip = self.tmp / "bundle.zip"
        subprocess.run(
            [sys.executable, str(client_script), "artifact", result_data["job_id"], "bundle.zip", "--out", str(out_zip)],
            env=clean_env,
            check=True,
            capture_output=True,
        )
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertTrue({"spec.json", "plan.json", "result.json", "result.csv", "evidence.json", "events.jsonl", "usage.json"}.issubset(names))

        # Test wait_for_job resilience against transient 503 and URLError + backoff growth
        client = ForecastClient(self.base_url, jwt_assertion=hdr["Cf-Access-Jwt-Assertion"])
        calls = {"n": 0}
        sleeps: list[float] = []
        orig_status = client.status

        def flaky_status(jid):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError("temporary dns blip")
            if calls["n"] == 2:
                raise ClientAPIError(503, {"error": "temporary"})
            return orig_status(jid)

        client.status = flaky_status  # type: ignore[method-assign]
        info = client.wait_for_job(result_data["job_id"], poll_interval=5.0, max_poll_interval=30.0, sleep_fn=sleeps.append)
        self.assertEqual(info["status"], "succeeded")
        self.assertEqual(sleeps, [5.0, 7.5])


# ── 4. Worker Isolation, Crash Recovery & Real Subprocess Cancellation Tests ─

class TestWorkerIsolationAndRecovery(unittest.TestCase):
    def test_isolated_env_strips_inherited_keys_and_never_touches_dashboard_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "airo"
            (root / "home" / ".config" / "fri-forecaster").mkdir(parents=True)
            (root / "state" / "data").mkdir(parents=True)
            env_file = root / "home" / ".config" / "fri-forecaster" / "env"
            env_file.write_text("ANTHROPIC_API_KEY=from-file-ant\nEXA_API_KEY=from-file-exa\n", encoding="utf-8")
            airo_cfg = Path(tmp) / "airo.json"
            airo_cfg.write_text(json.dumps({"root": str(root), "path": "/usr/bin:/bin"}), encoding="utf-8")

            # Hold an exclusive lock on worker-forecast.lock to prove ad-hoc worker never touches it
            lock_path = root / "worker-forecast.lock"
            with lock_path.open("a") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                isolated = build_isolated_env(
                    airo_config=airo_cfg,
                    research_backend="exa",
                    block_url_patterns=["example\\.com/leak"],
                    block_domains=["bad.example"],
                    base_env={
                        "PATH": "/usr/bin",
                        "OPENAI_API_KEY": "leaked-from-shell",
                        "ANTHROPIC_AUTH_TOKEN": "oauth-consumer-token",
                        "ANTHROPIC_OAUTH_TOKEN": "oauth-consumer-token-2",
                    },
                )
                self.assertNotIn("OPENAI_API_KEY", isolated)
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", isolated)
                self.assertNotIn("ANTHROPIC_OAUTH_TOKEN", isolated)
                self.assertEqual(isolated["ANTHROPIC_API_KEY"], "from-file-ant")
                self.assertEqual(isolated["FORECASTER_ENV_FILE"], str(env_file))
                self.assertEqual(isolated["FORECASTER_ECI_DIR"], str(root / "state" / "data"))
                self.assertEqual(isolated["FORECASTER_SEARCH"], "exa")
                self.assertEqual(isolated["FORECASTER_BLOCK_URL_PATTERNS"], "example\\.com/leak")
                self.assertEqual(isolated["FORECASTER_BLOCK_DOMAINS"], "bad.example")

    def test_crash_recovery_resumes_only_unfinished_models_and_bounds_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            env = {
                "ANTHROPIC_API_KEY": "k1",
                "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3",
                "XAI_API_KEY": "k4",
                "EXA_API_KEY": "k5",
            }
            panel_info = resolve_rule_b_panel(snapshot_dir=eci_dir, env=env, require_all_keys=True)
            store = JobStore(jobs_dir / "queue.db")
            spec = validate_job_spec(_sample_questions_spec(idempotency_key="crash-rec"))
            job, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            job_id = job["job_id"]
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=999999)
            store.set_job_pgid(job_id, 999999)

            # Pretend first model finished and wrote checkpoint before crash!
            first_member = panel_info["members"][0]
            models_dir = jobs_dir / job_id / "models"
            models_dir.mkdir(parents=True, exist_ok=True)
            (models_dir / f"{first_member['key']}.json").write_text(
                json.dumps({
                    "model_key": first_member["key"],
                    "label": first_member["label"],
                    "epoch_name": first_member["epoch_name"],
                    "lab": first_member["lab"],
                    "pi_model": first_member["pi_model"],
                    "eci": first_member["eci"],
                    "weight": first_member["weight"],
                    "status": "succeeded",
                    "elapsed_sec": 12.3,
                    "cost_usd": 0.42,
                    "research_cost_usd": 0.02,
                    "usage": {"turns": 3, "input_tokens": 200, "output_tokens": 80, "cost_usd": 0.42},
                    "cells": {"q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.9}},
                    "answer": {"summary": "cached before crash"},
                    "evidence": [],
                    "trace_files": [],
                    "error": None,
                }),
                encoding="utf-8",
            )

            # Reconcile dead PID -> job is re-queued (retry_count=1) with first model preserved as succeeded!
            actions = store.reconcile_dead_running_jobs(jobs_dir=jobs_dir, pid_alive_fn=lambda _p: False)
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["action"], "requeued")
            self.assertEqual(actions[0]["succeeded_models"], 1)

            # Resume job: verify first_member is NOT called again, only the 3 unfinished models run!
            claimed = store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
            self.assertIsNotNone(claimed)
            invoked_models: list[str] = []

            def _resume_runner(model, prompt, **kw):
                invoked_models.append(model)
                return {
                    "rc": 0,
                    "seconds": 0.05,
                    "usage": {"turns": 1, "input_tokens": 50, "output_tokens": 20, "cost_usd": 0.1},
                    "evidence": [],
                    "cells": {"q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.5}},
                    "answer": {},
                    "trace": "",
                }

            status = execute_job(job_id, store=store, jobs_dir=jobs_dir, baseline_runner=_resume_runner)
            self.assertEqual(status, "succeeded")
            self.assertEqual(len(invoked_models), 3)
            self.assertNotIn(first_member["model"], invoked_models)

            # Verify max_retries bound prevents infinite loops on repeated crashes
            spec2 = validate_job_spec(_sample_questions_spec(idempotency_key="crash-bound"))
            spec2["execution"]["max_retries"] = 1
            job2, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec2,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=999998)
            a1 = store.reconcile_dead_running_jobs(jobs_dir=jobs_dir, pid_alive_fn=lambda _p: False)
            self.assertEqual(a1[0]["action"], "requeued")
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=999997)
            a2 = store.reconcile_dead_running_jobs(jobs_dir=jobs_dir, pid_alive_fn=lambda _p: False)
            self.assertEqual(a2[0]["action"], "failed")
            self.assertEqual(store.get_job(job2["job_id"])["status"], "failed")

    def test_real_subprocess_cancel_preserves_completed_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            env = {
                "ANTHROPIC_API_KEY": "k1",
                "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3",
                "XAI_API_KEY": "k4",
                "EXA_API_KEY": "k5",
            }
            panel_info = resolve_rule_b_panel(snapshot_dir=eci_dir, env=env, require_all_keys=True)
            store = JobStore(jobs_dir / "queue.db")
            spec = validate_job_spec(_sample_questions_spec(idempotency_key="subproc-cancel"))
            job, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            job_id = job["job_id"]
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())

            # Spawn a real subprocess in its own process group running execute_job where model 1 completes fast and others wait for SIGTERM
            runner_code = f"""
import signal, threading, time
from fri_forecaster.service.store import JobStore
from fri_forecaster.service.worker import execute_job

cancel_ev = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: cancel_ev.set())

def runner(model, prompt, **kw):
    if "anthropic" in model:
        return {{"rc": 0, "seconds": 0.01, "usage": {{"cost_usd": 0.1}}, "evidence": [], "cells": {{"q_bin|2028-12-31": {{"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.7}}}}, "answer": {{}}}}
    while not cancel_ev.is_set():
        time.sleep(0.05)
    return {{"rc": -15, "seconds": 0.1, "usage": {{"cost_usd": 0.0}}, "evidence": [], "cells": {{}}, "answer": {{}}}}

execute_job({job_id!r}, store=JobStore({str(jobs_dir / 'queue.db')!r}), jobs_dir={str(jobs_dir)!r}, baseline_runner=runner, cancel_event=cancel_ev)
"""
            proc = subprocess.Popen([sys.executable, "-c", runner_code], start_new_session=True)
            store.set_job_pgid(job_id, proc.pid)

            # Wait for model 1 checkpoint to land on disk
            ckpt = jobs_dir / job_id / "models" / "claude-opus-5-5.json"
            deadline = time.time() + 10
            while not ckpt.is_file() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(ckpt.is_file(), "First model checkpoint should be written before cancel")

            # Request cancel and send SIGTERM to job_pgid
            updated, action = store.request_cancel(job_id, caller_id="cos-main-svc-token-id")
            self.assertEqual(action, "canceling")
            os.killpg(updated["job_pgid"], signal.SIGTERM)
            proc.wait(timeout=10)

            final_job = store.get_job(job_id)
            self.assertEqual(final_job["status"], "canceled")
            # Completed model checkpoint preserved!
            saved = json.loads(ckpt.read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "succeeded")

    def test_concurrency_respects_per_caller_and_global_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)
            env = {
                "ANTHROPIC_API_KEY": "k1", "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3", "XAI_API_KEY": "k4", "EXA_API_KEY": "k5",
            }
            panel_info = resolve_rule_b_panel(snapshot_dir=eci_dir, env=env, require_all_keys=True)
            store = JobStore(jobs_dir / "queue.db")
            reg = CallerRegistry(data=_sample_callers_config())

            # Alice (fri-staff, max_concurrent=1) submits 2 jobs; cos-main (max_concurrent=2) submits 1 job
            for cid, cname, idem in [
                ("alice@forecastingresearch.org", "fri-staff", "a1"),
                ("alice@forecastingresearch.org", "fri-staff", "a2"),
                ("cos-main-svc-token-id", "cos-main", "c1"),
            ]:
                store.create_job(
                    caller_id=cid,
                    caller_name=cname,
                    spec=validate_job_spec(_sample_questions_spec(idempotency_key=idem)),
                    panel_info=panel_info,
                    estimated_cost_usd=5.0,
                    monthly_budget_usd=200.0,
                )

            limit_fn = lambda cid: reg.policy_for_caller_id(cid).max_concurrent_jobs  # noqa: E731
            c1 = store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=limit_fn, worker_pid=100)
            self.assertEqual(c1["caller_id"], "alice@forecastingresearch.org")
            # Next claim must skip Alice's 2nd job (per-caller cap=1) and claim cos-main's job!
            c2 = store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=limit_fn, worker_pid=100)
            self.assertEqual(c2["caller_id"], "cos-main-svc-token-id")
            # Global cap=2 reached -> None
            c3 = store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=limit_fn, worker_pid=100)
            self.assertIsNone(c3)

    def test_release_switch_execv_between_jobs_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "airo"
            rel1 = root / "releases" / "r1" / "code"
            rel2 = root / "releases" / "r2" / "code"
            rel1.mkdir(parents=True)
            rel2.mkdir(parents=True)
            (root / "current").symlink_to(root / "releases" / "r1")
            airo_cfg = Path(tmp) / "airo.json"
            airo_cfg.write_text(json.dumps({"root": str(root)}), encoding="utf-8")

            jobs_dir = Path(tmp) / "jobs"
            worker = ForecastWorker(
                store=JobStore(jobs_dir / "queue.db"),
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                airo_config=airo_cfg,
            )
            # No switch yet -> False
            self.assertFalse(worker.check_release_update(argv=["--once"]))

            # Switch current symlink to r2
            (root / "current").unlink()
            (root / "current").symlink_to(root / "releases" / "r2")

            # While a job is active, must NOT execv
            worker._active["job_1"] = object()  # type: ignore[assignment]
            self.assertFalse(worker.check_release_update(argv=["--once"]))
            worker._active.clear()

            # Between jobs, invokes os.execv with the new release
            seen = []
            orig_execv = os.execv
            try:
                os.execv = lambda exe, argv: seen.append((exe, argv))  # type: ignore[assignment]
                self.assertTrue(worker.check_release_update(argv=["--config", "/etc/fri-forecaster/service.json"]))
            finally:
                os.execv = orig_execv
            self.assertEqual(len(seen), 1)
            self.assertIn("fri_forecaster.service.worker", seen[0][1])

    def test_per_question_and_raw_prompt_execution_and_list_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)
            env = {
                "ANTHROPIC_API_KEY": "k1", "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3", "XAI_API_KEY": "k4", "EXA_API_KEY": "k5",
            }
            panel_info = resolve_rule_b_panel(snapshot_dir=eci_dir, env=env, require_all_keys=True)
            store = JobStore(jobs_dir / "queue.db")

            # per_question mode
            spec = _sample_questions_spec(idempotency_key="per-q")
            spec["questions"] = spec["questions"][:2]
            spec["execution"]["batch_mode"] = "per_question"
            norm = validate_job_spec(spec)
            job, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=norm,
                panel_info=panel_info,
                estimated_cost_usd=6.0,
                monthly_budget_usd=500.0,
            )
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
            calls = []

            def per_q_runner(model, prompt, **kw):
                calls.append((model, kw["allowed_keys"]))
                key = kw["allowed_keys"][0]
                qid, h = key.split("|", 1)
                cell = {"question_id": qid, "horizon": h, "probability": 0.6} if qid == "q_bin" else {"question_id": qid, "horizon": h, "value": 3.0}
                return {"rc": 0, "seconds": 0.01, "usage": {"cost_usd": 0.05}, "evidence": [], "cells": {key: cell}, "answer": {}}

            status = execute_job(job["job_id"], store=store, jobs_dir=jobs_dir, baseline_runner=per_q_runner)
            self.assertEqual(status, "succeeded")
            # 4 models * 2 questions = 8 baseline calls
            self.assertEqual(len(calls), 8)

            # raw_prompt mode
            raw_spec = validate_job_spec({
                "schema_version": "1",
                "idempotency_key": "raw-1",
                "project": "leap-eval",
                "title": "Raw LEAP batch",
                "mode": "raw_prompt",
                "prompt": "Forecast custom cells.",
                "cell_schema": {"type": "object", "properties": {"id": {"type": "string"}, "val": {"type": "number"}}},
                "key_fields": ["id"],
                "allowed_keys": ["c1"],
            })
            rjob, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=raw_spec,
                panel_info=panel_info,
                estimated_cost_usd=4.0,
                monthly_budget_usd=500.0,
            )
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
            rstatus = execute_job(
                rjob["job_id"],
                store=store,
                jobs_dir=jobs_dir,
                baseline_runner=lambda m, p, **kw: {
                    "rc": 0, "seconds": 0.01, "usage": {"cost_usd": 0.05}, "evidence": [],
                    "cells": {"c1": {"id": "c1", "val": 42}}, "answer": {"note": "ok"},
                },
            )
            self.assertEqual(rstatus, "succeeded")
            res = json.loads((jobs_dir / rjob["job_id"] / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(res["mode"], "raw_prompt")
            self.assertEqual(len(res["items"][0]["models_reporting"]), 4)

            # List filters by project & status
            filtered = store.list_jobs(caller_id="cos-main-svc-token-id", project="leap-eval", status="succeeded")
            self.assertEqual([j["job_id"] for j in filtered], [rjob["job_id"]])


if __name__ == "__main__":
    unittest.main()
