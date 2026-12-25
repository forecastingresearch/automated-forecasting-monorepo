"""Unit and end-to-end tests for fri-forecastd opt-in `mode='workspace'`."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import tarfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from fri_forecaster import harness, workspace as ws_mod
from fri_forecaster.service import (
    AccessJWTVerifier,
    CallerRegistry,
    JobStore,
    JWKSProvider,
    SpecValidationError,
    estimate_job_cost,
    validate_job_spec,
)
from fri_forecaster.service.client import ClientAPIError, ForecastClient, main as client_main
from fri_forecaster.service.server import ForecastApp, ForecastHTTPServer
from fri_forecaster.service.worker import execute_job

from test_forecast_service import _RSATestKey, _write_published_eci_snapshot


def _sample_workspace_spec(**overrides) -> dict:
    base = {
        "schema_version": "1",
        "project": "eeai",
        "title": "Workspace benchmark test",
        "mode": "workspace",
        "ensemble": {
            "rule": "explicit",
            "models": ["anthropic/claude-sonnet-5-5"],
        },
        "research": {
            "backend": "exa",
            "block_url_patterns": [r"forecastingresearch\.org"],
        },
        "prompt": "Read README.md, generate output/out.csv, validate with validate.py, then submit_forecast.",
        "workspace": {
            "files": {
                "README.md": "# Test Workspace\nWrite 42 to output/out.csv.\n",
                "data/input.csv": {"encoding": "base64", "content": base64.b64encode(b"x,y\n1,42\n").decode("ascii")},
                "validate.py": (
                    "import json, pathlib, sys\n"
                    "p = pathlib.Path('output/out.csv')\n"
                    "probs = []\n"
                    "if not p.is_file():\n"
                    "    probs.append('missing output/out.csv')\n"
                    "elif '42' not in p.read_text(encoding='utf-8'):\n"
                    "    probs.append('expected 42 in output/out.csv')\n"
                    "if '--json' in sys.argv:\n"
                    "    print(json.dumps({'ok': not probs, 'problems': probs}))\n"
                    "else:\n"
                    "    print('OK' if not probs else '; '.join(probs))\n"
                    "sys.exit(0 if not probs else 1)\n"
                ),
            },
            "readonly": ["README.md", "data"],
            "ensure_dirs": ["output"],
            "allow_python": True,
            "python_timeout_sec": 60,
            "validate_script": "validate.py",
            "validate_args": ["--json"],
        },
    }
    base.update(overrides)
    return base


# ── Schema validation tests ──────────────────────────────────────────────────

class TestWorkspaceJobSpecSchema:
    def test_valid_workspace_spec_defaults_no_arbitrary_timeout(self):
        norm = validate_job_spec(_sample_workspace_spec())
        assert norm["mode"] == "workspace"
        assert norm["execution"]["per_call_timeout_sec"] is None
        assert norm["execution"]["max_turns"] is None
        # validate_script is automatically protected read-only
        assert "validate.py" in norm["workspace"]["readonly"]
        assert norm["workspace"]["validate_script"] == "validate.py"
        assert norm["workspace"]["validate_args"] == ["--json"]

        est = estimate_job_cost(norm, panel_size=1)
        assert est["breakdown"]["max_turns"] is None
        assert est["breakdown"]["reference_turns"] == 150
        assert est["breakdown"]["turn_scale"] == 1.0
        assert est["estimated_cost_usd"] == pytest.approx(8.30, abs=0.05)

    def test_rejects_bad_paths_and_malformed_workspace_payloads(self):
        # Traversal in files
        bad = _sample_workspace_spec()
        bad["workspace"]["files"]["../escape.txt"] = "nope"
        with pytest.raises(SpecValidationError, match="escapes workspace"):
            validate_job_spec(bad)

        # Absolute path in readonly
        bad2 = _sample_workspace_spec()
        bad2["workspace"]["readonly"] = ["/etc/passwd"]
        with pytest.raises(SpecValidationError, match="absolute paths"):
            validate_job_spec(bad2)

        # validate_script missing from files
        bad3 = _sample_workspace_spec()
        bad3["workspace"]["validate_script"] = "missing_validator.py"
        with pytest.raises(SpecValidationError, match="must be provided in workspace.files"):
            validate_job_spec(bad3)

        # Unknown key in workspace
        bad4 = _sample_workspace_spec()
        bad4["workspace"]["host_bash"] = True
        with pytest.raises(SpecValidationError, match="unsupported key"):
            validate_job_spec(bad4)

        # Invalid base64
        bad5 = _sample_workspace_spec()
        bad5["workspace"]["files"]["data/bad.bin"] = {"encoding": "base64", "content": "!!!not-b64!!!"}
        with pytest.raises(SpecValidationError, match="invalid base64"):
            validate_job_spec(bad5)

        # Short arbitrary timeout (< 60) rejected
        bad6 = _sample_workspace_spec(execution={"per_call_timeout_sec": 30})
        with pytest.raises(SpecValidationError, match="null.*>= 60"):
            validate_job_spec(bad6)

    def test_existing_questions_and_raw_prompt_defaults_unchanged(self):
        q_spec = {
            "schema_version": "1",
            "project": "demo",
            "title": "Regression check",
            "mode": "questions",
            "questions": [{"id": "q1", "question": "Will X happen?", "answer_type": "binary"}],
        }
        norm = validate_job_spec(q_spec)
        assert norm["execution"]["per_call_timeout_sec"] == 10800
        assert norm["execution"]["max_turns"] is None


# ── End-to-end HTTP server + worker + sandbox + tarball download ─────────────

class _LiveWorkspaceServiceFixture:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.key = _RSATestKey(tmp_path)
        self.eci_dir = tmp_path / "eci"
        self.eci_dir.mkdir()
        _write_published_eci_snapshot(self.eci_dir)

        self.env_file = tmp_path / "forecaster.env"
        self.env_file.write_text(
            "ANTHROPIC_API_KEY=sk-ant-live-secret-do-not-leak\n"
            "OPENAI_API_KEY=sk-openai-live-secret-do-not-leak\n"
            "GEMINI_API_KEY=gemini-live-secret\n"
            "XAI_API_KEY=xai-live-secret\n"
            "EXA_API_KEY=exa-live-secret-do-not-leak\n",
            encoding="utf-8",
        )
        self.jobs_dir = tmp_path / "jobs"
        self.store = JobStore(tmp_path / "queue.db")
        self.callers = CallerRegistry(data={
            "callers": {
                "cos-main-cid": {
                    "name": "cos-main",
                    "scopes": ["submit", "read_own", "cancel_own", "raw_prompt"],
                    "max_concurrent_jobs": 2,
                    "auto_approve_usd": 50.0,
                    "monthly_budget_usd": 500.0,
                },
                "ws-only-cid": {
                    "name": "ws-caller",
                    "scopes": ["submit", "read_own", "cancel_own", "workspace"],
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
            }
        })
        jwks = JWKSProvider("fri.cloudflareaccess.com", fetcher=lambda _u: {"keys": [self.key.jwk]})
        self.verifier = AccessJWTVerifier("fri.cloudflareaccess.com", "test-aud", jwks_provider=jwks)
        self.app = ForecastApp(
            store=self.store,
            jobs_dir=self.jobs_dir,
            callers=self.callers,
            verifier=self.verifier,
            eci_dir=self.eci_dir,
            env_file=self.env_file,
            alert_deployment=None,
        )
        self.server = ForecastHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def token(self, *, common_name: str | None = None, email: str | None = None) -> str:
        now = int(time.time())
        payload = {
            "iss": "https://fri.cloudflareaccess.com",
            "aud": ["test-aud"],
            "iat": now - 10,
            "nbf": now - 10,
            "exp": now + 3600,
        }
        if common_name:
            payload["common_name"] = common_name
        if email:
            payload["email"] = email
        return self.key.sign_jwt(payload)

    def client(self, *, common_name: str | None = "cos-main-cid", email: str | None = None) -> ForecastClient:
        return ForecastClient(
            f"http://127.0.0.1:{self.port}",
            jwt_assertion=self.token(common_name=common_name, email=email),
        )

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_health_capabilities_and_scope_gating(tmp_path, monkeypatch):
    fx = _LiveWorkspaceServiceFixture(tmp_path)
    try:
        cos_client = fx.client(common_name="cos-main-cid")
        health = cos_client.health()
        caps = health.get("capabilities") or {}
        assert "workspace" in caps["modes"]
        assert caps["pinned_pi_version"] == harness.PINNED_PI_VERSION == "1.10.0"
        assert caps["workspace_sandbox"] in ("bwrap", "unshare")
        assert caps["workspace_ready"] is True

        # fri-staff lacks 'workspace' / 'raw_prompt' -> 403 on estimate & submit
        staff_client = fx.client(common_name=None, email="alice@forecastingresearch.org")
        with pytest.raises(ClientAPIError) as exc_info:
            staff_client.estimate(_sample_workspace_spec())
        assert exc_info.value.status_code == 403
        with pytest.raises(ClientAPIError) as exc_info2:
            staff_client.submit(_sample_workspace_spec())
        assert exc_info2.value.status_code == 403

        # Explicit 'workspace' scope caller is allowed
        ws_client = fx.client(common_name="ws-only-cid")
        est = ws_client.estimate(_sample_workspace_spec())
        assert est["ok"] is True

        # Fail-closed 503 if bwrap is unavailable (even if unshare -Urn would succeed!)
        monkeypatch.setattr(
            ws_mod,
            "detect_sandbox_backend",
            lambda preferred=None: None if preferred == "bwrap" else "unshare",
        )
        health_no_bwrap = cos_client.health()
        assert health_no_bwrap["capabilities"]["workspace_ready"] is False
        assert health_no_bwrap["capabilities"]["workspace_sandbox"] is None
        with pytest.raises(ClientAPIError) as exc_info3:
            cos_client.submit(_sample_workspace_spec())
        assert exc_info3.value.status_code == 503
        assert exc_info3.value.payload["error"] == "sandbox_unavailable"
    finally:
        fx.close()


def test_workspace_job_end_to_end_sandbox_isolation_and_tarball_download(tmp_path):
    fx = _LiveWorkspaceServiceFixture(tmp_path)
    try:
        cos_client = fx.client(common_name="cos-main-cid")
        sub = cos_client.submit(_sample_workspace_spec())
        job_id = sub["job_id"]
        assert sub["status"] == "queued"

        claimed = fx.store.claim_next_job(
            global_max_concurrent=2,
            caller_max_concurrent_fn=lambda _cid: 2,
            worker_pid=os.getpid(),
        )
        assert claimed is not None and claimed["job_id"] == job_id

        seen_calls: list[dict] = []

        def fake_baseline_runner(
            model,
            prompt,
            *,
            workdir,
            cell_schema,
            key_fields,
            allowed_keys,
            submit_forecast,
            submit_cells=None,
            env=None,
            timeout=None,
            cwd=None,
            retries=0,
            max_turns=100,
            flat_context=None,
            extra_tools=None,
            submit_validator=None,
        ):
            seen_calls.append({
                "model": model,
                "timeout": timeout,
                "max_turns": max_turns,
                "flat_context": flat_context,
                "submit_cells": submit_cells,
                "extra_tools": extra_tools,
                "submit_validator": submit_validator,
                "env": env,
            })
            # Verify no arbitrary timeout and no flat_context / submit_cells
            assert timeout is None
            assert flat_context is None
            assert submit_cells is None
            assert allowed_keys == []
            assert "ANTHROPIC_API_KEY" in (env or {})  # pi gets direct key

            tools_by_name = {t["name"]: t for t in (extra_tools or [])}
            assert {"read", "write", "edit", "ls", "grep", "run_python"} <= set(tools_by_name)
            ws_dir = tools_by_name["run_python"]["handler"]["kwargs"]["workspace_dir"]
            ro_list = tools_by_name["run_python"]["handler"]["kwargs"]["readonly"]

            # 1. Confirm submit_validator fails BEFORE output/out.csv exists
            assert submit_validator is not None
            sv_kw = submit_validator["kwargs"]
            pre_problems = ws_mod.validate_workspace_script({}, **sv_kw)
            assert pre_problems and "missing output/out.csv" in pre_problems[0]

            # 2. Write a model script via workspace write tool and execute it in the REAL sandbox!
            ws_mod.tool_write(
                {
                    "path": "model.py",
                    "content": (
                        "import csv, os, socket\n"
                        "# Prove zero API keys leaked and networking is disabled!\n"
                        "assert not any('API_KEY' in k for k in os.environ), list(os.environ)\n"
                        "s = socket.socket(); s.settimeout(1.0)\n"
                        "assert s.connect_ex(('1.1.1.1', 80)) != 0\n"
                        "rows = list(csv.DictReader(open('data/input.csv')))\n"
                        "with open('output/out.csv', 'w', newline='') as f:\n"
                        "    w = csv.writer(f)\n"
                        "    w.writerow(['answer'])\n"
                        "    w.writerow([rows[0]['y']])\n"
                        "print('MODEL_DONE', rows[0]['y'])\n"
                    ),
                },
                workspace_dir=ws_dir,
                readonly=ro_list,
            )
            py_res = ws_mod.tool_run_python(
                {"script": "model.py"},
                workspace_dir=ws_dir,
                readonly=ro_list,
            )
            assert py_res["ok"] is True, py_res
            assert "MODEL_DONE 42" in py_res["stdout"]

            # 3. Confirm submit_validator now passes cleanly inside the sandbox!
            post_problems = ws_mod.validate_workspace_script({}, **sv_kw)
            assert post_problems == []

            # 4. Write a realistic trace file
            trace_file = Path(workdir) / "events.jsonl"
            trace_file.write_text(
                json.dumps({"type": "compaction_end", "result": {"summary": "ok"}, "aborted": False}) + "\n",
                encoding="utf-8",
            )
            return {
                "rc": 0,
                "seconds": 12.5,
                "evidence": [{"tool": "web_search", "args": {"query": "test"}, "result": {"results": [], "cost_usd": 0.01}}],
                "usage": {
                    "turns": 5,
                    "input_tokens": 12000,
                    "cached_tokens": 8000,
                    "output_tokens": 1500,
                    "cost_usd": 0.18,
                    "compactions": 1,
                    "compaction_failures": 0,
                    "refusals": 0,
                },
                "cells": {},
                "answer": {"rationale": "Computed 42 via model.py in sandbox", "key_sources": []},
                "trace": str(trace_file),
                "workdir": workdir,
            }

        status = execute_job(
            job_id,
            store=fx.store,
            jobs_dir=fx.jobs_dir,
            env_file=fx.env_file,
            eci_dir=fx.eci_dir,
            baseline_runner=fake_baseline_runner,
        )
        assert status == "succeeded"
        assert len(seen_calls) == 1
        assert seen_calls[0]["max_turns"] == 0

        # Verify status + result + workspace.tar.gz artifact over HTTP
        info = cos_client.status(job_id)
        assert info["status"] == "succeeded"
        assert "workspace.tar.gz" in info["artifacts"]

        res = cos_client.result(job_id)
        assert res["mode"] == "workspace"
        assert res["usage"]["compactions"] == 1
        assert res["usage"]["cached_tokens"] == 8000
        assert res["usage"]["refusals"] == 0
        m0 = res["models"][0]
        assert m0["validation_ok"] is True
        assert m0["validation_problems"] == []
        assert set(m0["workspace_artifacts"]) == {"model.py", "output/out.csv"}

        # Download workspace.tar.gz via CLI `artifact` command
        tar_out = tmp_path / "downloaded-workspace.tar.gz"
        env_cli = tmp_path / "client.env"
        env_cli.write_text(
            f"FORECAST_API_URL=http://127.0.0.1:{fx.port}\n"
            f"CF_ACCESS_JWT_ASSERTION={fx.token(common_name='cos-main-cid')}\n",
            encoding="utf-8",
        )
        rc = client_main(["--env-file", str(env_cli), "artifact", job_id, "workspace.tar.gz", "--out", str(tar_out)])
        assert rc == 0
        assert tar_out.is_file()

        with tarfile.open(tar_out, "r:gz") as tf:
            names = set(tf.getnames())
            assert "result.json" in names
            assert "events.jsonl" in names
            assert "workspaces/claude-sonnet-5-5/model.py" in names
            assert "workspaces/claude-sonnet-5-5/output/out.csv" in names
            csv_body = tf.extractfile("workspaces/claude-sonnet-5-5/output/out.csv").read().decode("utf-8")
            assert "42" in csv_body
            # Ensure no API key leaked into any file in the tarball
            for member_name in ("result.json", "spec.json", "events.jsonl"):
                raw_txt = tf.extractfile(member_name).read().decode("utf-8")
                assert "do-not-leak" not in raw_txt
    finally:
        fx.close()


def test_a_refused_model_records_the_refusal_ahead_of_the_fatal_error(tmp_path):
    fx = _LiveWorkspaceServiceFixture(tmp_path)
    try:
        client = fx.client(common_name="cos-main-cid")
        job_id = client.submit(_sample_workspace_spec())["job_id"]
        assert fx.store.claim_next_job(
            global_max_concurrent=2, caller_max_concurrent_fn=lambda _c: 2, worker_pid=os.getpid()
        )

        def refused_runner(model, prompt, **kwargs):
            return {
                "rc": 0, "cells": {}, "answer": {}, "evidence": [], "fatal": "3 replies in a row failed",
                "usage": {"turns": 3, "cost_usd": 0.1, "refusals": 3, "refused": True,
                          "refusal_details": [{"stop_details_category": "bio"}] * 3},
            }

        status = execute_job(job_id, store=fx.store, jobs_dir=fx.jobs_dir, env_file=fx.env_file,
                             eci_dir=fx.eci_dir, baseline_runner=refused_runner)
        assert status == "failed"
        assert client.status(job_id)["models"][0]["error"] == (
            "provider refused 3 replies from anthropic/claude-sonnet-5-5 (category: bio); 3 replies in a row failed"
        )
    finally:
        fx.close()
