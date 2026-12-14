#!/usr/bin/env python3
"""Thin `fri-forecast` CLI client for `fri-forecastd`.

100% Python stdlib — zero forecasting API keys, zero third-party or server
dependencies. Can be installed via `fri-forecaster` (`fri-forecast`) or copied
as a single standalone script onto `cos-main`.

Credentials/config are read from environment variables or
`~/.config/fri-forecast-client/env` (override path with `FRI_FORECAST_CLIENT_ENV`):
  - `FORECAST_API_URL`         (e.g. https://forecast.<utility-domain>)
  - `CF_ACCESS_CLIENT_ID`      (Cloudflare Access Service Token ID)
  - `CF_ACCESS_CLIENT_SECRET`  (Cloudflare Access Service Token secret)
  - `CF_ACCESS_JWT_ASSERTION`  (optional; for direct JWT / local tests)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CLIENT_ENV_PATH = Path.home() / ".config" / "fri-forecast-client" / "env"
TERMINAL_STATUSES = frozenset({"succeeded", "partial", "failed", "canceled", "expired"})
TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})


class ClientAPIError(RuntimeError):
    """Non-2xx API error returned by `fri-forecastd`."""

    def __init__(self, status_code: int, payload: dict | str):
        self.status_code = status_code
        self.payload = payload
        msg = payload.get("message") if isinstance(payload, dict) else str(payload)
        super().__init__(f"HTTP {status_code}: {msg or payload}")


def parse_env_file(path: str | Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def load_client_config(env_path: str | Path | None = None, *, environ: dict[str, str] | None = None) -> dict[str, str]:
    env_map = os.environ if environ is None else environ
    path = Path(env_path or env_map.get("FRI_FORECAST_CLIENT_ENV") or DEFAULT_CLIENT_ENV_PATH).expanduser()
    file_vals = parse_env_file(path)

    def _get(name: str) -> str:
        return (env_map.get(name) or file_vals.get(name) or "").strip()

    api_url = _get("FORECAST_API_URL").rstrip("/")
    if not api_url:
        raise ValueError(
            f"FORECAST_API_URL is not set (checked environment and {path}). "
            "Configure FORECAST_API_URL, CF_ACCESS_CLIENT_ID, and CF_ACCESS_CLIENT_SECRET."
        )
    return {
        "api_url": api_url,
        "client_id": _get("CF_ACCESS_CLIENT_ID"),
        "client_secret": _get("CF_ACCESS_CLIENT_SECRET"),
        "jwt_assertion": _get("CF_ACCESS_JWT_ASSERTION"),
    }


class ForecastClient:
    """Stdlib HTTP client for `fri-forecastd`."""

    def __init__(
        self,
        api_url: str,
        *,
        client_id: str = "",
        client_secret: str = "",
        jwt_assertion: str = "",
        timeout: float = 30.0,
    ):
        self.api_url = api_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.jwt_assertion = jwt_assertion
        self.timeout = float(timeout)

    def _headers(self, *, content_type: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "fri-forecast-cli/1.0",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if self.client_id:
            headers["CF-Access-Client-Id"] = self.client_id
        if self.client_secret:
            headers["CF-Access-Client-Secret"] = self.client_secret
        if self.jwt_assertion:
            headers["Cf-Access-Jwt-Assertion"] = self.jwt_assertion
        return headers

    def _request_json(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"{self.api_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(content_type="application/json" if body is not None else None),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
            raise ClientAPIError(exc.code, payload) from None

    def _download_bytes(self, path: str) -> bytes:
        url = f"{self.api_url}{path}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 300.0)) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
            raise ClientAPIError(exc.code, payload) from None

    def download_artifact_to(self, job_id: str, name: str, dest: str | Path) -> int:
        """Stream a job artifact directly to disk (handles multi-MB workspace.tar.gz cleanly)."""
        path = f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/artifacts/{urllib.parse.quote(name, safe='')}"
        url = f"{self.api_url}{path}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 300.0)) as resp, dest_path.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    total += len(chunk)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw
            raise ClientAPIError(exc.code, payload) from None
        return total

    def health(self) -> dict:
        _, data = self._request_json("GET", "/v1/health")
        return data

    def usage(self, *, month: str | None = None) -> dict:
        qs = f"?{urllib.parse.urlencode({'month': month})}" if month else ""
        _, data = self._request_json("GET", f"/v1/usage{qs}")
        return data

    def estimate(self, spec: dict) -> dict:
        _, data = self._request_json("POST", "/v1/jobs/estimate", spec)
        return data

    def submit(self, spec: dict) -> dict:
        payload = json.loads(json.dumps(spec))
        _, data = self._request_json("POST", "/v1/jobs", payload)
        return data

    def list_jobs(self, *, project: str | None = None, status: str | None = None, limit: int | None = None) -> dict:
        params: dict[str, str] = {}
        if project:
            params["project"] = project
        if status:
            params["status"] = status
        if limit is not None:
            params["limit"] = str(int(limit))
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        _, data = self._request_json("GET", f"/v1/jobs{qs}")
        return data

    def status(self, job_id: str) -> dict:
        _, data = self._request_json("GET", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}")
        return data

    def cancel(self, job_id: str) -> dict:
        _, data = self._request_json("POST", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/cancel")
        return data

    def result(self, job_id: str) -> dict:
        _, data = self._request_json("GET", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/result")
        return data

    def artifact(self, job_id: str, name: str) -> bytes:
        return self._download_bytes(
            f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}/artifacts/{urllib.parse.quote(name, safe='')}"
        )

    def wait_for_job(
        self,
        job_id: str,
        *,
        poll_interval: float = 5.0,
        max_poll_interval: float = 30.0,
        sleep_fn=time.sleep,
        on_update=None,
    ) -> dict:
        """Poll `GET /v1/jobs/{job_id}` with exponential backoff (5s -> 30s), tolerating transient network faults."""
        interval = max(0.05, float(poll_interval))
        max_interval = max(interval, float(max_poll_interval))
        last_summary = None
        while True:
            try:
                info = self.status(job_id)
            except ClientAPIError as exc:
                if exc.status_code not in TRANSIENT_HTTP_STATUSES:
                    raise
                if on_update:
                    on_update(f"transient HTTP {exc.status_code}; retrying in {interval:.1f}s")
                sleep_fn(interval)
                interval = min(max_interval, interval * 1.5)
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if on_update:
                    on_update(f"transient network error ({type(exc).__name__}); retrying in {interval:.1f}s")
                sleep_fn(interval)
                interval = min(max_interval, interval * 1.5)
                continue

            status = info.get("status")
            done_models = sum(1 for m in (info.get("models") or []) if m.get("status") == "succeeded")
            total_models = len(info.get("models") or [])
            progress = "incomplete" if info.get("model_read_error") else f"{done_models}/{total_models}"
            summary = f"job={job_id} status={status} models={progress} cost=${info.get('total_cost_usd', 0):.4f}"
            if on_update and summary != last_summary:
                on_update(summary)
                last_summary = summary

            if status in TERMINAL_STATUSES:
                return info

            sleep_fn(interval)
            interval = min(max_interval, interval * 1.5)


def _write_json_output(data: dict, out_path: str | None) -> None:
    text = json.dumps(data, indent=2) + "\n"
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fri-forecast", description="Thin CLI for the FRI forecast-prod job service")
    ap.add_argument("--env-file", default=None, help="Path to client env file (default ~/.config/fri-forecast-client/env)")
    ap.add_argument("--api-url", default=None, help="Override FORECAST_API_URL")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="Check service health, Rule B panel, and key names")

    p_usage = sub.add_parser("usage", help="Show monthly spend, remaining budget, active jobs, and per-project cost")
    p_usage.add_argument("--month", default=None, help="Optional UTC month in YYYY-MM format")

    p_est = sub.add_parser("estimate", help="Free preflight validation, Rule B panel, and USD cost estimate")
    p_est.add_argument("spec", help="Path to ForecastJobSpec JSON file")

    p_sub = sub.add_parser("submit", help="Submit a ForecastJobSpec JSON file")
    p_sub.add_argument("spec", help="Path to ForecastJobSpec JSON file")
    p_sub.add_argument("--wait", action="store_true", help="Poll until terminal status and fetch canonical result")
    p_sub.add_argument("--out", default=None, help="Write JSON output/result to file path")
    p_sub.add_argument(
        "--workspace-out",
        default=None,
        help="With --wait, also download workspace.tar.gz artifact to this path when available",
    )
    p_sub.add_argument("--poll-interval", type=float, default=5.0, help="Initial poll interval in seconds (default 5)")
    p_sub.add_argument("--max-poll-interval", type=float, default=30.0, help="Max backoff poll interval in seconds (default 30)")

    p_list = sub.add_parser("list", help="List caller's jobs")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--limit", type=int, default=50)

    p_status = sub.add_parser("status", help="Show job status and per-model progress")
    p_status.add_argument("job_id")

    p_res = sub.add_parser("result", help="Fetch canonical result JSON for a completed job")
    p_res.add_argument("job_id")
    p_res.add_argument("--out", default=None, help="Write result JSON to file path")

    p_art = sub.add_parser(
        "artifact",
        help="Download a job artifact (result.csv, evidence.json, events.jsonl, bundle.zip, workspace.tar.gz)",
    )
    p_art.add_argument("job_id")
    p_art.add_argument("name")
    p_art.add_argument("--out", required=True, help="Destination file path")

    p_can = sub.add_parser("cancel", help="Cancel a queued or running job")
    p_can.add_argument("job_id")

    args = ap.parse_args(argv)

    try:
        cfg = load_client_config(args.env_file)
    except ValueError as exc:
        if args.api_url:
            cfg = {"api_url": args.api_url.rstrip("/"), "client_id": "", "client_secret": "", "jwt_assertion": ""}
        else:
            sys.stderr.write(f"error: {exc}\n")
            return 2

    if args.api_url:
        cfg["api_url"] = args.api_url.rstrip("/")

    client = ForecastClient(
        cfg["api_url"],
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        jwt_assertion=cfg["jwt_assertion"],
    )

    try:
        if args.cmd == "health":
            _write_json_output(client.health(), None)
            return 0

        if args.cmd == "usage":
            _write_json_output(client.usage(month=args.month), None)
            return 0

        if args.cmd == "estimate":
            spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
            _write_json_output(client.estimate(spec), None)
            return 0

        if args.cmd == "submit":
            spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
            resp = client.submit(spec)
            if not args.wait:
                _write_json_output(resp, args.out)
                return 0
            job_id = resp["job_id"]
            sys.stderr.write(f"submitted {job_id} (status={resp.get('status')}, est=${resp.get('estimated_cost_usd')})\n")
            if resp.get("status") == "pending_approval" and resp.get("approve_url"):
                sys.stderr.write(
                    f"approval required: {resp['approve_url']} "
                    f"(expires {resp.get('approval_expires_at', 'in ~15 min')})\n"
                )
            final_info = client.wait_for_job(
                job_id,
                poll_interval=args.poll_interval,
                max_poll_interval=args.max_poll_interval,
                on_update=lambda line: sys.stderr.write(line + "\n"),
            )
            final_status = final_info.get("status")
            try:
                output = client.result(job_id)
            except ClientAPIError:
                output = final_info
            _write_json_output(output, args.out)
            if args.workspace_out and "workspace.tar.gz" in (final_info.get("artifacts") or []):
                nbytes = client.download_artifact_to(job_id, "workspace.tar.gz", args.workspace_out)
                sys.stderr.write(f"wrote {nbytes} bytes to {args.workspace_out}\n")
            if final_status == "succeeded":
                return 0
            if final_status == "partial":
                return 2
            return 1

        if args.cmd == "list":
            _write_json_output(client.list_jobs(project=args.project, status=args.status, limit=args.limit), None)
            return 0

        if args.cmd == "status":
            _write_json_output(client.status(args.job_id), None)
            return 0

        if args.cmd == "result":
            _write_json_output(client.result(args.job_id), args.out)
            return 0

        if args.cmd == "artifact":
            nbytes = client.download_artifact_to(args.job_id, args.name, args.out)
            sys.stderr.write(f"wrote {nbytes} bytes to {args.out}\n")
            return 0

        if args.cmd == "cancel":
            _write_json_output(client.cancel(args.job_id), None)
            return 0
    except ClientAPIError as exc:
        if isinstance(exc.payload, dict):
            sys.stderr.write(json.dumps(exc.payload, indent=2) + "\n")
        else:
            sys.stderr.write(f"error: {exc}\n")
        return 1
    except (OSError, ValueError, urllib.error.URLError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
