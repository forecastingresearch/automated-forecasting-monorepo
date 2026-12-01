"""Unit tests for packages/ops/publish_r2.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

OPS_DIR = Path(__file__).resolve().parents[1]
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

import publish_r2  # noqa: E402


class FakeR2Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.upload_calls: list[str] = []

    def head_object(self, key: str) -> tuple[bool, int]:
        if key in self.objects:
            return True, len(self.objects[key])
        return False, 0

    def get_object(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def put_object(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.objects[key] = data

    def upload_file(self, key: str, path: Path, content_type: str, size: int) -> None:
        self.upload_calls.append(key)
        self.objects[key] = path.read_bytes()

    def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)


def make_site(root: Path, release_id: str, html: str, csv_text: str = "a,b\n1,2\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(html, encoding="utf-8")
    (root / "release.json").write_text(json.dumps({"release": release_id}), encoding="utf-8")
    (root / "forecasts.csv").write_text(csv_text, encoding="utf-8")
    return root


class PublishR2Tests(unittest.TestCase):
    def test_publish_deduplicates_unchanged_blobs_and_switches_atomically(self) -> None:
        client = FakeR2Client()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            s1 = make_site(tmp_path / "s1", "20261130T010000-aaaa", "<h1>v1</h1>")
            r1 = publish_r2.publish(client, "airo", s1)
            self.assertEqual(r1["blobs_uploaded"], 3)
            self.assertEqual(r1["blobs_reused"], 0)

            # Second deploy changes index.html and release.json, keeps forecasts.csv identical.
            s2 = make_site(tmp_path / "s2", "20261130T020000-bbbb", "<h1>v2</h1>")
            r2 = publish_r2.publish(client, "airo", s2)
            self.assertEqual(r2["blobs_uploaded"], 2)
            self.assertEqual(r2["blobs_reused"], 1)

            cur = json.loads(client.objects["airo/current.json"].decode("utf-8"))
            self.assertEqual(cur["release"], "20261130T020000-bbbb")
            idx_sha = cur["files"]["index.html"]["sha256"]
            self.assertEqual(client.objects[f"blobs/{idx_sha}"], b"<h1>v2</h1>")

    def test_failed_verification_restores_previous_manifest(self) -> None:
        client = FakeR2Client()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            s1 = make_site(tmp_path / "s1", "20261130T010000-aaaa", "<h1>good</h1>")
            publish_r2.publish(client, "airo", s1)

            s2 = make_site(tmp_path / "s2", "20261130T020000-bad", "<h1>bad</h1>")
            with mock.patch.object(publish_r2, "verify_live", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    publish_r2.publish(client, "airo", s2, verify_url="https://example.test")

            cur = json.loads(client.objects["airo/current.json"].decode("utf-8"))
            self.assertEqual(cur["release"], "20261130T010000-aaaa")

    def test_rollback_restores_previous_release(self) -> None:
        client = FakeR2Client()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            s1 = make_site(tmp_path / "s1", "20261130T010000-aaaa", "<h1>v1</h1>")
            s2 = make_site(tmp_path / "s2", "20261130T020000-bbbb", "<h1>v2</h1>")
            publish_r2.publish(client, "rsi", s1)
            publish_r2.publish(client, "rsi", s2)

            res = publish_r2.rollback(client, "rsi")
            self.assertEqual(res["release"], "20261130T010000-aaaa")
            cur = json.loads(client.objects["rsi/current.json"].decode("utf-8"))
            self.assertEqual(cur["release"], "20261130T010000-aaaa")

    def test_scan_site_rejects_symlinks_and_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            site = make_site(tmp_path / "s", "r1", "<h1>ok</h1>")
            (site / "badlink").symlink_to(site / "index.html")
            with self.assertRaises(ValueError):
                publish_r2.scan_site(site)

    def test_sigv4_headers_format(self) -> None:
        headers = publish_r2._sigv4_headers(
            "PUT",
            "acct.r2.cloudflarestorage.com",
            "/fri-sites/blobs/abc",
            [("partNumber", "1"), ("uploadId", "u1")],
            hashlib.sha256(b"hello").hexdigest(),
            "AKIA_TEST",
            "SECRET_TEST",
        )
        self.assertTrue(headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA_TEST/"))
        self.assertIn("SignedHeaders=host;x-amz-content-sha256;x-amz-date", headers["authorization"])


if __name__ == "__main__":
    unittest.main()
