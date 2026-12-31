"""`fri-forecastd`: local-only HTTP job-submission daemon behind Cloudflare Tunnel + Access.

Security & operational invariants:
- Binds strictly to 127.0.0.1:8787 by default; refuses non-loopback binds unless
  explicitly overridden for dev/test.
- Cryptographically verifies `Cf-Access-Jwt-Assertion` (RS256 against Cloudflare
  Access JWKS with iss/aud/exp/nbf validation) and authorizes against
  `/etc/fri-forecaster/callers.json`.
- Fast synchronous endpoints only (<100 ms; POST /v1/jobs returns 202 Accepted).
- Owner-scoped access on all per-job endpoints (404 when owned by another caller).
- Strict artifact allowlist & path traversal protection.
- Never returns or logs API key secret values.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

from fri_forecaster import harness, panel as base_panel, panel_refresh, quorum_browser as quorum_mod, workspace as ws_mod

from .approval import (
    render_already_decided_page,
    render_approved_page,
    render_canceled_page,
    render_error_page,
    render_expired_page,
    render_pending_approval_page,
)
from .auth import AccessJWTVerifier, AuthError, AuthenticatedCaller, CallerRegistry, extract_jwt_from_headers
from .mcp import handle_mcp_request
from .oauth import MCPOAuthConfig, MCPOAuthService, OAuthResponse, _extract_cookie
from .panel_resolver import (
    MissingKeyError,
    PANEL_K,
    notify_missing_keys,
    resolve_explicit_models,
    resolve_rule_b_panel,
)
from .schema import ALLOWED_MODES, SpecValidationError, estimate_job_cost, validate_job_spec, write_json_atomic
from .store import APPROVAL_TTL_SEC, BudgetExceededError, JobStore, PENDING_APPROVAL_STATUS, TERMINAL_STATUSES, utc_month

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_JOBS_DIR = Path("/srv/forecasts/jobs")
DEFAULT_CALLERS_PATH = Path("/etc/fri-forecaster/callers.json")
DEFAULT_AIRO_CONFIG = Path("/etc/fri-dashboards/airo.json")
MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB

ALLOWED_ARTIFACTS = {
    "result.csv": "text/csv; charset=utf-8",
    "evidence.json": "application/json; charset=utf-8",
    "events.jsonl": "application/x-ndjson; charset=utf-8",
    "bundle.zip": "application/zip",
    "workspace.tar.gz": "application/gzip",
}

_JOB_ID_RE = re.compile(r"^job_[0-9TZ]+_[0-9a-f]{6,32}$")
_APPROVAL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_APPROVE_PATH_TOKEN_RE = re.compile(r"(/approve/)([^/\s?#\"']+)")


def _redact_approval_tokens(text: str) -> str:
    """Redact the secret token segment of any `/approve/<token>` path before logging."""
    return _APPROVE_PATH_TOKEN_RE.sub(r"\1<redacted>", text)
_SAFE_HOST_RE = re.compile(r"^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?$")
_SAFE_ARTIFACT_NAME_RE = re.compile(r"^[a-z0-9_.-]+$")
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_ALLOWED_CORS_EXACT_ORIGINS = frozenset({"https://claude.ai", "https://claude.com"})
_LOOPBACK_ORIGIN_RE = re.compile(r"^http://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$")
_MCP_PLANE_EXACT_PATHS = frozenset({
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
    "/oauth/register",
    "/oauth/authorize",
    "/oauth/callback",
    "/oauth/consent",
    "/oauth/token",
    "/mcp",
})


def _is_mcp_plane_path(path: str) -> bool:
    return path in _MCP_PLANE_EXACT_PATHS or path.startswith("/dl/")


def _allowed_cors_origin(origin: str | None) -> str | None:
    if not origin or not isinstance(origin, str):
        return None
    o = origin.strip()
    if o in _ALLOWED_CORS_EXACT_ORIGINS or _LOOPBACK_ORIGIN_RE.fullmatch(o):
        return o
    return None


def is_loopback_host(host: str) -> bool:
    h = (host or "").strip()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def resolve_airo_paths(airo_config_path: str | Path | None) -> tuple[Path | None, Path | None]:
    """Derive (env_file, eci_dir) from `/etc/fri-dashboards/airo.json` when present."""
    if not airo_config_path:
        return None, None
    p = Path(airo_config_path)
    if not p.is_file():
        return None, None
    cfg = json.loads(p.read_text(encoding="utf-8"))
    root = Path(cfg["root"]).expanduser().resolve()
    env_file = root / "home" / ".config" / "fri-forecaster" / "env"
    eci_dir = root / "state" / "data"
    return env_file, eci_dir


def resolve_airo_alerts_file(airo_config_path: str | Path | None) -> Path | None:
    """Derive `<airo_root>/home/.config/fri-forecaster/alerts.json` from `airo.json` when present."""
    if not airo_config_path:
        return None
    p = Path(airo_config_path)
    if not p.is_file():
        return None
    cfg = json.loads(p.read_text(encoding="utf-8"))
    root = Path(cfg["root"]).expanduser().resolve()
    return root / "home" / ".config" / "fri-forecaster" / "alerts.json"


def resolve_airo_panel_lock(airo_config_path: str | Path | None) -> Path | None:
    """Derive `<airo_root>/state/panel.lock` from `airo.json` when present."""
    if not airo_config_path:
        return None
    p = Path(airo_config_path)
    if not p.is_file():
        return None
    cfg = json.loads(p.read_text(encoding="utf-8"))
    root = Path(cfg["root"]).expanduser().resolve()
    return root / "state" / "panel.lock"


class ForecastApp:
    """Application state & endpoint logic for `fri-forecastd`."""

    def __init__(
        self,
        *,
        store: JobStore,
        jobs_dir: str | Path,
        callers: CallerRegistry,
        verifier: AccessJWTVerifier,
        approval_verifier: AccessJWTVerifier | None = None,
        eci_dir: str | Path | None = None,
        env_file: str | Path | None = None,
        env_override: dict[str, str] | None = None,
        airo_config: str | Path | None = None,
        panel_lock_path: str | Path | None = None,
        panel_refresh_enabled: bool = False,
        panel_freshness_ttl_sec: float | None = None,
        panel_freshness_fn=None,
        panel_autoreg_fn=None,
        alert_deployment: str | None = "forecast-service",
        signal_pgid_fn=None,
        mcp_oauth: MCPOAuthService | None = None,
        public_url: str | None = None,
        approval_ttl_sec: int = APPROVAL_TTL_SEC,
        now_fn=None,
    ):
        self.store = store
        self.jobs_dir = Path(jobs_dir).expanduser().resolve()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.callers = callers
        self.verifier = verifier
        self.approval_verifier = approval_verifier
        self.eci_dir = Path(eci_dir).expanduser().resolve() if eci_dir else None
        self.env_file = Path(env_file).expanduser().resolve() if env_file else None
        self.env_override = env_override
        self.airo_config = Path(airo_config).expanduser().resolve() if airo_config else None
        self.panel_lock_path = Path(panel_lock_path).expanduser().resolve() if panel_lock_path else None
        self.panel_refresh_enabled = bool(panel_refresh_enabled or panel_freshness_fn is not None)
        self.panel_freshness_ttl_sec = (
            max(0.0, float(panel_freshness_ttl_sec))
            if panel_freshness_ttl_sec is not None
            else None
        )
        self._panel_freshness_fn = panel_freshness_fn
        self._panel_autoreg_fn = panel_autoreg_fn
        self.alert_deployment = alert_deployment
        self._signal_pgid = signal_pgid_fn or self._default_signal_pgid
        self.mcp_oauth = mcp_oauth
        self.public_url = (public_url or "").strip().rstrip("/") or None
        self.approval_ttl_sec = max(60, int(approval_ttl_sec))
        self._now_fn = now_fn

    def _now(self) -> float:
        if self._now_fn is not None:
            return float(self._now_fn())
        return time.time()

    def approval_base_url(self) -> str | None:
        """Resolve the trusted Cloudflare-Access-protected base URL for browser spend approval links.

        Never derives approval URLs from the untrusted HTTP `Host` header: uses explicit
        `public_url` from server config, or (when Remote MCP is configured on `mcp.<domain>`)
        derives `forecast.<domain>` from trusted server-side `MCP_PUBLIC_URL`.
        """
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
            return None
        if self.mcp_oauth is not None:
            parsed = urlsplit(self.mcp_oauth.config.normalized_public_url)
            hostname = (parsed.hostname or "").lower()
            if hostname.startswith("mcp.") and len(hostname) > 4:
                derived_host = "forecast." + hostname[4:]
                netloc = f"{derived_host}:{parsed.port}" if parsed.port else derived_host
                scheme = parsed.scheme or "https"
                return f"{scheme}://{netloc}"
        return None

    def build_approve_url(self, token: str | None) -> str | None:
        if not token:
            return None
        base = self.approval_base_url()
        if not base:
            return None
        return f"{base}/approve/{token}"

    @staticmethod
    def _approval_cookie_name(is_https: bool) -> str:
        return "__Host-fri_approve_csrf" if is_https else "fri_approve_csrf"

    @staticmethod
    def _clear_approval_cookie(is_https: bool) -> str:
        name = ForecastApp._approval_cookie_name(is_https)
        cookie = f"{name}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
        if is_https:
            cookie += "; Secure"
        return cookie

    def _origin_matches_request(self, headers, *, request_host: str | None, is_https: bool) -> bool:
        origin = headers.get("Origin") if hasattr(headers, "get") else None
        if not origin or not isinstance(origin, str) or not origin.strip():
            return True
        parsed = urlsplit(origin.strip())
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.netloc:
            return False

        def _norm_netloc(netloc: str, sch: str) -> str:
            nl = netloc.strip().lower()
            if sch == "https" and nl.endswith(":443"):
                return nl[:-4]
            if sch == "http" and nl.endswith(":80"):
                return nl[:-3]
            return nl

        orig_pair = (scheme, _norm_netloc(parsed.netloc, scheme))
        allowed: set[tuple[str, str]] = set()
        base = self.approval_base_url()
        if base:
            pub = urlsplit(base)
            pub_scheme = (pub.scheme or "https").lower()
            if pub.netloc:
                allowed.add((pub_scheme, _norm_netloc(pub.netloc, pub_scheme)))
        elif request_host and _SAFE_HOST_RE.fullmatch(request_host.strip()):
            expected_scheme = "https" if is_https else "http"
            allowed.add((expected_scheme, _norm_netloc(request_host, expected_scheme)))
        return orig_pair in allowed

    @staticmethod
    def _default_signal_pgid(pgid: int) -> bool:
        if not pgid or pgid <= 0:
            return False
        if pgid == os.getpgrp():
            return False
        try:
            os.killpg(pgid, signal.SIGTERM)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return False

    def authenticate(self, headers) -> AuthenticatedCaller:
        token = extract_jwt_from_headers(headers)
        if not token:
            raise AuthError(401, "missing_token", "Authentication required (missing Cf-Access-Jwt-Assertion).")
        payload = self.verifier.verify(token)
        return self.callers.authorize_payload(payload)

    def authenticate_approval(self, headers) -> AuthenticatedCaller:
        """Authenticate a browser `/approve/*` request using `approval_verifier` if configured, else `verifier`."""
        token = extract_jwt_from_headers(headers)
        if not token:
            raise AuthError(401, "missing_token", "Authentication required (missing Cf-Access-Jwt-Assertion).")
        active_verifier = self.approval_verifier or self.verifier
        payload = active_verifier.verify(token)
        return self.callers.authorize_payload(payload)

    def _run_isolated_autoreg(self, *, k: int = PANEL_K, snapshot_dir=None, path=None, rule=None, timeout: float = 300.0):
        """Run `fri_forecaster.autoreg` in an isolated subprocess when a brand-new keyed model appears.

        Keeps `fri-forecastd`'s own `os.environ` strictly free of API keys, keeps
        HOME and probe scratch files inside PrivateTmp (`tempfile.TemporaryDirectory`)
        so `ProtectSystem=strict` remains intact, and terminates the child process
        group cleanly on timeout so a hung probe cannot orphan processes.
        """
        from .worker import build_isolated_env

        target_dir = Path(snapshot_dir) if snapshot_dir else self.eci_dir
        if target_dir is None:
            return [], []
        env = dict(
            build_isolated_env(
                airo_config=self.airo_config,
                env_file=self.env_file,
                eci_dir=target_dir,
            )
        )
        eff_rule = rule or base_panel.DEFAULT_RULE
        with tempfile.TemporaryDirectory(prefix="fri-autoreg-") as tmp:
            tmp_path = Path(tmp)
            tmp_home = tmp_path / "home"
            tmp_home.mkdir()
            env["HOME"] = str(tmp_home)
            env["TMPDIR"] = str(tmp_path)
            env["FORECASTER_PROBE_DIR"] = str(tmp_path / "probe")
            env["PI_CODING_AGENT_DIR"] = str(tmp_path / "agent")
            env["FORECASTER_PI_CWD"] = str(tmp_path / "w")
            env["REDLINES_PI_CWD"] = str(tmp_path / "w")
            if path is not None:
                env["FORECASTER_AUTO_MODELS"] = str(path)
            cmd = [
                sys.executable,
                "-m",
                "fri_forecaster.autoreg",
                "--dir",
                str(target_dir),
                "--k",
                str(int(k)),
                "--rule",
                str(eff_rule),
            ]
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.communicate()
                raise RuntimeError(f"isolated autoreg timed out after {timeout:g}s")
            if proc.returncode != 0:
                detail = (stderr or stdout or f"exit {proc.returncode}").strip()
                raise RuntimeError(f"isolated autoreg exited {proc.returncode}: {detail[:300]}")
        return [], []

    def _resolve_panel(self, *, k: int = PANEL_K, require_all_keys: bool = True, research_backend: str = "exa",
                       send_alert: bool = False, ensemble: dict | None = None,
                       refresh: bool = False, thinking: str | None = None) -> dict:
        if ensemble and ensemble.get("rule") == "explicit":
            resolved = resolve_explicit_models(
                list(ensemble.get("models") or []),
                snapshot_dir=self.eci_dir,
                env=self.env_override,
                env_file=self.env_file,
                require_all_keys=require_all_keys,
                research_backend=research_backend,
            )
            if thinking is not None:
                for row in resolved["members"] + resolved["roster"]:
                    row["reasoning"] = thinking
            return resolved
        should_refresh = bool(refresh and self.panel_refresh_enabled)
        autoreg_hook = self._panel_autoreg_fn
        if autoreg_hook is None and should_refresh and self.env_override is None and (self.env_file or self.airo_config):
            autoreg_hook = self._run_isolated_autoreg
        return resolve_rule_b_panel(
            snapshot_dir=self.eci_dir,
            k=k,
            env=self.env_override,
            env_file=self.env_file,
            require_all_keys=require_all_keys,
            research_backend=research_backend,
            alert_deployment=self.alert_deployment if send_alert else None,
            ensure_fresh=should_refresh,
            freshness_ttl_sec=self.panel_freshness_ttl_sec,
            lock_path=self.panel_lock_path,
            fail_open=True,
            freshness_fn=self._panel_freshness_fn,
            autoreg_fn=autoreg_hook,
        )

    def _available_artifacts(self, job_id: str) -> list[str]:
        job_dir = self.jobs_dir / job_id
        if not job_dir.is_dir():
            return []
        found = []
        for name in sorted(ALLOWED_ARTIFACTS):
            p = job_dir / name
            if p.is_file() and not p.is_symlink():
                found.append(name)
        return found

    def _format_job_summary(self, job: dict) -> dict:
        return {
            "job_id": job["job_id"],
            "caller_id": job["caller_id"],
            "caller_name": job["caller_name"],
            "project": job["project"],
            "title": job["title"],
            "mode": job["mode"],
            "status": job["status"],
            "estimated_cost_usd": job["estimated_cost_usd"],
            "total_cost_usd": job["actual_cost_usd"],
            "created_at": job["created_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "cancel_requested": job["cancel_requested"],
            "retry_count": job["retry_count"],
            "max_retries": job["max_retries"],
            "error": job["error"],
        }

    def _format_job_detail(self, job: dict) -> dict:
        out = self._format_job_summary(job)
        if "model_read_error" in job:
            out["model_read_error"] = job["model_read_error"]
        out["queue_position"] = self.store.queue_position(job["job_id"]) if job["status"] == "queued" else None
        out["idempotency_key"] = job["idempotency_key"]
        out["archived_uri"] = job["archived_uri"]
        if job.get("approval_expires_at"):
            out["approval_expires_at"] = job["approval_expires_at"]
        if job["status"] == PENDING_APPROVAL_STATUS:
            out["requires_approval"] = True
        panel_info = job.get("panel") or {}
        out["resolved_panel"] = {
            "rule": panel_info.get("rule"),
            "set": panel_info.get("set"),
            "half_life": panel_info.get("half_life"),
            "snapshot": panel_info.get("snapshot"),
            "members": [
                {
                    "key": m.get("key"),
                    "label": m.get("label"),
                    "epoch_name": m.get("epoch_name"),
                    "lab": m.get("lab"),
                    "eci": m.get("eci"),
                    "weight": m.get("weight"),
                }
                for m in panel_info.get("members") or []
            ],
        }
        out["models"] = [
            {
                "model_key": m["model_key"],
                "epoch_name": m["epoch_name"],
                "lab": m["lab"],
                "pi_model": m["pi_model"],
                "eci": m["eci"],
                "weight": m["weight"],
                "status": m["status"],
                "attempts": m["attempts"],
                "elapsed_sec": m["elapsed_sec"],
                "cost_usd": m["cost_usd"],
                "research_cost_usd": m["research_cost_usd"],
                "input_tokens": m["input_tokens"],
                "output_tokens": m["output_tokens"],
                "error": m["error"],
            }
            for m in job.get("models") or []
        ]
        out["artifacts"] = self._available_artifacts(job["job_id"])
        return out

    @staticmethod
    def _installed_pi_version() -> str | None:
        """Read installed @earendil-works/pi-coding-agent version fast (no subprocess lag)."""
        return harness.installed_pi_version()

    def _capabilities_payload(self) -> dict:
        # Require bwrap (mount + network namespace isolation) for the shared multi-key service;
        # never silently degrade to unshare -Urn, which lacks mount-namespace filesystem isolation.
        sandbox = ws_mod.detect_sandbox_backend("bwrap")
        pw = quorum_mod.detect_playwright()
        return {
            "modes": sorted(ALLOWED_MODES),
            "pinned_pi_version": harness.PINNED_PI_VERSION,
            "pi_version": self._installed_pi_version(),
            "workspace_sandbox": sandbox,
            "bwrap_available": bool(shutil.which("bwrap")),
            "unshare_available": bool(shutil.which("unshare")),
            "workspace_ready": sandbox == "bwrap",
            "playwright_installed": bool(pw.get("playwright_installed")),
            "chromium_installed": bool(pw.get("chromium_installed")),
            "quorum_browser_ready": bool(pw.get("quorum_browser_ready")),
        }

    def handle_health(self, caller: AuthenticatedCaller) -> tuple[int, dict]:
        try:
            check = self._resolve_panel(require_all_keys=False, research_backend="exa", send_alert=False, refresh=False)
            checked_at_raw = check.get("snapshot_checked_at")
            checked_at_iso = (
                datetime.fromtimestamp(float(checked_at_raw), timezone.utc).isoformat(timespec="seconds")
                if isinstance(checked_at_raw, (int, float)) and not isinstance(checked_at_raw, bool)
                else None
            )
            panel_payload = {
                "ok": check["ok"],
                "keys_ok": check["keys_ok"],
                "rule": check["rule"],
                "set": check["set"],
                "k": check["k"],
                "half_life": check["half_life"],
                "snapshot": check["snapshot"],
                "snapshot_date": check.get("snapshot_date"),
                "snapshot_age_days": check.get("snapshot_age_days"),
                "snapshot_checked_at": checked_at_iso,
                "roster": [
                    {
                        "seat": r["seat"],
                        "model": r["model"],
                        "lab": r["lab"],
                        "eci": r["eci"],
                        "weight": r["weight"],
                        "env_var": r["env_var"],
                        "has_key": r["has_key"],
                        "runnable": r["runnable"],
                    }
                    for r in check["roster"]
                ],
                "missing_keys": check["missing_keys"],
                "skipped_gated": check.get("skipped_gated") or [],
                "warnings": check.get("warnings") or [],
            }
            key_names = check["present_key_names"]
            missing_names = sorted({m["env_var"] for m in check["missing_keys"] if m.get("env_var")})
            status_str = "ok" if check["ok"] else "degraded"
        except (FileNotFoundError, base_panel.PanelError) as exc:
            panel_payload = {"ok": False, "error": str(exc)}
            key_names = []
            missing_names = []
            status_str = "degraded"

        return 200, {
            "status": status_str,
            "service": "fri-forecastd",
            "caller": caller.name,
            "server_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "panel": panel_payload,
            "keys": {
                "present_names": key_names,
                "missing_names": missing_names,
            },
            "queue": self.store.queue_counts(),
            "capabilities": self._capabilities_payload(),
        }

    def handle_usage(self, caller: AuthenticatedCaller, query: dict[str, list[str]] | None = None) -> tuple[int, dict]:
        caller.require_scope("read_own")
        month_raw = ((query or {}).get("month") or [None])[0]
        month: str | None = None
        if month_raw is not None and str(month_raw).strip():
            month = str(month_raw).strip()
            if not _MONTH_RE.fullmatch(month):
                return 400, {"error": "invalid_query", "message": "month must be in YYYY-MM format"}
        summary = self.store.usage_summary(caller.caller_id, month=month)
        uncapped = caller.monthly_budget_usd is None
        remaining = (
            None
            if uncapped
            else round(max(0.0, caller.monthly_budget_usd - summary["committed_spend_usd"]), 6)
        )
        return 200, {
            "caller_id": caller.caller_id,
            "caller_name": caller.name,
            "owner_id": caller.owner_id,
            "identity_kind": caller.identity_kind,
            "month": summary["month"],
            "budget": {
                "auto_approve_usd": caller.auto_approve_usd,
                "spend_approval_exempt": caller.spend_approval_exempt,
                "monthly_budget_usd": caller.monthly_budget_usd,
                "monthly_budget_uncapped": uncapped,
                "committed_spend_usd": summary["committed_spend_usd"],
                "actual_spend_usd": summary["actual_spend_usd"],
                "in_flight_reserved_usd": summary["in_flight_reserved_usd"],
                "remaining_budget_usd": remaining,
            },
            "concurrency": {
                "active_jobs": summary["active_jobs"],
                "queued_jobs": summary["queued_jobs"],
                "running_jobs": summary["running_jobs"],
                "max_concurrent_jobs": caller.max_concurrent_jobs,
            },
            "queue": self.store.queue_counts(),
            "jobs_this_month": summary["jobs_this_month"],
            "by_project": summary["by_project"],
        }

    def handle_estimate(self, caller: AuthenticatedCaller, body: dict) -> tuple[int, dict]:
        caller.require_scope("submit")
        try:
            spec = validate_job_spec(body)
        except SpecValidationError as exc:
            return 400, {"error": "invalid_spec", "errors": exc.errors}
        if spec["mode"] == "raw_prompt":
            caller.require_scope("raw_prompt")
        elif spec["mode"] == "workspace":
            if not (caller.has_scope("workspace") or caller.has_scope("raw_prompt")):
                raise AuthError(
                    403,
                    "insufficient_scope",
                    f"Caller '{caller.name}' lacks required scope 'workspace' (or 'raw_prompt').",
                )

        try:
            check = self._resolve_panel(
                k=spec["ensemble"]["k"],
                require_all_keys=False,
                research_backend=spec["research"]["backend"],
                send_alert=False,
                ensemble=spec["ensemble"],
                thinking=spec["execution"].get("thinking"),
                refresh=True,
            )
        except (FileNotFoundError, base_panel.PanelError, OSError, ValueError) as exc:
            return 503, {"error": "panel_unavailable", "message": str(exc)}

        hist = self.store.historical_cost_per_call()
        est = estimate_job_cost(spec, panel_size=len(check["roster"]) or spec["ensemble"]["k"], historical_cost_per_call_usd=hist)
        month_spend = self.store.monthly_spend(caller.caller_id)
        est_usd = est["estimated_cost_usd"]
        needs_approval = (not caller.spend_approval_exempt) and (est_usd > caller.auto_approve_usd + 1e-9)
        uncapped = caller.monthly_budget_usd is None
        within_budget = True if uncapped else ((month_spend + est_usd) <= caller.monthly_budget_usd)

        return 200, {
            "ok": check["ok"] and within_budget,
            "keys_ok": check["keys_ok"],
            "missing_keys": check["missing_keys"],
            "unrunnable_with_key": check["unrunnable_with_key"],
            "resolved_panel": {
                "rule": check["rule"],
                "set": check["set"],
                "half_life": check["half_life"],
                "snapshot": check["snapshot"],
                "roster": check["roster"],
                "skipped_gated": check.get("skipped_gated") or [],
            },
            "estimated_cost_usd": est_usd,
            "cost_breakdown": est["breakdown"],
            **({"execution": spec["execution"]} if "thinking" in spec["execution"] else {}),
            "budget": {
                "auto_approve_usd": caller.auto_approve_usd,
                "spend_approval_exempt": caller.spend_approval_exempt,
                "monthly_budget_usd": caller.monthly_budget_usd,
                "monthly_budget_uncapped": uncapped,
                "month_spend_usd": month_spend,
                "requires_confirmation": needs_approval,
                "requires_browser_approval": needs_approval,
                "within_monthly_budget": within_budget,
            },
        }

    def _format_submit_response(
        self,
        *,
        job: dict,
        panel_info: dict,
        caller: AuthenticatedCaller,
        deduplicated: bool,
        approver_email: str | None = None,
    ) -> dict:
        out: dict = {
            "job_id": job["job_id"],
            "status": job["status"],
            "queue_position": self.store.queue_position(job["job_id"]) if job["status"] == "queued" else None,
            "estimated_cost_usd": job["estimated_cost_usd"],
            "resolved_panel": panel_info.get("roster") or panel_info.get("members"),
            "deduplicated": deduplicated,
        }
        if job["status"] == PENDING_APPROVAL_STATUS:
            out["requires_approval"] = True
            out["auto_approve_usd"] = caller.auto_approve_usd
            out["approval_ttl_sec"] = self.approval_ttl_sec
            if approver_email:
                out["approver_email"] = approver_email
            if job.get("approval_expires_at"):
                out["approval_expires_at"] = job["approval_expires_at"]
            approve_url = self.build_approve_url(job.get("approval_token"))
            if approve_url:
                out["approve_url"] = approve_url
        return out

    def handle_submit(
        self,
        caller: AuthenticatedCaller,
        body: dict,
    ) -> tuple[int, dict]:
        caller.require_scope("submit")
        try:
            spec = validate_job_spec(body)
        except SpecValidationError as exc:
            return 400, {"error": "invalid_spec", "errors": exc.errors}
        if spec["mode"] == "raw_prompt":
            caller.require_scope("raw_prompt")
        elif spec["mode"] == "workspace":
            if not (caller.has_scope("workspace") or caller.has_scope("raw_prompt")):
                raise AuthError(
                    403,
                    "insufficient_scope",
                    f"Caller '{caller.name}' lacks required scope 'workspace' (or 'raw_prompt').",
                )
            if spec["workspace"].get("allow_python", True) and ws_mod.detect_sandbox_backend("bwrap") != "bwrap":
                return 503, {
                    "error": "sandbox_unavailable",
                    "message": "Workspace Python sandbox requires working unprivileged bwrap (mount + network isolation).",
                }
        elif spec["mode"] == "quorum":
            pw = quorum_mod.detect_playwright()
            if not pw.get("quorum_browser_ready"):
                return 503, {
                    "error": "quorum_browser_unavailable",
                    "message": (
                        "Quorum browser+vision mode requires Playwright + headless Chromium on forecast-prod: "
                        f"{pw.get('error') or 'unavailable'}"
                    ),
                }

        # Fast path: check idempotency key via indexed lookup before key/budget checks on client retry.
        idem = spec.get("idempotency_key")
        if idem:
            ej = self.store.get_job_by_idempotency_key(caller.caller_id, idem)
            if ej is not None:
                return 202, self._format_submit_response(
                    job=ej,
                    panel_info=ej["panel"],
                    caller=caller,
                    deduplicated=True,
                )

        try:
            panel_info = self._resolve_panel(
                k=spec["ensemble"]["k"],
                require_all_keys=spec["ensemble"]["require_all_keys"],
                research_backend=spec["research"]["backend"],
                send_alert=True,
                ensemble=spec["ensemble"],
                thinking=spec["execution"].get("thinking"),
                refresh=True,
            )
        except MissingKeyError as exc:
            return 503, {
                "error": "missing_api_key",
                "message": str(exc),
                "missing_keys": exc.missing_keys,
            }
        except (FileNotFoundError, base_panel.PanelError, OSError, ValueError) as exc:
            return 503, {"error": "panel_unavailable", "message": str(exc)}

        if not panel_info.get("members"):
            if panel_info.get("missing_keys"):
                return 503, {
                    "error": "missing_api_key",
                    "message": "No runnable panel members available with configured direct API keys.",
                    "missing_keys": panel_info["missing_keys"],
                }
            return 503, {
                "error": "panel_unavailable",
                "message": "No runnable panel members available in the active ECI snapshot.",
            }

        hist = self.store.historical_cost_per_call()
        est = estimate_job_cost(spec, panel_size=len(panel_info["members"]), historical_cost_per_call_usd=hist)
        est_usd = est["estimated_cost_usd"]

        needs_approval = (not caller.spend_approval_exempt) and (est_usd > caller.auto_approve_usd + 1e-9)
        approver_id: str | None = None
        if needs_approval:
            if caller.identity_kind == "human":
                approver_id = caller.caller_id
            elif caller.approver_email:
                approver_id = caller.approver_email
            else:
                return 403, {
                    "error": "approver_not_configured",
                    "message": (
                        f"Estimated cost (${est_usd:.2f}) exceeds auto-approve limit (${caller.auto_approve_usd:.2f}), "
                        f"and service token '{caller.name}' has no configured approver_email in callers.json."
                    ),
                    "estimated_cost_usd": est_usd,
                    "auto_approve_usd": caller.auto_approve_usd,
                }
            if not self.approval_base_url():
                return 503, {
                    "error": "approval_url_not_configured",
                    "message": "Server public_url is not configured for spend approval links.",
                }
            initial_status = PENDING_APPROVAL_STATUS
        else:
            initial_status = "queued"

        try:
            job, deduplicated = self.store.create_job(
                caller_id=caller.caller_id,
                caller_name=caller.name,
                spec=spec,
                panel_info=panel_info,
                estimated_cost_usd=est_usd,
                monthly_budget_usd=caller.monthly_budget_usd,
                initial_status=initial_status,
                approval_ttl_sec=self.approval_ttl_sec,
                approver_id=approver_id,
            )
        except BudgetExceededError as exc:
            return 402, {
                "error": "monthly_budget_exceeded",
                "message": str(exc),
                "month_spend_usd": exc.month_spend_usd,
                "estimated_cost_usd": exc.estimated_cost_usd,
                "monthly_budget_usd": exc.monthly_budget_usd,
            }

        if not deduplicated:
            job_dir = self.jobs_dir / job["job_id"]
            (job_dir / "models").mkdir(parents=True, exist_ok=True)
            (job_dir / "attempts").mkdir(parents=True, exist_ok=True)
            write_json_atomic(job_dir / "spec.json", spec)
            write_json_atomic(
                job_dir / "plan.json",
                {
                    "job_id": job["job_id"],
                    "caller_id": caller.caller_id,
                    "caller_name": caller.name,
                    "owner_id": caller.owner_id,
                    "created_at": job["created_at"],
                    "estimated_cost_usd": est_usd,
                    "cost_breakdown": est["breakdown"],
                    "panel": panel_info,
                },
            )

        resp_panel = job["panel"] if deduplicated else panel_info
        return 202, self._format_submit_response(
            job=job,
            panel_info=resp_panel,
            caller=caller,
            deduplicated=deduplicated,
            approver_email=approver_id,
        )

    def handle_approval_get(
        self,
        caller: AuthenticatedCaller,
        token: str,
        *,
        is_https: bool,
    ) -> OAuthResponse:
        if caller.identity_kind != "human":
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Human login required",
                    "Spend approval requires an interactive Cloudflare Access human login.",
                ),
            )
        if not _APPROVAL_TOKEN_RE.fullmatch(token or ""):
            return OAuthResponse(
                404,
                html_body=render_error_page(
                    "Not found",
                    "Approval request not found",
                    "This spend approval link is invalid or does not exist.",
                ),
            )
        approval, job = self.store.get_approval_by_token(token)
        if approval is None or job is None:
            return OAuthResponse(
                404,
                html_body=render_error_page(
                    "Not found",
                    "Approval request not found",
                    "This spend approval link is invalid or does not exist.",
                ),
            )
        if not hmac.compare_digest(caller.caller_id, str(approval["approver_id"])):
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Wrong account",
                    "Only the authorized approver for this forecast may approve or cancel it. "
                    "Sign in with the designated account.",
                ),
            )
        now_epoch = self._now()
        if job["status"] == "expired" or approval.get("decision") == "expired" or float(approval["expires_at"]) <= now_epoch:
            return OAuthResponse(410, html_body=render_expired_page(job=job))
        if job["status"] != PENDING_APPROVAL_STATUS or approval.get("decision") is not None:
            return OAuthResponse(200, html_body=render_already_decided_page(job=job))

        owner_id = str(job["caller_id"])
        owner_policy = self.callers.policy_for_caller_id(owner_id)
        if owner_policy is None:
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Submitter unauthorized",
                    "The account that submitted this forecast is no longer authorized.",
                ),
            )

        session_token, csrf_token = self.store.create_approval_csrf(
            job_id=job["job_id"],
            caller_id=caller.caller_id,
            expires_at=float(approval["expires_at"]),
        )
        # Use the current approval month explicitly to match decide_approval's budget check across rollovers.
        current_month = utc_month(datetime.fromtimestamp(now_epoch, tz=timezone.utc))
        summary = self.store.usage_summary(owner_id, month=current_month)
        remaining_ttl = max(60, int(float(approval["expires_at"]) - now_epoch))
        cookie_parts = [
            f"{self._approval_cookie_name(is_https)}={session_token}",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            f"Max-Age={remaining_ttl}",
        ]
        if is_https:
            cookie_parts.append("Secure")

        submitted_by = (
            f"{job['caller_name']} ({owner_id})"
            if owner_id != caller.caller_id
            else None
        )
        page = render_pending_approval_page(
            job=job,
            token=token,
            csrf_token=csrf_token,
            caller_email=caller.caller_id,
            auto_approve_usd=owner_policy.auto_approve_usd,
            monthly_budget_usd=owner_policy.monthly_budget_usd,
            committed_spend_usd=summary["committed_spend_usd"],
            expires_epoch=float(approval["expires_at"]),
            now_epoch=now_epoch,
            submitted_by=submitted_by,
        )
        return OAuthResponse(200, html_body=page, headers={"Set-Cookie": "; ".join(cookie_parts)})

    def handle_approval_post(
        self,
        caller: AuthenticatedCaller,
        token: str,
        *,
        headers,
        form: dict[str, list[str]],
        request_host: str | None,
        is_https: bool,
    ) -> OAuthResponse:
        clear_hdrs = {"Set-Cookie": self._clear_approval_cookie(is_https)}
        if caller.identity_kind != "human":
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Human login required",
                    "Spend approval requires an interactive Cloudflare Access human login.",
                ),
                headers=clear_hdrs,
            )
        if not self._origin_matches_request(headers, request_host=request_host, is_https=is_https):
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Cross-origin request rejected",
                    "Approval forms must be submitted directly from the approval page.",
                ),
                headers=clear_hdrs,
            )
        if not _APPROVAL_TOKEN_RE.fullmatch(token or ""):
            return OAuthResponse(
                404,
                html_body=render_error_page(
                    "Not found",
                    "Approval request not found",
                    "This spend approval link is invalid or does not exist.",
                ),
                headers=clear_hdrs,
            )

        approval, job = self.store.get_approval_by_token(token)
        if approval is None or job is None:
            return OAuthResponse(
                404,
                html_body=render_error_page(
                    "Not found",
                    "Approval request not found",
                    "This spend approval link is invalid or does not exist.",
                ),
                headers=clear_hdrs,
            )
        if not hmac.compare_digest(caller.caller_id, str(approval["approver_id"])):
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Wrong account",
                    "Only the authorized approver for this forecast may approve or cancel it.",
                ),
                headers=clear_hdrs,
            )

        now_epoch = self._now()
        if job["status"] == "expired" or approval.get("decision") == "expired" or float(approval["expires_at"]) <= now_epoch:
            return OAuthResponse(410, html_body=render_expired_page(job=job), headers=clear_hdrs)
        if job["status"] != PENDING_APPROVAL_STATUS or approval.get("decision") is not None:
            return OAuthResponse(409, html_body=render_already_decided_page(job=job), headers=clear_hdrs)

        session_token = _extract_cookie(headers, self._approval_cookie_name(is_https))
        csrf_token = (form.get("csrf_token") or [""])[0].strip()
        if not self.store.consume_approval_csrf(
            session_token=session_token,
            csrf_token=csrf_token,
            job_id=job["job_id"],
            caller_id=caller.caller_id,
        ):
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Invalid or expired CSRF token",
                    "Reload the approval page and try again.",
                ),
                headers=clear_hdrs,
            )

        decision = (form.get("decision") or [""])[0].strip().lower()
        if decision not in ("approve", "cancel"):
            return OAuthResponse(
                400,
                html_body=render_error_page(
                    "Invalid request",
                    "Invalid action",
                    "Expected decision to be 'approve' or 'cancel'.",
                ),
                headers=clear_hdrs,
            )

        owner_id = str(job["caller_id"])
        owner_policy = self.callers.policy_for_caller_id(owner_id)
        if owner_policy is None:
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Submitter unauthorized",
                    "The account that submitted this forecast is no longer authorized.",
                ),
                headers=clear_hdrs,
            )
        if decision == "approve":
            if "submit" not in owner_policy.scopes:
                raise AuthError(403, "insufficient_scope", f"Caller '{owner_policy.name}' lacks required scope 'submit'.")
            if owner_id == caller.caller_id:
                caller.require_scope("submit")

        try:
            outcome, _upd_a, upd_job = self.store.decide_approval(
                token=token,
                caller_id=caller.caller_id,
                decision=decision,
                monthly_budget_usd=owner_policy.monthly_budget_usd,
            )
        except BudgetExceededError as exc:
            return OAuthResponse(
                402,
                html_body=render_error_page(
                    "Monthly budget exceeded",
                    "Monthly budget exceeded",
                    str(exc),
                ),
                headers=clear_hdrs,
            )

        if outcome == "approved" and upd_job is not None:
            pos = self.store.queue_position(upd_job["job_id"])
            return OAuthResponse(200, html_body=render_approved_page(job=upd_job, queue_position=pos), headers=clear_hdrs)
        if outcome == "canceled" and upd_job is not None:
            return OAuthResponse(200, html_body=render_canceled_page(job=upd_job), headers=clear_hdrs)
        if outcome == "expired":
            return OAuthResponse(410, html_body=render_expired_page(job=upd_job or job), headers=clear_hdrs)
        if outcome == "already_decided" and upd_job is not None:
            return OAuthResponse(409, html_body=render_already_decided_page(job=upd_job), headers=clear_hdrs)
        if outcome == "forbidden":
            return OAuthResponse(
                403,
                html_body=render_error_page(
                    "Forbidden",
                    "Wrong account",
                    "Only the user who submitted this forecast may approve or cancel it.",
                ),
                headers=clear_hdrs,
            )
        return OAuthResponse(
            404,
            html_body=render_error_page(
                "Not found",
                "Approval request not found",
                "This spend approval link is invalid or does not exist.",
            ),
            headers=clear_hdrs,
        )

    def handle_list_jobs(self, caller: AuthenticatedCaller, query: dict[str, list[str]]) -> tuple[int, dict]:
        caller.require_scope("read_own")
        project = (query.get("project") or [None])[0]
        status = (query.get("status") or [None])[0]
        limit_raw = (query.get("limit") or ["50"])[0]
        try:
            limit = int(limit_raw)
        except ValueError:
            return 400, {"error": "invalid_query", "message": "limit must be an integer"}
        jobs = self.store.list_jobs(caller_ids=caller.owner_caller_ids, project=project, status=status, limit=limit)
        return 200, {"jobs": [self._format_job_summary(j) for j in jobs]}

    def handle_get_job(self, caller: AuthenticatedCaller, job_id: str) -> tuple[int, dict]:
        caller.require_scope("read_own")
        if not _JOB_ID_RE.fullmatch(job_id):
            return 404, {"error": "not_found", "message": "Job not found."}
        job = self.store.get_owned_job_detail(job_id, caller_ids=caller.owner_caller_ids)
        if job is None:
            return 404, {"error": "not_found", "message": "Job not found."}
        return 200, self._format_job_detail(job)

    def handle_cancel_job(self, caller: AuthenticatedCaller, job_id: str) -> tuple[int, dict]:
        caller.require_scope("cancel_own")
        if not _JOB_ID_RE.fullmatch(job_id):
            return 404, {"error": "not_found", "message": "Job not found."}
        job, action = self.store.request_cancel(
            job_id,
            caller_id=caller.caller_id,
            owner_caller_ids=caller.owner_caller_ids,
        )
        if job is None:
            return 404, {"error": "not_found", "message": "Job not found."}
        signaled = False
        if action == "canceling" and job.get("job_pgid"):
            signaled = self._signal_pgid(int(job["job_pgid"]))
        return 200, {
            "job_id": job["job_id"],
            "status": job["status"],
            "cancel_requested": job["cancel_requested"],
            "action": action,
            "signaled": signaled,
        }

    def handle_get_result(self, caller: AuthenticatedCaller, job_id: str) -> tuple[int, dict]:
        caller.require_scope("read_own")
        if not _JOB_ID_RE.fullmatch(job_id):
            return 404, {"error": "not_found", "message": "Job not found."}
        status = self.store.owned_job_status(job_id, caller_ids=caller.owner_caller_ids)
        if status is None:
            return 404, {"error": "not_found", "message": "Job not found."}
        if status not in TERMINAL_STATUSES:
            return 409, {
                "error": "job_not_finished",
                "status": status,
                "message": f"Job is currently {status}; result is available once terminal.",
            }
        result_path = self.jobs_dir / job_id / "result.json"
        if not result_path.is_file() or result_path.is_symlink():
            return 404, {"error": "result_not_found", "message": "Result file is not available for this job."}
        return 200, json.loads(result_path.read_text(encoding="utf-8"))

    def resolve_artifact_path(self, caller: AuthenticatedCaller, job_id: str, raw_name: str) -> tuple[int, Path | dict, str | None]:
        caller.require_scope("read_own")
        if not _JOB_ID_RE.fullmatch(job_id):
            return 404, {"error": "not_found", "message": "Job not found."}, None
        # Strict traversal rejection on both raw and decoded segments
        if any(bad in raw_name for bad in ("/", "\\", "..", "%2f", "%2F", "%5c", "%5C", "\x00")):
            return 400, {"error": "invalid_artifact_name", "message": "Invalid artifact name."}, None
        name = unquote(raw_name)
        if not _SAFE_ARTIFACT_NAME_RE.fullmatch(name) or name not in ALLOWED_ARTIFACTS:
            return 400, {"error": "invalid_artifact_name", "message": f"Allowed artifacts: {sorted(ALLOWED_ARTIFACTS)}"}, None

        status = self.store.owned_job_status(job_id, caller_ids=caller.owner_caller_ids)
        if status is None:
            return 404, {"error": "not_found", "message": "Job not found."}, None

        job_dir = (self.jobs_dir / job_id).resolve()
        candidate = job_dir / name
        if candidate.is_symlink():
            return 400, {"error": "invalid_artifact", "message": "Symlink artifacts are refused."}, None
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            return 404, {"error": "artifact_not_found", "message": f"Artifact {name!r} not found."}, None
        if resolved.parent != job_dir or not resolved.is_file():
            return 400, {"error": "invalid_artifact", "message": "Artifact escapes job directory."}, None
        return 200, resolved, ALLOWED_ARTIFACTS[name]


class ForecastHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], app: ForecastApp, *, allow_non_loopback: bool = False):
        host, port = server_address
        if not allow_non_loopback and not is_loopback_host(host):
            raise ValueError(
                f"Refusing to bind fri-forecastd to non-loopback address {host!r}; "
                "use 127.0.0.1 behind cloudflared (or pass --allow-non-loopback for dev/test only)."
            )
        self.app = app
        super().__init__((host, int(port)), ForecastRequestHandler)


class ForecastRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        msg = _redact_approval_tokens(format % args)
        sys.stderr.write(f"[fri-forecastd] {self.address_string()} {msg}\n")

    def _has_request_body(self) -> bool:
        if self.headers.get("Transfer-Encoding"):
            return True
        cl = self.headers.get("Content-Length")
        if cl is None:
            return False
        try:
            return int(cl) != 0
        except ValueError:
            return True

    def _maybe_close_connection(self) -> None:
        if self._has_request_body() and not getattr(self, "_body_consumed", False):
            self.close_connection = True

    def _send_json(self, status: int, payload: dict, *, extra_headers: dict[str, str] | None = None) -> None:
        self._maybe_close_connection()
        raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html_text: str, *, extra_headers: dict[str, str] | None = None) -> None:
        self._maybe_close_connection()
        raw = html_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        )
        self.send_header("Cache-Control", "private, no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_redirect(self, location: str, *, status: int = 302, extra_headers: dict[str, str] | None = None) -> None:
        self._maybe_close_connection()
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "private, no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send_empty(self, status: int, *, extra_headers: dict[str, str] | None = None) -> None:
        self._maybe_close_connection()
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send_oauth_response(self, resp: OAuthResponse, *, cors_headers: dict[str, str] | None = None) -> None:
        hdrs = dict(cors_headers or {})
        hdrs.update(resp.headers)
        if resp.redirect_to is not None:
            self._send_redirect(resp.redirect_to, status=resp.status, extra_headers=hdrs)
            return
        if resp.html_body is not None:
            self._send_html(resp.status, resp.html_body, extra_headers=hdrs)
            return
        if resp.json_body is not None:
            hdrs.setdefault("Pragma", "no-cache")
            self._send_json(resp.status, resp.json_body, extra_headers=hdrs)
            return
        self._send_empty(resp.status, extra_headers=hdrs)

    def _send_file(self, path: Path, content_type: str) -> None:
        self._maybe_close_connection()
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        with path.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _read_chunked_body(self) -> tuple[int | None, bytes | dict]:
        buf = bytearray()
        while True:
            line = self.rfile.readline(65536)
            if not line or not line.endswith(b"\n"):
                self.close_connection = True
                return 400, {"error": "invalid_chunked_body", "message": "Malformed chunk size line."}
            size_part = line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_part, 16)
            except ValueError:
                self.close_connection = True
                return 400, {"error": "invalid_chunked_body", "message": "Invalid chunk size."}
            if chunk_size < 0:
                self.close_connection = True
                return 400, {"error": "invalid_chunked_body", "message": "Negative chunk size."}
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                self._body_consumed = True
                return None, bytes(buf)
            if len(buf) + chunk_size > MAX_REQUEST_BODY_BYTES:
                self.close_connection = True
                return 413, {"error": "payload_too_large", "message": f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes."}
            chunk = self.rfile.read(chunk_size)
            if len(chunk) != chunk_size:
                self.close_connection = True
                return 400, {"error": "invalid_chunked_body", "message": "Truncated chunk data."}
            buf.extend(chunk)
            crlf = self.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                self.close_connection = True
                return 400, {"error": "invalid_chunked_body", "message": "Missing CRLF after chunk data."}

    def _read_raw_body(self) -> tuple[int | None, bytes | dict]:
        te_headers = self.headers.get_all("Transfer-Encoding") or []
        codings = [c.strip().lower() for h in te_headers for c in h.split(",") if c.strip()]
        length_header = self.headers.get("Content-Length")

        if codings:
            if length_header is not None:
                self.close_connection = True
                return 400, {
                    "error": "ambiguous_framing",
                    "message": "Request must not contain both Transfer-Encoding and Content-Length.",
                }
            if codings != ["chunked"]:
                self.close_connection = True
                return 400, {
                    "error": "unsupported_transfer_encoding",
                    "message": f"Unsupported Transfer-Encoding: {', '.join(codings)}",
                }
            return self._read_chunked_body()

        if length_header is None:
            self._body_consumed = True
            return None, b""
        try:
            length = int(length_header)
        except ValueError:
            self.close_connection = True
            return 400, {"error": "invalid_content_length", "message": "Invalid Content-Length header."}
        if length < 0:
            self.close_connection = True
            return 400, {"error": "invalid_content_length", "message": "Negative Content-Length header."}
        if length > MAX_REQUEST_BODY_BYTES:
            self.close_connection = True
            return 413, {"error": "payload_too_large", "message": f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes."}
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            self.close_connection = True
            return 400, {"error": "truncated_body", "message": "Request body shorter than Content-Length."}
        self._body_consumed = True
        return None, raw

    def _read_json_body(self) -> tuple[int | None, dict | None]:
        err_code, raw_or_err = self._read_raw_body()
        if err_code is not None:
            return err_code, raw_or_err  # type: ignore[return-value]
        raw = raw_or_err  # type: ignore[assignment]
        if not raw.strip():
            return None, {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, {"error": "invalid_json", "message": "Request body must be valid UTF-8 JSON."}
        if not isinstance(parsed, dict):
            return 400, {"error": "invalid_json", "message": "Request body must be a JSON object."}
        return None, parsed

    def _read_form_body(self) -> tuple[int | None, dict[str, list[str]] | dict]:
        err_code, raw_or_err = self._read_raw_body()
        if err_code is not None:
            return err_code, raw_or_err  # type: ignore[return-value]
        raw = raw_or_err  # type: ignore[assignment]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return 400, {"error": "invalid_encoding", "message": "Request body must be valid UTF-8."}
        return None, parse_qs(text, keep_blank_values=True)

    def _read_token_params(self) -> tuple[int | None, dict[str, str] | dict]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype == "application/json":
            err_code, body = self._read_json_body()
            if err_code is not None:
                return err_code, body  # type: ignore[return-value]
            return None, {str(k): str(v) for k, v in (body or {}).items() if v is not None}
        err_code, form = self._read_form_body()
        if err_code is not None:
            return err_code, form
        return None, {k: (v[0] if v else "") for k, v in form.items()}  # type: ignore[union-attr]

    def _cors_headers(self) -> dict[str, str]:
        origin = _allowed_cors_origin(self.headers.get("Origin"))
        if not origin:
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id",
            "Access-Control-Expose-Headers": "WWW-Authenticate, MCP-Protocol-Version",
            "Vary": "Origin",
        }

    def _dispatch_mcp_plane(self, app: ForecastApp, method: str, raw_path: str, query: dict[str, list[str]]) -> None:
        oauth = app.mcp_oauth
        assert oauth is not None
        cors = self._cors_headers()

        if method == "OPTIONS":
            self._send_empty(204, extra_headers=cors)
            return

        if method == "GET" and raw_path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._send_json(200, oauth.protected_resource_metadata(), extra_headers=cors)
            return

        if method == "GET" and raw_path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            self._send_json(200, oauth.authorization_server_metadata(), extra_headers=cors)
            return

        if raw_path == "/oauth/register":
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed", "message": "POST required."}, extra_headers=cors)
                return
            err_code, body = self._read_json_body()
            if err_code is not None:
                self._send_json(err_code, body, extra_headers=cors)
                return
            self._send_oauth_response(oauth.handle_register(body or {}), cors_headers=cors)
            return

        if raw_path == "/oauth/authorize":
            if method != "GET":
                self._send_json(405, {"error": "method_not_allowed", "message": "GET required."})
                return
            self._send_oauth_response(oauth.handle_authorize(query))
            return

        if raw_path == "/oauth/callback":
            if method != "GET":
                self._send_json(405, {"error": "method_not_allowed", "message": "GET required."})
                return
            self._send_oauth_response(oauth.handle_oidc_callback(query))
            return

        if raw_path == "/oauth/consent":
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed", "message": "POST required."})
                return
            err_code, form = self._read_form_body()
            if err_code is not None:
                self._send_json(err_code, form)  # type: ignore[arg-type]
                return
            self._send_oauth_response(oauth.handle_consent_post(self.headers, form))  # type: ignore[arg-type]
            return

        if raw_path == "/oauth/token":
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed", "message": "POST required."}, extra_headers=cors)
                return
            err_code, params = self._read_token_params()
            if err_code is not None:
                self._send_json(err_code, params, extra_headers=cors)  # type: ignore[arg-type]
                return
            self._send_oauth_response(oauth.handle_token(self.headers, params), cors_headers=cors)  # type: ignore[arg-type]
            return

        if raw_path.startswith("/dl/"):
            if method != "GET":
                self._send_json(405, {"error": "method_not_allowed", "message": "GET required."})
                return
            rest = raw_path[len("/dl/"):]
            token, sep, raw_name = rest.partition("/")
            if not sep or not token or not raw_name or "/" in raw_name or ".." in raw_name or "%" in raw_name:
                self._send_json(404, {"error": "not_found", "message": "Invalid download path."})
                return
            caller, job_id = oauth.verify_artifact_token(token, raw_name)
            code, payload_or_path, ctype = app.resolve_artifact_path(caller, job_id, raw_name)
            if code == 200 and isinstance(payload_or_path, Path) and ctype:
                self._send_file(payload_or_path, ctype)
            else:
                self._send_json(code, payload_or_path)  # type: ignore[arg-type]
            return

        if raw_path == "/mcp":
            if method == "GET":
                hdrs = dict(cors)
                hdrs["Allow"] = "POST, DELETE, OPTIONS"
                self._send_json(
                    405,
                    {"error": "method_not_allowed", "message": "Stateless Streamable HTTP MCP accepts POST /mcp."},
                    extra_headers=hdrs,
                )
                return
            if method == "DELETE":
                try:
                    oauth.authenticate_bearer(self.headers)
                except AuthError as exc:
                    hdrs = dict(cors)
                    if exc.status_code == 401:
                        hdrs["WWW-Authenticate"] = oauth.www_authenticate_header(exc.code, exc.message)
                    self._send_json(exc.status_code, {"error": exc.code, "message": exc.message}, extra_headers=hdrs)
                    return
                self._send_empty(204, extra_headers=cors)
                return
            if method != "POST":
                self._send_json(405, {"error": "method_not_allowed", "message": "Method Not Allowed"}, extra_headers=cors)
                return
            try:
                caller = oauth.authenticate_bearer(self.headers)
            except AuthError as exc:
                hdrs = dict(cors)
                if exc.status_code == 401:
                    hdrs["WWW-Authenticate"] = oauth.www_authenticate_header(exc.code, exc.message)
                self._send_json(exc.status_code, {"error": exc.code, "message": exc.message}, extra_headers=hdrs)
                return
            err_code, body = self._read_json_body()
            if err_code is not None:
                self._send_json(err_code, body, extra_headers=cors)
                return
            rpc_resp = handle_mcp_request(app, caller, body)
            if rpc_resp is None:
                self._send_empty(202, extra_headers=cors)
                return
            self._send_json(200, rpc_resp, extra_headers=cors)
            return

        self._send_json(404, {"error": "not_found", "message": "Endpoint not found."}, extra_headers=cors)

    def _dispatch(self, method: str) -> None:
        self._body_consumed = False
        app: ForecastApp = self.server.app  # type: ignore[attr-defined]
        parsed_url = urlsplit(self.path)
        raw_path = parsed_url.path
        query = parse_qs(parsed_url.query)

        try:
            # Strict host-isolated routing for Remote MCP + OAuth 2.1 plane.
            if app.mcp_oauth is not None:
                if app.mcp_oauth.config.allow_any_host:
                    if _is_mcp_plane_path(raw_path):
                        self._dispatch_mcp_plane(app, method, raw_path, query)
                        return
                elif app.mcp_oauth.matches_host(self.headers.get("Host")):
                    self._dispatch_mcp_plane(app, method, raw_path, query)
                    return

            if method not in ("GET", "POST"):
                self._send_json(405, {"error": "method_not_allowed", "message": "Method Not Allowed"})
                return

            req_host = self.headers.get("Host")
            fwd_proto = self.headers.get("X-Forwarded-Proto")

            # Server-side browser spend approval pages (behind Cloudflare Access FRI login).
            # Uses app.authenticate_approval() so an optional separate Access AUD can be enforced on /approve/*.
            if raw_path.startswith("/approve/"):
                caller = app.authenticate_approval(self.headers)
                token = raw_path[len("/approve/"):]
                if "/" in token or not token:
                    self._send_html(
                        404,
                        render_error_page("Not found", "Approval request not found", "Invalid approval path."),
                    )
                    return
                base = app.approval_base_url() or ""
                is_https = base.startswith("https://") or (fwd_proto or "").split(",", 1)[0].strip().lower() == "https"
                if method == "GET":
                    self._send_oauth_response(app.handle_approval_get(caller, token, is_https=is_https))
                    return
                if method == "POST":
                    err_code, form = self._read_form_body()
                    if err_code is not None:
                        self._send_json(err_code, form)  # type: ignore[arg-type]
                        return
                    self._send_oauth_response(
                        app.handle_approval_post(
                            caller,
                            token,
                            headers=self.headers,
                            form=form,  # type: ignore[arg-type]
                            request_host=req_host,
                            is_https=is_https,
                        )
                    )
                    return
                self._send_json(405, {"error": "method_not_allowed", "message": "GET or POST required."})
                return

            caller = app.authenticate(self.headers)
            if method == "GET" and raw_path == "/v1/health":
                code, data = app.handle_health(caller)
                self._send_json(code, data)
                return

            if method == "GET" and raw_path == "/v1/usage":
                code, data = app.handle_usage(caller, query)
                self._send_json(code, data)
                return

            if method == "POST" and raw_path == "/v1/jobs/estimate":
                err_code, body = self._read_json_body()
                if err_code is not None:
                    self._send_json(err_code, body)
                    return
                code, data = app.handle_estimate(caller, body)
                self._send_json(code, data)
                return

            if method == "POST" and raw_path == "/v1/jobs":
                err_code, body = self._read_json_body()
                if err_code is not None:
                    self._send_json(err_code, body)
                    return
                code, data = app.handle_submit(caller, body)
                self._send_json(code, data)
                return

            if method == "GET" and raw_path == "/v1/jobs":
                code, data = app.handle_list_jobs(caller, query)
                self._send_json(code, data)
                return

            # Per-job routes: /v1/jobs/{job_id}[/cancel|/result|/artifacts/{name}]
            if raw_path.startswith("/v1/jobs/"):
                rest = raw_path[len("/v1/jobs/"):]
                # Preserve everything after /artifacts/ intact so traversal probes like ../../etc/passwd hit 400!
                if "/artifacts/" in rest:
                    job_id, _, raw_artifact = rest.partition("/artifacts/")
                    if method != "GET":
                        self._send_json(405, {"error": "method_not_allowed", "message": "Method Not Allowed"})
                        return
                    code, payload_or_path, ctype = app.resolve_artifact_path(caller, job_id, raw_artifact)
                    if code == 200 and isinstance(payload_or_path, Path) and ctype:
                        self._send_file(payload_or_path, ctype)
                    else:
                        self._send_json(code, payload_or_path)
                    return

                parts = [p for p in rest.split("/") if p]
                if len(parts) == 1 and method == "GET":
                    code, data = app.handle_get_job(caller, parts[0])
                    self._send_json(code, data)
                    return
                if len(parts) == 2 and parts[1] == "cancel" and method == "POST":
                    code, data = app.handle_cancel_job(caller, parts[0])
                    self._send_json(code, data)
                    return
                if len(parts) == 2 and parts[1] == "result" and method == "GET":
                    code, data = app.handle_get_result(caller, parts[0])
                    self._send_json(code, data)
                    return

            self._send_json(404, {"error": "not_found", "message": "Endpoint not found."})
        except AuthError as exc:
            accept = (self.headers.get("Accept") or "").lower()
            if raw_path.startswith("/approve/") and "application/json" not in accept:
                self._send_html(
                    exc.status_code,
                    render_error_page("Authentication required", "Access denied", exc.message),
                )
            else:
                self._send_json(exc.status_code, {"error": exc.code, "message": exc.message})
        except Exception as exc:
            self.close_connection = True
            safe_path = _redact_approval_tokens(raw_path)
            safe_exc = _redact_approval_tokens(f"{type(exc).__name__}: {exc}")
            if raw_path.startswith("/approve/"):
                tok = raw_path[len("/approve/"):].split("/", 1)[0]
                if tok:
                    safe_exc = safe_exc.replace(tok, "<redacted>")
            sys.stderr.write(f"[fri-forecastd] unhandled error on {method} {safe_path}: {safe_exc}\n")
            self._send_json(500, {"error": "internal_error", "message": "Internal server error."})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")


def load_service_config(path: str | Path | None) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fri-forecastd", description="FRI Forecast local HTTP API daemon")
    ap.add_argument("--config", default=os.environ.get("FRI_FORECAST_CONFIG", "/etc/fri-forecaster/service.json"))
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--jobs-dir", default=None)
    ap.add_argument("--db", default=None)
    ap.add_argument("--callers", default=None)
    ap.add_argument("--access-team-domain", default=None)
    ap.add_argument("--access-aud", default=None)
    ap.add_argument(
        "--approval-access-aud",
        default=None,
        help="Optional separate Cloudflare Access AUD tag required on /approve/* (off by default)",
    )
    ap.add_argument("--airo-config", default=None)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--eci-dir", default=None)
    ap.add_argument("--alerts-file", default=None)
    ap.add_argument("--mcp-env-file", default=None, help="Path to MCP OAuth/OIDC env file to enable Remote MCP")
    ap.add_argument("--public-url", default=None, help="Public Cloudflare-Access-protected base URL (for browser approval links)")
    ap.add_argument(
        "--panel-freshness-ttl",
        type=float,
        default=None,
        help="ECI freshness TTL in seconds before re-checking Epoch via conditional GET (default: 300; 0 = every forecast)",
    )
    ap.add_argument(
        "--no-panel-refresh",
        action="store_true",
        help="Disable automatic pre-forecast ECI freshness checks",
    )
    ap.add_argument("--allow-non-loopback", action="store_true", help="Dev/test override to allow non-loopback bind")
    args = ap.parse_args(argv)

    cfg = load_service_config(args.config)
    host = args.host or os.environ.get("FRI_FORECAST_HOST") or cfg.get("host") or DEFAULT_HOST
    port = (
        args.port
        if args.port is not None
        else int(os.environ.get("FRI_FORECAST_PORT") or cfg.get("port") or DEFAULT_PORT)
    )
    jobs_dir = Path(args.jobs_dir or os.environ.get("FRI_FORECAST_JOBS_DIR") or cfg.get("jobs_dir") or DEFAULT_JOBS_DIR)
    db_path = Path(args.db or os.environ.get("FRI_FORECAST_DB") or cfg.get("db") or (jobs_dir / "queue.db"))
    callers_path = Path(args.callers or os.environ.get("FRI_FORECAST_CALLERS") or cfg.get("callers") or DEFAULT_CALLERS_PATH)
    team_domain = args.access_team_domain or os.environ.get("FRI_FORECAST_ACCESS_TEAM") or cfg.get("access_team_domain") or ""
    access_aud = args.access_aud or os.environ.get("FRI_FORECAST_ACCESS_AUD") or cfg.get("access_aud") or ""
    approval_access_aud = (
        args.approval_access_aud
        or os.environ.get("FRI_FORECAST_APPROVAL_ACCESS_AUD")
        or cfg.get("approval_access_aud")
        or ""
    ).strip()
    public_url = (args.public_url or os.environ.get("FRI_FORECAST_PUBLIC_URL") or cfg.get("public_url") or "").strip() or None
    airo_cfg = args.airo_config or os.environ.get("FRI_FORECAST_AIRO_CONFIG") or cfg.get("airo_config") or str(DEFAULT_AIRO_CONFIG)
    airo_env_file, airo_eci_dir = resolve_airo_paths(airo_cfg)
    airo_alerts_file = resolve_airo_alerts_file(airo_cfg)
    airo_panel_lock = resolve_airo_panel_lock(airo_cfg)
    env_file = args.env_file or os.environ.get("FRI_FORECAST_ENV_FILE") or cfg.get("env_file") or airo_env_file
    eci_dir = args.eci_dir or os.environ.get("FRI_FORECAST_ECI_DIR") or cfg.get("eci_dir") or airo_eci_dir
    panel_lock_path = (
        os.environ.get("FORECASTER_PANEL_LOCK")
        or cfg.get("panel_lock")
        or airo_panel_lock
        or (Path(eci_dir).expanduser().resolve().parent / "panel.lock" if eci_dir else None)
    )
    panel_refresh_enabled = (not args.no_panel_refresh) and bool(cfg.get("panel_refresh_enabled", True))
    if args.panel_freshness_ttl is not None:
        panel_freshness_ttl_sec = max(0.0, float(args.panel_freshness_ttl))
    elif os.environ.get("FORECASTER_ECI_FRESHNESS_TTL_SEC"):
        panel_freshness_ttl_sec = panel_refresh.freshness_ttl_sec()
    elif cfg.get("panel_freshness_ttl_sec") is not None:
        panel_freshness_ttl_sec = max(0.0, float(cfg["panel_freshness_ttl_sec"]))
    else:
        panel_freshness_ttl_sec = panel_refresh.DEFAULT_FRESHNESS_TTL_SEC
    if args.alerts_file:
        os.environ["FRI_ALERTS_FILE"] = str(Path(args.alerts_file).expanduser().resolve())
    elif not os.environ.get("FRI_ALERTS_FILE"):
        derived_alerts = cfg.get("alerts_file") or airo_alerts_file
        if derived_alerts:
            os.environ["FRI_ALERTS_FILE"] = str(Path(derived_alerts).expanduser().resolve())

    callers = CallerRegistry(callers_path)
    mcp_env_raw = args.mcp_env_file or os.environ.get("FRI_FORECAST_MCP_ENV_FILE") or cfg.get("mcp_env_file")
    mcp_oauth: MCPOAuthService | None = None
    if mcp_env_raw:
        mcp_cfg = MCPOAuthConfig.from_env_file(mcp_env_raw)
        if mcp_cfg is not None:
            mcp_oauth = MCPOAuthService(db_path=db_path, config=mcp_cfg, callers=callers)
            sys.stderr.write(f"[fri-forecastd] Remote MCP + OAuth 2.1 enabled for {mcp_cfg.mcp_resource_url}\n")

    verifier = AccessJWTVerifier(team_domain, access_aud)
    approval_verifier: AccessJWTVerifier | None = None
    if approval_access_aud:
        approval_verifier = AccessJWTVerifier(
            team_domain,
            approval_access_aud,
            jwks_provider=verifier.jwks,
        )
        sys.stderr.write("[fri-forecastd] Separate Cloudflare Access AUD enforced on /approve/*\n")

    app = ForecastApp(
        store=JobStore(db_path),
        jobs_dir=jobs_dir,
        callers=callers,
        verifier=verifier,
        approval_verifier=approval_verifier,
        eci_dir=eci_dir,
        env_file=env_file,
        airo_config=airo_cfg if airo_cfg and Path(airo_cfg).is_file() else None,
        panel_lock_path=panel_lock_path,
        panel_refresh_enabled=panel_refresh_enabled,
        panel_freshness_ttl_sec=panel_freshness_ttl_sec,
        alert_deployment=cfg.get("alert_deployment", "forecast-service"),
        mcp_oauth=mcp_oauth,
        public_url=public_url,
    )
    if team_domain and access_aud and not app.approval_base_url():
        sys.stderr.write(
            "[fri-forecastd] ERROR: public_url must be configured in service.json "
            "(or --public-url / FRI_FORECAST_PUBLIC_URL) in production for spend approval links.\n"
        )
        return 2
    if team_domain and access_aud and not public_url and app.approval_base_url():
        sys.stderr.write(
            f"[fri-forecastd] WARNING: public_url not set explicitly; using {app.approval_base_url()} "
            "derived from MCP_PUBLIC_URL. Set public_url in service.json explicitly.\n"
        )
    server = ForecastHTTPServer((host, port), app, allow_non_loopback=args.allow_non_loopback)

    shutting_down = False

    def _shutdown_worker(signum: int) -> None:
        sys.stderr.write(f"[fri-forecastd] received signal {signum}, shutting down\n")
        sys.stderr.flush()
        server.shutdown()

    def _shutdown(signum, _frame):
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        threading.Thread(target=_shutdown_worker, args=(signum,), daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    bound_port = server.server_address[1]
    sys.stderr.write(f"[fri-forecastd] listening on http://{host}:{bound_port} (jobs_dir={jobs_dir})\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
