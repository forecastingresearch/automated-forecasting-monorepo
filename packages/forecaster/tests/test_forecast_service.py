"""Comprehensive unit and end-to-end tests for the shared forecast-prod job service."""
from __future__ import annotations

import csv
from dataclasses import replace
import fcntl
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile

from fri_forecaster import eci, harness, panel as base_panel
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
    normalize_percentile_map,
    normalize_quantile_key,
    normalize_question_cells,
    normalize_quorum_answer,
    parse_quantile_key,
    resolve_explicit_models,
    resolve_rule_b_panel,
    validate_explicit_model_spec,
    validate_job_spec,
    weighted_mean,
)
from fri_forecaster.service.auth import b64url_encode
from fri_forecaster.service.client import ClientAPIError, ForecastClient, main as client_main
from fri_forecaster.service.panel_resolver import read_key_names
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer, resolve_airo_alerts_file
from fri_forecaster.service.worker import (
    ForecastWorker,
    _sanitize_process_environ,
    build_isolated_env,
    execute_job,
)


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


def _sample_questions_spec(*, idempotency_key: str | None = "batch-1", extra_questions: int = 0) -> dict:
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
                "approver_email": "approver@forecastingresearch.org",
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

            # Graceful keyed-subset degradation (default require_all_keys=False):
            # runs on the 3 keyed labs with renormalized H=5 weights summing to 1.0 + alerts on Meta.
            ledger.unlink()
            try:
                os.environ["FRI_ALERTS_FILE"] = str(Path(tmp) / "nonexistent-alerts.json")
                os.environ["FRI_ALERT_LEDGER"] = str(ledger)
                degraded = resolve_rule_b_panel(
                    snapshot_dir=eci_dir,
                    env=partial_env,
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

            self.assertEqual([m["lab"] for m in degraded["members"]], ["Anthropic", "OpenAI", "Google DeepMind"])
            self.assertAlmostEqual(sum(m["weight"] for m in degraded["members"]), 1.0, places=5)
            self.assertEqual(len(degraded["missing_keys"]), 1)
            self.assertEqual(degraded["missing_keys"][0]["env_var"], "META_API_KEY")
            self.assertTrue(ledger.is_file())

    def test_service_panel_resolver_skips_gated_unavailable_and_promotes_when_runnable(self):
        with tempfile.TemporaryDirectory() as tmp:
            eci_dir = Path(tmp) / "eci"
            eci_dir.mkdir()
            snap = eci_dir / "epoch_capabilities_index_2026-12-22.csv"
            snap.write_text(
                "Model,Display name,eci,eci_ci_low,eci_ci_high,date,Organization,Country (of organization),Model accessibility,Accessibility group,model_versions\n"
                "GPT-Ada,GPT-Ada,177.39,174.0,180.0,2026-12-21,OpenAI,United States of America,Limited access,Other,\n"
                "GPT-6.3 Astra,GPT-6.3 Astra,174.75,171.0,178.0,2026-12-16,OpenAI,United States of America,API access,Closed weights,\n"
                "Claude Fable 5.2,Claude Fable 5.2,172.11,169.0,175.0,2026-11-11,Anthropic,United States of America,API access,Closed weights,\n"
                "Gemini 4 Neon,Gemini 4 Neon,170.90,168.0,174.0,2026-12-04,Google DeepMind,United States of America,API access,Closed weights,\n"
                "Muse Wonder,Muse Wonder,161.67,158.0,165.0,2026-12-01,Meta AI,United States of America,API access,Closed weights,\n",
                encoding="utf-8",
            )
            auto_rows = [
                {"key": "gpt-6.3-astra", "family": "gpt-astra", "label": "GPT-6.3 Astra",
                 "model": "openai/responses/gpt-6.3-astra", "litellm_id": "openai/responses/gpt-6.3-astra",
                 "epoch_name": "GPT-6.3 Astra"},
                {"key": "claude-fable-5-2", "family": "claude-fable", "label": "Fable 5.2",
                 "model": "anthropic/claude-fable-5-2", "litellm_id": "anthropic/claude-fable-5-2",
                 "epoch_name": "Claude Fable 5.2"},
                {"key": "gemini-4-neon", "family": "gemini-neon", "label": "Gemini 4 Neon",
                 "model": "gemini/gemini-4-neon", "litellm_id": "gemini/gemini-4-neon",
                 "epoch_name": "Gemini 4 Neon"},
            ]
            (eci_dir / "auto_models.json").write_text(json.dumps(auto_rows), encoding="utf-8")
            full_env = {
                "OPENAI_API_KEY": "sk-oai",
                "ANTHROPIC_API_KEY": "sk-ant",
                "GEMINI_API_KEY": "sk-gem",
                "META_API_KEY": "sk-meta",
                "EXA_API_KEY": "sk-exa",
            }
            check = resolve_rule_b_panel(snapshot_dir=eci_dir, env=full_env, require_all_keys=True)
            self.assertTrue(check["ok"])
            self.assertEqual(check["unrunnable_with_key"], [])
            self.assertEqual(
                [m["epoch_name"] for m in check["members"]],
                ["GPT-6.3 Astra", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
            )
            self.assertEqual(len(check["skipped_gated"]), 1)
            self.assertEqual(check["skipped_gated"][0]["model"], "GPT-Ada")
            self.assertEqual(check["skipped_gated"][0]["replaced_by"], "GPT-6.3 Astra")
            self.assertTrue(any("skipped gated model GPT-Ada" in w for w in check["warnings"]))

            # Once GPT-Ada is registered in auto_models.json, it is seated at #1.
            auto_rows.append({
                "key": "gpt-ada", "family": "gpt-ada", "label": "GPT-Ada",
                "model": "openai/responses/gpt-ada", "litellm_id": "openai/responses/gpt-ada",
                "epoch_name": "GPT-Ada",
            })
            (eci_dir / "auto_models.json").write_text(json.dumps(auto_rows), encoding="utf-8")
            promoted = resolve_rule_b_panel(snapshot_dir=eci_dir, env=full_env, require_all_keys=True)
            self.assertTrue(promoted["ok"])
            self.assertEqual(
                [m["epoch_name"] for m in promoted["members"]],
                ["GPT-Ada", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
            )
            self.assertEqual(promoted["skipped_gated"], [])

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

    def test_max_turns_unlimited_defaults_high_values_and_validation(self):
        mode_specs = {
            "questions": {
                "schema_version": "1",
                "project": "demo",
                "title": "Q unlimited",
                "mode": "questions",
                "questions": [{"id": "q1", "question": "Will X happen?", "answer_type": "binary"}],
            },
            "raw_prompt": {
                "schema_version": "1",
                "project": "demo",
                "title": "Raw unlimited",
                "mode": "raw_prompt",
                "prompt": "Forecast cell a.",
                "cell_schema": {"type": "object"},
                "key_fields": ["id"],
                "allowed_keys": ["a"],
            },
            "workspace": {
                "schema_version": "1",
                "project": "demo",
                "title": "WS unlimited",
                "mode": "workspace",
                "prompt": "Solve in workspace.",
                "workspace": {"files": {"README.md": "hi"}},
            },
            "quorum": {
                "schema_version": "1",
                "project": "demo",
                "title": "Quorum unlimited",
                "mode": "quorum",
                "quorum": {"url": "https://quorumapp.com/?sid=1234"},
            },
        }
        for mode, base in mode_specs.items():
            with self.subTest(mode=mode):
                # Omitted -> unlimited turns and no per-call timeout (None)
                norm = validate_job_spec(base)
                self.assertIsNone(norm["execution"]["max_turns"])
                self.assertIsNone(norm["execution"]["per_call_timeout_sec"])
                # Explicit null and 0 -> unlimited (None)
                for raw_zero in (None, 0):
                    s = json.loads(json.dumps(base))
                    s["execution"] = {"max_turns": raw_zero}
                    self.assertIsNone(validate_job_spec(s)["execution"]["max_turns"])
                # High values above old 500 cap are accepted and preserved
                for high_val in (501, 1000, 10000):
                    s = json.loads(json.dumps(base))
                    s["execution"] = {"max_turns": high_val}
                    self.assertEqual(validate_job_spec(s)["execution"]["max_turns"], high_val)
                # Explicit smaller limit is preserved
                s = json.loads(json.dumps(base))
                s["execution"] = {"max_turns": 42}
                self.assertEqual(validate_job_spec(s)["execution"]["max_turns"], 42)
                # Invalid values are rejected
                for bad_val in (-1, -100, True, False, 1.5, "100"):
                    s = json.loads(json.dumps(base))
                    s["execution"] = {"max_turns": bad_val}
                    with self.assertRaises(SpecValidationError):
                        validate_job_spec(s)
                # per_call_timeout_sec: null allowed, >=60 allowed, <60 rejected
                s = json.loads(json.dumps(base))
                s["execution"] = {"per_call_timeout_sec": None}
                self.assertIsNone(validate_job_spec(s)["execution"]["per_call_timeout_sec"])
                s["execution"] = {"per_call_timeout_sec": 3600}
                self.assertEqual(validate_job_spec(s)["execution"]["per_call_timeout_sec"], 3600)
                s["execution"] = {"per_call_timeout_sec": 30}
                with self.assertRaises(SpecValidationError):
                    validate_job_spec(s)

    def test_worker_passes_unlimited_explicit_high_and_legacy_stored_max_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            jobs_dir = tmp_path / "jobs"
            store = JobStore(jobs_dir / "queue.db")
            eci_dir = tmp_path / "eci"
            eci_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)
            env_file = tmp_path / "env"
            env_file.write_text("ANTHROPIC_API_KEY=k1\nEXA_API_KEY=k2\n", encoding="utf-8")
            panel_info = {
                "rule": "explicit",
                "members": [{
                    "key": "claude",
                    "label": "Claude",
                    "epoch_name": "Claude",
                    "lab": "Anthropic",
                    "pi_model": "anthropic/claude-sonnet-5-5",
                    "model": "anthropic/claude-sonnet-5-5",
                    "eci": 168.0,
                    "weight": 1.0,
                }],
            }

            cases = [
                # Unset in all four modes -> max_turns=0 passed to baseline.run
                (
                    "questions_unlimited",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "Q",
                        "mode": "questions",
                        "questions": [{"id": "q1", "question": "Will X?", "answer_type": "binary"}],
                    }),
                    0,
                ),
                (
                    "raw_prompt_unlimited",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "R",
                        "mode": "raw_prompt",
                        "prompt": "Forecast.",
                        "cell_schema": {"type": "object"},
                        "key_fields": ["id"],
                        "allowed_keys": ["a"],
                    }),
                    0,
                ),
                (
                    "workspace_unlimited",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "W",
                        "mode": "workspace",
                        "prompt": "Work.",
                        "workspace": {"files": {"README.md": "hi"}, "allow_python": False},
                    }),
                    0,
                ),
                (
                    "quorum_unlimited",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "Qrm",
                        "mode": "quorum",
                        "quorum": {"url": "https://quorumapp.com/?sid=1"},
                    }),
                    0,
                ),
                (
                    "workspace_thinking",
                    validate_job_spec({
                        "schema_version": "1", "project": "demo", "title": "Explicit effort",
                        "mode": "workspace", "prompt": "Work.",
                        "workspace": {"files": {"README.md": "hi"}, "allow_python": False},
                        "ensemble": {"rule": "explicit", "models": ["anthropic/claude-sonnet-5-5"]},
                        "execution": {"thinking": "high"},
                    }),
                    0,
                ),
                # Explicit high limit (> 500) honoured
                (
                    "explicit_high_750",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "High",
                        "mode": "questions",
                        "questions": [{"id": "q1", "question": "Will X?", "answer_type": "binary"}],
                        "execution": {"max_turns": 750},
                    }),
                    750,
                ),
                # Explicit small limit honoured
                (
                    "explicit_small_25",
                    validate_job_spec({
                        "schema_version": "1",
                        "project": "demo",
                        "title": "Small",
                        "mode": "questions",
                        "questions": [{"id": "q1", "question": "Will X?", "answer_type": "binary"}],
                        "execution": {"max_turns": 25},
                    }),
                    25,
                ),
                # Legacy stored job loaded directly from SQLite with max_turns=150
                (
                    "legacy_stored_150",
                    {
                        "schema_version": "1",
                        "project": "demo",
                        "title": "Legacy",
                        "mode": "questions",
                        "questions": [{"id": "q1", "question": "Will X?", "answer_type": "binary", "horizons": ["default"], "resolution_criteria": "", "background": ""}],
                        "ensemble": {"rule": "explicit", "require_all_keys": True, "k": 1, "models": ["anthropic/claude-sonnet-5-5"]},
                        "research": {"backend": "exa", "min_research": 0, "block_url_patterns": [], "block_domains": []},
                        "execution": {"batch_mode": "batched", "max_turns": 150, "per_call_timeout_sec": 10800, "max_retries": 2},
                    },
                    150,
                ),
                # Legacy stored job missing max_turns key altogether -> 0
                (
                    "legacy_missing_key",
                    {
                        "schema_version": "1",
                        "project": "demo",
                        "title": "LegacyMissing",
                        "mode": "questions",
                        "questions": [{"id": "q1", "question": "Will X?", "answer_type": "binary", "horizons": ["default"], "resolution_criteria": "", "background": ""}],
                        "ensemble": {"rule": "explicit", "require_all_keys": True, "k": 1, "models": ["anthropic/claude-sonnet-5-5"]},
                        "research": {"backend": "exa", "min_research": 0, "block_url_patterns": [], "block_domains": []},
                        "execution": {"batch_mode": "batched", "per_call_timeout_sec": 10800, "max_retries": 2},
                    },
                    0,
                ),
            ]

            for label, spec, expected_mt in cases:
                with self.subTest(case=label):
                    job, _ = store.create_job(
                        caller_id="alice@forecastingresearch.org",
                        caller_name="fri-staff",
                        spec=spec,
                        panel_info=panel_info,
                        estimated_cost_usd=5.0,
                        monthly_budget_usd=500.0,
                        initial_status="queued",
                    )
                    claimed = store.claim_next_job(
                        global_max_concurrent=4,
                        caller_max_concurrent_fn=lambda _c: 4,
                        worker_pid=os.getpid(),
                    )
                    self.assertIsNotNone(claimed)
                    seen_mt: list[int] = []
                    seen_timeout: list[int | None] = []

                    def fake_runner(model, prompt, **kwargs):
                        self.assertEqual(kwargs.get("thinking"), "high" if label == "workspace_thinking" else None)
                        seen_mt.append(kwargs["max_turns"])
                        seen_timeout.append(kwargs["timeout"])
                        if spec["mode"] in ("workspace", "quorum"):
                            return {
                                "rc": 0,
                                "seconds": 0.01,
                                "usage": {"turns": 2, "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.1},
                                "evidence": [],
                                "cells": {},
                                "answer": {"rationale": "ok", "answers": []},
                            }
                        cells = {
                            k: ({"id": k, "probability": 0.5} if spec["mode"] == "raw_prompt"
                                else {"question_id": k.split("|")[0], "horizon": k.split("|")[1], "probability": 0.5})
                            for k in kwargs["allowed_keys"]
                        }
                        return {
                            "rc": 0,
                            "seconds": 0.01,
                            "usage": {"turns": 2, "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.1},
                            "evidence": [],
                            "cells": cells,
                            "answer": {"rationale": "ok"},
                        }

                    st = execute_job(
                        job["job_id"],
                        store=store,
                        jobs_dir=jobs_dir,
                        env_file=env_file,
                        eci_dir=eci_dir,
                        baseline_runner=fake_runner,
                    )
                    self.assertEqual(st, "succeeded")
                    self.assertEqual(seen_mt, [expected_mt])
                    expected_to = spec["execution"].get("per_call_timeout_sec")
                    self.assertEqual(seen_timeout, [expected_to])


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
        self.app.public_url = self.base_url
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

    def test_idempotency_pending_approval_rejects_confirm_flag_and_enforces_monthly_cap(self):
        hdr_svc = self._headers_for(common_name="low-budget-svc")  # auto_approve=$5, monthly=$12
        # 4 questions -> est ~$7.20 (> $5 auto_approve, < $12 monthly)
        spec_over = _sample_questions_spec(idempotency_key="idem-over-1")

        # Estimate shows requires_confirmation & requires_browser_approval
        code, est = _http_request(f"{self.base_url}/v1/jobs/estimate", method="POST", headers=hdr_svc, body=spec_over)
        self.assertEqual(code, 200)
        self.assertTrue(est["budget"]["requires_confirmation"])
        self.assertTrue(est["budget"]["requires_browser_approval"])
        self.assertTrue(est["budget"]["within_monthly_budget"])

        # confirm_over_budget flag is rejected by schema validation (400)
        spec_with_flag = _sample_questions_spec(idempotency_key="idem-flag")
        spec_with_flag["execution"]["confirm_over_budget"] = True
        code, err = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_svc, body=spec_with_flag)
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "invalid_spec")

        # Submitting above auto_approve_usd holds job in pending_approval and returns approve_url
        code, j1 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_svc, body=spec_over)
        self.assertEqual(code, 202)
        self.assertFalse(j1["deduplicated"])
        self.assertEqual(j1["status"], "pending_approval")
        self.assertTrue(j1["requires_approval"])
        self.assertIn("/approve/", j1["approve_url"])
        self.assertIsNone(j1["queue_position"])

        # Retry with same idempotency_key -> deduplicated 202, same job_id (token not stored in plaintext!)
        code, j1_dup = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_svc, body=spec_over)
        self.assertEqual(code, 202)
        self.assertTrue(j1_dup["deduplicated"])
        self.assertEqual(j1_dup["job_id"], j1["job_id"])
        self.assertEqual(j1_dup["status"], "pending_approval")
        self.assertNotIn("approve_url", j1_dup)

        # A job exceeding the $12 monthly cap is rejected immediately with 402 monthly_budget_exceeded
        spec_too_big = _sample_questions_spec(idempotency_key="idem-over-cap", extra_questions=15)
        code, err2 = _http_request(f"{self.base_url}/v1/jobs", method="POST", headers=hdr_svc, body=spec_too_big)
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

    def test_owner_reads_survive_unreadable_model_row(self):
        headers = self._headers_for()
        url = f"{self.base_url}/v1/jobs"
        code, created = _http_request(
            url, method="POST", headers=headers, body=_sample_questions_spec(idempotency_key="model-row")
        )
        self.assertEqual(code, 202)
        job_id = created["job_id"]
        endpoint = f"{url}/{job_id}"
        job_dir = self.jobs_dir / job_id
        claimed = self.store.claim_next_job(
            global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid()
        )
        self.assertEqual(claimed["job_id"], job_id)
        code, clean = _http_request(endpoint, headers=headers)
        self.assertEqual(code, 200)
        self.assertNotIn("model_read_error", clean)
        with self.store._tx() as conn:
            conn.execute(
                "UPDATE job_models SET error = CAST(? AS TEXT) WHERE job_id = ? AND model_key = ?",
                (b"\xffprivate-marker", job_id, clean["models"][0]["model_key"]),
            )
        with self.assertRaises(sqlite3.OperationalError):
            self.store.get_job(job_id)
        self.assertEqual(_http_request(url, headers=headers)[1]["jobs"][0]["status"], "running")
        code, detail = _http_request(endpoint, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail.pop("model_read_error"), "invalid_text")
        self.assertEqual(detail, clean)
        self.assertEqual(_http_request(f"{endpoint}/result", headers=headers)[0], 409)
        events = f"{endpoint}/artifacts/events.jsonl"
        self.assertEqual(_http_request(events, headers=headers)[0], 404)
        with self.store._tx() as conn:
            conn.execute("UPDATE job_models SET error = ? WHERE job_id = ?", (b"private-marker", job_id))
        code, detail = _http_request(endpoint, headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail.pop("model_read_error"), "invalid_text")
        self.assertEqual(detail, clean)
        (job_dir / "events.jsonl").write_bytes(b"{}\n")
        self.assertEqual(_http_request(events, headers=headers), (200, b"{}\n"))
        self.store.finish_job(job_id, "succeeded")
        self.assertEqual(_http_request(f"{endpoint}/result", headers=headers)[0], 404)
        (job_dir / "result.json").write_text("{}")
        client = ForecastClient(self.base_url, jwt_assertion=headers["Cf-Access-Jwt-Assertion"])
        updates = []
        self.assertEqual(client.wait_for_job(job_id, on_update=updates.append)["status"], "succeeded")
        self.assertIn("models=incomplete", updates[-1])
        self.assertEqual(_http_request(f"{endpoint}/result", headers=headers), (200, {}))
        foreign = self._headers_for(common_name="low-budget-svc")
        for path in (endpoint, events, f"{endpoint}/result"):
            self.assertEqual(_http_request(path, headers=foreign)[0], 404)
        denied = replace(self.app.authenticate(headers), scopes=frozenset())
        for handler, args in (
            (self.app.handle_get_job, (job_id,)),
            (self.app.handle_get_result, (job_id,)),
            (self.app.resolve_artifact_path, (job_id, "events.jsonl")),
        ):
            with self.assertRaises(AuthError) as caught:
                handler(denied, *args)
            self.assertEqual(caught.exception.status_code, 403)

    def test_missing_model_does_not_hide_pending_approval(self):
        headers = self._headers_for(common_name="low-budget-svc")
        url = f"{self.base_url}/v1/jobs"
        code, created = _http_request(url, method="POST", headers=headers, body=_sample_questions_spec())
        self.assertEqual(code, 202)
        job_id = created["job_id"]
        with self.store._tx() as conn:
            conn.execute("DELETE FROM job_models WHERE job_id = ?", (job_id,))
        code, detail = _http_request(f"{url}/{job_id}", headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail["model_read_error"], "count_mismatch")
        self.assertEqual(detail["status"], "pending_approval")
        self.assertTrue(detail["requires_approval"])
        self.assertNotIn("approve_url", detail)
        self.assertEqual(_http_request(f"{url}/{job_id}/result", headers=headers)[0], 409)
        self.assertIsNone(self.store.claim_next_job(
            global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid()
        ))

    def test_model_query_failure_does_not_expose_sql_or_hide_job(self):
        headers = self._headers_for()
        url = f"{self.base_url}/v1/jobs"
        code, created = _http_request(url, method="POST", headers=headers, body=_sample_questions_spec())
        self.assertEqual(code, 202)
        job_id = created["job_id"]
        with self.store._tx() as conn:
            conn.execute("ALTER TABLE job_models RENAME TO unavailable_models")
        code, detail = _http_request(f"{url}/{job_id}", headers=headers)
        self.assertEqual(code, 200)
        self.assertEqual(detail["model_read_error"], "database")
        self.assertEqual(detail["models"], [])
        self.assertNotIn("job_models", json.dumps(detail))
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.get_job(job_id)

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


# ── 5. PR #140 Review Regression Tests ────────────────────────────────────────

class TestPR140Regressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._key_tmp = tempfile.TemporaryDirectory()
        cls.rsa = _RSATestKey(Path(cls._key_tmp.name), "reg-kid")
        cls.team = "fri-test.cloudflareaccess.com"
        cls.aud = "aud-reg-test"

    @classmethod
    def tearDownClass(cls):
        cls._key_tmp.cleanup()

    def _headers_for(self, *, common_name: str = "cos-main-svc-token-id") -> dict:
        now = int(time.time())
        payload = {
            "iss": f"https://{self.team}",
            "aud": [self.aud],
            "exp": now + 3600,
            "nbf": now - 10,
            "common_name": common_name,
        }
        return {"Cf-Access-Jwt-Assertion": self.rsa.sign_jwt(payload)}

    # Bug 1: SIGTERM/SIGINT deadlock in fri-forecastd
    def test_daemon_exits_cleanly_on_sigterm_without_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            callers_path = root / "callers.json"
            callers_path.write_text(json.dumps(_sample_callers_config()), encoding="utf-8")
            airo_root = root / "airo"
            (airo_root / "home" / ".config" / "fri-forecaster").mkdir(parents=True)
            (airo_root / "state" / "data").mkdir(parents=True)
            airo_cfg = root / "airo.json"
            airo_cfg.write_text(json.dumps({"root": str(airo_root)}), encoding="utf-8")

            env = dict(os.environ)
            env.pop("FRI_ALERTS_FILE", None)
            pkg_root = str(Path(__file__).resolve().parents[1])
            env["PYTHONPATH"] = f"{pkg_root}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_root

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "fri_forecaster.service.server",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--jobs-dir",
                    str(jobs_dir),
                    "--callers",
                    str(callers_path),
                    "--airo-config",
                    str(airo_cfg),
                    "--access-team-domain",
                    self.team,
                    "--access-aud",
                    self.aud,
                    "--public-url",
                    "https://forecast.example.org",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stderr is not None
                deadline = time.time() + 10
                listening_line = ""
                while time.time() < deadline:
                    line = proc.stderr.readline()
                    if "listening on http://127.0.0.1:" in line:
                        listening_line = line
                        break
                    if proc.poll() is not None:
                        break
                self.assertIn("listening on http://127.0.0.1:", listening_line)

                # Send SIGTERM (twice to test repeat-signal guard) — must exit promptly with rc=0
                proc.send_signal(signal.SIGTERM)
                proc.send_signal(signal.SIGTERM)
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    # Bug 2: Inherited *_API_KEY env leak through harness.pi_env(), OPENROUTER/LOGIN_TOKENS filtering,
    # read_key_names() env_file isolation, and subprocess env sanitization.
    def test_env_isolation_blocks_inherited_keys_in_pi_env_env_file_and_read_key_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "forecaster.env"
            env_file.write_text(
                "ANTHROPIC_API_KEY=from-file-ant\n"
                "EXA_API_KEY=from-file-exa\n"
                "OPENROUTER_API_KEY=must-be-filtered-from-file\n"
                "ANTHROPIC_AUTH_TOKEN=must-be-filtered-auth\n"
                "ANTHROPIC_OAUTH_TOKEN=must-be-filtered-oauth\n"
                "OPENAI_AUTH_TOKEN=must-be-filtered-oai-auth\n",
                encoding="utf-8",
            )
            agent_dir = root / "agent"
            agent_dir.mkdir()

            saved = {
                k: os.environ.get(k)
                for k in (
                    "OPENAI_API_KEY",
                    "OPENROUTER_API_KEY",
                    "ANTHROPIC_API_KEY",
                    "ANTHROPIC_AUTH_TOKEN",
                    "ANTHROPIC_OAUTH_TOKEN",
                    "OPENAI_AUTH_TOKEN",
                    "PI_CODING_AGENT_DIR",
                    "FORECASTER_ENV_FILE",
                )
            }
            try:
                os.environ["OPENAI_API_KEY"] = "leaked-from-shell-openai"
                os.environ["OPENROUTER_API_KEY"] = "leaked-from-shell-openrouter"
                os.environ["ANTHROPIC_AUTH_TOKEN"] = "leaked-from-shell-bearer"
                os.environ["ANTHROPIC_OAUTH_TOKEN"] = "leaked-from-shell-oauth"
                os.environ["OPENAI_AUTH_TOKEN"] = "leaked-from-shell-oai-auth"
                os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)

                isolated = build_isolated_env(env_file=env_file, research_backend="exa")
                self.assertEqual(isolated["ANTHROPIC_API_KEY"], "from-file-ant")
                self.assertEqual(isolated["EXA_API_KEY"], "from-file-exa")
                for forbidden in (
                    "OPENAI_API_KEY",
                    "OPENROUTER_API_KEY",
                    "ANTHROPIC_AUTH_TOKEN",
                    "ANTHROPIC_OAUTH_TOKEN",
                    "OPENAI_AUTH_TOKEN",
                ):
                    self.assertNotIn(forbidden, isolated)

                # Critical: harness.pi_env(model, isolated) must NOT resurrect inherited *_API_KEY from os.environ!
                pi_result = harness.pi_env("anthropic/claude-opus-5-5", isolated)
                self.assertEqual(pi_result["ANTHROPIC_API_KEY"], "from-file-ant")
                for forbidden in (
                    "OPENAI_API_KEY",
                    "OPENROUTER_API_KEY",
                    "ANTHROPIC_AUTH_TOKEN",
                    "ANTHROPIC_OAUTH_TOKEN",
                    "OPENAI_AUTH_TOKEN",
                ):
                    self.assertNotIn(forbidden, pi_result)

                # Backwards compatibility: plain dict overlay in harness.pi_env still inherits os.environ keys
                os.environ["ANTHROPIC_API_KEY"] = "ambient-ant-key"
                overlay_result = harness.pi_env("anthropic/claude-opus-5-5", {"PI_CODING_AGENT_DIR": str(agent_dir)})
                self.assertEqual(overlay_result["ANTHROPIC_API_KEY"], "ambient-ant-key")
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", overlay_result)

                # read_key_names(env_file=...) must NOT merge ambient os.environ keys
                names_from_file = read_key_names(env_file=env_file)
                self.assertIn("ANTHROPIC_API_KEY", names_from_file)
                self.assertNotIn("OPENAI_API_KEY", names_from_file)

                # read_key_names(env_file=None) still consults os.environ
                os.environ["FORECASTER_ENV_FILE"] = str(root / "missing.env")
                names_ambient = read_key_names(env_file=None)
                self.assertIn("OPENAI_API_KEY", names_ambient)

                # _spawn_job_subprocess passes sanitized env (no inherited *_API_KEY or login tokens)
                jobs_dir = root / "jobs"
                jobs_dir.mkdir()
                store = JobStore(jobs_dir / "queue.db")
                worker = ForecastWorker(
                    store=store,
                    jobs_dir=jobs_dir,
                    callers=CallerRegistry(data=_sample_callers_config()),
                    env_file=env_file,
                )
                captured_env: dict[str, str] = {}

                class _DummyProc:
                    pid = 99991

                    def poll(self):
                        return None

                orig_popen = subprocess.Popen
                try:
                    def _fake_popen(cmd, **kw):
                        captured_env.update(kw.get("env") or {})
                        return _DummyProc()

                    subprocess.Popen = _fake_popen  # type: ignore[assignment]
                    worker._spawn_job_subprocess("job_20261207T000000Z_abcdef")
                finally:
                    subprocess.Popen = orig_popen  # type: ignore[assignment]

                self.assertTrue(captured_env)
                self.assertNotIn("OPENAI_API_KEY", captured_env)
                self.assertNotIn("OPENROUTER_API_KEY", captured_env)
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", captured_env)
                self.assertNotIn("OPENAI_AUTH_TOKEN", captured_env)

                # _sanitize_process_environ strips inherited keys from os.environ on --run-job startup
                _sanitize_process_environ()
                self.assertNotIn("OPENAI_API_KEY", os.environ)
                self.assertNotIn("ANTHROPIC_AUTH_TOKEN", os.environ)
            finally:
                for k, v in saved.items():
                    os.environ.pop(k, None)
                    if v is not None:
                        os.environ[k] = v

    # Bug 3: HTTP/1.1 persistent connection desync & Transfer-Encoding: chunked
    def test_http11_chunked_encoding_and_early_error_connection_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            env_override = {
                "ANTHROPIC_API_KEY": "k1",
                "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3",
                "XAI_API_KEY": "k4",
                "EXA_API_KEY": "k5",
            }
            app = ForecastApp(
                store=JobStore(jobs_dir / "queue.db"),
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                verifier=AccessJWTVerifier(
                    self.team, self.aud, jwks_provider=JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
                ),
                eci_dir=eci_dir,
                env_override=env_override,
                alert_deployment=None,
            )
            server = ForecastHTTPServer(("127.0.0.1", 0), app)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                hdrs = self._headers_for()
                payload = json.dumps(_sample_questions_spec(idempotency_key="chunked-1")).encode("utf-8")
                mid = len(payload) // 2
                part1, part2 = payload[:mid], payload[mid:]
                chunked_wire = (
                    f"{len(part1):x};ext=1\r\n".encode("ascii")
                    + part1
                    + b"\r\n"
                    + f"{len(part2):x}\r\n".encode("ascii")
                    + part2
                    + b"\r\n0\r\nX-Trailer: ok\r\n\r\n"
                )

                # 1. Valid Transfer-Encoding: chunked POST followed by GET /v1/health on SAME persistent TCP socket
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("POST", "/v1/jobs/estimate")
                    conn.putheader("Cf-Access-Jwt-Assertion", hdrs["Cf-Access-Jwt-Assertion"])
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Transfer-Encoding", "chunked")
                    conn.endheaders()
                    conn.send(chunked_wire)
                    resp1 = conn.getresponse()
                    data1 = json.loads(resp1.read().decode("utf-8"))
                    self.assertEqual(resp1.status, 200)
                    self.assertTrue(data1["ok"])

                    # Reuse the exact same socket for a second HTTP/1.1 request
                    conn.request("GET", "/v1/health", headers=hdrs)
                    resp2 = conn.getresponse()
                    data2 = json.loads(resp2.read().decode("utf-8"))
                    self.assertEqual(resp2.status, 200)
                    self.assertEqual(data2["status"], "ok")
                finally:
                    conn.close()

                # 2. Early 401 on POST with unread body must return Connection: close and close socket (no desync)
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    req = (
                        b"POST /v1/jobs HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: 100\r\n"
                        b"Content-Type: application/json\r\n\r\n"
                        + b"x" * 100
                    )
                    sock.sendall(req)
                    raw_resp = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        raw_resp += chunk
                    self.assertIn(b"HTTP/1.1 401", raw_resp)
                    self.assertIn(b"Connection: close", raw_resp)

                # 3. Early 413 on oversized Content-Length must return Connection: close without waiting for body
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    req = (
                        b"POST /v1/jobs HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        + f"Cf-Access-Jwt-Assertion: {hdrs['Cf-Access-Jwt-Assertion']}\r\n".encode("ascii")
                        + b"Content-Length: 99999999\r\n"
                        b"Content-Type: application/json\r\n\r\n"
                    )
                    sock.sendall(req)
                    raw_resp = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        raw_resp += chunk
                    self.assertIn(b"HTTP/1.1 413", raw_resp)
                    self.assertIn(b"Connection: close", raw_resp)

                # 4. Oversized chunked body must return 413 + Connection: close
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    req = (
                        b"POST /v1/jobs HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        + f"Cf-Access-Jwt-Assertion: {hdrs['Cf-Access-Jwt-Assertion']}\r\n".encode("ascii")
                        + b"Transfer-Encoding: chunked\r\n\r\n"
                        b"ffffff\r\n"
                    )
                    sock.sendall(req)
                    raw_resp = b""
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        raw_resp += chunk
                    self.assertIn(b"HTTP/1.1 413", raw_resp)
                    self.assertIn(b"Connection: close", raw_resp)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=5)

    # Bug 4: Crash recovery updates actual_cost_usd + usage_ledger, writes result.json on partial/canceled,
    # and recovers from _spawn_job_subprocess failure before set_job_pgid().
    def test_crash_recovery_accounting_result_json_and_spawn_failure(self):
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
            app = ForecastApp(
                store=store,
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                verifier=AccessJWTVerifier(
                    self.team, self.aud, jwks_provider=JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
                ),
                eci_dir=eci_dir,
                env_override=env,
                alert_deployment=None,
            )
            caller = app.callers.authorize_payload({"common_name": "cos-main-svc-token-id"})

            # 4a + 4b (partial): max_retries=0 with 1 completed on-disk checkpoint
            spec_p = validate_job_spec(_sample_questions_spec(idempotency_key="rec-partial"))
            spec_p["execution"]["max_retries"] = 0
            job_p, _ = store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=spec_p,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            jid_p = job_p["job_id"]
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=999990)
            store.set_job_pgid(jid_p, 999990)
            m0 = panel_info["members"][0]
            (jobs_dir / jid_p / "models").mkdir(parents=True, exist_ok=True)
            (jobs_dir / jid_p / "models" / f"{m0['key']}.json").write_text(
                json.dumps({
                    "model_key": m0["key"],
                    "label": m0["label"],
                    "epoch_name": m0["epoch_name"],
                    "lab": m0["lab"],
                    "pi_model": m0["pi_model"],
                    "eci": m0["eci"],
                    "weight": m0["weight"],
                    "status": "succeeded",
                    "elapsed_sec": 10.0,
                    "cost_usd": 0.42,
                    "research_cost_usd": 0.03,
                    "usage": {"turns": 2, "input_tokens": 120, "output_tokens": 40, "cost_usd": 0.42},
                    "cells": {"q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.75}},
                    "answer": {"summary": "done before crash"},
                    "evidence": [{"tool": "web_search", "result": {"cost_usd": 0.03}}],
                    "trace_files": [],
                    "error": None,
                }),
                encoding="utf-8",
            )

            actions = store.reconcile_dead_running_jobs(jobs_dir=jobs_dir, pid_alive_fn=lambda _p: False)
            self.assertEqual(actions[0]["action"], "partial")
            refreshed = store.get_job(jid_p)
            self.assertEqual(refreshed["status"], "partial")
            self.assertAlmostEqual(refreshed["actual_cost_usd"], 0.45, places=5)
            self.assertAlmostEqual(store.monthly_spend(caller.caller_id), 0.45, places=5)

            # Verify usage_ledger rows were populated
            with sqlite3.connect(store.path) as conn:
                ledger_rows = conn.execute(
                    "SELECT source, cost_usd FROM usage_ledger WHERE job_id = ? ORDER BY source",
                    (jid_p,),
                ).fetchall()
            self.assertEqual(ledger_rows, [("model", 0.42), ("research", 0.03)])

            # Verify result.json & GET /v1/jobs/{id}/result return 200 (not 404!)
            code, res_body = app.handle_get_result(caller, jid_p)
            self.assertEqual(code, 200)
            self.assertEqual(res_body["status"], "partial")
            q_bin = next(i for i in res_body["items"] if i["question_id"] == "q_bin")
            self.assertAlmostEqual(q_bin["aggregate"]["probability"], 0.75, places=5)
            self.assertTrue((jobs_dir / jid_p / "bundle.zip").is_file())

            # 4b (canceled): dead running job with cancel_requested + completed checkpoint writes result.json
            spec_c = validate_job_spec(_sample_questions_spec(idempotency_key="rec-canceled"))
            job_c, _ = store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=spec_c,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            jid_c = job_c["job_id"]
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=999991)
            store.set_job_pgid(jid_c, 999991)
            (jobs_dir / jid_c / "models").mkdir(parents=True, exist_ok=True)
            (jobs_dir / jid_c / "models" / f"{m0['key']}.json").write_text(
                (jobs_dir / jid_p / "models" / f"{m0['key']}.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            store.request_cancel(jid_c, caller_id=caller.caller_id)
            actions_c = store.reconcile_dead_running_jobs(jobs_dir=jobs_dir, pid_alive_fn=lambda _p: False)
            self.assertEqual(actions_c[0]["action"], "canceled")
            code_c, res_c = app.handle_get_result(caller, jid_c)
            self.assertEqual(code_c, 200)
            self.assertEqual(res_c["status"], "canceled")
            self.assertAlmostEqual(store.get_job(jid_c)["actual_cost_usd"], 0.45, places=5)

            # 4c: _spawn_job_subprocess() failure before set_job_pgid() must NOT wedge job in 'running'
            spec_s = validate_job_spec(_sample_questions_spec(idempotency_key="spawn-fail"))
            spec_s["execution"]["max_retries"] = 1
            job_s, _ = store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=spec_s,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            jid_s = job_s["job_id"]
            worker = ForecastWorker(
                store=store,
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
            )
            worker._spawn_job_subprocess = lambda _jid: (_ for _ in ()).throw(OSError("simulated fork failure"))  # type: ignore[method-assign]

            # Tick 1: spawn fails -> reconciled as queued (retry_count=1), NOT wedged in running
            self.assertEqual(worker.tick(), 0)
            after_1 = store.get_job(jid_s)
            self.assertEqual(after_1["status"], "queued")
            self.assertEqual(after_1["retry_count"], 1)

            # Tick 2: spawn fails again -> exceeds max_retries=1 -> marked failed with result.json
            self.assertEqual(worker.tick(), 0)
            after_2 = store.get_job(jid_s)
            self.assertEqual(after_2["status"], "failed")
            self.assertTrue((jobs_dir / jid_s / "result.json").is_file())

    # Bug 5: Cancel race window between claim_next_job() and set_job_pgid()
    def test_cancel_race_before_set_job_pgid_still_signals_subprocess(self):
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
            spec = validate_job_spec(_sample_questions_spec(idempotency_key="cancel-race"))
            job, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            jid = job["job_id"]

            signaled_pgids: list[int] = []
            procs: list[subprocess.Popen] = []

            def _record_and_signal(pgid: int) -> bool:
                signaled_pgids.append(pgid)
                return ForecastApp._default_signal_pgid(pgid)

            worker = ForecastWorker(
                store=store,
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                signal_pgid_fn=_record_and_signal,
            )

            def _racing_spawn(job_id: str) -> subprocess.Popen:
                # Simulate POST /v1/jobs/{id}/cancel arriving while job_pgid is still NULL
                # (so server.py saw job_pgid=None and did NOT send SIGTERM)
                updated, action = store.request_cancel(job_id, caller_id="cos-main-svc-token-id")
                self.assertEqual(action, "canceling")
                self.assertIsNone(updated["job_pgid"])
                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
                procs.append(proc)
                store.set_job_pgid(job_id, proc.pid)
                return proc

            worker._spawn_job_subprocess = _racing_spawn  # type: ignore[method-assign]
            try:
                started = worker.tick()
                self.assertEqual(started, 1)
                self.assertEqual(len(procs), 1)
                # Worker must have detected cancel_requested and sent SIGTERM to proc.pid's process group!
                self.assertEqual(signaled_pgids, [procs[0].pid])
                rc = procs[0].wait(timeout=5)
                self.assertNotEqual(rc, 0)
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)

    # Bug 6: CallerRegistry reload error handling on malformed callers.json
    def test_malformed_callers_json_reload_keeps_last_good_config_in_daemon_and_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            callers_path = root / "callers.json"
            callers_path.write_text(json.dumps(_sample_callers_config()), encoding="utf-8")
            reg = CallerRegistry(callers_path)
            store = JobStore(jobs_dir / "queue.db")
            app = ForecastApp(
                store=store,
                jobs_dir=jobs_dir,
                callers=reg,
                verifier=AccessJWTVerifier(
                    self.team, self.aud, jwks_provider=JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
                ),
                eci_dir=eci_dir,
                env_override={
                    "ANTHROPIC_API_KEY": "k1", "OPENAI_API_KEY": "k2",
                    "GEMINI_API_KEY": "k3", "XAI_API_KEY": "k4", "EXA_API_KEY": "k5",
                },
                alert_deployment=None,
            )
            worker = ForecastWorker(store=store, jobs_dir=jobs_dir, callers=reg)
            server = ForecastHTTPServer(("127.0.0.1", 0), app)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Corrupt callers.json with invalid JSON and advance mtime
                callers_path.write_text("{truncated json", encoding="utf-8")
                future_ts = time.time() + 10
                os.utime(callers_path, (future_ts, future_ts))

                # Daemon continues serving requests using last-known-good config (no dropped connection / 500)
                code, data = _http_request(f"http://127.0.0.1:{port}/v1/health", headers=self._headers_for())
                self.assertEqual(code, 200)
                self.assertEqual(data["caller"], "cos-main")

                # Worker does not crash and retains last-known-good concurrency limit
                self.assertEqual(worker._caller_limit("cos-main-svc-token-id"), 2)
                self.assertEqual(worker.tick(), 0)

                # Invalid schema (valid JSON, wrong shape) also keeps last-known-good config
                callers_path.write_text(json.dumps({"callers": "not-an-object"}), encoding="utf-8")
                os.utime(callers_path, (future_ts + 5, future_ts + 5))
                self.assertEqual(worker._caller_limit("cos-main-svc-token-id"), 2)

                # Once fixed, registry picks up updated config cleanly
                updated = _sample_callers_config()
                updated["callers"]["cos-main-svc-token-id"]["max_concurrent_jobs"] = 4
                callers_path.write_text(json.dumps(updated), encoding="utf-8")
                os.utime(callers_path, (future_ts + 10, future_ts + 10))
                self.assertEqual(worker._caller_limit("cos-main-svc-token-id"), 4)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=5)

    # Minor fixes bundled in PR #140 review
    def test_minor_edge_cases_zero_cells_min_research_zero_members_alerts_and_dedup_panel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            # 1. Non-zero research.min_research rejected in Phase 1
            bad_mr = _sample_questions_spec()
            bad_mr["research"]["min_research"] = 3
            with self.assertRaises(SpecValidationError) as ctx:
                validate_job_spec(bad_mr)
            self.assertIn("min_research", str(ctx.exception))

            # 2. Zero-cell silent success marked as failed
            full_env = {
                "ANTHROPIC_API_KEY": "k1", "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3", "XAI_API_KEY": "k4", "EXA_API_KEY": "k5",
            }
            panel_info = resolve_rule_b_panel(snapshot_dir=eci_dir, env=full_env, require_all_keys=True)
            store = JobStore(jobs_dir / "queue.db")
            spec = validate_job_spec(_sample_questions_spec(idempotency_key="zero-cells"))
            job, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=7.0,
                monthly_budget_usd=500.0,
            )
            store.claim_next_job(global_max_concurrent=2, caller_max_concurrent_fn=lambda _: 2, worker_pid=os.getpid())
            status = execute_job(
                job["job_id"],
                store=store,
                jobs_dir=jobs_dir,
                baseline_runner=lambda m, p, **kw: {
                    "rc": 0, "seconds": 0.01, "usage": {"cost_usd": 0.05}, "evidence": [], "cells": {}, "answer": {},
                },
            )
            self.assertEqual(status, "failed")
            finished = store.get_job(job["job_id"])
            self.assertTrue(all(m["status"] == "failed" for m in finished["models"]))

            # 3. Zero-member submission when require_all_keys=false returns 503 (never queues 0-model job)
            app = ForecastApp(
                store=store,
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                verifier=AccessJWTVerifier(
                    self.team, self.aud, jwks_provider=JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
                ),
                eci_dir=eci_dir,
                env_override={},  # Zero API keys configured
                alert_deployment=None,
            )
            caller = app.callers.authorize_payload({"common_name": "cos-main-svc-token-id"})
            spec_no_req = _sample_questions_spec(idempotency_key="zero-members")
            spec_no_req["ensemble"]["require_all_keys"] = False
            code, err = app.handle_submit(caller, spec_no_req)
            self.assertEqual(code, 503)
            self.assertEqual(err["error"], "missing_api_key")
            self.assertIsNone(store.get_job_by_idempotency_key(caller.caller_id, "zero-members"))

            # 4. Production FRI_ALERTS_FILE path derivation from airo.json
            airo_root = root / "airo"
            airo_root.mkdir()
            airo_cfg = root / "airo.json"
            airo_cfg.write_text(json.dumps({"root": str(airo_root)}), encoding="utf-8")
            self.assertEqual(
                resolve_airo_alerts_file(airo_cfg),
                (airo_root / "home" / ".config" / "fri-forecaster" / "alerts.json").resolve(),
            )

            # 5. Concurrent deduplication inside create_job() returns original job["panel"]
            app.env_override = full_env
            orig_spec = _sample_questions_spec(idempotency_key="dedup-race")
            orig_panel = {
                "rule": "one_per_lab",
                "set": "eci_top4_1perlab",
                "half_life": 5.0,
                "snapshot": "older_snapshot.csv",
                "roster": [{"seat": 1, "model": "Original Model", "lab": "Anthropic", "eci": 168.0, "weight": 1.0}],
                "members": [panel_info["members"][0]],
            }
            orig_job, _ = store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=validate_job_spec(orig_spec),
                panel_info=orig_panel,
                estimated_cost_usd=2.0,
                monthly_budget_usd=500.0,
            )
            # Bypass fast-path lookup to exercise concurrent deduplication inside store.create_job()
            orig_lookup = store.get_job_by_idempotency_key
            try:
                store.get_job_by_idempotency_key = lambda _c, _k: None  # type: ignore[method-assign]
                code_d, body_d = app.handle_submit(caller, orig_spec)
            finally:
                store.get_job_by_idempotency_key = orig_lookup  # type: ignore[method-assign]
            self.assertEqual(code_d, 202)
            self.assertTrue(body_d["deduplicated"])
            self.assertEqual(body_d["job_id"], orig_job["job_id"])
            self.assertEqual(body_d["resolved_panel"], orig_panel["roster"])

            # 6. Explicit direct-lab model selection (e.g. off-panel Sonnet 5.5 test) + OpenRouter rejection
            exp_spec = _sample_questions_spec(idempotency_key="explicit-sonnet")
            exp_spec["ensemble"] = {
                "rule": "explicit",
                "models": ["anthropic/claude-sonnet-5-5"],
                "require_all_keys": True,
            }
            norm_exp = validate_job_spec(exp_spec)
            self.assertEqual(norm_exp["ensemble"]["rule"], "explicit")
            self.assertEqual(norm_exp["ensemble"]["models"], ["anthropic/claude-sonnet-5-5"])
            self.assertEqual(norm_exp["ensemble"]["k"], 1)
            code_e, body_e = app.handle_submit(caller, exp_spec)
            self.assertEqual(code_e, 202, body_e)
            self.assertEqual(len(body_e["resolved_panel"]), 1)
            self.assertEqual(body_e["resolved_panel"][0]["key"], "claude-sonnet-5-5")

            # Disallow OpenRouter even in explicit rule
            bad_or = _sample_questions_spec(idempotency_key="explicit-or")
            bad_or["ensemble"] = {"rule": "explicit", "models": ["openrouter/anthropic/claude-sonnet-5-5"]}
            with self.assertRaises(SpecValidationError):
                validate_job_spec(bad_or)

    def test_explicit_ensemble_segment_validation_and_require_all_keys_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eci_dir = root / "eci"
            eci_dir.mkdir()
            jobs_dir = root / "jobs"
            jobs_dir.mkdir()
            _write_published_eci_snapshot(eci_dir)

            full_env = {
                "ANTHROPIC_API_KEY": "k1",
                "OPENAI_API_KEY": "k2",
                "GEMINI_API_KEY": "k3",
                "XAI_API_KEY": "k4",
                "META_API_KEY": "k5",
                "DEEPINFRA_API_KEY": "k6",
                "EXA_API_KEY": "k7",
            }
            store = JobStore(jobs_dir / "queue.db")
            app = ForecastApp(
                store=store,
                jobs_dir=jobs_dir,
                callers=CallerRegistry(data=_sample_callers_config()),
                verifier=AccessJWTVerifier(
                    self.team, self.aud, jwks_provider=JWKSProvider(self.team, fetcher=lambda _u: {"keys": [self.rsa.jwk]})
                ),
                eci_dir=eci_dir,
                env_override=dict(full_env),
                alert_deployment=None,
            )
            caller = app.callers.authorize_payload({"common_name": "cos-main-svc-token-id"})

            # 1. Invalid / path-unsafe explicit model specs must fail cleanly with ValueError
            # in both schema validation (SpecValidationError <: ValueError) and panel resolution,
            # and return HTTP 400 invalid_spec through handle_submit.
            invalid_specs = [
                "anthropic/..",
                "anthropic/.",
                "../claude-sonnet-5-5",
                "./claude-sonnet-5-5",
                "anthropic/",
                "/claude-sonnet-5-5",
                "/",
                "",
                "claude-sonnet-5-5",
                "anthropic/foo bar",
                "anthropic /claude-sonnet-5-5",
                "anthropic/ claude-sonnet-5-5",
                "anthropic//claude-sonnet-5-5",
                "anthropic/../claude-sonnet-5-5",
                "anthropic/foo/bar",
                "anthropic/foo\\bar",
                "anthropic/.hidden",
                "anthropic/trailing.",
                "anthropic/foo..bar",
                "anthropic/-flag",
                "anthropic/foo:bar",
                "openai/responses/..",
                "openrouter/..",
            ]
            for idx, bad_model in enumerate(invalid_specs):
                with self.subTest(bad_model=bad_model):
                    with self.assertRaises(ValueError):
                        validate_explicit_model_spec(bad_model)
                    with self.assertRaises(ValueError):
                        resolve_explicit_models([bad_model], snapshot_dir=eci_dir, env=full_env)
                    bad_spec = _sample_questions_spec(idempotency_key=f"bad-seg-{idx}")
                    bad_spec["ensemble"] = {"rule": "explicit", "models": [bad_model]}
                    with self.assertRaises(SpecValidationError) as ctx:
                        validate_job_spec(bad_spec)
                    self.assertIsInstance(ctx.exception, ValueError)
                    code, err = app.handle_submit(caller, bad_spec)
                    self.assertEqual(code, 400, f"expected 400 for {bad_model!r}, got {code}: {err}")
                    self.assertEqual(err["error"], "invalid_spec")

            # Corrupt auto_models.json row with unsafe key ('..') is also rejected with ValueError
            bad_auto = root / "bad_auto_models.json"
            bad_auto.write_text(
                json.dumps([{"key": "..", "family": "x", "label": "X", "model": "anthropic/custom-x", "epoch_name": "X"}]),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                resolve_explicit_models(["anthropic/custom-x"], snapshot_dir=eci_dir, auto=bad_auto, env=full_env)

            # All real panel.MODELS + DIRECT_MODELS routes (dots, hyphens, uppercase, underscores,
            # openai/responses/..., deepinfra/<org>/<model>) pass validation and resolution cleanly.
            all_real_routes = [row["model"] for row in list(base_panel.MODELS) + list(base_panel.DIRECT_MODELS)]
            all_real_routes.extend([
                "anthropic/claude-haiku-4.5",
                "fake-anth/claude_test_model_1",
                "z.ai/glm-5.0",
            ])
            real_env = {**full_env, "ZAI_API_KEY": "kz"}
            for route in all_real_routes:
                with self.subTest(valid_route=route):
                    s = _sample_questions_spec()
                    s["ensemble"] = {"rule": "explicit", "models": [route]}
                    norm = validate_job_spec(s)
                    self.assertEqual(norm["ensemble"]["models"], [route])
                    resolved = resolve_explicit_models(
                        [route],
                        snapshot_dir=eci_dir,
                        env=real_env,
                        require_all_keys=(not route.startswith("fake-anth/")),
                    )
                    if not route.startswith("fake-anth/"):
                        self.assertEqual(len(resolved["members"]), 1)

            # 2. require_all_keys default behavior:
            # 2a. Non-explicit rules default require_all_keys to False (and preserve True override)
            s_omitted_ens = _sample_questions_spec()
            del s_omitted_ens["ensemble"]
            self.assertIs(validate_job_spec(s_omitted_ens)["ensemble"]["require_all_keys"], False)

            s_rule_b_default = _sample_questions_spec()
            s_rule_b_default["ensemble"] = {"rule": "rule_b"}
            self.assertIs(validate_job_spec(s_rule_b_default)["ensemble"]["require_all_keys"], False)

            s_rule_b_true = _sample_questions_spec()
            s_rule_b_true["ensemble"] = {"rule": "rule_b", "require_all_keys": True}
            self.assertIs(validate_job_spec(s_rule_b_true)["ensemble"]["require_all_keys"], True)

            # 2b. Explicit rule defaults require_all_keys to True when omitted
            s_exp_default = _sample_questions_spec(idempotency_key="exp-default-req-keys")
            s_exp_default["ensemble"] = {
                "rule": "explicit",
                "models": ["anthropic/claude-sonnet-5-5", "openai/gpt-5.5"],
            }
            norm_exp_default = validate_job_spec(s_exp_default)
            self.assertIs(norm_exp_default["ensemble"]["require_all_keys"], True)

            # With OPENAI_API_KEY missing and require_all_keys omitted on rule='explicit',
            # handle_submit must fail fast with 503 missing_api_key (never silently dropping gpt-5.5).
            app.env_override = {"ANTHROPIC_API_KEY": "k1", "EXA_API_KEY": "k7"}
            code_m1, err_m1 = app.handle_submit(caller, s_exp_default)
            self.assertEqual(code_m1, 503)
            self.assertEqual(err_m1["error"], "missing_api_key")
            self.assertEqual([m["env_var"] for m in err_m1["missing_keys"]], ["OPENAI_API_KEY"])
            self.assertIsNone(store.get_job_by_idempotency_key(caller.caller_id, "exp-default-req-keys"))

            # With model key present but EXA_API_KEY missing and require_all_keys omitted on rule='explicit',
            # handle_submit must also fail fast with 503 missing_api_key.
            s_exp_no_exa = _sample_questions_spec(idempotency_key="exp-missing-exa")
            s_exp_no_exa["ensemble"] = {"rule": "explicit", "models": ["anthropic/claude-sonnet-5-5"]}
            app.env_override = {"ANTHROPIC_API_KEY": "k1"}
            code_m2, err_m2 = app.handle_submit(caller, s_exp_no_exa)
            self.assertEqual(code_m2, 503)
            self.assertEqual(err_m2["error"], "missing_api_key")
            self.assertEqual([m["env_var"] for m in err_m2["missing_keys"]], ["EXA_API_KEY"])

            # 2c. Explicit caller override require_all_keys=False is preserved
            s_exp_false = _sample_questions_spec(idempotency_key="exp-override-false")
            s_exp_false["ensemble"] = {
                "rule": "explicit",
                "models": ["anthropic/claude-sonnet-5-5", "openai/gpt-5.5"],
                "require_all_keys": False,
            }
            norm_exp_false = validate_job_spec(s_exp_false)
            self.assertIs(norm_exp_false["ensemble"]["require_all_keys"], False)
            app.env_override = {"ANTHROPIC_API_KEY": "k1", "EXA_API_KEY": "k7"}
            code_ok, body_ok = app.handle_submit(caller, s_exp_false)
            self.assertEqual(code_ok, 202, body_ok)
            stored_job = store.get_job(body_ok["job_id"])
            self.assertEqual([m["key"] for m in stored_job["panel"]["members"]], ["claude-sonnet-5-5"])

            # 3. Defense-in-depth in worker.execute_job against forged unsafe member['key'] in store
            forged_panel = {
                "rule": "explicit",
                "set": "explicit",
                "k": 1,
                "half_life": None,
                "snapshot": None,
                "roster": [{"seat": 1, "model": "Sonnet 5.5", "lab": "Anthropic", "eci": None, "weight": 1.0}],
                "members": [{
                    "key": "..",
                    "label": "Bad",
                    "epoch_name": "Bad",
                    "model": "anthropic/claude-sonnet-5-5",
                    "pi_model": "anthropic/claude-sonnet-5-5",
                    "lab": "Anthropic",
                    "eci": None,
                    "weight": 1.0,
                }],
            }
            forged_job, _ = store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=validate_job_spec(_sample_questions_spec(idempotency_key="forged-unsafe-key")),
                panel_info=forged_panel,
                estimated_cost_usd=1.0,
                monthly_budget_usd=500.0,
            )
            while True:
                claimed = store.claim_next_job(
                    global_max_concurrent=4, caller_max_concurrent_fn=lambda _: 4, worker_pid=os.getpid()
                )
                if claimed is None or claimed["job_id"] == forged_job["job_id"]:
                    break
            called_models: list[str] = []
            st = execute_job(
                forged_job["job_id"],
                store=store,
                jobs_dir=jobs_dir,
                baseline_runner=lambda m, p, **kw: (called_models.append(m) or {"rc": 0, "cells": {}}),
            )
            self.assertEqual(st, "failed")
            self.assertEqual(called_models, [])
            forged_done = store.get_job(forged_job["job_id"])
            self.assertIn("Unsafe model_key", forged_done["models"][0]["error"])


class TestSQLiteFcntlLockSafety(unittest.TestCase):
    """Regression tests for POSIX fcntl lock-drop safety in JobStore & MCPOAuthService."""

    @staticmethod
    def _test_panel() -> dict:
        return {
            "rule": "rule_b_eci_weighted",
            "set": "top_k",
            "k": 4,
            "half_life": 5.0,
            "snapshot": "2026-12-13",
            "members": [
                {
                    "key": "claude-fable-5-2",
                    "label": "Fable 5.2",
                    "epoch_name": "Claude Fable 5.2",
                    "model": "anthropic/claude-fable-5-2",
                    "pi_model": "anthropic/claude-fable-5-2",
                    "lab": "Anthropic",
                    "eci": 172.87,
                    "weight": 0.35,
                },
                {
                    "key": "gemini-4-neon",
                    "label": "Gemini 4 Neon",
                    "epoch_name": "Gemini 4 Neon",
                    "model": "gemini/gemini-4-neon",
                    "pi_model": "google/gemini-4-neon",
                    "lab": "Google DeepMind",
                    "eci": 171.58,
                    "weight": 0.29,
                },
                {
                    "key": "gpt-6.2-astra",
                    "label": "GPT-6.2 Astra",
                    "epoch_name": "GPT-6.2 Astra",
                    "model": "openai/responses/gpt-6.2-astra",
                    "pi_model": "openai/gpt-6.2-astra",
                    "lab": "OpenAI",
                    "eci": 171.38,
                    "weight": 0.28,
                },
                {
                    "key": "muse-wonder",
                    "label": "Muse Wonder",
                    "epoch_name": "Muse Wonder",
                    "model": "meta/muse-wonder-1.0",
                    "pi_model": "meta/muse-wonder-1.0",
                    "lab": "Meta",
                    "eci": 161.66,
                    "weight": 0.08,
                },
            ],
        }

    def test_store_connect_never_opens_extra_fd_on_existing_db(self):
        import stat
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "queue.db"
            store = JobStore(db_path)
            self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

            real_open = os.open
            opened_db_paths: list[str] = []

            def spy_open(path, flags, *args, **kwargs):
                try:
                    if Path(path).resolve() == db_path.resolve():
                        opened_db_paths.append(str(path))
                except (TypeError, OSError):
                    pass
                return real_open(path, flags, *args, **kwargs)

            spec = validate_job_spec(_sample_questions_spec(idempotency_key="fd-safety-check"))
            panel_info = self._test_panel()
            with mock.patch("os.open", side_effect=spy_open):
                conn = store._connect()
                conn.close()
                job, _ = store.create_job(
                    caller_id="caller-1",
                    caller_name="Caller 1",
                    spec=spec,
                    panel_info=panel_info,
                    estimated_cost_usd=2.0,
                    monthly_budget_usd=100.0,
                )
                store.mark_model_running(job["job_id"], "claude-fable-5-2")
                store.add_model_spend(
                    job["job_id"], "claude-fable-5-2", cost_usd=0.25, input_tokens=10, output_tokens=5
                )
                store.record_model_result(
                    job["job_id"], "claude-fable-5-2", status="succeeded", elapsed_sec=1.0, cost_usd=0.25
                )
                self.assertIsNotNone(store.get_job(job["job_id"]))
                # Re-opening JobStore on an existing DB must also never call os.open on db_path.
                store2 = JobStore(db_path)
                self.assertIsNotNone(store2.get_job(job["job_id"]))

            self.assertEqual(opened_db_paths, [])

    def test_oauth_connect_never_opens_extra_fd_on_existing_db(self):
        import stat
        from unittest import mock
        from fri_forecaster.service.oauth import MCPOAuthConfig, MCPOAuthService

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "queue.db"
            callers_path = Path(td) / "callers.json"
            callers_path.write_text(json.dumps({"callers": {}}), encoding="utf-8")
            base = "https://team.cloudflareaccess.com/cdn-cgi/access/sso/oidc/test"
            cfg = MCPOAuthConfig(
                public_url="https://forecast.example.org",
                oidc_issuer=base,
                oidc_auth_url=f"{base}/authorization",
                oidc_token_url=f"{base}/token",
                oidc_jwks_url=f"{base}/jwks",
                oidc_client_id="cid",
                oidc_client_secret="csec",
                signing_secret="a" * 64,
            )
            oauth = MCPOAuthService(db_path=db_path, config=cfg, callers=CallerRegistry(callers_path))
            self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

            real_open = os.open
            opened_db_paths: list[str] = []

            def spy_open(path, flags, *args, **kwargs):
                try:
                    if Path(path).resolve() == db_path.resolve():
                        opened_db_paths.append(str(path))
                except (TypeError, OSError):
                    pass
                return real_open(path, flags, *args, **kwargs)

            with mock.patch("os.open", side_effect=spy_open):
                conn = oauth._connect()
                conn.close()
                resp = oauth.handle_register({
                    "client_name": "test-client",
                    "redirect_uris": ["http://127.0.0.1:9999/cb"],
                    "token_endpoint_auth_method": "none",
                })
                self.assertEqual(resp.status, 201)
                oauth2 = MCPOAuthService(db_path=db_path, config=cfg, callers=CallerRegistry(callers_path))
                conn2 = oauth2._connect()
                conn2.close()

            self.assertEqual(opened_db_paths, [])

    def test_store_concurrent_multithread_and_multiprocess_write_integrity(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "queue.db"
            store = JobStore(db_path)
            panel_info = self._test_panel()
            model_keys = [m["key"] for m in panel_info["members"]]
            n_procs = 3
            jobs_per_proc = 4

            # Pre-create jobs so each subprocess + parent threads hammer job_models,
            # usage_ledger, and jobs concurrently (mirroring forecastd + worker subprocesses).
            proc_job_ids: list[list[str]] = []
            for p in range(n_procs):
                jids: list[str] = []
                for j in range(jobs_per_proc):
                    spec = validate_job_spec(_sample_questions_spec(idempotency_key=f"conc-{p}-{j}"))
                    job, _ = store.create_job(
                        caller_id=f"caller-{p}",
                        caller_name=f"Caller {p}",
                        spec=spec,
                        panel_info=panel_info,
                        estimated_cost_usd=2.0,
                        monthly_budget_usd=500.0,
                    )
                    jids.append(job["job_id"])
                proc_job_ids.append(jids)

            child_script = """
from concurrent.futures import ThreadPoolExecutor
import json, sys
from fri_forecaster.service.store import JobStore

db_path = sys.argv[1]
job_ids = json.loads(sys.argv[2])
model_keys = json.loads(sys.argv[3])
store = JobStore(db_path)

def run_model(args):
    jid, mk = args
    store.mark_model_running(jid, mk)
    for _ in range(3):
        store.add_model_spend(jid, mk, cost_usd=0.05, research_cost_usd=0.01, input_tokens=10, output_tokens=5)
        store.get_job(jid)
    store.record_model_result(jid, mk, status="succeeded", elapsed_sec=0.5, cost_usd=0.15, research_cost_usd=0.03)

with ThreadPoolExecutor(max_workers=4) as pool:
    futs = [pool.submit(run_model, (jid, mk)) for jid in job_ids for mk in model_keys]
    for f in futs:
        f.result()
"""
            child_env = dict(os.environ)
            forecaster_root = str(Path(__file__).resolve().parents[1])
            existing_pp = child_env.get("PYTHONPATH", "")
            child_env["PYTHONPATH"] = f"{forecaster_root}:{existing_pp}" if existing_pp else forecaster_root
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", child_script, str(db_path), json.dumps(jids), json.dumps(model_keys)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=child_env,
                )
                for jids in proc_job_ids
            ]

            # Meanwhile, run concurrent reader/writer threads in the parent process (like fri-forecastd).
            all_jids = [jid for group in proc_job_ids for jid in group]
            parent_errors: list[Exception] = []

            def parent_worker(idx: int) -> None:
                try:
                    for k in range(15):
                        jid = all_jids[(idx + k) % len(all_jids)]
                        self.assertIsNotNone(store.get_job(jid))
                        store.queue_counts()
                    spec = validate_job_spec(_sample_questions_spec(idempotency_key=f"parent-{idx}"))
                    store.create_job(
                        caller_id="parent-caller",
                        caller_name="Parent",
                        spec=spec,
                        panel_info=panel_info,
                        estimated_cost_usd=1.0,
                        monthly_budget_usd=500.0,
                    )
                except Exception as exc:
                    parent_errors.append(exc)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(parent_worker, i) for i in range(4)]
                for f in futs:
                    f.result()

            for proc in procs:
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, f"child failed: stdout={out}\nstderr={err}")
            self.assertEqual(parent_errors, [])

            # Verify SQLite B-tree + index integrity, foreign keys, and exact row counts.
            with sqlite3.connect(db_path) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                total_jobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                total_models = conn.execute("SELECT COUNT(*) FROM job_models").fetchone()[0]
                succeeded_models = conn.execute(
                    "SELECT COUNT(*) FROM job_models WHERE status = 'succeeded'"
                ).fetchone()[0]
            self.assertEqual(total_jobs, n_procs * jobs_per_proc + 4)
            self.assertEqual(total_models, total_jobs * len(model_keys))
            self.assertEqual(succeeded_models, n_procs * jobs_per_proc * len(model_keys))


class TestServiceEnsembleFreshness(unittest.TestCase):
    """End-to-end tests for ForecastApp pre-forecast Rule B freshness checks."""

    def _make_app(self, tmp: Path, *, panel_refresh_enabled: bool = True, ttl_sec: float = 300.0, freshness_fn=None):
        eci_dir = tmp / "eci"
        eci_dir.mkdir(exist_ok=True)
        jobs_dir = tmp / "jobs"
        jobs_dir.mkdir(exist_ok=True)
        store = JobStore(jobs_dir / "queue.db")
        callers = CallerRegistry(data=_sample_callers_config())
        rsa = _RSATestKey(tmp)
        jwks = JWKSProvider("fri-test.cloudflareaccess.com", fetcher=lambda _u: {"keys": [rsa.jwk]})
        verifier = AccessJWTVerifier("fri-test.cloudflareaccess.com", "aud-test", jwks_provider=jwks)
        full_env = {
            "ANTHROPIC_API_KEY": "sk-ant",
            "OPENAI_API_KEY": "sk-oai",
            "GEMINI_API_KEY": "sk-gem",
            "XAI_API_KEY": "sk-xai",
            "EXA_API_KEY": "sk-exa",
        }
        app = ForecastApp(
            store=store,
            jobs_dir=jobs_dir,
            callers=callers,
            verifier=verifier,
            eci_dir=eci_dir,
            env_override=full_env,
            panel_lock_path=tmp / "panel.lock",
            panel_refresh_enabled=panel_refresh_enabled,
            panel_freshness_ttl_sec=ttl_sec,
            panel_freshness_fn=freshness_fn,
            public_url="https://forecast.example.test",
        )
        caller = callers.authorize_payload({"common_name": "cos-main-svc-token-id"})
        return app, caller, eci_dir

    def test_submit_and_estimate_refresh_stale_rule_b_while_explicit_and_health_bypass(self):
        from datetime import date as _date, datetime as _dt, timezone as _tz
        from fri_forecaster import panel_refresh

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls = []
            today_str = _dt.now(_tz.utc).date().isoformat()
            new_rows = [
                ("Claude Fable 5.1", 171.0, "Anthropic"),
                ("GPT-6 Astra", 168.0, "OpenAI"),
                ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
                ("Grok 4.20", 164.0, "xAI"),
            ]

            def fake_ensure_fresh(**kw):
                calls.append(dict(kw))
                kw["autoreg_fn"] = lambda **_: ([], [])
                return panel_refresh.ensure_fresh(
                    **kw,
                    today=_date.fromisoformat(today_str),
                    fetch_fn=lambda snapshot_dir: _write_published_eci_snapshot(Path(snapshot_dir), day=today_str, rows=new_rows),
                    notify_fn=lambda *a, **k: 1,
                )

            app, caller, eci_dir = self._make_app(tmp, panel_refresh_enabled=True, ttl_sec=300.0, freshness_fn=fake_ensure_fresh)
            # Seed a stale snapshot from several days ago (Opus 5.5 instead of Fable 5.1).
            _write_published_eci_snapshot(eci_dir, day="2026-12-07")

            # 1. /v1/health is strictly read-only and NEVER triggers ECI refresh.
            code_h, body_h = app.handle_health(caller)
            self.assertEqual(code_h, 200)
            self.assertEqual(calls, [])
            self.assertEqual(body_h["panel"]["snapshot_date"], "2026-12-07")

            # 2. Pinned / explicit-model constellation NEVER triggers ECI refresh on estimate or submit.
            exp_spec = _sample_questions_spec(idempotency_key="exp-1")
            exp_spec["ensemble"] = {
                "rule": "explicit",
                "models": ["anthropic/claude-opus-5-5", "openai/gpt-5.5"],
                "require_all_keys": True,
            }
            code_default, default_estimate = app.handle_estimate(caller, exp_spec)
            self.assertEqual(code_default, 200)
            self.assertNotIn("execution", default_estimate)
            for row in default_estimate["resolved_panel"]["roster"]:
                self.assertNotIn("reasoning", row)
            exp_spec["execution"] = {"thinking": "high"}
            for bad in ("invalid", [], True):
                with self.assertRaises(SpecValidationError):
                    validate_job_spec({**exp_spec, "execution": {"thinking": bad}})
            with self.assertRaises(SpecValidationError):
                validate_job_spec({**exp_spec, "ensemble": {"rule": "rule_b"}})
            code_ee, estimate = app.handle_estimate(caller, exp_spec)
            self.assertEqual(code_ee, 200)
            self.assertEqual(estimate["execution"]["thinking"], "high")
            self.assertIsNone(estimate["execution"]["max_turns"])
            self.assertIsNone(estimate["execution"]["per_call_timeout_sec"])
            self.assertEqual([m["reasoning"] for m in estimate["resolved_panel"]["roster"]], ["high", "high"])
            code_es, _ = app.handle_submit(caller, exp_spec)
            self.assertEqual(code_es, 202)
            self.assertEqual(calls, [])

            # 3. Rule B estimate triggers freshness check and picks up Fable 5.1 immediately!
            rb_spec = _sample_questions_spec(idempotency_key="rb-1")
            code_re, body_re = app.handle_estimate(caller, rb_spec)
            self.assertEqual(code_re, 200)
            self.assertEqual(len(calls), 1)
            self.assertEqual(body_re["resolved_panel"]["snapshot"], f"epoch_capabilities_index_{today_str}.csv")
            roster_models = [r["model"] for r in body_re["resolved_panel"]["roster"]]
            self.assertIn("Claude Fable 5.1", roster_models)
            self.assertNotIn("Claude Opus 5.5", roster_models)

            # 4. Subsequent Rule B submit uses the freshly-updated snapshot & records Fable 5.1.
            code_rs, body_rs = app.handle_submit(caller, rb_spec)
            self.assertEqual(code_rs, 202)
            submit_models = [m["model"] for m in body_rs["resolved_panel"]]
            self.assertIn("Claude Fable 5.1", submit_models)

            # 5. /v1/health now reflects the updated snapshot date and checked_at timestamp.
            code_h2, body_h2 = app.handle_health(caller)
            self.assertEqual(code_h2, 200)
            self.assertEqual(body_h2["panel"]["snapshot_date"], today_str)
            self.assertIsNotNone(body_h2["panel"]["snapshot_checked_at"])

    def test_submit_fails_open_when_epoch_is_down(self):
        from fri_forecaster import panel_refresh

        panel_refresh._clear_failure_cooldown()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            def failing_ensure_fresh(**kw):
                return panel_refresh.ensure_fresh(
                    **kw,
                    fetch_fn=lambda snapshot_dir: (_ for _ in ()).throw(OSError("Epoch unreachable")),
                )

            app, caller, eci_dir = self._make_app(tmp, panel_refresh_enabled=True, ttl_sec=300.0, freshness_fn=failing_ensure_fresh)
            _write_published_eci_snapshot(eci_dir, day="2026-12-07")

            spec = _sample_questions_spec(idempotency_key="fail-open-1")
            code, body = app.handle_submit(caller, spec)
            self.assertEqual(code, 202)
            self.assertEqual(body["status"], "queued")
            self.assertIn("Claude Opus 5.5", [m["model"] for m in body["resolved_panel"]])

    def test_concurrent_rule_b_submits_single_flight_refresh(self):
        from datetime import date as _date, datetime as _dt, timezone as _tz
        from fri_forecaster import panel_refresh

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            today_str = _dt.now(_tz.utc).date().isoformat()
            new_rows = [
                ("Claude Fable 5.1", 171.0, "Anthropic"),
                ("GPT-6 Astra", 168.0, "OpenAI"),
                ("Gemini 3.1 Pro", 166.0, "Google DeepMind"),
                ("Grok 4.20", 164.0, "xAI"),
            ]
            fetch_calls = []
            fetch_lock = threading.Lock()
            barrier = threading.Barrier(4)

            def slow_fetch(snapshot_dir):
                time.sleep(0.06)
                with fetch_lock:
                    fetch_calls.append(snapshot_dir)
                return _write_published_eci_snapshot(Path(snapshot_dir), day=today_str, rows=new_rows)

            def single_flight_fresh(**kw):
                kw["autoreg_fn"] = lambda **_: ([], [])
                return panel_refresh.ensure_fresh(
                    **kw,
                    today=_date.fromisoformat(today_str),
                    fetch_fn=slow_fetch,
                    notify_fn=lambda *a, **k: 1,
                )

            app, caller, eci_dir = self._make_app(tmp, panel_refresh_enabled=True, ttl_sec=300.0, freshness_fn=single_flight_fresh)
            _write_published_eci_snapshot(eci_dir, day="2026-12-07")

            results = []
            errors = []

            def submit_one(i: int):
                try:
                    barrier.wait(timeout=5)
                    spec = _sample_questions_spec(idempotency_key=f"concurrent-rb-{i}")
                    results.append(app.handle_submit(caller, spec))
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=submit_one, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertEqual(len(results), 4)
            self.assertEqual(len(fetch_calls), 1)
            for code, body in results:
                self.assertEqual(code, 202)
                self.assertIn("Claude Fable 5.1", [m["model"] for m in body["resolved_panel"]])

    def test_empty_eci_dir_and_epoch_outage_returns_503_not_500(self):
        from fri_forecaster import panel_refresh

        panel_refresh._clear_failure_cooldown()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            def failing_fresh(**kw):
                return panel_refresh.ensure_fresh(
                    **kw,
                    fetch_fn=lambda snapshot_dir: (_ for _ in ()).throw(OSError("Epoch DNS failure")),
                )

            # Empty eci_dir: no cached snapshot exists to fail open to.
            app, caller, _ = self._make_app(tmp, panel_refresh_enabled=True, ttl_sec=300.0, freshness_fn=failing_fresh)
            spec = _sample_questions_spec(idempotency_key="empty-dir-1")
            code_est, body_est = app.handle_estimate(caller, spec)
            self.assertEqual(code_est, 503)
            self.assertEqual(body_est["error"], "panel_unavailable")

            code_sub, body_sub = app.handle_submit(caller, spec)
            self.assertEqual(code_sub, 503)
            self.assertEqual(body_sub["error"], "panel_unavailable")

    def test_isolated_autoreg_passes_k_and_rule_hardens_home_and_kills_pgid_on_timeout(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app, _, eci_dir = self._make_app(tmp, panel_refresh_enabled=True)
            recorded = {}

            class _FakeProc:
                def __init__(self, cmd, *, env, stdout, stderr, text, start_new_session):
                    recorded["cmd"] = cmd
                    recorded["env"] = env
                    recorded["start_new_session"] = start_new_session
                    self.pid = 424242
                    self.returncode = 0

                def communicate(self, timeout=None):
                    recorded["timeout"] = timeout
                    return "", ""

            with mock.patch("fri_forecaster.service.server.subprocess.Popen", _FakeProc):
                app._run_isolated_autoreg(k=6, snapshot_dir=eci_dir, rule="one_per_family", timeout=12.0)

            self.assertEqual(recorded["start_new_session"], True)
            self.assertIn("--k", recorded["cmd"])
            self.assertEqual(recorded["cmd"][recorded["cmd"].index("--k") + 1], "6")
            self.assertIn("--rule", recorded["cmd"])
            self.assertEqual(recorded["cmd"][recorded["cmd"].index("--rule") + 1], "one_per_family")
            # HOME is redirected inside the private temp directory, never the read-only runtime home.
            self.assertTrue(recorded["env"]["HOME"].startswith(recorded["env"]["TMPDIR"]))

            # Timeout path kills the entire child process group via os.killpg.
            killed_pgids = []

            class _HangingProc:
                def __init__(self, *a, **kw):
                    self.pid = 515151
                    self.returncode = -15
                    self._calls = 0

                def communicate(self, timeout=None):
                    self._calls += 1
                    if self._calls == 1:
                        raise subprocess.TimeoutExpired(cmd="autoreg", timeout=timeout)
                    return "", ""

            with (
                mock.patch("fri_forecaster.service.server.subprocess.Popen", _HangingProc),
                mock.patch("fri_forecaster.service.server.os.killpg", side_effect=lambda pgid, sig: killed_pgids.append((pgid, sig))),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    app._run_isolated_autoreg(k=4, snapshot_dir=eci_dir, timeout=0.5)
            self.assertIn("timed out", str(ctx.exception))
            self.assertEqual(killed_pgids, [(515151, signal.SIGTERM)])


class TestPercentileKeyNormalization(unittest.TestCase):
    """Verify quoted/padded quantile key normalization across parser, worker, and aggregator."""

    def test_parse_and_normalize_quantile_key_valid_and_invalid(self):
        # Standard, double-quoted (Gemini 4 Neon), single-quoted, padded, and numeric keys
        valid_cases = [
            ("0.05", 0.05, "0.05"),
            ("0.1", 0.1, "0.1"),
            ("0.5", 0.5, "0.5"),
            ("0.50", 0.5, "0.5"),
            (".25", 0.25, "0.25"),
            ('"0.1"', 0.1, "0.1"),
            ('"0.5"', 0.5, "0.5"),
            ("'0.9'", 0.9, "0.9"),
            (' "0.25" ', 0.25, "0.25"),
            ('" 0.75 "', 0.75, "0.75"),
            ("' 0.95 '", 0.95, "0.95"),
            ("'\"0.5\"'", 0.5, "0.5"),
            (0.5, 0.5, "0.5"),
            ("1e-5", 1e-5, "1e-05"),
        ]
        for raw, expected_f, expected_s in valid_cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse_quantile_key(raw), expected_f)
                self.assertEqual(normalize_quantile_key(raw), expected_s)

        # Genuinely invalid keys must NOT be coerced or masked
        invalid_cases = [
            "",
            "   ",
            '""',
            "''",
            '"0.5',       # mismatched leading double quote
            '0.5"',       # mismatched trailing double quote
            '"0.5\'',     # mismatched double + single quote
            "'0.5\"",     # mismatched single + double quote
            "p50",
            '"p50"',
            "50%",
            '"50%"',
            "median",
            "0",
            "0.0",
            '"0.0"',
            "1",
            "1.0",
            '"1.0"',
            "-0.1",
            '"-0.5"',
            "1.5",
            '"50"',
            "nan",
            '"NaN"',
            "inf",
            '"-inf"',
            "0.5_0",
            '"0.5_0"',
            "0.0000001",  # rounds to 0.0
            "0.9999999",  # rounds to 1.0
            True,
            False,
            None,
        ]
        for raw in invalid_cases:
            with self.subTest(raw=raw):
                self.assertIsNone(parse_quantile_key(raw))
                self.assertIsNone(normalize_quantile_key(raw))

    def test_normalize_percentile_map_precedence_and_invalid_preservation(self):
        # Exact canonical key wins over quoted/variant duplicates regardless of order
        self.assertEqual(
            normalize_percentile_map({'"0.5"': 999.0, "0.5": 20.0, "'0.9'": 30.0}),
            {"0.5": 20.0, "0.9": 30.0},
        )
        self.assertEqual(
            normalize_percentile_map({"0.5": 20.0, '"0.5"': 999.0}),
            {"0.5": 20.0},
        )
        # Original insertion order is preserved when mixing clean and quoted keys
        self.assertEqual(
            list(normalize_percentile_map({"0.1": 10.0, '"0.5"': 20.0, "0.9": 30.0}).keys()),
            ["0.1", "0.5", "0.9"],
        )

        # Invalid keys are preserved verbatim when keep_invalid=True, excluded when keep_invalid=False
        raw = {'"0.1"': 10, '"0.5': 20, "bogus": 99, "1.5": 40, "'0.9'": 30}
        self.assertEqual(
            normalize_percentile_map(raw, keep_invalid=True),
            {"0.1": 10, '"0.5': 20, "bogus": 99, "1.5": 40, "0.9": 30},
        )
        self.assertEqual(
            normalize_percentile_map(raw, keep_invalid=False),
            {"0.1": 10, "0.9": 30},
        )

        # Non-dict inputs fail safely to {}
        self.assertEqual(normalize_percentile_map(None), {})
        self.assertEqual(normalize_percentile_map([10, 20, 30]), {})

    def test_aggregate_questions_normalizes_quoted_percentile_keys_without_mutating_inputs(self):
        spec = validate_job_spec(_sample_questions_spec())
        panel_info = {
            "rule": "one_per_lab",
            "set": "eci_top4_1perlab",
            "half_life": 5.0,
            "members": [
                {"key": "claude", "label": "Claude", "epoch_name": "Claude", "lab": "Anthropic", "pi_model": "a/c", "eci": 170.0},
                {"key": "gemini", "label": "Gemini", "epoch_name": "Gemini", "lab": "Google DeepMind", "pi_model": "g/g", "eci": 170.0},
                {"key": "gpt", "label": "GPT", "epoch_name": "GPT", "lab": "OpenAI", "pi_model": "o/g", "eci": 170.0},
            ],
        }
        gemini_raw_pcts = {'"0.1"': 16.0, '"0.5"': 26.0, '"0.9"': 36.0}
        gpt_raw_pcts = {"'0.10'": 14.0, ' "0.5" ': 24.0, "' 0.9 '": 34.0}
        receipts = [
            {
                "model_key": "claude",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": {"0.1": 10.0, "0.5": 20.0, "0.9": 30.0},
                        "rationale": "Claude verbatim rationale.",
                    },
                },
            },
            {
                "model_key": "gemini",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": gemini_raw_pcts,
                        "rationale": "Gemini verbatim rationale.",
                    },
                },
            },
            {
                "model_key": "gpt",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": gpt_raw_pcts,
                        "rationale": "GPT verbatim rationale.",
                    },
                },
            },
        ]

        res = aggregate_job_results(spec, panel_info, receipts)
        pct_item = next(it for it in res["items"] if it["question_id"] == "q_pct")

        # Equal weights (all ECI=170): mean([10, 16, 14])=13.333333, [20, 26, 24]=23.333333, [30, 36, 34]=33.333333
        self.assertEqual(
            pct_item["aggregate"],
            {"percentiles": {"0.1": 13.333333, "0.5": 23.333333, "0.9": 33.333333}},
        )
        # Per-model item entries and models[].cells have normalized keys and untouched rationales
        self.assertEqual(pct_item["per_model"]["gemini"]["percentiles"], {"0.1": 16.0, "0.5": 26.0, "0.9": 36.0})
        self.assertEqual(pct_item["per_model"]["gemini"]["rationale"], "Gemini verbatim rationale.")
        self.assertEqual(pct_item["per_model"]["gpt"]["percentiles"], {"0.1": 14.0, "0.5": 24.0, "0.9": 34.0})
        models_by_key = {m["model_key"]: m for m in res["models"]}
        self.assertEqual(
            models_by_key["gemini"]["cells"]["q_pct|2027-12-31"]["percentiles"],
            {"0.1": 16.0, "0.5": 26.0, "0.9": 36.0},
        )
        # Caller-owned input dicts are never mutated
        self.assertEqual(gemini_raw_pcts, {'"0.1"': 16.0, '"0.5"': 26.0, '"0.9"': 36.0})
        self.assertEqual(gpt_raw_pcts, {"'0.10'": 14.0, ' "0.5" ': 24.0, "' 0.9 '": 34.0})

    def test_aggregate_questions_does_not_mask_invalid_keys_or_non_finite_values(self):
        spec = validate_job_spec(_sample_questions_spec())
        panel_info = {
            "rule": "one_per_lab",
            "set": "eci_top4_1perlab",
            "half_life": 5.0,
            "members": [
                {"key": "clean", "label": "Clean", "epoch_name": "Clean", "lab": "Anthropic", "pi_model": "a/c", "eci": 170.0},
                {"key": "broken", "label": "Broken", "epoch_name": "Broken", "lab": "Google DeepMind", "pi_model": "g/g", "eci": 170.0},
                {"key": "non_dict", "label": "NonDict", "epoch_name": "NonDict", "lab": "OpenAI", "pi_model": "o/g", "eci": 170.0},
            ],
        }
        receipts = [
            {
                "model_key": "clean",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": {"0.1": 10.0, "0.5": 20.0, "0.9": 30.0},
                    },
                },
            },
            {
                "model_key": "broken",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": {
                            '"0.1"': 20.0,
                            '"0.5': 999.0,       # mismatched quote -> must NOT match 0.5
                            "p50": 888.0,        # non-quantile label -> must NOT match 0.5
                            "'0.9'": float("nan"),  # non-finite -> skipped safely
                            "1.5": 777.0,
                        },
                    },
                },
            },
            {
                "model_key": "non_dict",
                "status": "succeeded",
                "cells": {
                    "q_pct|2027-12-31": {
                        "question_id": "q_pct",
                        "horizon": "2027-12-31",
                        "percentiles": [10.0, 20.0, 30.0],  # malformed non-dict
                    },
                },
            },
        ]

        res = aggregate_job_results(spec, panel_info, receipts)
        pct_item = next(it for it in res["items"] if it["question_id"] == "q_pct")
        # 0.1 averages clean(10) and broken(20) -> 15.0; 0.5 & 0.9 use clean only (20.0, 30.0)
        self.assertEqual(pct_item["aggregate"], {"percentiles": {"0.1": 15.0, "0.5": 20.0, "0.9": 30.0}})
        # Invalid keys stay visible in per_model rather than silently erased
        self.assertIn('"0.5', pct_item["per_model"]["broken"]["percentiles"])
        self.assertIn("p50", pct_item["per_model"]["broken"]["percentiles"])
        self.assertIn("1.5", pct_item["per_model"]["broken"]["percentiles"])

    def test_worker_normalizes_quoted_percentile_keys_at_parse_time_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            jobs_dir = tmp / "jobs"
            store = JobStore(jobs_dir / "queue.db")
            spec = validate_job_spec(_sample_questions_spec(idempotency_key="quoted-pct-worker-1"))
            panel_info = {
                "rule": "explicit",
                "set": "explicit",
                "half_life": 5.0,
                "members": [
                    {
                        "key": "claude",
                        "label": "Claude",
                        "epoch_name": "Claude",
                        "lab": "Anthropic",
                        "model": "anthropic/claude-test",
                        "pi_model": "anthropic/claude-test",
                        "eci": 170.0,
                        "weight": 0.5,
                    },
                    {
                        "key": "gemini",
                        "label": "Gemini",
                        "epoch_name": "Gemini",
                        "lab": "Google DeepMind",
                        "model": "google/gemini-test",
                        "pi_model": "google/gemini-test",
                        "eci": 170.0,
                        "weight": 0.5,
                    },
                ],
            }
            created, _ = store.create_job(
                caller_id="cos-main-svc-token-id",
                caller_name="cos-main",
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=2.0,
                monthly_budget_usd=500.0,
                initial_status="queued",
            )
            job_id = created["job_id"]
            claimed = store.claim_next_job(
                global_max_concurrent=2,
                caller_max_concurrent_fn=lambda _: 2,
                worker_pid=os.getpid(),
            )
            self.assertIsNotNone(claimed)

            def _fake_baseline(model, prompt, **kw):
                trace = Path(kw["workdir"]) / "events.jsonl"
                trace.write_text(json.dumps({"type": "done", "model": model}) + "\n", encoding="utf-8")
                if "gemini" in model:
                    pcts = {'"0.1"': 20.0, '"0.5"': 40.0, "'0.9'": 60.0}
                else:
                    pcts = {"0.1": 10.0, "0.5": 20.0, "0.9": 30.0}
                return {
                    "rc": 0,
                    "seconds": 0.05,
                    "usage": {"turns": 1, "input_tokens": 50, "output_tokens": 25, "cost_usd": 0.1},
                    "evidence": [],
                    "cells": {
                        "q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.5},
                        "q_num|2027-12-31": {"question_id": "q_num", "horizon": "2027-12-31", "value": 2.0},
                        "q_pct|2027-12-31": {"question_id": "q_pct", "horizon": "2027-12-31", "percentiles": pcts},
                        "q_cat|2027-12-31": {
                            "question_id": "q_cat",
                            "horizon": "2027-12-31",
                            "probabilities": {"LabA": 0.5, "LabB": 0.3, "Other": 0.2},
                        },
                    },
                    "answer": {"rationale": f"done {model}"},
                    "trace": str(trace),
                }

            status = execute_job(
                job_id,
                store=store,
                jobs_dir=jobs_dir,
                baseline_runner=_fake_baseline,
            )
            self.assertEqual(status, "succeeded")

            # Verify parse-time normalization persisted into models/gemini.json checkpoint
            gemini_ckpt = json.loads((jobs_dir / job_id / "models" / "gemini.json").read_text(encoding="utf-8"))
            self.assertEqual(
                gemini_ckpt["cells"]["q_pct|2027-12-31"]["percentiles"],
                {"0.1": 20.0, "0.5": 40.0, "0.9": 60.0},
            )

            # Verify final result.json aggregate includes both models cleanly
            result = json.loads((jobs_dir / job_id / "result.json").read_text(encoding="utf-8"))
            pct_item = next(it for it in result["items"] if it["question_id"] == "q_pct")
            self.assertEqual(pct_item["aggregate"], {"percentiles": {"0.1": 15.0, "0.5": 30.0, "0.9": 45.0}})

            # Verify normalize_question_cells and normalize_quorum_answer leave non-percentile cells untouched
            sample_cells = {
                "q_bin|2028-12-31": {"question_id": "q_bin", "horizon": "2028-12-31", "probability": 0.5},
                "q_pct|2027-12-31": {"question_id": "q_pct", "horizon": "2027-12-31", "percentiles": {'"0.5"': 12.0}},
            }
            norm_cells = normalize_question_cells(spec, sample_cells)
            self.assertEqual(norm_cells["q_pct|2027-12-31"]["percentiles"], {"0.5": 12.0})
            self.assertEqual(sample_cells["q_pct|2027-12-31"]["percentiles"], {'"0.5"': 12.0})

            raw_quorum = {
                "answers": [
                    {"question_id": "Q1", "answer_type": "percentile", "percentiles": {'"0.1"': 1, "'0.9'": 9}},
                    {"question_id": "Q2", "answer_type": "binary", "probability": 0.4},
                ]
            }
            norm_quorum = normalize_quorum_answer(raw_quorum)
            self.assertEqual(norm_quorum["answers"][0]["percentiles"], {"0.1": 1, "0.9": 9})
            self.assertEqual(raw_quorum["answers"][0]["percentiles"], {'"0.1"': 1, "'0.9'": 9})


if __name__ == "__main__":
    unittest.main()
