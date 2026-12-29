"""Cloudflare Access JWT defense-in-depth verification and caller authorization.

Pure Python stdlib (no third-party cryptography dependencies):
- Implements exact RFC 8017 Section 8.2.2 RSASSA-PKCS1-v1_5 + SHA-256 (RS256)
  verification against Cloudflare Access JWKS (`https://<team>/cdn-cgi/access/certs`)
  with TTL caching and rate-limited `kid`-miss refresh.
- Checks `alg == "RS256"`, `kid`, `iss`, `aud`, `exp`, and `nbf` (with 30s clock
  skew tolerance on `nbf`), matching `packages/ops/cloudflare/worker.js`.
- Maps `payload.email` (human) or `payload.common_name` (Access Service Token)
  against `/etc/fri-forecaster/callers.json` supporting exact matches and domain
  wildcards (`*@forecastingresearch.org`), enforcing scopes, concurrency caps,
  auto-approve thresholds, and monthly USD budgets.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request

# DER DigestInfo prefix for SHA-256 (RFC 8017 Section 9.2, Note 1)
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
MIN_RSA_BITS = 2048
NBF_SKEW_SECONDS = 30
DEFAULT_JWKS_TTL_SECONDS = 300.0
DEFAULT_JWKS_MIN_REFRESH_INTERVAL = 10.0

VALID_SCOPES = frozenset({"submit", "read_own", "cancel_own", "raw_prompt", "workspace", "quorum", "health"})


class AuthError(Exception):
    """Authentication or authorization failure mapped directly to HTTP status."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def b64url_decode(data: str) -> bytes:
    """Decode base64url (with or without padding) strictly."""
    if not isinstance(data, str) or not data:
        raise ValueError("empty base64url segment")
    if not all(c.isalnum() or c in "-_=" for c in data):
        raise ValueError("invalid base64url character")
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + pad)


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def verify_rs256(signing_input: bytes, signature: bytes, jwk: dict, *, min_rsa_bits: int = MIN_RSA_BITS) -> bool:
    """Verify an RSASSA-PKCS1-v1_5 SHA-256 signature against an RSA JWK.

    Constructs the exact expected full-length PKCS#1 v1.5 block and compares all
    modulus bytes in constant time (`hmac.compare_digest`), avoiding any padding
    oracle or Bleichenbacher-style parsing shortcuts.
    """
    if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
        return False
    alg = jwk.get("alg")
    if alg is not None and alg != "RS256":
        return False
    use = jwk.get("use")
    if use is not None and use != "sig":
        return False
    try:
        n_bytes = b64url_decode(jwk["n"])
        e_bytes = b64url_decode(jwk["e"])
    except (KeyError, ValueError, TypeError):
        return False
    n = int.from_bytes(n_bytes, "big")
    e = int.from_bytes(e_bytes, "big")
    if n.bit_length() < min_rsa_bits or e < 3 or e % 2 == 0 or e >= n:
        return False
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    sig_int = int.from_bytes(signature, "big")
    if sig_int < 0 or sig_int >= n:
        return False
    em = pow(sig_int, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(signing_input).digest()
    t = _SHA256_DIGEST_INFO_PREFIX + digest
    if k < len(t) + 11:
        return False
    ps = b"\xff" * (k - len(t) - 3)
    expected = b"\x00\x01" + ps + b"\x00" + t
    return hmac.compare_digest(em, expected)


def _normalize_team_domain(team_domain: str) -> str:
    cleaned = (team_domain or "").strip()
    for prefix in ("https://", "http://"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    cleaned = cleaned.rstrip("/")
    if not cleaned or "/" in cleaned or any(ch.isspace() for ch in cleaned):
        return ""
    return cleaned


def _default_jwks_fetch(url: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "fri-forecastd/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"JWKS endpoint returned HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


class JWKSProvider:
    """TTL-cached Cloudflare Access JWKS fetcher with kid-miss refresh."""

    def __init__(
        self,
        team_domain: str = "",
        *,
        jwks_url: str | None = None,
        ttl_seconds: float = DEFAULT_JWKS_TTL_SECONDS,
        min_refresh_interval: float = DEFAULT_JWKS_MIN_REFRESH_INTERVAL,
        fetcher=None,
        clock=time.monotonic,
    ):
        self.team_domain = _normalize_team_domain(team_domain)
        cleaned_url = (jwks_url or "").strip()
        if cleaned_url:
            self.url = cleaned_url
        else:
            self.url = f"https://{self.team_domain}/cdn-cgi/access/certs" if self.team_domain else ""
        self.ttl_seconds = float(ttl_seconds)
        self.min_refresh_interval = float(min_refresh_interval)
        self._fetcher = fetcher or _default_jwks_fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: list[dict] = []
        self._fetched_at: float | None = None

    def _refresh_locked(self, now: float) -> list[dict]:
        if not self.url:
            raise RuntimeError("JWKS team domain not configured")
        data = self._fetcher(self.url)
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list):
            raise RuntimeError("JWKS response missing 'keys' list")
        self._keys = [k for k in keys if isinstance(k, dict)]
        self._fetched_at = now
        return list(self._keys)

    def get_key(self, kid: str) -> dict | None:
        if not kid or not isinstance(kid, str):
            return None
        with self._lock:
            now = self._clock()
            expired = self._fetched_at is None or (now - self._fetched_at) >= self.ttl_seconds
            if expired:
                self._refresh_locked(now)
            for jwk in self._keys:
                if jwk.get("kid") == kid:
                    return jwk
            # Kid miss: force a single refresh if not rate-limited.
            if self._fetched_at is None or (now - self._fetched_at) >= self.min_refresh_interval:
                self._refresh_locked(now)
                for jwk in self._keys:
                    if jwk.get("kid") == kid:
                        return jwk
            return None


def extract_jwt_from_headers(headers) -> str | None:
    """Extract Cloudflare Access JWT from Cf-Access-Jwt-Assertion header or CF_Authorization cookie."""
    token = None
    if hasattr(headers, "get"):
        token = headers.get("Cf-Access-Jwt-Assertion") or headers.get("cf-access-jwt-assertion")
    if token and token.strip():
        return token.strip()
    if hasattr(headers, "get_all"):
        cookie_headers = headers.get_all("Cookie") or []
    elif hasattr(headers, "get"):
        single = headers.get("Cookie")
        cookie_headers = [single] if single else []
    else:
        cookie_headers = []
    for cookie_header in cookie_headers:
        if not cookie_header:
            continue
        for part in cookie_header.split(";"):
            if "=" not in part:
                continue
            k, _, v = part.partition("=")
            if k.strip() == "CF_Authorization" and v.strip():
                return v.strip()
    return None


class AccessJWTVerifier:
    """Verifies Cloudflare Access JWT assertions (RS256 + JWKS + iss/aud/exp/nbf)."""

    def __init__(
        self,
        team_domain: str,
        expected_aud: str,
        *,
        expected_iss: str | None = None,
        jwks_url: str | None = None,
        jwks_provider: JWKSProvider | None = None,
        now_fn=time.time,
        min_rsa_bits: int = MIN_RSA_BITS,
    ):
        self.team_domain = _normalize_team_domain(team_domain)
        self.expected_aud = (expected_aud or "").strip()
        if expected_iss is not None and expected_iss.strip():
            self.expected_iss = expected_iss.strip()
        else:
            self.expected_iss = f"https://{self.team_domain}" if self.team_domain else ""
        if jwks_provider is not None:
            self.jwks = jwks_provider
        elif jwks_url and jwks_url.strip():
            self.jwks = JWKSProvider(self.team_domain, jwks_url=jwks_url.strip())
        elif self.team_domain:
            self.jwks = JWKSProvider(self.team_domain)
        else:
            self.jwks = None
        self._now = now_fn
        self._min_rsa_bits = min_rsa_bits

    def verify(self, token: str, *, expected_nonce: str | None = None) -> dict:
        """Verify JWT string and return decoded payload dict, or raise AuthError."""
        if not self.expected_iss or not self.expected_aud or self.jwks is None:
            raise AuthError(403, "access_not_configured", "Cloudflare Access verification is not configured.")
        if not token or not isinstance(token, str):
            raise AuthError(401, "missing_token", "Authentication required (missing Cf-Access-Jwt-Assertion).")
        parts = token.strip().split(".")
        if len(parts) != 3 or not all(parts):
            raise AuthError(403, "invalid_token", "Malformed access token.")
        try:
            header = json.loads(b64url_decode(parts[0]).decode("utf-8"))
            payload = json.loads(b64url_decode(parts[1]).decode("utf-8"))
            signature = b64url_decode(parts[2])
        except (ValueError, UnicodeDecodeError):
            raise AuthError(403, "invalid_token", "Malformed access token encoding.") from None

        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise AuthError(403, "invalid_token", "Invalid access token structure.")
        if header.get("alg") != "RS256":
            raise AuthError(403, "invalid_alg", "Access token must use RS256.")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid.strip():
            raise AuthError(403, "missing_kid", "Access token missing key id.")

        now_sec = float(self._now())
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= now_sec:
            raise AuthError(403, "token_expired", "Access token has expired.")

        nbf = payload.get("nbf")
        if nbf is not None:
            if isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or nbf > now_sec + NBF_SKEW_SECONDS:
                raise AuthError(403, "token_not_yet_valid", "Access token is not yet valid.")

        if payload.get("iss") != self.expected_iss:
            raise AuthError(403, "invalid_issuer", "Access token issuer mismatch.")

        aud = payload.get("aud")
        if isinstance(aud, list):
            aud_ok = any(isinstance(a, str) and hmac.compare_digest(a, self.expected_aud) for a in aud)
        elif isinstance(aud, str):
            aud_ok = hmac.compare_digest(aud, self.expected_aud)
        else:
            aud_ok = False
        if not aud_ok:
            raise AuthError(403, "invalid_audience", "Access token audience mismatch.")

        try:
            jwk = self.jwks.get_key(kid)
        except Exception as exc:
            raise AuthError(403, "jwks_unavailable", f"Failed to fetch Access JWKS: {type(exc).__name__}") from None
        if jwk is None:
            raise AuthError(403, "unknown_kid", "Access token signing key not found.")

        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        if not verify_rs256(signing_input, signature, jwk, min_rsa_bits=self._min_rsa_bits):
            raise AuthError(403, "invalid_signature", "Access token signature verification failed.")
        if expected_nonce is not None:
            nonce = payload.get("nonce")
            if not isinstance(nonce, str) or not hmac.compare_digest(nonce, expected_nonce):
                raise AuthError(403, "invalid_nonce", "ID token nonce mismatch.")
        return payload


@dataclass(frozen=True)
class CallerPolicy:
    pattern: str
    name: str
    scopes: frozenset[str]
    max_concurrent_jobs: int
    auto_approve_usd: float
    monthly_budget_usd: float | None
    approver_email: str | None = None
    spend_approval_exempt: bool = False
    owner_id: str | None = None

    @property
    def monthly_budget_uncapped(self) -> bool:
        return self.monthly_budget_usd is None


@dataclass(frozen=True)
class AuthenticatedCaller:
    caller_id: str        # Specific authenticated identity (email or service token common_name)
    name: str             # Policy label (e.g. "cos-main", "fri-staff")
    identity_kind: str    # "human" or "service_token"
    scopes: frozenset[str]
    max_concurrent_jobs: int
    auto_approve_usd: float
    monthly_budget_usd: float | None
    matched_pattern: str
    approver_email: str | None = None
    spend_approval_exempt: bool = False
    owner_id: str | None = None
    owner_caller_ids: frozenset[str] = frozenset()

    @property
    def monthly_budget_uncapped(self) -> bool:
        return self.monthly_budget_usd is None

    def __post_init__(self) -> None:
        if not self.owner_id:
            object.__setattr__(self, "owner_id", self.caller_id)
        if not self.owner_caller_ids:
            object.__setattr__(self, "owner_caller_ids", frozenset({self.caller_id}))
        elif self.caller_id not in self.owner_caller_ids:
            object.__setattr__(self, "owner_caller_ids", self.owner_caller_ids | {self.caller_id})

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes

    def require_scope(self, scope: str) -> None:
        if scope not in self.scopes:
            raise AuthError(403, "insufficient_scope", f"Caller '{self.name}' lacks required scope '{scope}'.")


def _parse_policy(pattern: str, raw: dict) -> CallerPolicy:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("Caller pattern must be a non-empty string")
    if not isinstance(raw, dict):
        raise ValueError(f"Caller entry for {pattern!r} must be an object")
    name = str(raw.get("name") or pattern).strip()
    scopes_raw = raw.get("scopes")
    if not isinstance(scopes_raw, list) or not all(isinstance(s, str) and s.strip() for s in scopes_raw):
        raise ValueError(f"Caller {pattern!r}: scopes must be a list of strings")
    scopes = frozenset(s.strip() for s in scopes_raw)
    unknown = scopes - VALID_SCOPES
    if unknown:
        raise ValueError(f"Caller {pattern!r}: unknown scopes {sorted(unknown)}")
    max_conc = int(raw.get("max_concurrent_jobs", 1))
    if max_conc < 1:
        raise ValueError(f"Caller {pattern!r}: max_concurrent_jobs must be >= 1")
    raw_auto = raw.get("auto_approve_usd", 50.0)
    if isinstance(raw_auto, bool):
        raise ValueError(f"Caller {pattern!r}: auto_approve_usd must be a non-negative number")
    auto_approve = float(raw_auto)
    if not math.isfinite(auto_approve) or auto_approve < 0:
        raise ValueError(f"Caller {pattern!r}: budget limits must be non-negative finite numbers")
    if "monthly_budget_usd" not in raw:
        monthly_budget: float | None = 200.0
    elif raw["monthly_budget_usd"] is None:
        if pattern.strip().startswith("*@"):
            raise ValueError(
                f"Caller {pattern!r}: uncapped monthly_budget_usd (null) is not allowed on wildcard entries"
            )
        monthly_budget = None
    else:
        raw_monthly = raw["monthly_budget_usd"]
        if isinstance(raw_monthly, bool):
            raise ValueError(
                f"Caller {pattern!r}: monthly_budget_usd must be a non-negative number or null"
            )
        monthly_budget = float(raw_monthly)
        if not math.isfinite(monthly_budget) or monthly_budget < 0:
            raise ValueError(f"Caller {pattern!r}: budget limits must be non-negative finite numbers")
    approver_raw = raw.get("approver_email")
    approver_email: str | None = None
    if approver_raw is not None:
        if not isinstance(approver_raw, str):
            raise ValueError(f"Caller {pattern!r}: approver_email must be a string")
        cleaned = approver_raw.strip().lower()
        if cleaned:
            if (
                "@" not in cleaned
                or cleaned.startswith("@")
                or cleaned.endswith("@")
                or "*" in cleaned
                or any(ch.isspace() for ch in cleaned)
            ):
                raise ValueError(f"Caller {pattern!r}: approver_email must be a valid email address")
            approver_email = cleaned
    exempt_raw = raw.get("spend_approval_exempt", False)
    if not isinstance(exempt_raw, bool):
        raise ValueError(f"Caller {pattern!r}: spend_approval_exempt must be a boolean")
    owner_raw = raw.get("owner_id")
    owner_id: str | None = None
    if owner_raw is not None:
        if pattern.strip().startswith("*@"):
            raise ValueError(f"Caller {pattern!r}: owner_id is not allowed on wildcard entries")
        if not isinstance(owner_raw, str):
            raise ValueError(f"Caller {pattern!r}: owner_id must be a string")
        cleaned_owner = owner_raw.strip()
        if not cleaned_owner:
            raise ValueError(f"Caller {pattern!r}: owner_id must be a non-empty string")
        if (
            len(cleaned_owner) > 255
            or "*" in cleaned_owner
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned_owner)
        ):
            raise ValueError(f"Caller {pattern!r}: owner_id contains invalid characters or length")
        if "@" in cleaned_owner:
            cleaned_owner = cleaned_owner.lower()
            if (
                cleaned_owner.count("@") != 1
                or cleaned_owner.startswith("@")
                or cleaned_owner.endswith("@")
            ):
                raise ValueError(f"Caller {pattern!r}: owner_id must be a valid email address or owner identifier")
        owner_id = cleaned_owner
    return CallerPolicy(
        pattern=pattern.strip(),
        name=name,
        scopes=scopes,
        max_concurrent_jobs=max_conc,
        auto_approve_usd=auto_approve,
        monthly_budget_usd=monthly_budget,
        approver_email=approver_email,
        spend_approval_exempt=exempt_raw,
        owner_id=owner_id,
    )


class CallerRegistry:
    """Loads caller authorization rules from `/etc/fri-forecaster/callers.json` or an in-memory dict."""

    def __init__(self, path: str | Path | None = None, *, data: dict | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._loaded = False
        self._exact: dict[str, CallerPolicy] = {}
        self._wildcards: dict[str, CallerPolicy] = {}
        self._owner_groups: dict[str, frozenset[str]] = {}
        if data is not None:
            self._load_dict(data)
        elif self.path is not None:
            self.reload()

    def _load_dict(self, data: dict) -> None:
        callers = data.get("callers") if isinstance(data, dict) else None
        if not isinstance(callers, dict):
            raise ValueError("callers.json must contain a top-level 'callers' object")
        exact: dict[str, CallerPolicy] = {}
        wildcards: dict[str, CallerPolicy] = {}
        for pattern, raw in callers.items():
            policy = _parse_policy(pattern, raw)
            if policy.pattern.startswith("*@") and len(policy.pattern) > 2:
                domain = policy.pattern[2:].lower()
                wildcards[domain] = policy
            else:
                key = policy.pattern.lower() if "@" in policy.pattern else policy.pattern
                exact[key] = policy
        owner_groups_mut: dict[str, set[str]] = {}
        for key, policy in exact.items():
            if policy.owner_id is None:
                continue
            if policy.owner_id in exact and exact[policy.owner_id].owner_id != policy.owner_id:
                raise ValueError(
                    f"Caller {policy.pattern!r}: owner_id {policy.owner_id!r} matches exact caller "
                    f"{policy.owner_id!r} without the same explicit owner_id"
                )
            if "@" in policy.owner_id and policy.owner_id not in exact:
                _, _, o_domain = policy.owner_id.rpartition("@")
                if o_domain in wildcards:
                    raise ValueError(
                        f"Caller {policy.pattern!r}: owner_id {policy.owner_id!r} requires an explicit "
                        f"exact caller entry declaring the same owner_id"
                    )
            owner_groups_mut.setdefault(policy.owner_id, set()).add(key)
        self._exact = exact
        self._wildcards = wildcards
        self._owner_groups = {oid: frozenset(keys) for oid, keys in owner_groups_mut.items()}
        self._loaded = True

    def reload(self) -> None:
        if self.path is None:
            return
        with self._lock:
            st = self.path.stat()
            if self._mtime is not None and st.st_mtime == self._mtime:
                return
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._load_dict(data)
            self._mtime = st.st_mtime

    def _maybe_reload(self) -> None:
        if self.path is not None:
            try:
                self.reload()
            except (OSError, ValueError, TypeError) as exc:
                sys.stderr.write(
                    f"[fri-forecastd] caller registry reload failed for {self.path}: "
                    f"{type(exc).__name__}: {exc}\n"
                )
                if not self._loaded:
                    raise AuthError(
                        403,
                        "callers_unavailable",
                        f"Caller registry unavailable: {type(exc).__name__}",
                    ) from None

    def policy_for_caller_id(self, caller_id: str) -> CallerPolicy | None:
        """Look up policy by authenticated caller_id (used by worker for per-caller concurrency)."""
        self._maybe_reload()
        with self._lock:
            if caller_id in self._exact:
                return self._exact[caller_id]
            low = caller_id.lower()
            if low in self._exact:
                return self._exact[low]
            if "@" in low:
                _, _, domain = low.rpartition("@")
                if domain in self._wildcards:
                    return self._wildcards[domain]
            return None

    def authorize_payload(self, payload: dict) -> AuthenticatedCaller:
        """Map verified JWT payload (`email` or `common_name`) to an AuthenticatedCaller."""
        self._maybe_reload()
        email = payload.get("email")
        common_name = payload.get("common_name")

        if isinstance(email, str) and email.strip():
            identity = email.strip().lower()
            if "@" not in identity or identity.startswith("@") or identity.endswith("@"):
                raise AuthError(403, "invalid_identity", "Malformed email claim in access token.")
            identity_kind = "human"
        elif isinstance(common_name, str) and common_name.strip():
            identity = common_name.strip()
            identity_kind = "service_token"
        else:
            raise AuthError(403, "missing_identity", "Access token carries neither email nor common_name.")

        with self._lock:
            policy = self._exact.get(identity)
            matched_exact = policy is not None
            if policy is None and identity_kind == "human":
                _, _, domain = identity.rpartition("@")
                policy = self._wildcards.get(domain)
            if matched_exact and policy is not None and policy.owner_id is not None:
                owner_id = policy.owner_id
                owner_caller_ids = self._owner_groups.get(owner_id, frozenset({identity}))
            else:
                owner_id = identity
                owner_caller_ids = frozenset({identity})

        if policy is None:
            raise AuthError(403, "unauthorized_caller", "Caller is not authorized to access this service.")

        return AuthenticatedCaller(
            caller_id=identity,
            name=policy.name,
            identity_kind=identity_kind,
            scopes=policy.scopes,
            max_concurrent_jobs=policy.max_concurrent_jobs,
            auto_approve_usd=policy.auto_approve_usd,
            monthly_budget_usd=policy.monthly_budget_usd,
            matched_pattern=policy.pattern,
            approver_email=policy.approver_email,
            spend_approval_exempt=policy.spend_approval_exempt,
            owner_id=owner_id,
            owner_caller_ids=owner_caller_ids,
        )
