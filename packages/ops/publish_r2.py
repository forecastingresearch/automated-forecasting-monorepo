#!/usr/bin/env python3
"""Publish verified static dashboard releases to Cloudflare R2 with atomic pointer switching.

Storage layout in the R2 bucket:
  blobs/<sha256>                        content-addressed immutable files
  <dashboard>/releases/<release>.json   release manifest (path -> sha256, size, content_type)
  <dashboard>/current.json              active release manifest read by the Worker

Credentials are read from --env-file (chmod 600) or environment variables:
  R2_ACCOUNT_ID          Cloudflare account ID
  R2_ACCESS_KEY_ID       R2 S3 API access key ID
  R2_SECRET_ACCESS_KEY   R2 S3 API secret access key
  R2_BUCKET              R2 bucket name (default: fri-sites)
  R2_VERIFY_TOKEN        Optional bearer token for verifying Access-protected dashboards (EEAI)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
from pathlib import Path
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

SINGLE_PUT_LIMIT = 50 * 1024 * 1024  # 50 MiB
MULTIPART_CHUNK_SIZE = 64 * 1024 * 1024  # 64 MiB
HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_BUCKET = "fri-sites"
DEFAULT_KEEP_RELEASES = 5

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


class R2Client:
    """Minimal stdlib S3-compatible client for Cloudflare R2."""

    def __init__(self, account_id: str, access_key: str, secret_key: str, bucket: str, timeout: int = 120):
        self.account_id = account_id
        self.access_key = access_key
        self.secret_key = secret_key
        self.bucket = bucket
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.timeout = timeout
        self._ssl_ctx = ssl.create_default_context()

    def _request(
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

        conn = http.client.HTTPSConnection(self.host, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.request(method, path, body=body if body else None, headers=req_headers)
            resp = conn.getresponse()
            resp_body = resp.read() if method != "HEAD" else b""
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, resp_body
        finally:
            conn.close()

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
                raise RuntimeError(f"CompleteMultipartUpload {key} failed ({st}): {rbody[:300]!r}")
        except BaseException:
            try:
                self._request("DELETE", key, query=[("uploadId", upload_id)])
            except Exception:
                pass
            raise

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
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
                    keys.append(key_el.text)
            trunc = root.find("s3:IsTruncated", ns)
            if trunc is None:
                trunc = root.find("IsTruncated")
            if trunc is None or (trunc.text or "").lower() != "true":
                break
            next_el = root.find("s3:NextContinuationToken", ns)
            if next_el is None:
                next_el = root.find("NextContinuationToken")
            if next_el is None or not next_el.text:
                break
            token = next_el.text
        return keys

    def delete_object(self, key: str) -> None:
        status, _, body = self._request("DELETE", key)
        if status not in (200, 204, 404):
            raise RuntimeError(f"DELETE {key} failed ({status}): {body[:200]!r}")


def verify_live(
    verify_url: str,
    expected_release_sha: str,
    expected_index_sha: str,
    verify_anon_rejected: bool = False,
    bearer_token: str | None = None,
    timeout: int = 30,
) -> None:
    base = verify_url.rstrip("/")

    def fetch(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        req_headers = {"User-Agent": "fri-dashboard-publisher/1.0", **headers}
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    if verify_anon_rejected:
        status, _ = fetch(f"{base}/release.json", {"Cache-Control": "no-cache"})
        if status not in (401, 403, 302):
            raise RuntimeError(
                f"Anonymous request to protected dashboard returned HTTP {status} (expected 401/403/302)"
            )

    headers = {"Cache-Control": "no-cache"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    elif verify_anon_rejected:
        # Without a bearer token, anonymous rejection was already verified; cannot fetch content.
        return

    st_rel, rel_bytes = fetch(f"{base}/release.json", headers)
    if st_rel != 200:
        raise RuntimeError(f"Verification GET {base}/release.json returned HTTP {st_rel}")
    actual_rel_sha = hashlib.sha256(rel_bytes).hexdigest()
    if actual_rel_sha != expected_release_sha:
        raise RuntimeError(
            f"Served release.json digest mismatch: got {actual_rel_sha}, expected {expected_release_sha}"
        )

    st_idx, idx_bytes = fetch(f"{base}/index.html", headers)
    if st_idx != 200:
        raise RuntimeError(f"Verification GET {base}/index.html returned HTTP {st_idx}")
    actual_idx_sha = hashlib.sha256(idx_bytes).hexdigest()
    if actual_idx_sha != expected_index_sha:
        raise RuntimeError(
            f"Served index.html digest mismatch: got {actual_idx_sha}, expected {expected_index_sha}"
        )


def publish(
    client: R2Client,
    dashboard: str,
    site_dir: Path,
    verify_url: str | None = None,
    verify_anon_rejected: bool = False,
    bearer_token: str | None = None,
    keep_releases: int = DEFAULT_KEEP_RELEASES,
) -> dict[str, object]:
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

    manifest = {
        "format": 1,
        "dashboard": dashboard,
        "release": release_id,
        "published_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "files": files_meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    current_key = f"{dashboard}/current.json"
    release_key = f"{dashboard}/releases/{release_id}.json"
    previous_bytes = client.get_object(current_key)

    client.put_object(release_key, manifest_bytes, content_type="application/json")
    client.put_object(current_key, manifest_bytes, content_type="application/json")

    if verify_url:
        try:
            verify_live(
                verify_url,
                expected_release_sha=str(files_meta["release.json"]["sha256"]),
                expected_index_sha=str(files_meta["index.html"]["sha256"]),
                verify_anon_rejected=verify_anon_rejected,
                bearer_token=bearer_token,
            )
        except BaseException:
            if previous_bytes is not None:
                client.put_object(current_key, previous_bytes, content_type="application/json")
            else:
                client.delete_object(current_key)
            raise

    # Prune old release manifests (keep newest `keep_releases` + current/previous).
    if keep_releases > 0:
        rel_keys = sorted(client.list_keys(f"{dashboard}/releases/"))
        protected = {release_key}
        if previous_bytes is not None:
            try:
                prev_rel = json.loads(previous_bytes.decode("utf-8")).get("release")
                if prev_rel:
                    protected.add(f"{dashboard}/releases/{prev_rel}.json")
            except Exception:
                pass
        to_prune = rel_keys[:-keep_releases] if len(rel_keys) > keep_releases else []
        for old_key in to_prune:
            if old_key not in protected:
                client.delete_object(old_key)

    return {
        "ok": True,
        "dashboard": dashboard,
        "release": release_id,
        "file_count": len(files_meta),
        "blobs_uploaded": uploaded,
        "blobs_reused": skipped,
        "uploaded_bytes": uploaded_bytes,
    }


def rollback(
    client: R2Client,
    dashboard: str,
    target_release: str | None = None,
    verify_url: str | None = None,
    verify_anon_rejected: bool = False,
    bearer_token: str | None = None,
) -> dict[str, object]:
    current_key = f"{dashboard}/current.json"
    current_bytes = client.get_object(current_key)
    current_rel = None
    if current_bytes:
        current_rel = json.loads(current_bytes.decode("utf-8")).get("release")

    if target_release:
        chosen_key = f"{dashboard}/releases/{target_release}.json"
    else:
        rel_keys = sorted(client.list_keys(f"{dashboard}/releases/"))
        candidates = [k for k in rel_keys if not current_rel or k != f"{dashboard}/releases/{current_rel}.json"]
        if not candidates:
            raise RuntimeError(f"No previous release available to roll back for {dashboard}")
        chosen_key = candidates[-1]

    target_bytes = client.get_object(chosen_key)
    if not target_bytes:
        raise RuntimeError(f"Release manifest not found: {chosen_key}")
    target_doc = json.loads(target_bytes.decode("utf-8"))
    client.put_object(current_key, target_bytes, content_type="application/json")

    if verify_url:
        try:
            verify_live(
                verify_url,
                expected_release_sha=str(target_doc["files"]["release.json"]["sha256"]),
                expected_index_sha=str(target_doc["files"]["index.html"]["sha256"]),
                verify_anon_rejected=verify_anon_rejected,
                bearer_token=bearer_token,
            )
        except BaseException:
            if current_bytes is not None:
                client.put_object(current_key, current_bytes, content_type="application/json")
            raise

    return {
        "ok": True,
        "dashboard": dashboard,
        "rolled_back_from": current_rel,
        "release": target_doc.get("release"),
    }


def client_from_env(env: dict[str, str], bucket_override: str | None = None) -> R2Client:
    account_id = env.get("R2_ACCOUNT_ID", "").strip()
    access_key = env.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = env.get("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = (bucket_override or env.get("R2_BUCKET") or DEFAULT_BUCKET).strip()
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
    return R2Client(account_id, access_key, secret_key, bucket)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="mode", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dashboard", required=True, choices=("airo", "eeai", "rsi"))
        p.add_argument("--env-file", type=Path, help="Private env file holding R2_* credentials")
        p.add_argument("--bucket", help="Override R2 bucket name (default from R2_BUCKET or fri-sites)")

    pub = sub.add_parser("publish", help="Upload a verified static site and switch current.json atomically")
    add_common(pub)
    pub.add_argument("--verify-url", help="Public or preview URL to verify after switching")
    pub.add_argument(
        "--verify-anon-rejected",
        action="store_true",
        help="Require anonymous requests to verify-url to be rejected (for Access-gated dashboards like EEAI)",
    )
    pub.add_argument("--keep-releases", type=int, default=DEFAULT_KEEP_RELEASES)
    pub.add_argument("site", type=Path, help="Verified static site directory")

    rb = sub.add_parser("rollback", help="Switch current.json back to the previous (or named) release")
    add_common(rb)
    rb.add_argument("--to", dest="target_release", help="Specific release ID to restore")
    rb.add_argument("--verify-url", help="Public or preview URL to verify after rollback")
    rb.add_argument("--verify-anon-rejected", action="store_true")

    ls = sub.add_parser("list", help="List available release manifests for a dashboard")
    add_common(ls)

    args = ap.parse_args(argv)
    env = load_env_file(args.env_file)
    client = client_from_env(env, bucket_override=args.bucket)

    if args.mode == "publish":
        result = publish(
            client,
            dashboard=args.dashboard,
            site_dir=args.site,
            verify_url=args.verify_url,
            verify_anon_rejected=args.verify_anon_rejected,
            bearer_token=env.get("R2_VERIFY_TOKEN") or None,
            keep_releases=args.keep_releases,
        )
        print(json.dumps(result))
        return 0

    if args.mode == "rollback":
        result = rollback(
            client,
            dashboard=args.dashboard,
            target_release=args.target_release,
            verify_url=args.verify_url,
            verify_anon_rejected=args.verify_anon_rejected,
            bearer_token=env.get("R2_VERIFY_TOKEN") or None,
        )
        print(json.dumps(result))
        return 0

    if args.mode == "list":
        cur_bytes = client.get_object(f"{args.dashboard}/current.json")
        cur_rel = json.loads(cur_bytes.decode("utf-8")).get("release") if cur_bytes else None
        rels = [
            Path(k).stem for k in sorted(client.list_keys(f"{args.dashboard}/releases/"))
        ]
        print(json.dumps({"dashboard": args.dashboard, "current": cur_rel, "releases": rels}))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
