#!/usr/bin/env python3
"""Sync forecasting API keys from GCP Secret Manager into a local 0600 env file.

Designed for forecast-prod (a Compute Engine VM): authenticates via the VM's
attached service account through the GCE metadata server with zero static
credentials on disk, fetches per-key secrets from Secret Manager REST API v1,
and atomically writes `<airo_root>/home/.config/fri-forecaster/env` (mode 0600).

Standard library only (runs on the system Python outside the release venv).
Never prints, logs, or includes secret values or access tokens in output.

Graceful no-op when Secret Manager is not yet configured (no config file, no
--project, and no FRI_SECRETS_GCP_PROJECT), so deploying this script before
bootstrapping GCP Secret Manager cannot disrupt production.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_CONFIG_PATH = Path("/etc/fri-dashboards/secrets-sync.json")
DEFAULT_AIRO_CONFIG_PATH = Path("/etc/fri-dashboards/airo.json")
DEFAULT_PREFIX = "fri-forecaster-"
DEFAULT_API_BASE = "https://secretmanager.googleapis.com/v1"
DEFAULT_METADATA_ROOTS = (
    "http://metadata.google.internal",
    "http://169.254.169.254",
)
DEFAULT_TIMEOUT_SEC = 10.0

# Direct-lab and search keys recognized by fri_forecaster.keys.
DEFAULT_KEYS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "XAI_API_KEY",
    "META_API_KEY",
    "EXA_API_KEY",
    "TAVILY_API_KEY",
    "KEENABLE_API_KEY",
    "PERPLEXITY_API_KEY",
    "DEEPINFRA_API_KEY",
    "MOONSHOT_API_KEY",
    "DASHSCOPE_API_KEY",
    "DEEPSEEK_API_KEY",
    "ZAI_API_KEY",
    "MISTRAL_API_KEY",
    "MINIMAX_API_KEY",
    "COHERE_API_KEY",
)

# Never sync OpenRouter or consumer coding-provider OAuth/login tokens.
DISALLOWED_KEYS: frozenset[str] = frozenset({
    "OPENROUTER_API_KEY",
    "OPENAI_AUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
})

ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
SAFE_UNQUOTED_VALUE_RE = re.compile(r"^[A-Za-z0-9._:/+@=-]+$")

HEADER_COMMENT = "# Managed by packages/ops/sync_gcp_secrets.py (mode 0600; do not commit)"


class SyncError(RuntimeError):
    """Base error for GCP Secret Manager synchronization."""


class ConfigError(SyncError):
    """Invalid local configuration."""


class MetadataError(SyncError):
    """Unable to reach or parse the GCE metadata server."""


class ScopeError(SyncError):
    """VM service account lacks required OAuth scope for Secret Manager."""


class ApiDisabledError(SyncError):
    """Secret Manager API is not enabled in the target GCP project."""


class TransientFetchError(SyncError):
    """Network, auth, or upstream error while reading Secret Manager."""


class SecretFormatError(SyncError):
    """Secret name or value cannot be safely represented in the env file."""


@dataclass
class SyncResult:
    status: str  # synced | unchanged | dry_run | skipped | fallback | error
    env_file: str
    project: str | None = None
    changed: bool = False
    fetched: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_env_key(key: str) -> str:
    if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key):
        raise SecretFormatError(f"Invalid environment variable name: {key!r}")
    if key in DISALLOWED_KEYS:
        raise SecretFormatError(f"Disallowed key cannot be synced: {key}")
    return key


def validate_secret_name(name: str) -> str:
    if not isinstance(name, str) or not SECRET_NAME_RE.fullmatch(name):
        raise SecretFormatError(f"Invalid GCP Secret Manager secret name: {name!r}")
    return name


def parse_env_text(text: str) -> dict[str, str]:
    """Parse KEY=value lines matching fri_forecaster.keys.parse_env()."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def parse_env_file(path: Path) -> dict[str, str]:
    try:
        return parse_env_text(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def format_env_value(key: str, value: str) -> str:
    """Format a secret value so bash `source` and fri_forecaster.keys parse it identically."""
    if not isinstance(value, str) or not value:
        raise SecretFormatError(f"Empty secret value for {key}")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise SecretFormatError(f"Secret value for {key} contains forbidden control characters")
    if SAFE_UNQUOTED_VALUE_RE.fullmatch(value):
        return value
    if "'" in value:
        raise SecretFormatError(
            f"Secret value for {key} contains single quote unsupported by env-file parsers"
        )
    return f"'{value}'"


def render_env_file(values: Mapping[str, str]) -> str:
    lines = [HEADER_COMMENT]
    for key in sorted(values):
        validate_env_key(key)
        lines.append(f"{key}={format_env_value(key, values[key])}")
    return "\n".join(lines) + "\n"


def atomic_write_env(path: Path, content: str, *, force: bool = False) -> bool:
    """Atomically write `content` to `path` with mode 0600. Returns True if updated."""
    if path.is_symlink():
        raise SyncError(f"Refusing to write through symlink: {path}")

    if not force and path.exists():
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise SyncError(f"Target env path is not a regular file: {path}")
        if stat.S_IMODE(st.st_mode) == 0o600:
            try:
                if path.read_text(encoding="utf-8") == content:
                    return False
            except OSError:
                pass

    try:
        if not path.parent.exists():
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.chmod(path.parent, 0o700)

        tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    except OSError as exc:
        raise SyncError(f"Failed to prepare env file directory {path.parent}: {exc}") from exc
    fd = -1
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(fd, 0o600)
        data = content.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        dir_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return True
    except OSError as exc:
        raise SyncError(f"Failed to write env file {path}: {exc}") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_env_file(
    *,
    cli_env_file: str | Path | None = None,
    config_env_file: str | Path | None = None,
    airo_config: str | Path | None = DEFAULT_AIRO_CONFIG_PATH,
    environ: Mapping[str, str] | None = None,
) -> Path:
    env = os.environ if environ is None else environ
    if cli_env_file:
        return Path(cli_env_file).expanduser()
    if config_env_file:
        return Path(config_env_file).expanduser()
    if env.get("FORECASTER_ENV_FILE"):
        return Path(env["FORECASTER_ENV_FILE"]).expanduser()
    if airo_config:
        cfg_path = Path(airo_config).expanduser()
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                root = cfg.get("root")
                if isinstance(root, str) and root.strip():
                    return Path(root).expanduser().resolve() / "home" / ".config" / "fri-forecaster" / "env"
            except (OSError, json.JSONDecodeError) as exc:
                raise ConfigError(f"Failed to read airo config {cfg_path}: {exc}") from exc
    return Path.home() / ".config" / "fri-forecaster" / "env"


def _default_http_open(request: urllib.request.Request, timeout: float):
    # Bypass HTTP proxies for link-local GCE metadata server requests.
    host = urllib.parse.urlsplit(request.full_url).hostname or ""
    if host in ("metadata.google.internal", "169.254.169.254"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _metadata_get(
    path: str,
    *,
    metadata_roots: tuple[str, ...] = DEFAULT_METADATA_ROOTS,
    timeout: float = 3.0,
    http_open: Callable[..., Any] = _default_http_open,
) -> str:
    last_exc: Exception | None = None
    for root in metadata_roots:
        url = f"{root.rstrip('/')}/{path.lstrip('/')}"
        req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
        try:
            with http_open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            continue
    raise MetadataError(f"GCE metadata server unavailable ({type(last_exc).__name__})")


def fetch_metadata_token(
    *,
    service_account: str = "default",
    metadata_roots: tuple[str, ...] = DEFAULT_METADATA_ROOTS,
    timeout: float = 3.0,
    http_open: Callable[..., Any] = _default_http_open,
) -> str:
    sa = urllib.parse.quote(service_account, safe="")
    raw = _metadata_get(
        f"computeMetadata/v1/instance/service-accounts/{sa}/token",
        metadata_roots=metadata_roots,
        timeout=timeout,
        http_open=http_open,
    )
    try:
        payload = json.loads(raw)
        token = payload.get("access_token")
    except (json.JSONDecodeError, AttributeError) as exc:
        raise MetadataError("Invalid JSON response from GCE metadata token endpoint") from exc
    if not isinstance(token, str) or not token.strip():
        raise MetadataError("GCE metadata token endpoint returned empty access_token")
    return token.strip()


def fetch_metadata_project(
    *,
    metadata_roots: tuple[str, ...] = DEFAULT_METADATA_ROOTS,
    timeout: float = 3.0,
    http_open: Callable[..., Any] = _default_http_open,
) -> str:
    project = _metadata_get(
        "computeMetadata/v1/project/project-id",
        metadata_roots=metadata_roots,
        timeout=timeout,
        http_open=http_open,
    ).strip()
    if not project:
        raise MetadataError("GCE metadata server returned empty project-id")
    return project


def fetch_gcloud_token(*, timeout: float = 15.0) -> str:
    try:
        proc = subprocess.run(
            ["gcloud", "auth", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MetadataError(f"gcloud auth print-access-token failed ({type(exc).__name__})") from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MetadataError("gcloud auth print-access-token returned no token")
    return proc.stdout.strip()


def _parse_gcp_error(body: bytes) -> tuple[str, str, list[str]]:
    """Extract GCP error status, message, and errorInfo reasons without leaking sensitive data."""
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return "", "", []
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return "", "", []
    status = str(err.get("status") or "")
    message = str(err.get("message") or "")
    reasons: list[str] = []
    for detail in err.get("details") or []:
        if isinstance(detail, dict) and isinstance(detail.get("reason"), str):
            reasons.append(detail["reason"])
    return status, message, reasons


def access_secret_version(
    *,
    project: str,
    secret_name: str,
    access_token: str,
    version: str = "latest",
    api_base: str = DEFAULT_API_BASE,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    http_open: Callable[..., Any] = _default_http_open,
) -> tuple[str, str | None]:
    """Fetch a single secret version from GCP Secret Manager REST API v1.

    Returns:
      ("ok", value)
      ("missing", None)
      ("denied_or_missing", None)
      ("disabled", None)
    """
    validate_secret_name(secret_name)
    url = (
        f"{api_base.rstrip('/')}/projects/{urllib.parse.quote(project, safe='')}"
        f"/secrets/{urllib.parse.quote(secret_name, safe='')}"
        f"/versions/{urllib.parse.quote(version, safe='')}:access"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
    )
    try:
        with http_open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except OSError:
            pass
        status, message, reasons = _parse_gcp_error(body)
        low_msg = message.lower()

        if exc.code == 404:
            return "missing", None
        if exc.code == 400 and (
            status == "FAILED_PRECONDITION"
            or "disabled" in low_msg
            or "destroyed" in low_msg
        ):
            return "disabled", None
        if exc.code == 403:
            if (
                "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons
                or "insufficient authentication scopes" in low_msg
            ):
                raise ScopeError(
                    "VM service account token lacks cloud-platform OAuth scope for Secret Manager"
                ) from exc
            if (
                "SERVICE_DISABLED" in reasons
                or "secretmanager.googleapis.com" in low_msg and ("not been used" in low_msg or "disabled" in low_msg)
            ):
                raise ApiDisabledError(
                    f"Secret Manager API (secretmanager.googleapis.com) is not enabled in project {project}"
                ) from exc
            return "denied_or_missing", None
        raise TransientFetchError(
            f"Secret Manager HTTP {exc.code} while accessing {secret_name} ({status or 'error'})"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TransientFetchError(
            f"Network error accessing {secret_name} ({type(exc).__name__})"
        ) from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
        b64_data = payload["payload"]["data"]
        decoded = base64.b64decode(b64_data, validate=True).decode("utf-8")
    except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        raise TransientFetchError(f"Malformed Secret Manager payload for {secret_name}") from exc

    # Strip trailing newline(s) commonly added when uploading via stdin/files.
    return "ok", decoded.rstrip("\r\n")


def resolve_key_mapping(
    keys_spec: list[str] | dict[str, str] | tuple[str, ...] | None,
    prefix: str,
) -> dict[str, str]:
    """Resolve config/CLI keys spec into {ENV_VAR: gcp_secret_name}."""
    if keys_spec is None:
        keys_spec = DEFAULT_KEYS
    mapping: dict[str, str] = {}
    if isinstance(keys_spec, dict):
        for env_key, secret_name in keys_spec.items():
            validate_env_key(env_key)
            validate_secret_name(secret_name)
            mapping[env_key] = secret_name
    elif isinstance(keys_spec, (list, tuple)):
        for env_key in keys_spec:
            validate_env_key(env_key)
            secret_name = f"{prefix}{env_key}"
            validate_secret_name(secret_name)
            mapping[env_key] = secret_name
    else:
        raise ConfigError("keys must be a list of env var names or a mapping of env var -> secret name")
    if not mapping:
        raise ConfigError("keys list cannot be empty")
    return mapping


def _load_config_file(config_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to load secrets sync config {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Secrets sync config {config_path} must be a JSON object")
    return data


def _has_usable_local_env(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    parsed = parse_env_file(path)
    return any(bool(v) and k not in DISALLOWED_KEYS for k, v in parsed.items())


def sync_secrets(
    *,
    config_path: str | Path | None = DEFAULT_CONFIG_PATH,
    airo_config: str | Path | None = DEFAULT_AIRO_CONFIG_PATH,
    project: str | None = None,
    prefix: str | None = None,
    env_file: str | Path | None = None,
    keys: list[str] | dict[str, str] | None = None,
    required_keys: list[str] | None = None,
    replace: bool | None = None,
    service_account: str | None = None,
    metadata_roots: tuple[str, ...] | None = None,
    api_base: str = DEFAULT_API_BASE,
    timeout: float | None = None,
    dry_run: bool = False,
    force: bool = False,
    best_effort: bool = False,
    allow_gcloud_auth: bool = False,
    environ: Mapping[str, str] | None = None,
    http_open: Callable[..., Any] = _default_http_open,
) -> SyncResult:
    def _safe_resolve_env(config_env_file: str | Path | None = None) -> tuple[Path | None, SyncError | None]:
        try:
            return (
                resolve_env_file(
                    cli_env_file=env_file,
                    config_env_file=config_env_file,
                    airo_config=airo_config,
                    environ=env,
                ),
                None,
            )
        except SyncError as exc:
            return None, exc

    env = os.environ if environ is None else environ
    cfg: dict[str, Any] = {}
    cfg_exists = False
    if config_path is not None:
        cfg_file = Path(config_path).expanduser()
        if cfg_file.exists():
            cfg_exists = True
            try:
                cfg = _load_config_file(cfg_file)
            except SyncError as exc:
                fallback_env, _ = _safe_resolve_env()
                if best_effort and fallback_env is not None and _has_usable_local_env(fallback_env):
                    return SyncResult(
                        status="fallback",
                        env_file=str(fallback_env),
                        reason=str(exc),
                    )
                return SyncResult(
                    status="error",
                    env_file=str(fallback_env) if fallback_env is not None else "",
                    reason=str(exc),
                )

    # Explicit opt-out or completely unconfigured -> graceful no-op before touching airo_config.
    env_project = (env.get("FRI_SECRETS_GCP_PROJECT") or "").strip() or None
    cfg_enabled = cfg.get("enabled", True) if cfg_exists else False
    configured_project = project or cfg.get("project") or env_project

    if cfg_exists and cfg.get("enabled") is False:
        resolved_env, _ = _safe_resolve_env(cfg.get("env_file"))
        return SyncResult(
            status="skipped",
            env_file=str(resolved_env) if resolved_env is not None else "",
            reason="disabled_in_config",
        )
    if not cfg_exists and not configured_project:
        resolved_env, _ = _safe_resolve_env()
        return SyncResult(
            status="skipped",
            env_file=str(resolved_env) if resolved_env is not None else "",
            reason="not_configured",
        )
    if cfg_exists and not cfg_enabled and not configured_project:
        resolved_env, _ = _safe_resolve_env(cfg.get("env_file"))
        return SyncResult(
            status="skipped",
            env_file=str(resolved_env) if resolved_env is not None else "",
            reason="not_configured",
        )

    target_env, resolve_err = _safe_resolve_env(cfg.get("env_file"))
    if resolve_err is not None or target_env is None:
        return SyncResult(
            status="error",
            env_file="",
            project=str(configured_project) if configured_project else None,
            reason=str(resolve_err or "Could not resolve target env_file"),
        )

    eff_prefix = prefix if prefix is not None else str(cfg.get("prefix", DEFAULT_PREFIX))
    eff_keys_spec = keys if keys is not None else cfg.get("keys")
    eff_required = list(required_keys if required_keys is not None else cfg.get("required_keys", []))
    eff_replace = bool(replace if replace is not None else cfg.get("replace", False))
    eff_sa = service_account or str(cfg.get("service_account", "default"))
    eff_timeout = float(timeout if timeout is not None else cfg.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
    eff_api_base = str(cfg.get("api_base", api_base))

    if metadata_roots is not None:
        eff_meta_roots = metadata_roots
    elif env.get("GCE_METADATA_ROOT"):
        eff_meta_roots = (env["GCE_METADATA_ROOT"],)
    else:
        eff_meta_roots = DEFAULT_METADATA_ROOTS

    try:
        key_map = resolve_key_mapping(eff_keys_spec, eff_prefix)
        for req_key in eff_required:
            validate_env_key(req_key)
            if req_key not in key_map:
                raise ConfigError(f"Required key {req_key} is not in configured keys list")

        # Obtain access token (VM metadata server; optional gcloud fallback only when explicitly enabled).
        try:
            token = fetch_metadata_token(
                service_account=eff_sa,
                metadata_roots=eff_meta_roots,
                timeout=min(eff_timeout, 5.0),
                http_open=http_open,
            )
        except MetadataError:
            if not allow_gcloud_auth:
                raise
            token = fetch_gcloud_token(timeout=eff_timeout)

        # Resolve GCP project ID.
        eff_project = configured_project
        if not eff_project or str(eff_project).lower() == "auto":
            eff_project = fetch_metadata_project(
                metadata_roots=eff_meta_roots,
                timeout=min(eff_timeout, 5.0),
                http_open=http_open,
            )
        eff_project = str(eff_project).strip()
        if not eff_project:
            raise ConfigError("GCP project ID could not be resolved")

        fetched: dict[str, str] = {}
        missing: list[str] = []
        disabled: list[str] = []

        for env_key, secret_name in key_map.items():
            status, value = access_secret_version(
                project=eff_project,
                secret_name=secret_name,
                access_token=token,
                api_base=eff_api_base,
                timeout=eff_timeout,
                http_open=http_open,
            )
            if status == "ok" and value is not None:
                # Validate before accepting so malformed secrets never corrupt the env file.
                format_env_value(env_key, value)
                fetched[env_key] = value
            elif status == "disabled":
                disabled.append(env_key)
            else:
                missing.append(env_key)

        missing_required = [k for k in eff_required if k not in fetched]
        if missing_required:
            raise SyncError(
                f"Required secret(s) unavailable in GCP Secret Manager: {', '.join(sorted(missing_required))}"
            )
        if not fetched:
            raise SyncError(
                "No secrets were fetched from GCP Secret Manager; refusing to overwrite local env file"
            )

        existing = parse_env_file(target_env)
        clean_existing = {
            k: v
            for k, v in existing.items()
            if v and k not in DISALLOWED_KEYS and ENV_KEY_RE.fullmatch(k)
        }

        if eff_replace:
            merged = dict(fetched)
        else:
            merged = dict(clean_existing)
            for key in disabled:
                merged.pop(key, None)
            merged.update(fetched)

        added = sorted(k for k in merged if k not in clean_existing)
        updated = sorted(k for k in merged if k in clean_existing and clean_existing[k] != merged[k])
        removed = sorted(k for k in clean_existing if k not in merged)

        rendered = render_env_file(merged)

        if dry_run:
            return SyncResult(
                status="dry_run",
                env_file=str(target_env),
                project=eff_project,
                changed=bool(added or updated or removed),
                fetched=sorted(fetched),
                written=sorted(merged),
                added=added,
                updated=updated,
                removed=removed,
                missing=sorted(missing),
                disabled=sorted(disabled),
            )

        changed = atomic_write_env(target_env, rendered, force=force)
        return SyncResult(
            status="synced" if changed else "unchanged",
            env_file=str(target_env),
            project=eff_project,
            changed=changed,
            fetched=sorted(fetched),
            written=sorted(merged),
            added=added,
            updated=updated,
            removed=removed,
            missing=sorted(missing),
            disabled=sorted(disabled),
        )
    except SyncError as exc:
        if best_effort and _has_usable_local_env(target_env):
            return SyncResult(
                status="fallback",
                env_file=str(target_env),
                project=str(configured_project) if configured_project else None,
                reason=str(exc),
            )
        return SyncResult(
            status="error",
            env_file=str(target_env),
            project=str(configured_project) if configured_project else None,
            reason=str(exc),
        )


def _format_human_summary(result: SyncResult) -> str:
    if result.status == "skipped":
        return f"sync-gcp-secrets: skipped ({result.reason}); keeping {result.env_file}"
    if result.status == "fallback":
        return (
            f"sync-gcp-secrets: WARNING {result.reason}; "
            f"keeping existing local env file {result.env_file}"
        )
    if result.status == "error":
        return f"sync-gcp-secrets: ERROR {result.reason}"
    keys_str = ", ".join(result.written) if result.written else "none"
    parts = [f"sync-gcp-secrets: {result.status} ({len(result.fetched)} from {result.project}) -> {result.env_file}: {keys_str}"]
    if result.added:
        parts.append(f"added=[{', '.join(result.added)}]")
    if result.updated:
        parts.append(f"updated=[{', '.join(result.updated)}]")
    if result.removed:
        parts.append(f"removed=[{', '.join(result.removed)}]")
    if result.disabled:
        parts.append(f"disabled=[{', '.join(result.disabled)}]")
    return " ".join(parts)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync forecasting API keys from GCP Secret Manager into the local 0600 env file."
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Optional JSON config path (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--airo-config",
        default=str(DEFAULT_AIRO_CONFIG_PATH),
        help=f"AIRO runtime config used to locate FORECASTER_ENV_FILE (default: {DEFAULT_AIRO_CONFIG_PATH})",
    )
    parser.add_argument("--project", help="GCP project ID (or 'auto' to query GCE metadata)")
    parser.add_argument("--prefix", help=f"GCP Secret Manager name prefix (default: {DEFAULT_PREFIX})")
    parser.add_argument("--env-file", help="Target 0600 env file path")
    parser.add_argument(
        "--keys",
        help="Comma-separated list of env var names to fetch (default: known direct-lab + search keys)",
    )
    parser.add_argument(
        "--required-keys",
        help="Comma-separated list of env var names that must exist in Secret Manager",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        default=None,
        help="Write only secrets fetched from Secret Manager (do not preserve unmanaged local keys)",
    )
    parser.add_argument("--service-account", help="GCE metadata service account (default: default)")
    parser.add_argument("--metadata-url", help="Override GCE metadata base URL (for testing)")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="Override Secret Manager API base URL")
    parser.add_argument("--timeout", type=float, help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT_SEC})")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate secrets without writing the env file")
    parser.add_argument("--force", action="store_true", help="Rewrite the env file even if contents are unchanged")
    parser.add_argument(
        "--best-effort",
        action="store_true",
        help="Exit 0 and keep the existing local env file if Secret Manager is unavailable",
    )
    parser.add_argument(
        "--allow-gcloud-auth",
        action="store_true",
        help="Fall back to `gcloud auth print-access-token` if GCE metadata is unavailable (local testing only)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON summary object (never secret values)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    keys_list = [k.strip() for k in args.keys.split(",") if k.strip()] if args.keys else None
    req_list = [k.strip() for k in args.required_keys.split(",") if k.strip()] if args.required_keys else None
    meta_roots = (args.metadata_url,) if args.metadata_url else None

    result = sync_secrets(
        config_path=args.config,
        airo_config=args.airo_config,
        project=args.project,
        prefix=args.prefix,
        env_file=args.env_file,
        keys=keys_list,
        required_keys=req_list,
        replace=args.replace,
        service_account=args.service_account,
        metadata_roots=meta_roots,
        api_base=args.api_base,
        timeout=args.timeout,
        dry_run=args.dry_run,
        force=args.force,
        best_effort=args.best_effort,
        allow_gcloud_auth=args.allow_gcloud_auth,
    )

    if args.as_json:
        print(json.dumps(result.to_dict(), sort_keys=True))
    else:
        stream = sys.stderr if result.status in ("error", "fallback") else sys.stdout
        print(_format_human_summary(result), file=stream)

    return 1 if result.status == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
