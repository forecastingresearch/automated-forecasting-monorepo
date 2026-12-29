"""OAuth 2.1 Authorization Server + Cloudflare Access OIDC bridge + signed artifact URLs for `fri-forecastd` MCP.

Pure Python stdlib + SQLite WAL (reuses `auth.py`'s RFC 8017 constant-time RS256 JWKS verifier):
- Implements RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource[/mcp]`)
- Implements RFC 8414 Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
- Implements RFC 7591 Dynamic Client Registration (`POST /oauth/register`) with strict redirect_uri validation
- Bridges `/oauth/authorize` -> Cloudflare Access SaaS OIDC (`@forecastingresearch.org`) -> 1-click consent -> PKCE S256
- Issues SHA-256-hashed opaque access tokens (24h) and rotating refresh tokens (30d) with reuse family revocation
- Issues short-lived (15 min) HMAC-SHA256 signed artifact download tokens (`/dl/{token}/{name}`)
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .auth import AccessJWTVerifier, AuthError, AuthenticatedCaller, CallerRegistry, b64url_decode, b64url_encode
from .store import _ensure_private_db_file

ACCESS_TOKEN_TTL_SEC = 24 * 3600       # 24 hours
REFRESH_TOKEN_TTL_SEC = 30 * 24 * 3600 # 30 days
AUTH_CODE_TTL_SEC = 300                # 5 minutes
PENDING_AUTH_TTL_SEC = 600             # 10 minutes
PENDING_CONSENT_TTL_SEC = 300          # 5 minutes
ARTIFACT_URL_TTL_SEC = 900             # 15 minutes

SUPPORTED_SCOPES = ("forecast:read", "forecast:write")
DEFAULT_SCOPE = "forecast:read forecast:write"
ALLOWED_TOKEN_AUTH_METHODS = frozenset({"none", "client_secret_post", "client_secret_basic"})
ALLOWED_CUSTOM_SCHEMES = frozenset({"claude", "cursor", "vscode", "antigravity", "chatgpt", "codex"})
ALLOWED_CLAUDE_HTTPS_REDIRECTS = frozenset({
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
})

_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_SAFE_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")

_OAUTH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_secret_hash TEXT,
    client_name TEXT NOT NULL,
    redirect_uris_json TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_pending_auth (
    state_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    client_state TEXT,
    code_challenge TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT,
    oidc_nonce TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_pending_consent (
    consent_hash TEXT PRIMARY KEY,
    csrf_hash TEXT NOT NULL,
    client_id TEXT NOT NULL,
    client_name TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    client_state TEXT,
    code_challenge TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT,
    email TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    family_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT,
    email TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    token_type TEXT NOT NULL CHECK (token_type IN ('access', 'refresh')),
    family_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    email TEXT NOT NULL,
    scope TEXT NOT NULL,
    resource TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at REAL
);

CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family ON oauth_tokens (family_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_email ON oauth_tokens (email);
"""


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def _sanitize_client_name(raw: Any) -> str:
    if not isinstance(raw, str):
        return "MCP Client"
    cleaned = "".join(ch for ch in raw if ch >= " " and ch != "\x7f").strip()
    if not cleaned:
        return "MCP Client"
    return cleaned[:120]


def validate_redirect_uri(uri: Any, *, extra_https_hosts: frozenset[str] = frozenset()) -> str:
    """Validate an OAuth 2.1 redirect URI strictly (Claude web/Desktop, RFC 8252 loopback, desktop schemes)."""
    if not isinstance(uri, str):
        raise ValueError("redirect_uri must be a string")
    u = uri.strip()
    if not u or len(u) > 512 or any(ord(ch) < 33 or ord(ch) == 127 for ch in u):
        raise ValueError("redirect_uri contains invalid characters or length")
    parsed = urllib.parse.urlsplit(u)
    if parsed.fragment:
        raise ValueError("redirect_uri must not contain a fragment")
    if parsed.username or parsed.password:
        raise ValueError("redirect_uri must not contain embedded credentials")

    scheme = parsed.scheme.lower()
    if u in ALLOWED_CLAUDE_HTTPS_REDIRECTS:
        return u
    if scheme == "https":
        host = (parsed.hostname or "").lower()
        if host and host in extra_https_hosts:
            return u
        raise ValueError(f"HTTPS redirect_uri host {host!r} is not allowlisted")
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return u
        raise ValueError("HTTP redirect_uri is only permitted for loopback (localhost / 127.0.0.1 / [::1])")
    if scheme in ALLOWED_CUSTOM_SCHEMES:
        if not parsed.netloc and not parsed.path:
            raise ValueError("Custom scheme redirect_uri must include a host or path")
        return u
    raise ValueError(f"Unsupported redirect_uri scheme {scheme!r}")


def _redirect_uri_matches(registered_uris: list[str], candidate: str) -> bool:
    """Exact match, plus RFC 8252 §7.3 loopback dynamic port match for native CLI clients."""
    if candidate in registered_uris:
        return True
    try:
        cand = urllib.parse.urlsplit(validate_redirect_uri(candidate))
    except ValueError:
        return False
    if cand.scheme.lower() != "http" or (cand.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1"):
        return False
    for reg in registered_uris:
        reg_p = urllib.parse.urlsplit(reg)
        if (
            reg_p.scheme.lower() == "http"
            and (reg_p.hostname or "").lower() == (cand.hostname or "").lower()
            and reg_p.path == cand.path
            and reg_p.query == cand.query
        ):
            return True
    return False


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parts = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    for k, v in params.items():
        if v is not None:
            existing.append((k, v))
    new_query = urllib.parse.urlencode(existing)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))


def _extract_cookie(headers, name: str) -> str | None:
    if hasattr(headers, "get_all"):
        raw_list = headers.get_all("Cookie") or []
    elif hasattr(headers, "get"):
        single = headers.get("Cookie")
        raw_list = [single] if single else []
    else:
        raw_list = []
    for raw in raw_list:
        if not raw:
            continue
        for part in raw.split(";"):
            if "=" not in part:
                continue
            k, _, v = part.partition("=")
            if k.strip() == name and v.strip():
                return v.strip()
    return None


def _extract_basic_client_credentials(headers) -> tuple[str | None, str | None]:
    auth = headers.get("Authorization") if hasattr(headers, "get") else None
    if not auth or not isinstance(auth, str):
        return None, None
    scheme, _, rest = auth.strip().partition(" ")
    if scheme.lower() != "basic" or not rest.strip():
        return None, None
    try:
        decoded = base64.b64decode(rest.strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None, None
    if ":" not in decoded:
        return None, None
    cid, _, csec = decoded.partition(":")
    return urllib.parse.unquote_plus(cid), urllib.parse.unquote_plus(csec)


def _extract_bearer_token(headers) -> str | None:
    auth = headers.get("Authorization") if hasattr(headers, "get") else None
    if not auth or not isinstance(auth, str):
        return None
    scheme, _, rest = auth.strip().partition(" ")
    if scheme.lower() != "bearer" or not rest.strip():
        return None
    tok = rest.strip()
    if any(ch.isspace() for ch in tok):
        return None
    return tok


def _default_oidc_exchange(
    token_url: str,
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    timeout: float = 15.0,
) -> dict:
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode("utf-8")
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "fri-forecastd/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise AuthError(502, "oidc_exchange_failed", f"Upstream OIDC token exchange failed (HTTP {exc.code}): {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise AuthError(502, "oidc_exchange_failed", f"Upstream OIDC token exchange failed: {type(exc).__name__}") from None


@dataclass(frozen=True)
class MCPOAuthConfig:
    public_url: str
    oidc_issuer: str
    oidc_auth_url: str
    oidc_token_url: str
    oidc_jwks_url: str
    oidc_client_id: str
    oidc_client_secret: str
    signing_secret: str
    extra_redirect_hosts: frozenset[str] = frozenset()
    allow_any_host: bool = False

    @property
    def normalized_public_url(self) -> str:
        return self.public_url.rstrip("/")

    @property
    def mcp_resource_url(self) -> str:
        return f"{self.normalized_public_url}/mcp"

    @property
    def callback_url(self) -> str:
        return f"{self.normalized_public_url}/oauth/callback"

    @property
    def public_host(self) -> str:
        parsed = urllib.parse.urlsplit(self.normalized_public_url)
        return (parsed.hostname or "").lower()

    @property
    def is_https(self) -> bool:
        return self.normalized_public_url.startswith("https://")

    @property
    def consent_cookie_name(self) -> str:
        return "__Host-fri_mcp_consent" if self.is_https else "fri_mcp_consent"

    @classmethod
    def from_env_file(cls, path: str | Path, *, allow_any_host: bool = False) -> MCPOAuthConfig | None:
        p = Path(path).expanduser()
        vals = _parse_env_file(p)
        if not vals:
            return None
        required = (
            "MCP_PUBLIC_URL",
            "MCP_OIDC_ISSUER",
            "MCP_OIDC_AUTH_URL",
            "MCP_OIDC_TOKEN_URL",
            "MCP_OIDC_JWKS_URL",
            "MCP_OIDC_CLIENT_ID",
            "MCP_OIDC_CLIENT_SECRET",
            "MCP_SIGNING_SECRET",
        )
        missing = [k for k in required if not vals.get(k)]
        if missing:
            raise ValueError(f"MCP OAuth env file {p} missing required keys: {', '.join(missing)}")
        extra_hosts = frozenset(
            h.strip().lower()
            for h in (vals.get("MCP_EXTRA_REDIRECT_HOSTS") or "").split(",")
            if h.strip()
        )
        return cls(
            public_url=vals["MCP_PUBLIC_URL"].rstrip("/"),
            oidc_issuer=vals["MCP_OIDC_ISSUER"].strip(),
            oidc_auth_url=vals["MCP_OIDC_AUTH_URL"].strip(),
            oidc_token_url=vals["MCP_OIDC_TOKEN_URL"].strip(),
            oidc_jwks_url=vals["MCP_OIDC_JWKS_URL"].strip(),
            oidc_client_id=vals["MCP_OIDC_CLIENT_ID"].strip(),
            oidc_client_secret=vals["MCP_OIDC_CLIENT_SECRET"].strip(),
            signing_secret=vals["MCP_SIGNING_SECRET"].strip(),
            extra_redirect_hosts=extra_hosts,
            allow_any_host=allow_any_host,
        )


class OAuthResponse:
    """Structured HTTP response from an OAuth endpoint."""

    def __init__(
        self,
        status: int,
        *,
        json_body: dict | None = None,
        html_body: str | None = None,
        redirect_to: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        self.status = status
        self.json_body = json_body
        self.html_body = html_body
        self.redirect_to = redirect_to
        self.headers = dict(headers or {})


def _render_html_page(title: str, body_html: str) -> str:
    """Minimal iA Writer-styled page (light #f7f7f7/#191919, dark #1a1a1a/#cdcdcd, caret blue #44beff)."""
    esc_title = html.escape(title)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f7f7f7;
    --fg: #191919;
    --muted: #666666;
    --rule: #dedede;
    --card: #ffffff;
    --accent: #44beff;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #1a1a1a;
      --fg: #cdcdcd;
      --muted: #8a8a8a;
      --rule: #2e2e2e;
      --card: #212121;
      --accent: #44beff;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 48px 20px;
    background: var(--bg);
    color: var(--fg);
    font-family: ui-monospace, "iA Writer Mono S", "SF Mono", Menlo, Consolas, monospace;
    font-size: 14px;
    line-height: 1.65;
  }}
  main {{
    max-width: 540px;
    margin: 0 auto;
    padding: 32px;
    background: var(--card);
    border: 1px solid var(--rule);
    border-top: 3px solid var(--accent);
  }}
  h1 {{
    margin: 0 0 12px 0;
    font-size: 18px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }}
  p {{ margin: 0 0 16px 0; }}
  .meta {{
    padding: 14px 16px;
    margin: 18px 0;
    border-left: 2px solid var(--accent);
    background: var(--bg);
    font-size: 13px;
  }}
  .meta div {{ margin: 4px 0; }}
  .label {{ color: var(--muted); }}
  ul {{ margin: 10px 0 20px 18px; padding: 0; }}
  li {{ margin: 6px 0; }}
  .actions {{
    display: flex;
    gap: 12px;
    margin-top: 24px;
  }}
  button {{
    font-family: inherit;
    font-size: 14px;
    padding: 10px 18px;
    border: 1px solid var(--fg);
    cursor: pointer;
    background: transparent;
    color: var(--fg);
  }}
  button.primary {{
    background: var(--fg);
    color: var(--bg);
    font-weight: 600;
  }}
  button:focus-visible {{
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }}
  .foot {{
    margin-top: 20px;
    color: var(--muted);
    font-size: 12px;
  }}
</style>
</head>
<body>
<main>
{body_html}
</main>
</body>
</html>
"""


class MCPOAuthService:
    """SQLite-backed OAuth 2.1 Authorization Server + Cloudflare Access OIDC bridge + signed URLs."""

    def __init__(
        self,
        *,
        db_path: str | Path,
        config: MCPOAuthConfig,
        callers: CallerRegistry,
        oidc_verifier: AccessJWTVerifier | None = None,
        oidc_exchange_fn=None,
        now_fn=time.time,
    ):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.callers = callers
        self.oidc_verifier = oidc_verifier or AccessJWTVerifier(
            team_domain="",
            expected_aud=config.oidc_client_id,
            expected_iss=config.oidc_issuer,
            jwks_url=config.oidc_jwks_url,
            now_fn=now_fn,
        )
        self._oidc_exchange = oidc_exchange_fn or _default_oidc_exchange
        self._now = now_fn
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        _ensure_private_db_file(self.db_path)
        conn = self._connect()
        try:
            conn.executescript(_OAUTH_SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def _tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def _ro(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _prune_expired_in_tx(self, conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM oauth_pending_auth WHERE expires_at < ?", (now,))
        conn.execute("DELETE FROM oauth_pending_consent WHERE expires_at < ?", (now,))
        conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now - 3600,))
        conn.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (now - 86400,))

    def matches_host(self, host_header: str | None) -> bool:
        if self.config.allow_any_host:
            return True
        if not host_header:
            return False
        raw = host_header.strip().lower()
        if raw.startswith("["):
            host = raw.split("]", 1)[0].lstrip("[")
        else:
            host = raw.split(":", 1)[0]
        return bool(host) and host == self.config.public_host

    def _resource_ok(self, resource: str | None) -> bool:
        if not resource:
            return True
        r = resource.strip().rstrip("/")
        return r in (self.config.normalized_public_url, self.config.mcp_resource_url)

    def _normalize_scope(self, raw_scope: str | None) -> str:
        if not raw_scope or not raw_scope.strip():
            return DEFAULT_SCOPE
        requested = [s for s in raw_scope.strip().split() if s in SUPPORTED_SCOPES]
        if not requested:
            return DEFAULT_SCOPE
        return " ".join(dict.fromkeys(requested))

    def www_authenticate_header(self, error: str | None = None, description: str | None = None) -> str:
        parts = [
            'realm="fri-forecast"',
            f'resource_metadata="{self.config.normalized_public_url}/.well-known/oauth-protected-resource"',
        ]
        if error:
            parts.append(f'error="{error}"')
        if description:
            safe_desc = description.replace('"', "'")[:160]
            parts.append(f'error_description="{safe_desc}"')
        return "Bearer " + ", ".join(parts)

    # --- Discovery metadata (RFC 9728 + RFC 8414) ---

    def protected_resource_metadata(self) -> dict:
        return {
            "resource": self.config.mcp_resource_url,
            "authorization_servers": [self.config.normalized_public_url],
            "scopes_supported": list(SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
        }

    def authorization_server_metadata(self) -> dict:
        base = self.config.normalized_public_url
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": sorted(ALLOWED_TOKEN_AUTH_METHODS),
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    # --- RFC 7591 Dynamic Client Registration ---

    def handle_register(self, body: dict) -> OAuthResponse:
        if not isinstance(body, dict):
            return OAuthResponse(400, json_body={"error": "invalid_client_metadata", "error_description": "Body must be JSON object."})

        raw_uris = body.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 10:
            return OAuthResponse(
                400,
                json_body={"error": "invalid_redirect_uri", "error_description": "redirect_uris must be a list of 1..10 URIs."},
            )
        clean_uris: list[str] = []
        for u in raw_uris:
            try:
                clean_uris.append(validate_redirect_uri(u, extra_https_hosts=self.config.extra_redirect_hosts))
            except ValueError as exc:
                return OAuthResponse(400, json_body={"error": "invalid_redirect_uri", "error_description": str(exc)})
        clean_uris = list(dict.fromkeys(clean_uris))

        auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ALLOWED_TOKEN_AUTH_METHODS:
            return OAuthResponse(
                400,
                json_body={
                    "error": "invalid_client_metadata",
                    "error_description": f"Unsupported token_endpoint_auth_method {auth_method!r}.",
                },
            )

        client_name = _sanitize_client_name(body.get("client_name"))
        client_id = f"fri_mcp_{secrets.token_urlsafe(18)}"
        client_secret: str | None = None
        secret_hash: str | None = None
        if auth_method != "none":
            client_secret = f"fri_mcs_{secrets.token_urlsafe(24)}"
            secret_hash = _sha256_hex(client_secret)

        now = float(self._now())
        with self._tx() as conn:
            self._prune_expired_in_tx(conn, now)
            conn.execute(
                """
                INSERT INTO oauth_clients (
                    client_id, client_secret_hash, client_name, redirect_uris_json, token_endpoint_auth_method, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, secret_hash, client_name, json.dumps(clean_uris), auth_method, now),
            )

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(now),
            "client_name": client_name,
            "redirect_uris": clean_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return OAuthResponse(201, json_body=resp)

    def _get_client(self, client_id: str) -> dict | None:
        if not client_id or not _SAFE_CLIENT_ID_RE.fullmatch(client_id):
            return None
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM oauth_clients WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["redirect_uris"] = json.loads(d["redirect_uris_json"])
        return d

    # --- OAuth Authorization Endpoint (Step 1: redirect to Cloudflare Access OIDC) ---

    def handle_authorize(self, query: dict[str, list[str]]) -> OAuthResponse:
        def _q(k: str) -> str:
            vals = query.get(k)
            return (vals[0] if vals else "").strip()

        client_id = _q("client_id")
        redirect_uri = _q("redirect_uri")
        response_type = _q("response_type")
        code_challenge = _q("code_challenge")
        code_challenge_method = _q("code_challenge_method")
        client_state = _q("state")
        scope = self._normalize_scope(_q("scope"))
        resource = _q("resource") or self.config.mcp_resource_url

        client = self._get_client(client_id)
        if client is None:
            return OAuthResponse(400, html_body=_render_html_page("Invalid client", "<h1>Authorization error</h1><p>Unknown OAuth client_id.</p>"))
        if not _redirect_uri_matches(client["redirect_uris"], redirect_uri):
            return OAuthResponse(400, html_body=_render_html_page("Invalid redirect URI", "<h1>Authorization error</h1><p>redirect_uri is not registered for this client.</p>"))

        def _err_redirect(err: str, desc: str) -> OAuthResponse:
            params = {"error": err, "error_description": desc}
            if client_state:
                params["state"] = client_state
            return OAuthResponse(302, redirect_to=_append_query_params(redirect_uri, params))

        if response_type != "code":
            return _err_redirect("unsupported_response_type", "Only response_type=code is supported.")
        if code_challenge_method != "S256" or not _PKCE_CHALLENGE_RE.fullmatch(code_challenge):
            return _err_redirect("invalid_request", "PKCE S256 code_challenge is required.")
        if not self._resource_ok(resource):
            return _err_redirect("invalid_target", "Requested resource does not match this MCP server.")

        upstream_state = secrets.token_urlsafe(32)
        oidc_nonce = secrets.token_urlsafe(24)
        now = float(self._now())
        with self._tx() as conn:
            self._prune_expired_in_tx(conn, now)
            conn.execute(
                """
                INSERT INTO oauth_pending_auth (
                    state_hash, client_id, redirect_uri, client_state, code_challenge,
                    scope, resource, oidc_nonce, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _sha256_hex(upstream_state),
                    client_id,
                    redirect_uri,
                    client_state,
                    code_challenge,
                    scope,
                    resource,
                    oidc_nonce,
                    now,
                    now + PENDING_AUTH_TTL_SEC,
                ),
            )

        oidc_url = _append_query_params(
            self.config.oidc_auth_url,
            {
                "client_id": self.config.oidc_client_id,
                "redirect_uri": self.config.callback_url,
                "response_type": "code",
                "scope": "openid email profile",
                "state": upstream_state,
                "nonce": oidc_nonce,
            },
        )
        return OAuthResponse(302, redirect_to=oidc_url)

    # --- Cloudflare Access OIDC Callback (Step 2: verify id_token, check callers.json, render consent) ---

    def handle_oidc_callback(self, query: dict[str, list[str]]) -> OAuthResponse:
        def _q(k: str) -> str:
            vals = query.get(k)
            return (vals[0] if vals else "").strip()

        upstream_error = _q("error")
        upstream_state = _q("state")
        oidc_code = _q("code")

        if not upstream_state:
            return OAuthResponse(400, html_body=_render_html_page("Invalid callback", "<h1>Sign-in error</h1><p>Missing state parameter.</p>"))

        now = float(self._now())
        state_hash = _sha256_hex(upstream_state)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM oauth_pending_auth WHERE state_hash = ?", (state_hash,)).fetchone()
            if row is not None:
                conn.execute("DELETE FROM oauth_pending_auth WHERE state_hash = ?", (state_hash,))
            pending = dict(row) if row is not None else None

        if pending is None or float(pending["expires_at"]) <= now:
            return OAuthResponse(400, html_body=_render_html_page("Expired sign-in", "<h1>Sign-in expired</h1><p>Please restart the connection from your agent.</p>"))

        if upstream_error:
            params = {"error": "access_denied", "error_description": f"Upstream SSO failed: {upstream_error}"}
            if pending["client_state"]:
                params["state"] = pending["client_state"]
            return OAuthResponse(302, redirect_to=_append_query_params(pending["redirect_uri"], params))

        if not oidc_code:
            return OAuthResponse(400, html_body=_render_html_page("Missing code", "<h1>Sign-in error</h1><p>Missing authorization code from Cloudflare Access.</p>"))

        try:
            token_resp = self._oidc_exchange(
                self.config.oidc_token_url,
                code=oidc_code,
                redirect_uri=self.config.callback_url,
                client_id=self.config.oidc_client_id,
                client_secret=self.config.oidc_client_secret,
            )
            id_token = token_resp.get("id_token") if isinstance(token_resp, dict) else None
            if not isinstance(id_token, str) or not id_token.strip():
                raise AuthError(502, "missing_id_token", "Cloudflare Access OIDC response omitted id_token.")
            claims = self.oidc_verifier.verify(id_token, expected_nonce=pending["oidc_nonce"])
            if claims.get("email_verified") is False:
                raise AuthError(403, "unverified_email", "Email address is not verified.")
            caller = self.callers.authorize_payload(claims)
        except AuthError as exc:
            msg = html.escape(exc.message)
            return OAuthResponse(
                exc.status_code,
                html_body=_render_html_page("Access denied", f"<h1>Access denied</h1><p>{msg}</p>"),
            )

        client = self._get_client(pending["client_id"])
        client_name = client["client_name"] if client else pending["client_id"]

        consent_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        with self._tx() as conn:
            self._prune_expired_in_tx(conn, now)
            conn.execute(
                """
                INSERT INTO oauth_pending_consent (
                    consent_hash, csrf_hash, client_id, client_name, redirect_uri, client_state,
                    code_challenge, scope, resource, email, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _sha256_hex(consent_token),
                    _sha256_hex(csrf_token),
                    pending["client_id"],
                    client_name,
                    pending["redirect_uri"],
                    pending["client_state"],
                    pending["code_challenge"],
                    pending["scope"],
                    pending["resource"],
                    caller.caller_id,
                    now,
                    now + PENDING_CONSENT_TTL_SEC,
                ),
            )

        cookie_parts = [
            f"{self.config.consent_cookie_name}={consent_token}",
            "HttpOnly",
            "SameSite=Lax",
            "Path=/",
            f"Max-Age={PENDING_CONSENT_TTL_SEC}",
        ]
        if self.config.is_https:
            cookie_parts.append("Secure")

        shared_owner_row = (
            f'  <div><span class="label">Shared forecast owner:</span> {html.escape(caller.owner_id)}</div>\n'
            if len(caller.owner_caller_ids) > 1 and caller.owner_id
            else ""
        )
        if caller.spend_approval_exempt:
            approval_row = (
                '  <div><span class="label">Spend approval:</span> Exempt (tracking only, no monthly cap)</div>'
                if caller.monthly_budget_usd is None
                else '  <div><span class="label">Spend approval:</span> Exempt (up to monthly budget cap)</div>'
            )
        else:
            approval_row = f'  <div><span class="label">Auto-approve limit:</span> ${caller.auto_approve_usd:.0f} per job</div>'
        budget_row = (
            '  <div><span class="label">Monthly budget:</span> Tracking only (no monthly cap)</div>'
            if caller.monthly_budget_usd is None
            else f'  <div><span class="label">Monthly budget cap:</span> ${caller.monthly_budget_usd:.0f} / month</div>'
        )
        usage_permission_item = (
            "Check ensemble health and your monthly spend tracking"
            if caller.monthly_budget_usd is None
            else "Check ensemble health, your spend so far, and remaining budget"
        )
        body_html = f"""
<h1>Authorize FRI Forecaster MCP</h1>
<p><strong>{html.escape(client_name)}</strong> is requesting access to run and monitor automated forecasts on your behalf.</p>
<div class="meta">
  <div><span class="label">Account:</span> {html.escape(caller.caller_id)}</div>
{shared_owner_row}{approval_row}
{budget_row}
  <div><span class="label">Concurrent jobs:</span> {caller.max_concurrent_jobs}</div>
</div>
<p>Permissions granted:</p>
<ul>
  <li>{usage_permission_item}</li>
  <li>Estimate, submit, monitor, cancel, and download results for your own forecast jobs</li>
</ul>
<form method="POST" action="/oauth/consent">
  <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
  <div class="actions">
    <button type="submit" name="decision" value="approve" class="primary">Approve access</button>
    <button type="submit" name="decision" value="deny">Deny</button>
  </div>
</form>
<div class="foot">Forecasting Research Institute &middot; automated forecasting service</div>
"""
        return OAuthResponse(
            200,
            html_body=_render_html_page("Authorize FRI Forecaster MCP", body_html),
            headers={"Set-Cookie": "; ".join(cookie_parts)},
        )

    # --- Consent Form POST (Step 3: issue single-use PKCE authorization code) ---

    def handle_consent_post(self, headers, form_data: dict[str, list[str]]) -> OAuthResponse:
        consent_token = _extract_cookie(headers, self.config.consent_cookie_name)
        csrf_token = (form_data.get("csrf_token") or [""])[0].strip()
        decision = (form_data.get("decision") or [""])[0].strip()

        clear_cookie = f"{self.config.consent_cookie_name}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
        if self.config.is_https:
            clear_cookie += "; Secure"

        if not consent_token or not csrf_token:
            return OAuthResponse(
                400,
                html_body=_render_html_page("Invalid request", "<h1>Invalid request</h1><p>Missing consent session or CSRF token.</p>"),
                headers={"Set-Cookie": clear_cookie},
            )

        now = float(self._now())
        consent_hash = _sha256_hex(consent_token)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM oauth_pending_consent WHERE consent_hash = ?", (consent_hash,)).fetchone()
            if row is not None:
                conn.execute("DELETE FROM oauth_pending_consent WHERE consent_hash = ?", (consent_hash,))
            pending = dict(row) if row is not None else None

        if pending is None or float(pending["expires_at"]) <= now:
            return OAuthResponse(
                400,
                html_body=_render_html_page("Expired session", "<h1>Consent session expired</h1><p>Please restart authentication from your agent.</p>"),
                headers={"Set-Cookie": clear_cookie},
            )

        if not hmac.compare_digest(_sha256_hex(csrf_token), pending["csrf_hash"]):
            return OAuthResponse(
                403,
                html_body=_render_html_page("Forbidden", "<h1>Invalid CSRF token</h1><p>Please restart authentication from your agent.</p>"),
                headers={"Set-Cookie": clear_cookie},
            )

        if decision != "approve":
            params = {"error": "access_denied", "error_description": "User denied access."}
            if pending["client_state"]:
                params["state"] = pending["client_state"]
            return OAuthResponse(
                302,
                redirect_to=_append_query_params(pending["redirect_uri"], params),
                headers={"Set-Cookie": clear_cookie},
            )

        auth_code = f"fri_ac_{secrets.token_urlsafe(32)}"
        family_id = secrets.token_hex(16)
        with self._tx() as conn:
            self._prune_expired_in_tx(conn, now)
            conn.execute(
                """
                INSERT INTO oauth_codes (
                    code_hash, family_id, client_id, redirect_uri, code_challenge,
                    scope, resource, email, created_at, expires_at, used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    _sha256_hex(auth_code),
                    family_id,
                    pending["client_id"],
                    pending["redirect_uri"],
                    pending["code_challenge"],
                    pending["scope"],
                    pending["resource"],
                    pending["email"],
                    now,
                    now + AUTH_CODE_TTL_SEC,
                ),
            )

        params = {"code": auth_code}
        if pending["client_state"]:
            params["state"] = pending["client_state"]
        return OAuthResponse(
            302,
            redirect_to=_append_query_params(pending["redirect_uri"], params),
            headers={"Set-Cookie": clear_cookie},
        )

    # --- Token Endpoint (Step 4: authorization_code + PKCE S256 & rotating refresh_token) ---

    def _authenticate_token_client(self, headers, params: dict[str, str]) -> tuple[dict | None, OAuthResponse | None]:
        basic_id, basic_secret = _extract_basic_client_credentials(headers)
        body_id = (params.get("client_id") or "").strip()
        body_secret = params.get("client_secret")

        if basic_id and body_id and basic_id != body_id:
            return None, OAuthResponse(400, json_body={"error": "invalid_request", "error_description": "Mismatched client_id."})
        client_id = basic_id or body_id
        client = self._get_client(client_id)
        if client is None:
            return None, OAuthResponse(401, json_body={"error": "invalid_client", "error_description": "Unknown client_id."})

        method = client["token_endpoint_auth_method"]
        if method == "none":
            return client, None
        supplied_secret = basic_secret if method == "client_secret_basic" else body_secret
        if not supplied_secret or not client["client_secret_hash"]:
            return None, OAuthResponse(401, json_body={"error": "invalid_client", "error_description": "Client authentication failed."})
        if not hmac.compare_digest(_sha256_hex(supplied_secret), client["client_secret_hash"]):
            return None, OAuthResponse(401, json_body={"error": "invalid_client", "error_description": "Client authentication failed."})
        return client, None

    def handle_token(self, headers, params: dict[str, str]) -> OAuthResponse:
        grant_type = (params.get("grant_type") or "").strip()
        client, err = self._authenticate_token_client(headers, params)
        if err is not None:
            return err
        assert client is not None

        now = float(self._now())
        if grant_type == "authorization_code":
            code = (params.get("code") or "").strip()
            redirect_uri = (params.get("redirect_uri") or "").strip()
            code_verifier = (params.get("code_verifier") or "").strip()
            resource = (params.get("resource") or "").strip() or None

            if not code or not redirect_uri or not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
                return OAuthResponse(400, json_body={"error": "invalid_request", "error_description": "code, redirect_uri, and valid PKCE code_verifier are required."})
            if not self._resource_ok(resource):
                return OAuthResponse(400, json_body={"error": "invalid_target", "error_description": "Invalid resource indicator."})

            code_hash = _sha256_hex(code)
            with self._tx() as conn:
                row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash = ?", (code_hash,)).fetchone()
                if row is None:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Invalid authorization code."})
                if row["used_at"] is not None:
                    # Code replay: revoke entire token family
                    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL", (now, row["family_id"]))
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Authorization code has already been used."})
                if float(row["expires_at"]) <= now:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Authorization code has expired."})
                if row["client_id"] != client["client_id"] or row["redirect_uri"] != redirect_uri:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Client or redirect_uri mismatch."})

                expected_challenge = b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
                if not hmac.compare_digest(expected_challenge, row["code_challenge"]):
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "PKCE verification failed."})

                try:
                    self.callers.authorize_payload({"email": row["email"]})
                except AuthError:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Caller is no longer authorized."})

                conn.execute("UPDATE oauth_codes SET used_at = ? WHERE code_hash = ?", (now, code_hash))
                access_token, refresh_token = self._issue_token_pair_in_tx(
                    conn,
                    family_id=row["family_id"],
                    client_id=client["client_id"],
                    email=row["email"],
                    scope=row["scope"],
                    resource=row["resource"] or self.config.mcp_resource_url,
                    now=now,
                )

            return OAuthResponse(
                200,
                json_body={
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL_SEC,
                    "refresh_token": refresh_token,
                    "scope": row["scope"],
                },
            )

        if grant_type == "refresh_token":
            refresh_token_in = (params.get("refresh_token") or "").strip()
            if not refresh_token_in:
                return OAuthResponse(400, json_body={"error": "invalid_request", "error_description": "refresh_token is required."})
            rt_hash = _sha256_hex(refresh_token_in)
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM oauth_tokens WHERE token_hash = ? AND token_type = 'refresh'",
                    (rt_hash,),
                ).fetchone()
                if row is None:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Invalid refresh token."})
                if row["revoked_at"] is not None:
                    # Refresh token reuse: revoke whole token family
                    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL", (now, row["family_id"]))
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Refresh token has been revoked."})
                if float(row["expires_at"]) <= now:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Refresh token has expired."})
                if row["client_id"] != client["client_id"]:
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Refresh token client mismatch."})
                try:
                    self.callers.authorize_payload({"email": row["email"]})
                except AuthError:
                    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL", (now, row["family_id"]))
                    return OAuthResponse(400, json_body={"error": "invalid_grant", "error_description": "Caller is no longer authorized."})

                conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE token_hash = ?", (now, rt_hash))
                access_token, new_refresh_token = self._issue_token_pair_in_tx(
                    conn,
                    family_id=row["family_id"],
                    client_id=client["client_id"],
                    email=row["email"],
                    scope=row["scope"],
                    resource=row["resource"] or self.config.mcp_resource_url,
                    now=now,
                )

            return OAuthResponse(
                200,
                json_body={
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL_SEC,
                    "refresh_token": new_refresh_token,
                    "scope": row["scope"],
                },
            )

        return OAuthResponse(400, json_body={"error": "unsupported_grant_type", "error_description": f"Unsupported grant_type {grant_type!r}."})

    def _issue_token_pair_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        family_id: str,
        client_id: str,
        email: str,
        scope: str,
        resource: str,
        now: float,
    ) -> tuple[str, str]:
        self._prune_expired_in_tx(conn, now)
        access_token = f"fri_at_{secrets.token_urlsafe(32)}"
        refresh_token = f"fri_rt_{secrets.token_urlsafe(32)}"
        conn.execute(
            """
            INSERT INTO oauth_tokens (
                token_hash, token_type, family_id, client_id, email, scope, resource, created_at, expires_at, revoked_at
            ) VALUES (?, 'access', ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (_sha256_hex(access_token), family_id, client_id, email, scope, resource, now, now + ACCESS_TOKEN_TTL_SEC),
        )
        conn.execute(
            """
            INSERT INTO oauth_tokens (
                token_hash, token_type, family_id, client_id, email, scope, resource, created_at, expires_at, revoked_at
            ) VALUES (?, 'refresh', ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (_sha256_hex(refresh_token), family_id, client_id, email, scope, resource, now, now + REFRESH_TOKEN_TTL_SEC),
        )
        return access_token, refresh_token

    # --- Bearer Token Verification for /mcp ---

    def authenticate_bearer(self, headers) -> AuthenticatedCaller:
        token = _extract_bearer_token(headers)
        if not token:
            raise AuthError(401, "missing_token", "Bearer access token required.")
        now = float(self._now())
        tok_hash = _sha256_hex(token)
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE token_hash = ? AND token_type = 'access'",
                (tok_hash,),
            ).fetchone()
        if row is None or row["revoked_at"] is not None or float(row["expires_at"]) <= now:
            raise AuthError(401, "invalid_token", "Access token is invalid or expired.")
        caller = self.callers.authorize_payload({"email": row["email"]})
        # Never grant raw_prompt over MCP OAuth even if an exact caller entry has it for CLI.
        return replace(caller, scopes=caller.scopes - {"raw_prompt"})

    # --- Short-Lived HMAC-SHA256 Signed Artifact Download URLs ---

    def sign_artifact_token(
        self,
        *,
        job_id: str,
        caller_id: str,
        artifact_name: str,
        ttl_sec: int = ARTIFACT_URL_TTL_SEC,
    ) -> str:
        exp = int(float(self._now()) + max(60, int(ttl_sec)))
        payload_bytes = json.dumps(
            {"j": job_id, "c": caller_id, "n": artifact_name, "e": exp},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        payload_b64 = b64url_encode(payload_bytes)
        mac = hmac.new(
            self.config.signing_secret.encode("utf-8"),
            b"fri-artifact-v1:" + payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return f"{payload_b64}.{b64url_encode(mac)}"

    def create_artifact_url(
        self,
        *,
        job_id: str,
        caller_id: str,
        artifact_name: str,
        ttl_sec: int = ARTIFACT_URL_TTL_SEC,
    ) -> str:
        tok = self.sign_artifact_token(job_id=job_id, caller_id=caller_id, artifact_name=artifact_name, ttl_sec=ttl_sec)
        safe_name = urllib.parse.quote(artifact_name, safe="")
        return f"{self.config.normalized_public_url}/dl/{tok}/{safe_name}"

    def verify_artifact_token(self, token: str, artifact_name: str) -> tuple[AuthenticatedCaller, str]:
        """Verify HMAC signature, expiry, artifact binding, and live caller authorization."""
        if not token or "." not in token:
            raise AuthError(403, "invalid_download_token", "Invalid download token.")
        payload_b64, _, sig_b64 = token.partition(".")
        if not payload_b64 or not sig_b64 or "." in sig_b64:
            raise AuthError(403, "invalid_download_token", "Malformed download token.")
        expected_mac = hmac.new(
            self.config.signing_secret.encode("utf-8"),
            b"fri-artifact-v1:" + payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        try:
            supplied_mac = b64url_decode(sig_b64)
            payload = json.loads(b64url_decode(payload_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise AuthError(403, "invalid_download_token", "Malformed download token encoding.") from None
        if not hmac.compare_digest(supplied_mac, expected_mac):
            raise AuthError(403, "invalid_download_token", "Invalid download token signature.")
        if not isinstance(payload, dict):
            raise AuthError(403, "invalid_download_token", "Invalid download token payload.")
        exp = payload.get("e")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or float(exp) <= float(self._now()):
            raise AuthError(403, "download_token_expired", "Download link has expired; fetch a fresh link via MCP.")
        if payload.get("n") != artifact_name:
            raise AuthError(403, "invalid_download_token", "Download token does not match requested artifact.")
        job_id = payload.get("j")
        caller_id = payload.get("c")
        if not isinstance(job_id, str) or not isinstance(caller_id, str):
            raise AuthError(403, "invalid_download_token", "Incomplete download token payload.")
        caller = self.callers.authorize_payload({"email": caller_id} if "@" in caller_id else {"common_name": caller_id})
        return caller, job_id
