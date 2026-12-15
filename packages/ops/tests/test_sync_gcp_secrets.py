"""Unit tests for GCP Secret Manager sync helper, systemd templates, and Mac bootstrap script."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import urllib.error

import pytest

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
import sync_gcp_secrets as sgs  # noqa: E402
from fri_forecaster import keys as fc_keys  # noqa: E402


class FakeResponse:
    def __init__(self, body: bytes | str):
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_exc) -> None:
        return None


def _http_error(url: str, code: int, payload: dict | str = "") -> urllib.error.HTTPError:
    body = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload.encode("utf-8")
    return urllib.error.HTTPError(url, code, f"HTTP {code}", hdrs={}, fp=io.BytesIO(body))


def _make_mock_http(
    *,
    token: str = "ya29.fake-vm-access-token",
    project_id: str = "demo-gcp-project",
    secrets: dict[str, str | tuple[int, dict | str]] | None = None,
    metadata_down: bool = False,
):
    """Build a fake `http_open(request, timeout)` serving GCE metadata + Secret Manager v1."""
    secrets = secrets or {}
    calls: list[dict] = []

    def http_open(request, timeout=10.0):
        url = request.full_url
        headers = {k.lower(): v for k, v in request.header_items()}
        calls.append({"url": url, "headers": headers, "timeout": timeout})

        if "computeMetadata/v1/" in url:
            if metadata_down:
                raise urllib.error.URLError("metadata unreachable")
            assert headers.get("metadata-flavor") == "Google"
            if url.endswith("/token"):
                return FakeResponse(json.dumps({"access_token": token, "token_type": "Bearer", "expires_in": 3600}))
            if url.endswith("/project/project-id"):
                return FakeResponse(project_id)
            raise _http_error(url, 404, "not found")

        if "/secrets/" in url and url.endswith(":access"):
            assert headers.get("authorization") == f"Bearer {token}"
            secret_name = url.split("/secrets/", 1)[1].split("/versions/", 1)[0]
            if secret_name not in secrets:
                raise _http_error(url, 404, {"error": {"status": "NOT_FOUND", "message": "Secret not found"}})
            entry = secrets[secret_name]
            if isinstance(entry, tuple):
                code, err_body = entry
                raise _http_error(url, code, err_body)
            encoded = base64.b64encode(entry.encode("utf-8")).decode("ascii")
            return FakeResponse(json.dumps({"name": f"projects/{project_id}/secrets/{secret_name}/versions/1", "payload": {"data": encoded}}))

        raise AssertionError(f"Unexpected URL: {url}")

    return http_open, calls


def test_unconfigured_is_graceful_noop_with_zero_network_calls(tmp_path):
    env_file = tmp_path / "home/.config/fri-forecaster/env"
    env_file.parent.mkdir(parents=True, mode=0o700)
    original = "ANTHROPIC_API_KEY=sk-ant-existing\n"
    env_file.write_text(original, encoding="utf-8")
    env_file.chmod(0o600)

    http_open, calls = _make_mock_http(metadata_down=True)
    res = sgs.sync_secrets(
        config_path=tmp_path / "does-not-exist.json",
        airo_config=tmp_path / "missing-airo.json",
        env_file=env_file,
        environ={},
        http_open=http_open,
    )
    assert res.status == "skipped"
    assert res.reason == "not_configured"
    assert calls == []
    assert env_file.read_text(encoding="utf-8") == original


def test_disabled_in_config_is_graceful_noop(tmp_path):
    cfg_path = tmp_path / "secrets-sync.json"
    cfg_path.write_text(json.dumps({"enabled": False, "project": "demo-gcp-project"}), encoding="utf-8")
    env_file = tmp_path / "env"

    http_open, calls = _make_mock_http(metadata_down=True)
    res = sgs.sync_secrets(config_path=cfg_path, env_file=env_file, environ={}, http_open=http_open)
    assert res.status == "skipped"
    assert res.reason == "disabled_in_config"
    assert calls == []
    assert not env_file.exists()


def test_sync_fetches_writes_atomic_0600_and_is_idempotent(tmp_path):
    env_file = tmp_path / "airo/home/.config/fri-forecaster/env"
    cfg_path = tmp_path / "secrets-sync.json"
    cfg_path.write_text(
        json.dumps({
            "enabled": True,
            "project": "auto",
            "prefix": "fri-forecaster-",
            "keys": ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "META_API_KEY", "EXA_API_KEY"],
        }),
        encoding="utf-8",
    )

    secret_ant = "sk-ant-super-secret-value-123"
    secret_oai = "sk-proj-value$with space#hash"
    secret_exa = "exa-key-456\n"  # trailing newline should be stripped
    http_open, calls = _make_mock_http(
        project_id="my-fri-project",
        secrets={
            "fri-forecaster-ANTHROPIC_API_KEY": secret_ant,
            "fri-forecaster-OPENAI_API_KEY": secret_oai,
            # META_API_KEY returns 403 PERMISSION_DENIED (not yet created/granted)
            "fri-forecaster-META_API_KEY": (
                403,
                {"error": {"status": "PERMISSION_DENIED", "message": "Permission denied on secret"}},
            ),
            "fri-forecaster-EXA_API_KEY": secret_exa,
        },
    )

    res = sgs.sync_secrets(config_path=cfg_path, env_file=env_file, environ={}, http_open=http_open)
    assert res.status == "synced"
    assert res.changed is True
    assert res.project == "my-fri-project"
    assert res.fetched == ["ANTHROPIC_API_KEY", "EXA_API_KEY", "OPENAI_API_KEY"]
    assert res.missing == ["META_API_KEY"]
    assert res.added == ["ANTHROPIC_API_KEY", "EXA_API_KEY", "OPENAI_API_KEY"]

    # File and parent directory permissions are strictly restricted.
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(env_file.parent.stat().st_mode) == 0o700

    # No stray temp files left behind.
    assert list(env_file.parent.iterdir()) == [env_file]

    # Parsed identically by fri_forecaster.keys.parse_env() AND bash `source`.
    parsed = fc_keys.parse_env(env_file)
    assert parsed == {
        "ANTHROPIC_API_KEY": secret_ant,
        "OPENAI_API_KEY": secret_oai,
        "EXA_API_KEY": "exa-key-456",
    }
    bash_out = subprocess.check_output(
        ["bash", "-c", 'set -a; . "$1"; printf "%s\\n%s\\n%s\\n" "$ANTHROPIC_API_KEY" "$OPENAI_API_KEY" "$EXA_API_KEY"', "_", str(env_file)],
        text=True,
    )
    assert bash_out.splitlines() == [secret_ant, secret_oai, "exa-key-456"]

    # Never leak secret values or access token in summary or JSON.
    summary = sgs._format_human_summary(res) + json.dumps(res.to_dict())
    for secret_val in (secret_ant, secret_oai, "exa-key-456", "ya29.fake-vm-access-token"):
        assert secret_val not in summary

    # Second run with identical secrets is unchanged (idempotent).
    res2 = sgs.sync_secrets(config_path=cfg_path, env_file=env_file, environ={}, http_open=http_open)
    assert res2.status == "unchanged"
    assert res2.changed is False


def test_sync_rotation_disabled_removal_and_unmanaged_preservation(tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text(
        "ANTHROPIC_API_KEY=old-ant\nEXA_API_KEY=old-exa\nLOCAL_ONLY_KEY=keep-me\nOPENROUTER_API_KEY=drop-me\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    http_open, _ = _make_mock_http(
        secrets={
            "fri-forecaster-ANTHROPIC_API_KEY": "new-ant",
            "fri-forecaster-EXA_API_KEY": (
                400,
                {"error": {"status": "FAILED_PRECONDITION", "message": "Secret Version is in state DISABLED"}},
            ),
        }
    )

    res = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY", "EXA_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_open,
    )
    assert res.status == "synced"
    assert res.updated == ["ANTHROPIC_API_KEY"]
    assert res.disabled == ["EXA_API_KEY"]
    assert res.removed == ["EXA_API_KEY"]
    parsed = fc_keys.parse_env(env_file)
    assert parsed == {"ANTHROPIC_API_KEY": "new-ant", "LOCAL_ONLY_KEY": "keep-me"}
    assert "OPENROUTER_API_KEY" not in parsed

    # Replace mode drops unmanaged local keys too.
    res_replace = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        replace=True,
        env_file=env_file,
        environ={},
        http_open=http_open,
    )
    assert res_replace.status == "synced"
    assert fc_keys.parse_env(env_file) == {"ANTHROPIC_API_KEY": "new-ant"}


def test_best_effort_fallback_keeps_existing_local_env_intact(tmp_path):
    env_file = tmp_path / "env"
    original = "ANTHROPIC_API_KEY=sk-local-backup\n"
    env_file.write_text(original, encoding="utf-8")
    env_file.chmod(0o600)

    http_open, _ = _make_mock_http(metadata_down=True)

    # Strict mode fails without touching env file.
    strict = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        best_effort=False,
        environ={},
        http_open=http_open,
    )
    assert strict.status == "error"
    assert env_file.read_text(encoding="utf-8") == original

    # Best-effort mode returns fallback (exit 0) and preserves local file.
    fallback = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        best_effort=True,
        environ={},
        http_open=http_open,
    )
    assert fallback.status == "fallback"
    assert env_file.read_text(encoding="utf-8") == original

    # Best-effort with NO existing local env file still reports error.
    missing_env = tmp_path / "missing-env"
    no_fallback = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=missing_env,
        best_effort=True,
        environ={},
        http_open=http_open,
    )
    assert no_fallback.status == "error"


def test_scope_error_api_disabled_and_zero_secrets_guards(tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text("ANTHROPIC_API_KEY=keep-me\n", encoding="utf-8")
    env_file.chmod(0o600)

    # 1. Insufficient VM OAuth scope
    http_scope, _ = _make_mock_http(
        secrets={
            "fri-forecaster-ANTHROPIC_API_KEY": (
                403,
                {
                    "error": {
                        "status": "PERMISSION_DENIED",
                        "message": "Request had insufficient authentication scopes.",
                        "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}],
                    }
                },
            )
        }
    )
    r_scope = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_scope,
    )
    assert r_scope.status == "error"
    assert "cloud-platform" in (r_scope.reason or "")
    assert env_file.read_text(encoding="utf-8") == "ANTHROPIC_API_KEY=keep-me\n"

    # 2. Secret Manager API disabled
    http_api, _ = _make_mock_http(
        secrets={
            "fri-forecaster-ANTHROPIC_API_KEY": (
                403,
                {
                    "error": {
                        "status": "PERMISSION_DENIED",
                        "message": "Secret Manager API has not been used in project demo-proj",
                        "details": [{"reason": "SERVICE_DISABLED"}],
                    }
                },
            )
        }
    )
    r_api = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_api,
    )
    assert r_api.status == "error"
    assert "secretmanager.googleapis.com" in (r_api.reason or "")

    # 3. Zero secrets fetched refuses to wipe existing file
    http_empty, _ = _make_mock_http(secrets={})
    r_empty = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_empty,
    )
    assert r_empty.status == "error"
    assert "refusing to overwrite" in (r_empty.reason or "")
    assert env_file.read_text(encoding="utf-8") == "ANTHROPIC_API_KEY=keep-me\n"


def test_rejects_disallowed_keys_bad_values_and_symlinks(tmp_path):
    env_file = tmp_path / "env"

    # Disallowed key in config
    http_ok, _ = _make_mock_http(secrets={"fri-forecaster-OPENROUTER_API_KEY": "sk-or-bad"})
    res = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["OPENROUTER_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_ok,
    )
    assert res.status == "error"
    assert "Disallowed key" in (res.reason or "")

    # Secret value containing embedded newline or single quote is rejected without leaking value
    bad_val = "line1\nEVIL=1"
    http_nl, _ = _make_mock_http(secrets={"fri-forecaster-ANTHROPIC_API_KEY": bad_val})
    res_nl = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=env_file,
        environ={},
        http_open=http_nl,
    )
    assert res_nl.status == "error"
    assert "EVIL" not in (res_nl.reason or "")
    assert not env_file.exists()

    # Symlink target is refused
    real_target = tmp_path / "real"
    real_target.write_text("OLD=1\n", encoding="utf-8")
    link = tmp_path / "link-env"
    link.symlink_to(real_target)
    http_good, _ = _make_mock_http(secrets={"fri-forecaster-ANTHROPIC_API_KEY": "sk-ant-ok"})
    res_sym = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY"],
        env_file=link,
        environ={},
        http_open=http_good,
    )
    assert res_sym.status == "error"
    assert "symlink" in (res_sym.reason or "")
    assert real_target.read_text(encoding="utf-8") == "OLD=1\n"


def test_dry_run_and_required_keys_and_airo_config_resolution(tmp_path):
    airo_root = tmp_path / "airo-root"
    airo_cfg = tmp_path / "airo.json"
    airo_cfg.write_text(json.dumps({"root": str(airo_root), "dashboard": "airo"}), encoding="utf-8")
    resolved = sgs.resolve_env_file(airo_config=airo_cfg, environ={})
    assert resolved == airo_root.resolve() / "home/.config/fri-forecaster/env"

    http_open, _ = _make_mock_http(secrets={"fri-forecaster-ANTHROPIC_API_KEY": "sk-ant-ok"})
    dry = sgs.sync_secrets(
        config_path=None,
        airo_config=airo_cfg,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        dry_run=True,
        environ={},
        http_open=http_open,
    )
    assert dry.status == "dry_run"
    assert dry.fetched == ["ANTHROPIC_API_KEY"]
    assert dry.missing == ["OPENAI_API_KEY"]
    assert not resolved.exists()

    req_fail = sgs.sync_secrets(
        config_path=None,
        airo_config=airo_cfg,
        project="demo-proj",
        keys=["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        required_keys=["OPENAI_API_KEY"],
        environ={},
        http_open=http_open,
    )
    assert req_fail.status == "error"
    assert "OPENAI_API_KEY" in (req_fail.reason or "")
    assert not resolved.exists()


def test_production_cli_sync_secrets_unconfigured_noop(tmp_path):
    airo_root = tmp_path / "airo"
    airo_cfg = tmp_path / "airo.json"
    airo_cfg.write_text(
        json.dumps({
            "dashboard": "airo",
            "root": str(airo_root),
            "socket": str(tmp_path / "airo.sock"),
            "repository": "https://example.invalid/repo.git",
            "github_repository": "org/repo",
            "path": "/usr/bin:/bin",
        }),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(OPS / "production.py"),
            "--config",
            str(airo_cfg),
            "sync-secrets",
            "--secrets-config",
            str(tmp_path / "absent.json"),
            "--best-effort",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "skipped (not_configured)" in proc.stdout


def test_systemd_templates_and_docs():
    sync_svc = (OPS / "examples/fri-secrets-sync.service").read_text(encoding="utf-8")
    sync_timer = (OPS / "examples/fri-secrets-sync.timer").read_text(encoding="utf-8")
    sync_cfg = json.loads((OPS / "examples/secrets-sync.json.example").read_text(encoding="utf-8"))
    dash_worker = (OPS / "examples/fri-dashboard-worker@.service").read_text(encoding="utf-8")
    fc_worker = (OPS / "examples/fri-forecast-worker.service").read_text(encoding="utf-8")

    assert "UMask=0077" in sync_svc
    assert "dashboardctl airo sync-secrets --best-effort" in sync_svc
    assert "OnUnitActiveSec=15min" in sync_timer
    assert sync_cfg["prefix"] == "fri-forecaster-"
    assert "META_API_KEY" in sync_cfg["keys"]
    assert "ExecStartPre=-/usr/local/bin/dashboardctl airo sync-secrets --best-effort" in dash_worker
    assert "ExecStartPre=-/usr/bin/python3" in fc_worker and "--best-effort" in fc_worker
    assert (OPS / "GCP_SECRETS.md").is_file()


GCLOUD_STUB = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

state_file = Path(os.environ["GCLOUD_STATE"])
log_file = Path(os.environ["GCLOUD_LOG"])
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")

state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"secrets": {}, "iam": []}

if args[:3] == ["config", "get-value", "account"]:
    print("operator@example.org")
    sys.exit(0)

if args[:3] == ["compute", "instances", "describe"]:
    fmt = next((a for a in args if a.startswith("--format=")), "")
    if "email" in fmt:
        print("123456-compute@developer.gserviceaccount.com")
    elif "scopes" in fmt:
        print(os.environ.get("GCLOUD_VM_SCOPES", "https://www.googleapis.com/auth/cloud-platform"))
    sys.exit(0)

if args[:2] == ["services", "enable"]:
    sys.exit(0)

if args[:2] == ["secrets", "describe"]:
    name = args[2]
    sys.exit(0 if name in state["secrets"] else 1)

if args[:2] == ["secrets", "create"]:
    name = args[2]
    state["secrets"].setdefault(name, [])
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:3] == ["secrets", "versions", "access"]:
    idx = args.index("--secret")
    name = args[idx + 1]
    versions = state["secrets"].get(name) or []
    if not versions:
        sys.exit(1)
    sys.stdout.write(versions[-1])
    sys.exit(0)

if args[:3] == ["secrets", "versions", "add"]:
    name = args[3]
    val = sys.stdin.read()
    state["secrets"].setdefault(name, []).append(val)
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:2] == ["secrets", "add-iam-policy-binding"]:
    state["iam"].append(args[2:])
    state_file.write_text(json.dumps(state), encoding="utf-8")
    sys.exit(0)

if args[:2] == ["compute", "ssh"]:
    assert "--tunnel-through-iap" in args, f"missing --tunnel-through-iap: {args}"
    cmd_idx = args.index("--command")
    remote_cmd = args[cmd_idx + 1]
    assert remote_cmd == "sudo python3 -", f"expected sudo python3 -, got: {remote_cmd!r}"
    stdin_script = sys.stdin.read()
    ssh_scripts_dir = Path(os.environ["GCLOUD_SSH_SCRIPTS_DIR"])
    ssh_scripts_dir.mkdir(parents=True, exist_ok=True)
    idx = len(list(ssh_scripts_dir.glob("*.py")))
    (ssh_scripts_dir / f"{idx:02d}.py").write_text(stdin_script, encoding="utf-8")
    if "remote_env" in stdin_script and "airo_root" in stdin_script:
        # Discovery call: return JSON metadata as forecast-prod would
        print(os.environ["GCLOUD_SSH_DISCOVER_JSON"])
        sys.exit(0)
    if "sys.stdout.buffer.write(p.read_bytes())" in stdin_script:
        # Pull call: emit remote env file bytes
        sys.stdout.write(Path(os.environ["GCLOUD_SSH_REMOTE_ENV"]).read_text(encoding="utf-8"))
        sys.exit(0)
    if "REMOTE_HELPER" in stdin_script and "REMOTE_SYNC_CFG" in stdin_script:
        # Apply + verify call: verify script syntax & expected markers without needing root
        compile(stdin_script, "<remote-apply>", "exec")
        assert '"sudo", "-u", SVC_USER' in stdin_script
        assert '"env", f"FORECASTER_ENV_FILE={REMOTE_ENV_FILE}"' in stdin_script
        print("stubbed remote apply + verify OK")
        sys.exit(0)
    sys.stderr.write(f"unexpected ssh script:\n{stdin_script[:300]}\n")
    sys.exit(3)

sys.stderr.write(f"unexpected gcloud call: {args}\n")
sys.exit(2)
"""


def test_bootstrap_script_dry_run_idempotency_and_zero_secret_leakage(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud_bin = bin_dir / "gcloud"
    gcloud_bin.write_text(GCLOUD_STUB, encoding="utf-8")
    gcloud_bin.chmod(0o755)

    state_file = tmp_path / "gcloud-state.json"
    log_file = tmp_path / "gcloud.log"
    src_env = tmp_path / "local.env"
    secret_ant = "sk-ant-top-secret-never-echo-999"
    secret_exa = "exa-top-secret-never-echo-888"
    src_env.write_text(
        f"ANTHROPIC_API_KEY={secret_ant}\nEXA_API_KEY={secret_exa}\nOPENROUTER_API_KEY=sk-or-forbidden\n",
        encoding="utf-8",
    )
    src_env.chmod(0o600)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GCLOUD_STATE": str(state_file),
        "GCLOUD_LOG": str(log_file),
    }

    # 1. Dry run makes zero mutating calls and never echoes secret values.
    dry = subprocess.run(
        [
            str(OPS / "bootstrap_gcp_secrets.sh"),
            "--project",
            "demo-project-123",
            "--zone",
            "us-central1-a",
            "--source-env-file",
            str(src_env),
            "--extra-keys",
            "META_API_KEY",
            "--skip-remote-verify",
            "--dry-run",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert dry.returncode == 0, dry.stderr
    assert "Dry run complete" in dry.stdout
    assert "ANTHROPIC_API_KEY, EXA_API_KEY" in dry.stdout
    assert "OPENROUTER_API_KEY" in dry.stderr
    assert secret_ant not in dry.stdout + dry.stderr
    assert secret_exa not in dry.stdout + dry.stderr
    assert not state_file.exists()

    # 2. Live run uploads secrets via stdin, grants minimal per-secret IAM, never leaks values.
    log_file.write_text("", encoding="utf-8")
    run1 = subprocess.run(
        [
            str(OPS / "bootstrap_gcp_secrets.sh"),
            "--project",
            "demo-project-123",
            "--zone",
            "us-central1-a",
            "--source-env-file",
            str(src_env),
            "--extra-keys",
            "META_API_KEY",
            "--skip-remote-verify",
            "--yes",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run1.returncode == 0, run1.stderr + run1.stdout
    assert secret_ant not in run1.stdout + run1.stderr
    assert secret_exa not in run1.stdout + run1.stderr
    assert secret_ant not in log_file.read_text(encoding="utf-8")
    assert secret_exa not in log_file.read_text(encoding="utf-8")

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["secrets"] == {
        "fri-forecaster-ANTHROPIC_API_KEY": [secret_ant],
        "fri-forecaster-EXA_API_KEY": [secret_exa],
    }
    # Minimal per-secret secretAccessor role only.
    assert len(state["iam"]) == 2
    for binding in state["iam"]:
        assert "roles/secretmanager.secretAccessor" in binding
        assert "serviceAccount:123456-compute@developer.gserviceaccount.com" in binding

    # 3. Second run is idempotent: does not add duplicate secret versions!
    run2 = subprocess.run(
        [
            str(OPS / "bootstrap_gcp_secrets.sh"),
            "--project",
            "demo-project-123",
            "--zone",
            "us-central1-a",
            "--source-env-file",
            str(src_env),
            "--skip-remote-verify",
            "--yes",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run2.returncode == 0, run2.stderr + run2.stdout
    assert "version unchanged" in run2.stdout
    state_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_after["secrets"] == state["secrets"]


def test_bootstrap_script_warns_on_missing_cloud_platform_scope(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud_bin = bin_dir / "gcloud"
    gcloud_bin.write_text(GCLOUD_STUB, encoding="utf-8")
    gcloud_bin.chmod(0o755)

    src_env = tmp_path / "local.env"
    src_env.write_text("ANTHROPIC_API_KEY=sk-ant-123\n", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GCLOUD_STATE": str(tmp_path / "state.json"),
        "GCLOUD_LOG": str(tmp_path / "gcloud.log"),
        "GCLOUD_VM_SCOPES": "https://www.googleapis.com/auth/devstorage.read_only",
    }
    res = subprocess.run(
        [
            str(OPS / "bootstrap_gcp_secrets.sh"),
            "--project",
            "demo-project-123",
            "--zone",
            "us-central1-a",
            "--source-env-file",
            str(src_env),
            "--skip-remote-verify",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0
    assert "cloud-platform" in res.stderr
    assert "set-service-account" in res.stderr


def test_cli_end_to_end_over_real_local_http_server(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    secret_val = "sk-live-http-secret-xyz"
    token_val = "ya29.live-http-token-abc"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/computeMetadata/v1/instance/service-accounts/default/token":
                if self.headers.get("Metadata-Flavor") != "Google":
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.dumps({"access_token": token_val}).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/v1/projects/demo-proj/secrets/fri-forecaster-ANTHROPIC_API_KEY/versions/latest:access":
                if self.headers.get("Authorization") != f"Bearer {token_val}":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"payload": {"data": base64.b64encode(secret_val.encode("utf-8")).decode("ascii")}}).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":{"status":"NOT_FOUND","message":"missing"}}')

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env_file = tmp_path / "env"
        proc = subprocess.run(
            [
                sys.executable,
                str(OPS / "sync_gcp_secrets.py"),
                "--config",
                str(tmp_path / "no-cfg.json"),
                "--project",
                "demo-proj",
                "--keys",
                "ANTHROPIC_API_KEY,META_API_KEY",
                "--env-file",
                str(env_file),
                "--metadata-url",
                f"http://127.0.0.1:{port}",
                "--api-base",
                f"http://127.0.0.1:{port}/v1",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert proc.returncode == 0, proc.stderr
    assert secret_val not in proc.stdout + proc.stderr
    assert token_val not in proc.stdout + proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["status"] == "synced"
    assert summary["fetched"] == ["ANTHROPIC_API_KEY"]
    assert summary["missing"] == ["META_API_KEY"]
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert fc_keys.parse_env(env_file) == {"ANTHROPIC_API_KEY": secret_val}


def test_production_cli_sync_secrets_rejects_non_airo_dashboard(tmp_path):
    eeai_cfg = tmp_path / "eeai.json"
    eeai_cfg.write_text(
        json.dumps({
            "dashboard": "eeai",
            "root": str(tmp_path / "eeai"),
            "socket": str(tmp_path / "eeai.sock"),
            "repository": "https://example.invalid/repo.git",
            "github_repository": "org/repo",
            "path": "/usr/bin:/bin",
        }),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(OPS / "production.py"), "--config", str(eeai_cfg), "sync-secrets"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "AIRO runtime" in proc.stderr


def test_bootstrap_script_full_remote_ssh_uses_sudo_and_auto_detects_owner(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud_bin = bin_dir / "gcloud"
    gcloud_bin.write_text(GCLOUD_STUB, encoding="utf-8")
    gcloud_bin.chmod(0o755)

    state_file = tmp_path / "gcloud-state.json"
    log_file = tmp_path / "gcloud.log"
    ssh_scripts_dir = tmp_path / "ssh-scripts"
    remote_env = tmp_path / "remote.env"
    secret_ant = "sk-ant-remote-pull-secret-777"
    secret_oai = "sk-proj-remote-pull-secret-666"
    remote_env.write_text(
        f"ANTHROPIC_API_KEY={secret_ant}\nOPENAI_API_KEY={secret_oai}\n",
        encoding="utf-8",
    )
    remote_env.chmod(0o600)

    discover_json = json.dumps({
        "airo_root": "/srv/forecast/airo",
        "env_file": "/srv/forecast/airo/home/.config/fri-forecaster/env",
        "user": "fri_svc",
        "group": "fri_grp",
    })

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GCLOUD_STATE": str(state_file),
        "GCLOUD_LOG": str(log_file),
        "GCLOUD_SSH_SCRIPTS_DIR": str(ssh_scripts_dir),
        "GCLOUD_SSH_DISCOVER_JSON": discover_json,
        "GCLOUD_SSH_REMOTE_ENV": str(remote_env),
    }

    res = subprocess.run(
        [
            str(OPS / "bootstrap_gcp_secrets.sh"),
            "--project",
            "demo-project-123",
            "--zone",
            "us-west1-b",
            "--extra-keys",
            "META_API_KEY",
            "--install-systemd",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    # Zero secret leakage anywhere in stdout, stderr, gcloud log, or SSH scripts!
    assert secret_ant not in res.stdout + res.stderr
    assert secret_oai not in res.stdout + res.stderr
    assert secret_ant not in log_file.read_text(encoding="utf-8")
    assert secret_oai not in log_file.read_text(encoding="utf-8")

    # Verify auto-detected service user/group and all 3 SSH scripts (discover, pull, apply+verify)
    assert "owner: fri_svc:fri_grp" in res.stdout
    scripts = sorted(ssh_scripts_dir.glob("*.py"))
    assert len(scripts) == 3
    for script_file in scripts:
        text = script_file.read_text(encoding="utf-8")
        assert secret_ant not in text
        assert secret_oai not in text

    apply_script = scripts[2].read_text(encoding="utf-8")
    assert "SVC_USER = 'fri_svc'" in apply_script
    assert "SVC_GROUP = 'fri_grp'" in apply_script
    assert "INSTALL_SYSTEMD = True" in apply_script
    assert "REMOTE_HELPER = Path('/usr/local/lib/fri-dashboards/sync_gcp_secrets.py')" in apply_script

    # Decode embedded secrets-sync.json from apply script and confirm env_file + extra META_API_KEY
    cfg_b64_line = next(line for line in apply_script.splitlines() if line.startswith("CFG_BYTES = base64.b64decode("))
    cfg_b64 = cfg_b64_line.split("'", 2)[1]
    embedded_cfg = json.loads(base64.b64decode(cfg_b64).decode("utf-8"))
    assert embedded_cfg["env_file"] == "/srv/forecast/airo/home/.config/fri-forecaster/env"
    assert embedded_cfg["keys"] == ["ANTHROPIC_API_KEY", "META_API_KEY", "OPENAI_API_KEY"]

    # Decode embedded systemd service unit and confirm dynamic User=/Group= and standalone helper path
    svc_b64_line = next(line for line in apply_script.splitlines() if line.startswith("SERVICE_BYTES = base64.b64decode("))
    svc_b64 = svc_b64_line.split("'", 2)[1]
    embedded_svc = base64.b64decode(svc_b64).decode("utf-8")
    assert "User=fri_svc" in embedded_svc
    assert "Group=fri_grp" in embedded_svc
    assert "/usr/local/lib/fri-dashboards/sync_gcp_secrets.py --config /etc/fri-dashboards/secrets-sync.json --best-effort" in embedded_svc

    # Verify uploaded secrets and IAM bindings
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["secrets"] == {
        "fri-forecaster-ANTHROPIC_API_KEY": [secret_ant],
        "fri-forecaster-OPENAI_API_KEY": [secret_oai],
    }
    assert len(state["iam"]) == 2


def test_unreadable_airo_config_and_write_oserror_handled_cleanly(tmp_path):
    # 1. Unreadable airo.json while Secret Manager is unconfigured -> still graceful skipped no-op.
    bad_airo = tmp_path / "airo.json"
    bad_airo.write_text("{not valid json", encoding="utf-8")
    res_skip = sgs.sync_secrets(
        config_path=tmp_path / "missing-secrets-sync.json",
        airo_config=bad_airo,
        environ={},
    )
    assert res_skip.status == "skipped"
    assert res_skip.reason == "not_configured"

    # 2. Unreadable/invalid airo.json ignored when secrets-sync.json explicitly sets env_file.
    env_file = tmp_path / "explicit.env"
    cfg = tmp_path / "secrets-sync.json"
    cfg.write_text(
        json.dumps({
            "enabled": True,
            "project": "demo-proj",
            "env_file": str(env_file),
            "keys": ["ANTHROPIC_API_KEY"],
        }),
        encoding="utf-8",
    )
    http_open, _ = _make_mock_http(secrets={"fri-forecaster-ANTHROPIC_API_KEY": "sk-ant-ok"})
    res_ok = sgs.sync_secrets(config_path=cfg, airo_config=bad_airo, environ={}, http_open=http_open)
    assert res_ok.status == "synced"
    assert fc_keys.parse_env(env_file) == {"ANTHROPIC_API_KEY": "sk-ant-ok"}

    # 3. Unwritable env directory returns clean SyncResult error (no unhandled OSError traceback).
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir(mode=0o500)
    try:
        ro_env = ro_dir / "env"
        res_err = sgs.sync_secrets(
            config_path=None,
            project="demo-proj",
            keys=["ANTHROPIC_API_KEY"],
            env_file=ro_env,
            environ={},
            http_open=http_open,
        )
        assert res_err.status == "error"
        assert "Failed to write env file" in (res_err.reason or "")
    finally:
        ro_dir.chmod(0o700)


def test_perplexity_api_key_in_default_keys_and_syncs(tmp_path):
    assert "PERPLEXITY_API_KEY" in sgs.DEFAULT_KEYS
    assert "PERPLEXITY_API_KEY" in fc_keys.KEYS
    env_file = tmp_path / "env"
    http_open, _ = _make_mock_http(
        secrets={
            "fri-forecaster-PERPLEXITY_API_KEY": "pplx-sync-test",
            "fri-forecaster-EXA_API_KEY": "exa-sync-test",
        }
    )
    res = sgs.sync_secrets(
        config_path=None,
        project="demo-proj",
        env_file=env_file,
        environ={},
        http_open=http_open,
    )
    assert res.status == "synced"
    assert "PERPLEXITY_API_KEY" in res.fetched
    assert "EXA_API_KEY" in res.fetched
    parsed = fc_keys.parse_env(env_file)
    assert parsed["PERPLEXITY_API_KEY"] == "pplx-sync-test"
    assert parsed["EXA_API_KEY"] == "exa-sync-test"



