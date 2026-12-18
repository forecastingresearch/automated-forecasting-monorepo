#!/usr/bin/env python3
"""Publish verified static dashboard releases to Cloudflare R2 with atomic pointer switching.

Storage layout in the R2 bucket:
  blobs/<sha256>                            content-addressed immutable files
  <dashboard>/releases/<publication>.json   manifest of one publication (path -> sha256, size, content_type)
  <dashboard>/current.json                  active manifest read by the Worker

A publication ID is unique per publish (UTC time, release name, content digest),
so publishing new data under the same code release keeps both manifests. A
manifest is written under releases/ only after its publication passed
verification, so everything there may be rolled back to. Each manifest records
the publication that was active before it ("previous"); `rollback` follows that
pointer and never guesses from the order of names.

Private dashboards (PRIVATE_DASHBOARDS: eeai) are stored in their own bucket,
which no public Worker is bound to, and are never written to the public one.

Credentials are read from --env-file (chmod 600) or environment variables:
  R2_ACCOUNT_ID          Cloudflare account ID
  R2_ACCESS_KEY_ID       R2 S3 API access key ID
  R2_SECRET_ACCESS_KEY   R2 S3 API secret access key
  R2_BUCKET              R2 bucket for public dashboards (default: fri-sites)
  R2_PRIVATE_BUCKET      R2 bucket for private dashboards (default: fri-sites-private)

To verify the served content of an Access-protected dashboard (EEAI), one of:
  R2_VERIFY_ACCESS_CLIENT_ID / R2_VERIFY_ACCESS_CLIENT_SECRET
                         Cloudflare Access service token allowed by the
                         application's Service Auth policy (custom domain)
  R2_VERIFY_TOKEN        the Worker's PREVIEW_BEARER_TOKEN (only reaches the
                         Worker where Access is not in front, e.g. workers.dev)
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SINGLE_PUT_LIMIT = 50 * 1024 * 1024  # 50 MiB
MULTIPART_CHUNK_SIZE = 64 * 1024 * 1024  # 64 MiB
HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_BUCKET = "fri-sites"
DEFAULT_PRIVATE_BUCKET = "fri-sites-private"
DEFAULT_KEEP_RELEASES = 5
MANIFEST_FORMAT = 2
# Dashboards that must never be public. Keep in step with PRIVATE_DASHBOARDS in cloudflare/worker.js.
PRIVATE_DASHBOARDS = frozenset({"eeai"})
# Cloudflare Access sends an unauthenticated browser to its login on the team domain.
ACCESS_LOGIN_HOST_SUFFIX = ".cloudflareaccess.com"
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 5
RETRY_BASE_DELAY = 1.0
GC_MIN_AGE_HOURS = 24.0

EXTRA_MIME_TYPES = {
    ".csv": "text/csv; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jsonl": "application/x-ndjson; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".zip": "application/zip",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
}


def load_env_file(path: Path | None) -> dict[str, str]:
    values = dict(os.environ)
    if path is None:
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def guess_content_type(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext in EXTRA_MIME_TYPES:
        return EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(rel_path)
    return guessed or "application/octet-stream"


def sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def scan_site(site_dir: Path) -> tuple[str, dict[str, dict[str, object]], dict[str, Path]]:
    """Validate a static site directory and hash every file."""
    if not site_dir.is_dir():
        raise ValueError(f"Site directory does not exist: {site_dir}")

    files_meta: dict[str, dict[str, object]] = {}
    blobs: dict[str, Path] = {}

    for root, dirs, filenames in os.walk(site_dir, followlinks=False):
        dirs.sort()
        filenames.sort()
        root_path = Path(root)
        for d in dirs:
            full = root_path / d
            if full.is_symlink():
                raise ValueError(f"Symlink directory not allowed in publication: {full}")
        for name in filenames:
            full = root_path / name
            if full.is_symlink() or not full.is_file():
                raise ValueError(f"Expected only regular files in publication: {full}")
            rel = full.relative_to(site_dir).as_posix()
            digest, size = sha256_file(full)
            files_meta[rel] = {
                "sha256": digest,
                "size": size,
                "content_type": guess_content_type(rel),
            }
            blobs.setdefault(digest, full)

    if "index.html" not in files_meta or int(files_meta["index.html"]["size"]) == 0:
        raise ValueError("Empty or missing index.html in publication")
    if "release.json" not in files_meta:
        raise ValueError("Missing release.json in publication")
    release_doc = json.loads((site_dir / "release.json").read_text(encoding="utf-8"))
    if not isinstance(release_doc, dict):
        raise ValueError("release.json must contain a JSON object")

    release_id = (
        str(release_doc.get("release") or release_doc.get("id") or "").strip()
        or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + str(files_meta["release.json"]["sha256"])[:12]
    )
    return release_id, files_meta, blobs


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_headers(
    method: str,
    host: str,
    canonical_uri: str,
    query_params: list[tuple[str, str]],
    payload_hash: str,
    access_key: str,
    secret_key: str,
    extra_headers: dict[str, str] | None = None,
    now: datetime.datetime | None = None,
) -> dict[str, str]:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    region = "auto"
    service = "s3"

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v.strip()

    sorted_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    encoded_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in sorted(query_params)
    )

    canonical_request = "\n".join(
        [method, canonical_uri, encoded_query, canonical_headers, signed_headers, payload_hash]
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers


_PROXY_ENV_KEYS = ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY")


def _parse_https_proxy(proxy_url: str) -> tuple[str, int, dict[str, str]]:
    """Parse an HTTP CONNECT proxy URL into (host, port, tunnel_headers)."""
    spec = proxy_url.strip()
    if not spec:
        raise ValueError("Invalid HTTPS proxy URL: empty")
    if "://" not in spec:
        spec = f"http://{spec}"
    parsed = urllib.parse.urlsplit(spec)
    if parsed.scheme.lower() != "http":
        raise ValueError(f"Unsupported HTTPS proxy scheme {parsed.scheme!r}; expected http://")
    proxy_host = parsed.hostname
    if not proxy_host or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Invalid HTTPS proxy URL")
    proxy_port = parsed.port if parsed.port is not None else 80
    tunnel_headers: dict[str, str] = {}
    if parsed.username is not None or parsed.password is not None:
        user = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        tunnel_headers["Proxy-Authorization"] = f"Basic {token}"
    return proxy_host, proxy_port, tunnel_headers


def _https_proxy_for_host(host: str, env: Mapping[str, str] | None = None) -> tuple[str, int, dict[str, str]] | None:
    """Resolve HTTPS_PROXY / https_proxy for `host`, honoring NO_PROXY / no_proxy."""
    source: Mapping[str, str] = os.environ if env is None else env
    # Match urllib's precedence: lowercase overrides uppercase, including an empty override.
    raw_proxy = (source.get("https_proxy", source.get("HTTPS_PROXY")) or "").strip()
    if not raw_proxy:
        return None
    no_proxy = (source.get("no_proxy", source.get("NO_PROXY")) or "").strip()
    if no_proxy:
        bypass_map = {"no": no_proxy}
        if urllib.request.proxy_bypass_environment(host, bypass_map) or (
            ":" not in host and urllib.request.proxy_bypass_environment(f"{host}:443", bypass_map)
        ):
            return None
    return _parse_https_proxy(raw_proxy)


class R2Client:
    """Minimal stdlib S3-compatible client for Cloudflare R2."""

    def __init__(
        self,
        account_id: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        timeout: int = 120,
        env: Mapping[str, str] | None = None,
    ):
        self.account_id = account_id
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.timeout = timeout
        self._ssl_ctx = ssl.create_default_context()
        self._env = env

    def _request_once(
        self,
        method: str,
        key: str = "",
        query: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        query = query or []
        quoted_key = urllib.parse.quote(key.lstrip("/"), safe="/-_.~")
        canonical_uri = f"/{self.bucket}/{quoted_key}" if quoted_key else f"/{self.bucket}"
        payload_hash = hashlib.sha256(body).hexdigest()
        req_headers = _sigv4_headers(
            method,
            self.host,
            canonical_uri,
            query,
            payload_hash,
            self.access_key,
            self.secret_key,
            extra_headers=extra_headers,
        )
        if body or method in ("PUT", "POST"):
            req_headers["content-length"] = str(len(body))
        path = canonical_uri
        if query:
            qs = "&".join(
                f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                for k, v in sorted(query)
            )
            path = f"{canonical_uri}?{qs}"
        return self._send(method, path, body, req_headers)

    def _send(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        """One HTTPS exchange, no retry. Tests replace this."""
        proxy = _https_proxy_for_host(self.host, self._env)
        if proxy is not None:
            proxy_host, proxy_port, tunnel_headers = proxy
            conn = http.client.HTTPSConnection(
                proxy_host,
                proxy_port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
            conn.set_tunnel(self.host, 443, headers=tunnel_headers or None)
        else:
            conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.request(method, path, body=body if body else None, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read() if method != "HEAD" else b""
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp_body
        finally:
            conn.close()

    def _request(
        self,
        method: str,
        key: str = "",
        query: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """Send a request, retrying network errors and transient statuses.

        Every request this client makes is safe to repeat: objects are written
        whole under fixed keys, and a repeated part upload replaces the part.
        Each attempt is signed afresh.
        """
        last: tuple[int, dict[str, str], bytes] | None = None
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            try:
                last = self._request_once(method, key, query, body, extra_headers)
            except (OSError, http.client.HTTPException) as exc:
                if attempt == RETRY_ATTEMPTS:
                    raise RuntimeError(
                        f"{method} {key or 'bucket'} failed after {attempt} attempts: {type(exc).__name__}"
                    ) from exc
            else:
                if last[0] not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS:
                    return last
            self._sleep(RETRY_BASE_DELAY * 2 ** (attempt - 1))
        assert last is not None
        return last

    _sleep = staticmethod(time.sleep)

    def head_object(self, key: str) -> tuple[bool, int]:
        status, headers, _ = self._request("HEAD", key)
        if status == 200:
            return True, int(headers.get("content-length", "0"))
        if status == 404:
            return False, 0
        raise RuntimeError(f"HEAD {key} failed with HTTP {status}")

    def get_object(self, key: str) -> bytes | None:
        status, _, body = self._request("GET", key)
        if status == 200:
            return body
        if status == 404:
            return None
        raise RuntimeError(f"GET {key} failed with HTTP {status}: {body[:200]!r}")

    def put_object(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        status, _, body = self._request(
            "PUT",
            key,
            body=data,
            extra_headers={"content-type": content_type},
        )
        if status not in (200, 201):
            raise RuntimeError(f"PUT {key} failed with HTTP {status}: {body[:300]!r}")

    def upload_file(self, key: str, path: Path, content_type: str, size: int) -> None:
        if size <= SINGLE_PUT_LIMIT:
            self.put_object(key, path.read_bytes(), content_type=content_type)
            return
        self._upload_multipart(key, path, content_type, size)

    def _upload_multipart(self, key: str, path: Path, content_type: str, size: int) -> None:
        status, _, body = self._request(
            "POST",
            key,
            query=[("uploads", "")],
            extra_headers={"content-type": content_type},
        )
        if status != 200:
            raise RuntimeError(f"CreateMultipartUpload {key} failed ({status}): {body[:300]!r}")
        root = ET.fromstring(body)
        ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
        uid_el = root.find("s3:UploadId", ns)
        if uid_el is None:
            uid_el = root.find("UploadId")
        if uid_el is None or not uid_el.text:
            raise RuntimeError(f"Missing UploadId in response for {key}")
        upload_id = uid_el.text.strip()

        parts_plan: list[tuple[int, int, int]] = []
        offset = 0
        part_num = 1
        while offset < size:
            length = min(MULTIPART_CHUNK_SIZE, size - offset)
            parts_plan.append((part_num, offset, length))
            offset += length
            part_num += 1

        def upload_part(spec: tuple[int, int, int]) -> tuple[int, str]:
            pnum, off, length = spec
            with path.open("rb") as f:
                f.seek(off)
                chunk = f.read(length)
            st, hdrs, rbody = self._request(
                "PUT",
                key,
                query=[("partNumber", str(pnum)), ("uploadId", upload_id)],
                body=chunk,
            )
            if st != 200:
                raise RuntimeError(f"UploadPart {pnum} for {key} failed ({st}): {rbody[:200]!r}")
            etag = hdrs.get("etag", "")
            if not etag:
                raise RuntimeError(f"Missing ETag for part {pnum} of {key}")
            return pnum, etag

        completed: list[tuple[int, str]] = []
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(upload_part, spec) for spec in parts_plan]
                for fut in as_completed(futs):
                    completed.append(fut.result())
            completed.sort(key=lambda item: item[0])
            xml_parts = "".join(
                f"<Part><PartNumber>{num}</PartNumber><ETag>{etag}</ETag></Part>"
                for num, etag in completed
            )
            complete_body = f"<CompleteMultipartUpload>{xml_parts}</CompleteMultipartUpload>".encode("utf-8")
            st, _, rbody = self._request(
                "POST",
                key,
                query=[("uploadId", upload_id)],
                body=complete_body,
                extra_headers={"content-type": "application/xml"},
            )
            if st != 200:
                # A retried completion can answer "no such upload" after the first
                # attempt succeeded and its reply was lost. The object decides.
                exists, remote_size = self.head_object(key)
                if not (exists and remote_size == size):
                    raise RuntimeError(f"CompleteMultipartUpload {key} failed ({st}): {rbody[:300]!r}")
                return
            if b"<Error>" in rbody:
                # S3 can report a failed completion inside a 200 reply.
                raise RuntimeError(f"CompleteMultipartUpload {key} failed: {rbody[:300]!r}")
        except BaseException:
            try:
                self._request("DELETE", key, query=[("uploadId", upload_id)])
            except Exception:
                pass
            raise

    def list_keys(self, prefix: str) -> list[str]:
        return [key for key, _ in self.list_objects(prefix)]

    def list_objects(self, prefix: str) -> list[tuple[str, datetime.datetime | None]]:
        """Every key under prefix with its last-modified time (None if R2 did not give one)."""
        keys: list[tuple[str, datetime.datetime | None]] = []
        token: str | None = None
        while True:
            query = [("list-type", "2"), ("prefix", prefix)]
            if token:
                query.append(("continuation-token", token))
            status, _, body = self._request("GET", "", query=query)
            if status != 200:
                raise RuntimeError(f"ListObjectsV2 {prefix} failed ({status}): {body[:300]!r}")
            root = ET.fromstring(body)
            ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
            for content in root.findall("s3:Contents", ns) or root.findall("Contents"):
                key_el = content.find("s3:Key", ns)
                if key_el is None:
                    key_el = content.find("Key")
                if key_el is not None and key_el.text:
                    mod_el = content.find("s3:LastModified", ns)
                    if mod_el is None:
                        mod_el = content.find("LastModified")
                    modified = None
                    if mod_el is not None and mod_el.text:
                        try:
                            modified = datetime.datetime.fromisoformat(mod_el.text.strip().replace("Z", "+00:00"))
                        except ValueError:
                            modified = None
                    keys.append((key_el.text, modified))
            trunc = root.find("s3:IsTruncated", ns)
            if trunc is None:
                trunc = root.find("IsTruncated")
            if trunc is None or (trunc.text or "").lower() != "true":
                break
            next_el = root.find("s3:NextContinuationToken", ns)
            if next_el is None:
                next_el = root.find("NextContinuationToken")
            if next_el is None or not next_el.text:
                # A truncated listing with no way to continue is not a complete listing.
                raise RuntimeError(f"ListObjectsV2 {prefix} was truncated without a continuation token")
            token = next_el.text
        return keys

    def delete_object(self, key: str) -> None:
        status, _, body = self._request("DELETE", key)
        if status not in (200, 204, 404):
            raise RuntimeError(f"DELETE {key} failed ({status}): {body[:200]!r}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect as the response it is; never follow it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _is_access_login(location: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(location)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host.endswith(ACCESS_LOGIN_HOST_SUFFIX)


def verification_credentials(env: dict[str, str]) -> dict[str, str]:
    """Request headers that let the verifier read a protected dashboard, or {}."""
    headers: dict[str, str] = {}
    client_id = (env.get("R2_VERIFY_ACCESS_CLIENT_ID") or "").strip()
    client_secret = (env.get("R2_VERIFY_ACCESS_CLIENT_SECRET") or "").strip()
    if bool(client_id) != bool(client_secret):
        raise ValueError("Set both R2_VERIFY_ACCESS_CLIENT_ID and R2_VERIFY_ACCESS_CLIENT_SECRET, or neither")
    if client_id:
        headers["CF-Access-Client-Id"] = client_id
        headers["CF-Access-Client-Secret"] = client_secret
    token = (env.get("R2_VERIFY_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _require_verifiable(dashboard: str, verify_url: str | None, anon_rejected: bool, auth_headers: dict[str, str]) -> None:
    """Refuse, before anything is changed, a protected publication whose content could not be checked."""
    if verify_url and anon_rejected and not auth_headers:
        raise ValueError(
            f"{dashboard} is access-protected: its served content cannot be verified without "
            "R2_VERIFY_ACCESS_CLIENT_ID / R2_VERIFY_ACCESS_CLIENT_SECRET or R2_VERIFY_TOKEN. Nothing was changed."
        )


def verify_live(
    verify_url: str,
    expected_release_sha: str,
    expected_index_sha: str,
    verify_anon_rejected: bool = False,
    auth_headers: dict[str, str] | None = None,
    timeout: int = 30,
) -> None:
    """Check that verify_url serves exactly this publication.

    Redirects are never followed. For a protected dashboard an anonymous
    request must be refused (401/403) or sent to the Cloudflare Access login;
    a 200 (public exposure), or a redirect anywhere else, fails. The content
    is then fetched with credentials and compared by digest. A protected
    dashboard without credentials is an error, not a pass.
    """
    base = verify_url.rstrip("/")
    auth_headers = dict(auth_headers or {})
    opener = urllib.request.build_opener(_NoRedirect)

    def fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
        req_headers = {"User-Agent": "fri-dashboard-publisher/1.0", "Cache-Control": "no-cache", **headers}
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

    if verify_anon_rejected:
        if not auth_headers:
            raise RuntimeError("Protected dashboard: no verification credentials, so its content cannot be verified")
        for name in ("release.json", "index.html", ""):
            status, _, headers = fetch(f"{base}/{name}", {})
            if status in (401, 403):
                continue
            if status in REDIRECT_STATUSES and _is_access_login(headers.get("location", "")):
                continue
            if status in REDIRECT_STATUSES:
                raise RuntimeError(
                    f"Anonymous request for /{name} of a protected dashboard was redirected (HTTP {status}) "
                    "somewhere other than the Cloudflare Access login"
                )
            raise RuntimeError(
                f"Anonymous request for /{name} of a protected dashboard returned HTTP {status} "
                "(expected 401, 403 or a redirect to the Cloudflare Access login)"
            )

    for name, expected in (("release.json", expected_release_sha), ("index.html", expected_index_sha)):
        status, body, headers = fetch(f"{base}/{name}", auth_headers)
        if status in REDIRECT_STATUSES:
            raise RuntimeError(
                f"Verification GET /{name} was redirected (HTTP {status}); redirects are not followed"
                + (". The verification credentials were not accepted." if auth_headers else "")
            )
        if status != 200:
            raise RuntimeError(f"Verification GET /{name} returned HTTP {status}")
        actual = hashlib.sha256(body).hexdigest()
        if actual != expected:
            raise RuntimeError(f"Served {name} digest mismatch: got {actual}, expected {expected}")
        if verify_anon_rejected and "public" in headers.get("cache-control", "").lower():
            raise RuntimeError(f"Protected dashboard served /{name} with a public Cache-Control")


def _release_key(dashboard: str, publication: str) -> str:
    return f"{dashboard}/releases/{publication}.json"


def make_publication_id(release_id: str, files_meta: dict[str, dict[str, object]], now: datetime.datetime) -> str:
    """Unique per publication and sortable by time: <UTC time>-<release>-<content digest>."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", release_id).strip("._") or "release"
    digest = hashlib.sha256(json.dumps(files_meta, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{safe[:80]}-{digest}"


def _load_manifest(data: bytes | None) -> dict[str, object] | None:
    if not data:
        return None
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, dict):
        raise RuntimeError("Manifest is not a JSON object")
    return doc


def _recorded_publication(client: R2Client, dashboard: str, doc: dict[str, object] | None) -> str | None:
    """The newest publication at or before `doc` that has a manifest under releases/.

    Only verified publications have one. A current.json left by a publisher
    that died before recording it is skipped in favour of its own predecessor.
    """
    if not doc:
        return None
    # "publication" from format 2; format 1 stored its manifest under the release name.
    for candidate in (doc.get("publication"), doc.get("release") if "publication" not in doc else None, doc.get("previous")):
        if isinstance(candidate, str) and candidate and client.head_object(_release_key(dashboard, candidate))[0]:
            return candidate
    return None


def publish(
    client: R2Client,
    dashboard: str,
    site_dir: Path,
    verify_url: str | None = None,
    verify_anon_rejected: bool = False,
    auth_headers: dict[str, str] | None = None,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
) -> dict[str, object]:
    # A private dashboard is always checked for anonymous rejection, flag or no flag.
    verify_anon_rejected = verify_anon_rejected or dashboard in PRIVATE_DASHBOARDS
    auth_headers = dict(auth_headers or {})
    _require_verifiable(dashboard, verify_url, verify_anon_rejected, auth_headers)
    release_id, files_meta, blobs = scan_site(site_dir)

    uploaded = 0
    skipped = 0
    uploaded_bytes = 0

    def ensure_blob(digest: str, path: Path) -> tuple[bool, int]:
        key = f"blobs/{digest}"
        size = path.stat().st_size
        exists, remote_size = client.head_object(key)
        if exists and remote_size == size:
            return False, size
        client.upload_file(key, path, guess_content_type(path.name), size)
        return True, size

    # Upload smaller files concurrently, large multipart files one at a time
    # so memory and connection concurrency stay bounded.
    small = [(d, p) for d, p in blobs.items() if p.stat().st_size <= SINGLE_PUT_LIMIT]
    large = [(d, p) for d, p in blobs.items() if p.stat().st_size > SINGLE_PUT_LIMIT]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(ensure_blob, d, p) for d, p in small]
        for fut in as_completed(futs):
            did_upload, sz = fut.result()
            if did_upload:
                uploaded += 1
                uploaded_bytes += sz
            else:
                skipped += 1

    for d, p in large:
        did_upload, sz = ensure_blob(d, p)
        if did_upload:
            uploaded += 1
            uploaded_bytes += sz
        else:
            skipped += 1

    current_key = f"{dashboard}/current.json"
    previous_bytes = client.get_object(current_key)
    previous = _recorded_publication(client, dashboard, _load_manifest(previous_bytes))

    now = _utcnow()
    publication = make_publication_id(release_id, files_meta, now)
    release_key = _release_key(dashboard, publication)
    manifest = {
        "format": MANIFEST_FORMAT,
        "dashboard": dashboard,
        "release": release_id,
        "publication": publication,
        "previous": previous,
        "published_utc": now.isoformat(),
        "verification": "live" if verify_url else "none",
        "files": files_meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # Switch, verify, and only then record. A publication that fails
    # verification leaves no manifest under releases/, so rollback cannot
    # select it.
    client.put_object(current_key, manifest_bytes, content_type="application/json")
    if verify_url:
        try:
            verify_live(
                verify_url,
                expected_release_sha=str(files_meta["release.json"]["sha256"]),
                expected_index_sha=str(files_meta["index.html"]["sha256"]),
                verify_anon_rejected=verify_anon_rejected,
                auth_headers=auth_headers,
            )
        except BaseException:
            if previous_bytes is not None:
                client.put_object(current_key, previous_bytes, content_type="application/json")
            else:
                client.delete_object(current_key)
            raise
    client.put_object(release_key, manifest_bytes, content_type="application/json")

    # Prune old manifests: keep the newest `keep_releases`, and always this
    # publication and the one rollback would select. Publication IDs start
    # with their UTC time, so name order is publication order.
    pruned = 0
    if keep_releases > 0:
        rel_keys = sorted(client.list_keys(f"{dashboard}/releases/"))
        protected = {release_key}
        if previous:
            protected.add(_release_key(dashboard, previous))
        to_prune = rel_keys[:-keep_releases] if len(rel_keys) > keep_releases else []
        for old_key in to_prune:
            if old_key not in protected:
                client.delete_object(old_key)
                pruned += 1

    return {
        "ok": True,
        "dashboard": dashboard,
        "release": release_id,
        "publication": publication,
        "previous": previous,
        "verification": manifest["verification"],
        "file_count": len(files_meta),
        "blobs_uploaded": uploaded,
        "blobs_reused": skipped,
        "uploaded_bytes": uploaded_bytes,
        "manifests_pruned": pruned,
    }


def rollback(
    client: R2Client,
    dashboard: str,
    target_release: str | None = None,
    verify_url: str | None = None,
    verify_anon_rejected: bool = False,
    auth_headers: dict[str, str] | None = None,
) -> dict[str, object]:
    """Make the previous verified publication (or the one named) current again.

    The previous publication is the one recorded in the current manifest, not
    a guess from names. The restored manifest carries its own predecessor, so
    a second rollback goes one step further back and never returns to the
    publication just rolled back from.
    """
    verify_anon_rejected = verify_anon_rejected or dashboard in PRIVATE_DASHBOARDS
    auth_headers = dict(auth_headers or {})
    _require_verifiable(dashboard, verify_url, verify_anon_rejected, auth_headers)

    current_key = f"{dashboard}/current.json"
    current_bytes = client.get_object(current_key)
    current_doc = _load_manifest(current_bytes) or {}
    current_id = current_doc.get("publication") or current_doc.get("release")

    target = target_release
    if not target:
        target = current_doc.get("previous")
        if not target:
            raise RuntimeError(
                f"No previous release recorded for {dashboard}. "
                "Run `list` and name a publication with --to."
            )
    if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", target):
        raise RuntimeError("Invalid publication ID")
    if target == current_id:
        raise RuntimeError(f"{target} is already the current publication for {dashboard}")

    chosen_key = _release_key(dashboard, target)
    target_bytes = client.get_object(chosen_key)
    if not target_bytes:
        raise RuntimeError(f"Release manifest not found (never verified, or pruned): {chosen_key}")
    target_doc = _load_manifest(target_bytes) or {}
    if target_doc.get("dashboard") != dashboard:
        raise RuntimeError(f"{chosen_key} is not a {dashboard} manifest")
    client.put_object(current_key, target_bytes, content_type="application/json")

    if verify_url:
        try:
            verify_live(
                verify_url,
                expected_release_sha=str(target_doc["files"]["release.json"]["sha256"]),
                expected_index_sha=str(target_doc["files"]["index.html"]["sha256"]),
                verify_anon_rejected=verify_anon_rejected,
                auth_headers=auth_headers,
            )
        except BaseException:
            if current_bytes is not None:
                client.put_object(current_key, current_bytes, content_type="application/json")
            raise

    return {
        "ok": True,
        "dashboard": dashboard,
        "rolled_back_from": current_id,
        "release": target_doc.get("release"),
        "publication": target,
        "verification": "live" if verify_url else "none",
    }


def publish_stats(
    client: R2Client,
    dashboard: str,
    stats_path: Path,
) -> dict[str, object]:
    """Upload a dashboard's private stats JSON to <dashboard>/stats.json.

    Stored strictly outside <dashboard>/current.json (manifest.files) and blobs/,
    so public site paths and blob GC never see or touch it.
    """
    if not stats_path.is_file():
        raise ValueError(f"Stats file does not exist: {stats_path}")
    raw = stats_path.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("Stats payload must be a JSON object")
    if doc.get("dashboard") != dashboard:
        raise ValueError(
            f"Stats payload dashboard {doc.get('dashboard')!r} does not match --dashboard {dashboard!r}"
        )
    key = f"{dashboard}/stats.json"
    client.put_object(key, raw, content_type="application/json; charset=utf-8")
    return {
        "ok": True,
        "dashboard": dashboard,
        "bucket": getattr(client, "bucket", None),
        "key": key,
        "bytes": len(raw),
    }


def list_publications(client: R2Client, dashboard: str) -> dict[str, object]:
    current = _load_manifest(client.get_object(f"{dashboard}/current.json")) or {}
    publications = []
    for key in sorted(client.list_keys(f"{dashboard}/releases/")):
        doc = _load_manifest(client.get_object(key)) or {}
        publications.append(
            {
                "publication": Path(key).stem,
                "release": doc.get("release"),
                "published_utc": doc.get("published_utc"),
                "previous": doc.get("previous"),
            }
        )
    return {
        "dashboard": dashboard,
        "current": current.get("publication") or current.get("release"),
        "current_release": current.get("release"),
        "rollback_target": current.get("previous"),
        "publications": publications,
    }


_MANIFEST_KEY = re.compile(r"[^/]+/(?:current|releases/[^/]+)\.json")
_BLOB_KEY = re.compile(r"blobs/([0-9a-f]{64})")


def collect_garbage(
    client: R2Client,
    min_age_hours: float = GC_MIN_AGE_HOURS,
    delete: bool = False,
) -> dict[str, object]:
    """Delete blobs that no manifest in the bucket refers to.

    Blobs are shared by every dashboard in the bucket, so every manifest in
    the bucket is read first, and any that cannot be read stops the run.
    Blobs younger than min_age_hours are kept (a publish in progress uploads
    its blobs before its manifest), as is anything whose age is unknown.
    Reports only, unless delete is set. Do not run it during a publish.
    """
    objects = client.list_objects("")
    manifest_keys = [key for key, _ in objects if _MANIFEST_KEY.fullmatch(key)]
    if not any(key.endswith("/current.json") for key in manifest_keys):
        raise RuntimeError("No current.json found in the bucket; refusing to collect anything")

    referenced: set[str] = set()
    for key in manifest_keys:
        data = client.get_object(key)
        if data is None:
            raise RuntimeError(f"Manifest disappeared during collection: {key}")
        files = (_load_manifest(data) or {}).get("files")
        if not isinstance(files, dict):
            raise RuntimeError(f"Manifest has no file list: {key}")
        for entry in files.values():
            digest = entry.get("sha256") if isinstance(entry, dict) else None
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise RuntimeError(f"Manifest has a malformed entry: {key}")
            referenced.add(digest)

    cutoff = _utcnow() - datetime.timedelta(hours=min_age_hours)
    unreferenced: list[str] = []
    kept_young = 0
    blob_count = 0
    for key, modified in objects:
        match = _BLOB_KEY.fullmatch(key)
        if not match:
            continue
        blob_count += 1
        if match.group(1) in referenced:
            continue
        if modified is None or modified > cutoff:
            kept_young += 1
            continue
        unreferenced.append(key)

    if delete:
        for key in unreferenced:
            client.delete_object(key)
    return {
        "ok": True,
        "bucket": getattr(client, "bucket", None),
        "manifests": len(manifest_keys),
        "blobs": blob_count,
        "referenced": len(referenced),
        "unreferenced": len(unreferenced),
        "kept_too_young": kept_young,
        "deleted": len(unreferenced) if delete else 0,
        "dry_run": not delete,
    }


def bucket_for(dashboard: str, env: dict[str, str], bucket_override: str | None = None) -> str:
    """The bucket a dashboard lives in. Private and public dashboards never share one."""
    public = (env.get("R2_BUCKET") or DEFAULT_BUCKET).strip()
    private = (env.get("R2_PRIVATE_BUCKET") or DEFAULT_PRIVATE_BUCKET).strip()
    if public == private:
        raise ValueError("R2_BUCKET and R2_PRIVATE_BUCKET must be different buckets")
    is_private = dashboard in PRIVATE_DASHBOARDS
    bucket = (bucket_override or (private if is_private else public)).strip()
    if is_private and bucket == public:
        raise ValueError(f"{dashboard} is private and must not be published to the public bucket {public}")
    if not is_private and bucket == private:
        raise ValueError(f"{dashboard} is public and must not be published to the private bucket")
    return bucket


def client_from_env(env: dict[str, str], dashboard: str, bucket_override: str | None = None) -> R2Client:
    account_id = env.get("R2_ACCOUNT_ID", "").strip()
    access_key = env.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = env.get("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = bucket_for(dashboard, env, bucket_override)
    missing = [
        name
        for name, val in (
            ("R2_ACCOUNT_ID", account_id),
            ("R2_ACCESS_KEY_ID", access_key),
            ("R2_SECRET_ACCESS_KEY", secret_key),
        )
        if not val
    ]
    if missing:
        raise ValueError(f"Missing R2 credentials: {', '.join(missing)}")
    proxy_env = {**os.environ, **env} if any(k in env for k in _PROXY_ENV_KEYS) else None
    return R2Client(account_id, access_key, secret_key, bucket, env=proxy_env)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="mode", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dashboard", required=True, choices=("airo", "eeai", "rsi"))
        p.add_argument("--env-file", type=Path, help="Private env file holding R2_* credentials")
        p.add_argument(
            "--bucket",
            help="Override the bucket (default: R2_BUCKET or fri-sites; R2_PRIVATE_BUCKET or fri-sites-private for eeai)",
        )

    def add_verify(p: argparse.ArgumentParser) -> None:
        p.add_argument("--verify-url", help="Public or preview URL to verify after switching")
        p.add_argument(
            "--verify-anon-rejected",
            action="store_true",
            help="Require anonymous requests to be rejected. Always on for eeai; needs verification credentials.",
        )

    pub = sub.add_parser("publish", help="Upload a verified static site and switch current.json atomically")
    add_common(pub)
    add_verify(pub)
    pub.add_argument("--keep-releases", type=int, default=DEFAULT_KEEP_RELEASES)
    pub.add_argument("site", type=Path, help="Verified static site directory")

    rb = sub.add_parser("rollback", help="Switch current.json back to the previous (or named) verified publication")
    add_common(rb)
    add_verify(rb)
    rb.add_argument("--to", dest="target_release", help="Publication ID to restore, as shown by `list`")

    ls = sub.add_parser("list", help="List the verified publications of a dashboard")
    add_common(ls)

    gc = sub.add_parser("gc", help="Report (or delete) blobs no manifest refers to, in the bucket holding --dashboard")
    add_common(gc)
    gc.add_argument("--min-age-hours", type=float, default=GC_MIN_AGE_HOURS)
    gc.add_argument("--delete", action="store_true", help="Delete the unreferenced blobs (default: report only)")

    st = sub.add_parser("publish-stats", help="Upload <dashboard>/stats.json outside public site manifests")
    add_common(st)
    st.add_argument("stats_file", type=Path, help="Sanitized stats JSON file produced by stats_builder.py")

    args = ap.parse_args(argv)
    env = load_env_file(args.env_file)
    client = client_from_env(env, args.dashboard, bucket_override=args.bucket)

    if args.mode == "publish":
        result = publish(
            client,
            dashboard=args.dashboard,
            site_dir=args.site,
            verify_url=args.verify_url,
            verify_anon_rejected=args.verify_anon_rejected,
            auth_headers=verification_credentials(env),
            keep_releases=args.keep_releases,
        )
    elif args.mode == "rollback":
        result = rollback(
            client,
            dashboard=args.dashboard,
            target_release=args.target_release,
            verify_url=args.verify_url,
            verify_anon_rejected=args.verify_anon_rejected,
            auth_headers=verification_credentials(env),
        )
    elif args.mode == "list":
        result = list_publications(client, args.dashboard)
    elif args.mode == "publish-stats":
        result = publish_stats(client, dashboard=args.dashboard, stats_path=args.stats_file)
    else:
        if args.min_age_hours < 1:
            ap.error("--min-age-hours must be at least 1")
        result = collect_garbage(client, min_age_hours=args.min_age_hours, delete=args.delete)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
