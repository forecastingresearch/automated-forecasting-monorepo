"""Unit tests for packages/ops/publish_r2.py. No network beyond 127.0.0.1 and no Cloudflare account."""

from __future__ import annotations

import base64
import datetime
import hashlib
import http.server
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

OPS_DIR = Path(__file__).resolve().parents[1]
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

import publish_r2  # noqa: E402

OLD = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
NOW = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)


class FakeR2Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.upload_calls: list[str] = []
        self.modified: dict[str, datetime.datetime | None] = {}
        self.bucket = "fri-sites"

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

    def list_objects(self, prefix: str):
        return [(k, self.modified.get(k, OLD)) for k in self.list_keys(prefix)]

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)

    def current(self, dashboard: str) -> dict:
        return json.loads(self.objects[f"{dashboard}/current.json"].decode("utf-8"))

    def recorded(self, dashboard: str) -> list[str]:
        return [Path(k).stem for k in self.list_keys(f"{dashboard}/releases/")]


def make_site(root: Path, release_id: str, html: str, csv_text: str = "a,b\n1,2\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(html, encoding="utf-8")
    (root / "release.json").write_text(json.dumps({"release": release_id}), encoding="utf-8")
    (root / "forecasts.csv").write_text(csv_text, encoding="utf-8")
    return root


class ClockedCase(unittest.TestCase):
    """Each publish gets its own second, as it would in production."""

    def setUp(self) -> None:
        ticks = itertools.count()
        patcher = mock.patch.object(
            publish_r2, "_utcnow", lambda: NOW + datetime.timedelta(minutes=next(ticks))
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.client = FakeR2Client()
        self._sites = itertools.count()

    def publish(self, dashboard: str, release: str, html: str, csv_text: str = "a,b\n1,2\n", **kwargs) -> dict:
        site = make_site(self.tmp / f"s{next(self._sites)}", release, html, csv_text)
        return publish_r2.publish(self.client, dashboard, site, **kwargs)

    def failing_publish(self, dashboard: str, release: str, html: str) -> None:
        with mock.patch.object(publish_r2, "verify_live", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.publish(dashboard, release, html, verify_url="https://example.test")


class PublishR2Tests(ClockedCase):
    def test_publish_deduplicates_unchanged_blobs_and_switches_atomically(self) -> None:
        r1 = self.publish("airo", "20261130T010000-aaaa", "<h1>v1</h1>")
        self.assertEqual(r1["blobs_uploaded"], 3)
        self.assertEqual(r1["blobs_reused"], 0)
        self.assertEqual(r1["verification"], "none")

        # Second deploy changes index.html and release.json, keeps forecasts.csv identical.
        r2 = self.publish("airo", "20261130T020000-bbbb", "<h1>v2</h1>")
        self.assertEqual(r2["blobs_uploaded"], 2)
        self.assertEqual(r2["blobs_reused"], 1)

        cur = self.client.current("airo")
        self.assertEqual(cur["release"], "20261130T020000-bbbb")
        self.assertEqual(cur["dashboard"], "airo")
        self.assertEqual(cur["previous"], r1["publication"])
        idx_sha = cur["files"]["index.html"]["sha256"]
        self.assertEqual(self.client.objects[f"blobs/{idx_sha}"], b"<h1>v2</h1>")
        self.assertEqual(cur["files"]["index.html"]["size"], len(b"<h1>v2</h1>"))

    def test_failed_verification_restores_previous_manifest_and_records_nothing(self) -> None:
        good = self.publish("airo", "20261130T010000-aaaa", "<h1>good</h1>")
        before = dict(self.client.objects)
        self.failing_publish("airo", "20261130T020000-bad", "<h1>bad</h1>")

        self.assertEqual(self.client.current("airo")["release"], "20261130T010000-aaaa")
        self.assertEqual(self.client.objects["airo/current.json"], before["airo/current.json"])
        # Blocking 2: the failed publication has no manifest, so nothing can select it.
        self.assertEqual(self.client.recorded("airo"), [good["publication"]])
        for key, data in self.client.objects.items():
            if key.endswith(".json") and "/" in key and not key.startswith("blobs/"):
                self.assertNotIn("20261130T020000-bad", data.decode("utf-8"), key)

    def test_first_publication_failing_verification_leaves_no_site(self) -> None:
        self.failing_publish("rsi", "r1", "<h1>bad</h1>")
        self.assertNotIn("rsi/current.json", self.client.objects)
        self.assertEqual(self.client.recorded("rsi"), [])

    def test_rollback_never_selects_a_release_that_failed_verification(self) -> None:
        # The reviewer's reproduction: A good, B fails (its name sorts last), then rollback.
        a = self.publish("airo", "20261130T010000-aaaa", "<h1>A</h1>")
        self.failing_publish("airo", "20261130T020000-zzzz", "<h1>B</h1>")
        with self.assertRaisesRegex(RuntimeError, "No previous release"):
            publish_r2.rollback(self.client, "airo")
        self.assertEqual(self.client.current("airo")["publication"], a["publication"])

        # With a real predecessor, rollback goes to it, and the failed one stays unreachable.
        c = self.publish("airo", "20261130T030000-cccc", "<h1>C</h1>")
        self.failing_publish("airo", "20261130T040000-zzzz", "<h1>D</h1>")
        self.assertEqual(self.client.current("airo")["publication"], c["publication"])
        res = publish_r2.rollback(self.client, "airo")
        self.assertEqual(res["publication"], a["publication"])
        self.assertEqual(self.client.current("airo")["release"], "20261130T010000-aaaa")

    def test_a_failed_publication_cannot_be_named_with_to(self) -> None:
        self.publish("airo", "r-a", "<h1>A</h1>")
        self.failing_publish("airo", "r-b", "<h1>B</h1>")
        with self.assertRaisesRegex(RuntimeError, "not found"):
            publish_r2.rollback(self.client, "airo", target_release="r-b")
        self.assertEqual(self.client.current("airo")["release"], "r-a")

    def test_rollback_restores_previous_release(self) -> None:
        r1 = self.publish("rsi", "20261130T010000-aaaa", "<h1>v1</h1>")
        r2 = self.publish("rsi", "20261130T020000-bbbb", "<h1>v2</h1>")
        res = publish_r2.rollback(self.client, "rsi")
        self.assertEqual(res["release"], "20261130T010000-aaaa")
        self.assertEqual(res["rolled_back_from"], r2["publication"])
        self.assertEqual(self.client.current("rsi")["publication"], r1["publication"])

    def test_rollback_follows_recorded_history_not_name_order(self) -> None:
        # Names deliberately sort against publication order.
        a = self.publish("airo", "zzz", "<h1>A</h1>")
        b = self.publish("airo", "mmm", "<h1>B</h1>")
        c = self.publish("airo", "aaa", "<h1>C</h1>")
        self.assertEqual(publish_r2.rollback(self.client, "airo")["publication"], b["publication"])
        # A second rollback goes further back; it does not flip back to C.
        self.assertEqual(publish_r2.rollback(self.client, "airo")["publication"], a["publication"])
        with self.assertRaisesRegex(RuntimeError, "No previous release"):
            publish_r2.rollback(self.client, "airo")
        self.assertEqual(self.client.current("airo")["publication"], a["publication"])
        # Rolling forward again is explicit.
        self.assertEqual(
            publish_r2.rollback(self.client, "airo", target_release=c["publication"])["release"], "aaa"
        )
        with self.assertRaisesRegex(RuntimeError, "already the current"):
            publish_r2.rollback(self.client, "airo", target_release=c["publication"])

    def test_publish_after_rollback_records_the_restored_publication_as_previous(self) -> None:
        a = self.publish("airo", "r-a", "<h1>A</h1>")
        self.publish("airo", "r-b", "<h1>B</h1>")
        publish_r2.rollback(self.client, "airo")
        c = self.publish("airo", "r-c", "<h1>C</h1>")
        self.assertEqual(c["previous"], a["publication"])
        self.assertEqual(publish_r2.rollback(self.client, "airo")["publication"], a["publication"])

    def test_republishing_the_same_release_keeps_both_manifests(self) -> None:
        # Item 6: a scheduled data publish keeps the code release name.
        first = self.publish("airo", "code-release-1", "<h1>site</h1>", csv_text="day,1\n")
        second = self.publish("airo", "code-release-1", "<h1>site</h1>", csv_text="day,2\n")
        self.assertNotEqual(first["publication"], second["publication"])
        self.assertEqual(self.client.recorded("airo"), [first["publication"], second["publication"]])
        res = publish_r2.rollback(self.client, "airo")
        self.assertEqual(res["publication"], first["publication"])
        cur = self.client.current("airo")
        self.assertEqual(self.client.objects[f"blobs/{cur['files']['forecasts.csv']['sha256']}"], b"day,1\n")

    def test_failed_rollback_verification_restores_current(self) -> None:
        self.publish("airo", "r-a", "<h1>A</h1>")
        b = self.publish("airo", "r-b", "<h1>B</h1>")
        with mock.patch.object(publish_r2, "verify_live", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                publish_r2.rollback(self.client, "airo", verify_url="https://example.test")
        self.assertEqual(self.client.current("airo")["publication"], b["publication"])

    def test_rollback_refuses_bad_targets(self) -> None:
        a = self.publish("airo", "r-a", "<h1>A</h1>")
        self.publish("rsi", "r-x", "<h1>X</h1>")
        for bad in ("../../rsi/current", "a/b", ""):
            with self.assertRaises(RuntimeError):
                publish_r2.rollback(self.client, "airo", target_release=bad or None)
        # Another dashboard's manifest placed under this one's releases/ is refused.
        self.client.objects["airo/releases/foreign.json"] = self.client.objects["rsi/current.json"]
        with self.assertRaisesRegex(RuntimeError, "not a airo manifest"):
            publish_r2.rollback(self.client, "airo", target_release="foreign")
        self.assertEqual(self.client.current("airo")["publication"], a["publication"])

    def test_pruning_keeps_the_newest_and_the_rollback_target(self) -> None:
        results = [self.publish("airo", f"r{i}", f"<h1>{i}</h1>", keep_releases=3) for i in range(6)]
        kept = self.client.recorded("airo")
        self.assertEqual(kept, [r["publication"] for r in results[-3:]])
        self.assertEqual(results[-1]["manifests_pruned"], 1)
        # Blobs are never deleted by publish.
        self.assertEqual(len([k for k in self.client.objects if k.startswith("blobs/")]), 6 * 2 + 1)

        # The rollback target survives even when it is older than the kept window.
        publish_r2.rollback(self.client, "airo", target_release=results[3]["publication"])
        for i in range(6, 9):
            last = self.publish("airo", f"r{i}", f"<h1>{i}</h1>", keep_releases=1)
        self.assertIn(last["previous"], self.client.recorded("airo"))
        self.assertEqual(len(self.client.recorded("airo")), 2)
        self.assertEqual(publish_r2.rollback(self.client, "airo")["publication"], last["previous"])

        before = len(self.client.recorded("airo"))
        self.publish("airo", "r-keep-all", "<h1>k</h1>", keep_releases=0)
        self.assertEqual(len(self.client.recorded("airo")), before + 1)

    def test_a_current_manifest_that_was_never_recorded_is_not_a_rollback_target(self) -> None:
        # A publisher that died between switching and recording leaves current.json unrecorded.
        a = self.publish("airo", "r-a", "<h1>A</h1>")
        b = self.publish("airo", "r-b", "<h1>B</h1>")
        self.client.delete_object(f"airo/releases/{b['publication']}.json")
        c = self.publish("airo", "r-c", "<h1>C</h1>")
        self.assertEqual(c["previous"], a["publication"])

    def test_format_1_manifests_from_the_first_version_still_work(self) -> None:
        legacy = {
            "format": 1,
            "dashboard": "airo",
            "release": "20261129T000000-old",
            "files": {
                "index.html": {"sha256": "a" * 64, "size": 1},
                "release.json": {"sha256": "b" * 64, "size": 1},
            },
        }
        data = json.dumps(legacy).encode("utf-8")
        self.client.objects["airo/current.json"] = data
        self.client.objects["airo/releases/20261129T000000-old.json"] = data
        with self.assertRaisesRegex(RuntimeError, "--to"):
            publish_r2.rollback(self.client, "airo")
        new = self.publish("airo", "r-new", "<h1>new</h1>")
        self.assertEqual(new["previous"], "20261129T000000-old")
        self.assertEqual(publish_r2.rollback(self.client, "airo")["release"], "20261129T000000-old")

    def test_list_reports_current_and_rollback_target(self) -> None:
        a = self.publish("airo", "r-a", "<h1>A</h1>")
        b = self.publish("airo", "r-b", "<h1>B</h1>")
        listing = publish_r2.list_publications(self.client, "airo")
        self.assertEqual(listing["current"], b["publication"])
        self.assertEqual(listing["rollback_target"], a["publication"])
        self.assertEqual([p["release"] for p in listing["publications"]], ["r-a", "r-b"])

    def test_publication_ids_are_safe_key_names(self) -> None:
        pid = publish_r2.make_publication_id("../../eeai/current v1", {"x": {"sha256": "0" * 64}}, NOW)
        self.assertRegex(pid, r"^20261130T120000Z-[A-Za-z0-9._-]+-[0-9a-f]{8}$")
        self.assertNotIn("/", pid)
        self.assertFalse(pid.split("-", 1)[1].startswith("."))

    def test_scan_site_rejects_symlinks_and_missing_files(self) -> None:
        site = make_site(self.tmp / "link", "r1", "<h1>ok</h1>")
        (site / "badlink").symlink_to(site / "index.html")
        with self.assertRaisesRegex(ValueError, "regular files"):
            publish_r2.scan_site(site)

        linked_dir = make_site(self.tmp / "dirlink", "r1", "<h1>ok</h1>")
        (self.tmp / "outside").mkdir()
        (linked_dir / "sub").symlink_to(self.tmp / "outside", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink directory"):
            publish_r2.scan_site(linked_dir)

        no_index = make_site(self.tmp / "noindex", "r1", "<h1>ok</h1>")
        (no_index / "index.html").unlink()
        with self.assertRaisesRegex(ValueError, "index.html"):
            publish_r2.scan_site(no_index)

        empty_index = make_site(self.tmp / "emptyindex", "r1", "")
        with self.assertRaisesRegex(ValueError, "index.html"):
            publish_r2.scan_site(empty_index)

        no_release = make_site(self.tmp / "norelease", "r1", "<h1>ok</h1>")
        (no_release / "release.json").unlink()
        with self.assertRaisesRegex(ValueError, "release.json"):
            publish_r2.scan_site(no_release)

        bad_release = make_site(self.tmp / "badrelease", "r1", "<h1>ok</h1>")
        (bad_release / "release.json").write_text("[1]", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "JSON object"):
            publish_r2.scan_site(bad_release)

        with self.assertRaisesRegex(ValueError, "does not exist"):
            publish_r2.scan_site(self.tmp / "absent")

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


class PrivateDashboardTests(ClockedCase):
    def test_eeai_is_private_here_and_in_the_worker(self) -> None:
        self.assertEqual(publish_r2.PRIVATE_DASHBOARDS, frozenset({"eeai"}))
        worker = (OPS_DIR / "cloudflare" / "worker.js").read_text(encoding="utf-8")
        self.assertIn('export const PRIVATE_DASHBOARDS = new Set(["eeai"]);', worker)

    def test_private_and_public_dashboards_never_share_a_bucket(self) -> None:
        self.assertEqual(publish_r2.bucket_for("airo", {}), "fri-sites")
        self.assertEqual(publish_r2.bucket_for("rsi", {}), "fri-sites")
        self.assertEqual(publish_r2.bucket_for("eeai", {}), "fri-sites-private")
        self.assertEqual(publish_r2.bucket_for("eeai", {"R2_BUCKET": "pub", "R2_PRIVATE_BUCKET": "priv"}), "priv")
        # R2_BUCKET alone never moves EEAI into the public bucket.
        self.assertEqual(publish_r2.bucket_for("eeai", {"R2_BUCKET": "pub"}), "fri-sites-private")
        with self.assertRaisesRegex(ValueError, "private"):
            publish_r2.bucket_for("eeai", {}, bucket_override="fri-sites")
        with self.assertRaisesRegex(ValueError, "public"):
            publish_r2.bucket_for("airo", {}, bucket_override="fri-sites-private")
        with self.assertRaisesRegex(ValueError, "different"):
            publish_r2.bucket_for("eeai", {"R2_BUCKET": "same", "R2_PRIVATE_BUCKET": "same"})
        env = {"R2_ACCOUNT_ID": "acct", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}
        self.assertEqual(publish_r2.client_from_env(env, "eeai").bucket, "fri-sites-private")
        self.assertEqual(publish_r2.client_from_env(env, "airo").bucket, "fri-sites")
        with self.assertRaisesRegex(ValueError, "Missing R2 credentials"):
            publish_r2.client_from_env({}, "airo")

    def test_wrangler_binds_eeai_to_its_own_bucket_and_each_worker_to_one_dashboard(self) -> None:
        import tomllib

        config = tomllib.loads((OPS_DIR / "cloudflare" / "wrangler.toml").read_text(encoding="utf-8"))
        buckets = {}
        for name, env in config["env"].items():
            self.assertEqual(env["vars"]["DASHBOARD"], name)
            self.assertEqual(env["name"], f"fri-{name}")
            (binding,) = env["r2_buckets"]
            self.assertEqual(binding["binding"], "FRI_SITES")
            buckets[name] = binding["bucket_name"]
            # Access settings are Worker secrets, never plain vars a deploy would overwrite.
            self.assertNotIn("ACCESS_AUD", env["vars"])
            self.assertNotIn("ACCESS_TEAM_DOMAIN", env["vars"])
        self.assertEqual(buckets, {"airo": "fri-sites", "rsi": "fri-sites", "eeai": "fri-sites-private"})
        self.assertEqual(config["env"]["eeai"]["vars"]["REQUIRE_ACCESS"], "true")

    def test_wrangler_router_uses_service_bindings_with_no_r2_buckets_or_routes(self) -> None:
        import tomllib

        workers = tomllib.loads((OPS_DIR / "cloudflare" / "wrangler.toml").read_text(encoding="utf-8"))
        router = tomllib.loads((OPS_DIR / "cloudflare" / "wrangler.router.toml").read_text(encoding="utf-8"))
        self.assertEqual(router["name"], "fri-router")
        self.assertEqual(router["main"], "router.js")
        self.assertIs(router["workers_dev"], False)
        # Router must hold zero R2 buckets, zero vars, and omit routes (managed in Cloudflare Dashboard).
        self.assertNotIn("r2_buckets", router)
        self.assertNotIn("vars", router)
        self.assertNotIn("route", router)
        self.assertNotIn("routes", router)
        services = {entry["binding"]: entry["service"] for entry in router["services"]}
        expected = {f"FRI_{name.upper()}": env["name"] for name, env in workers["env"].items()}
        self.assertEqual(services, expected)
        self.assertEqual(services, {"FRI_AIRO": "fri-airo", "FRI_RSI": "fri-rsi", "FRI_EEAI": "fri-eeai"})

    def test_handoff_and_backup_bucket_names_match_code(self) -> None:
        handoff = (OPS_DIR / "HANDOFF.md").read_text(encoding="utf-8")
        backup = (OPS_DIR / "backup_r2.sh").read_text(encoding="utf-8")
        for bucket in (publish_r2.DEFAULT_BUCKET, publish_r2.DEFAULT_PRIVATE_BUCKET, "fri-backups"):
            self.assertIn(bucket, handoff)
        self.assertIn("fri-backups", backup)
        self.assertIn("wrangler.router.toml", handoff)

    def test_eeai_without_verification_credentials_changes_nothing(self) -> None:
        site = make_site(self.tmp / "e", "r1", "<h1>private</h1>")
        with mock.patch.object(publish_r2, "verify_live") as verify:
            with self.assertRaisesRegex(ValueError, "cannot be verified"):
                publish_r2.publish(self.client, "eeai", site, verify_url="https://eeai.example.test")
        verify.assert_not_called()
        self.assertEqual(self.client.objects, {})

        with self.assertRaisesRegex(ValueError, "cannot be verified"):
            publish_r2.rollback(self.client, "eeai", verify_url="https://eeai.example.test")
        # The explicit flag gives the same protection to any dashboard.
        with self.assertRaisesRegex(ValueError, "cannot be verified"):
            publish_r2.publish(
                self.client, "airo", site, verify_url="https://x.example.test", verify_anon_rejected=True
            )
        self.assertEqual(self.client.objects, {})

    def test_eeai_is_always_verified_as_protected(self) -> None:
        site = make_site(self.tmp / "e", "r1", "<h1>private</h1>")
        auth = {"CF-Access-Client-Id": "id", "CF-Access-Client-Secret": "secret"}
        with mock.patch.object(publish_r2, "verify_live") as verify:
            publish_r2.publish(self.client, "eeai", site, verify_url="https://eeai.example.test", auth_headers=auth)
            self.assertIs(verify.call_args.kwargs["verify_anon_rejected"], True)
            self.assertEqual(verify.call_args.kwargs["auth_headers"], auth)
            site2 = make_site(self.tmp / "e2", "r2", "<h1>private 2</h1>")
            publish_r2.publish(self.client, "eeai", site2, verify_url="https://eeai.example.test", auth_headers=auth)
            verify.reset_mock()
            publish_r2.rollback(self.client, "eeai", verify_url="https://eeai.example.test", auth_headers=auth)
            self.assertIs(verify.call_args.kwargs["verify_anon_rejected"], True)
            verify.reset_mock()
            site3 = make_site(self.tmp / "a", "r1", "<h1>public</h1>")
            publish_r2.publish(self.client, "airo", site3, verify_url="https://airo.example.test")
            self.assertIs(verify.call_args.kwargs["verify_anon_rejected"], False)

    def test_verification_credentials(self) -> None:
        self.assertEqual(publish_r2.verification_credentials({}), {})
        self.assertEqual(
            publish_r2.verification_credentials({"R2_VERIFY_TOKEN": " tok "}), {"Authorization": "Bearer tok"}
        )
        both = {"R2_VERIFY_ACCESS_CLIENT_ID": "id.access", "R2_VERIFY_ACCESS_CLIENT_SECRET": "sec"}
        self.assertEqual(
            publish_r2.verification_credentials(both),
            {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "sec"},
        )
        with self.assertRaisesRegex(ValueError, "both"):
            publish_r2.verification_credentials({"R2_VERIFY_ACCESS_CLIENT_ID": "id"})


RELEASE = b'{"release": "r1"}'
INDEX = b"<h1>dashboard</h1>"
LOGIN_PAGE = b"<html>Sign in</html>"
ACCESS_LOGIN = "https://fri-test.cloudflareaccess.com/cdn-cgi/access/login/eeai.example.test?kid=abc"
SERVICE_TOKEN = {"CF-Access-Client-Id": "id.access", "CF-Access-Client-Secret": "sec"}


class LiveServer:
    """A real HTTP server on 127.0.0.1 whose behaviour each test supplies."""

    def __init__(self, respond) -> None:
        requests = self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                requests.append((self.path, dict(self.headers)))
                status, headers, body = respond(self.path, self.headers)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    def __enter__(self) -> "LiveServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def content(path: str, cache: str = "private, no-store"):
    if path == "/release.json":
        return 200, {"Cache-Control": cache}, RELEASE
    if path in ("/", "/index.html"):
        return 200, {"Cache-Control": cache}, INDEX
    return 404, {}, b"Not Found"


def behind_access(anonymous):
    """A site behind Access: service-token requests reach the content, others get `anonymous`."""

    def respond(path, headers):
        if headers.get("CF-Access-Client-Id") == "id.access" and headers.get("CF-Access-Client-Secret") == "sec":
            return content(path)
        return anonymous(path)

    return respond


class VerifyLiveTests(unittest.TestCase):
    def verify(self, url: str, **kwargs) -> None:
        publish_r2.verify_live(
            url,
            expected_release_sha=hashlib.sha256(RELEASE).hexdigest(),
            expected_index_sha=hashlib.sha256(INDEX).hexdigest(),
            timeout=5,
            **kwargs,
        )

    def test_public_site_serving_the_expected_release_passes(self) -> None:
        with LiveServer(lambda path, headers: content(path, "public, max-age=0")) as live:
            self.verify(live.url + "/")
            self.assertEqual([p for p, _ in live.requests], ["/release.json", "/index.html"])
            self.assertTrue(all(h.get("Cache-Control") == "no-cache" for _, h in live.requests))

    def test_wrong_content_or_status_fails(self) -> None:
        with LiveServer(lambda path, headers: (200, {}, b"stale")) as live:
            with self.assertRaisesRegex(RuntimeError, "release.json digest mismatch"):
                self.verify(live.url)
        with LiveServer(lambda path, headers: (200, {}, RELEASE if path == "/release.json" else b"old")) as live:
            with self.assertRaisesRegex(RuntimeError, "index.html digest mismatch"):
                self.verify(live.url)
        for status in (403, 404, 500, 503):
            with LiveServer(lambda path, headers, s=status: (s, {}, b"")) as live:
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    self.verify(live.url)

    def test_redirects_are_never_followed_for_a_public_site(self) -> None:
        # The redirect target would serve the right bytes; following it must not make this pass.
        def respond(path, headers):
            if path.startswith("/real"):
                return content(path[len("/real"):])
            return 302, {"Location": "/real" + path}, b""

        with LiveServer(respond) as live:
            with self.assertRaisesRegex(RuntimeError, "redirected"):
                self.verify(live.url)
            self.assertEqual([p for p, _ in live.requests], ["/release.json"])

    def test_access_login_redirect_counts_as_rejection_and_is_not_followed(self) -> None:
        # Blocking 3: Access answers an anonymous request with 302 to its login page.
        for status in (302, 303, 307):
            with LiveServer(behind_access(lambda path, s=status: (s, {"Location": ACCESS_LOGIN}, b""))) as live:
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)
                paths = [p for p, _ in live.requests]
                self.assertEqual(paths, ["/release.json", "/index.html", "/", "/release.json", "/index.html"])
                anonymous = [h for _, h in live.requests[:3]]
                self.assertTrue(all("CF-Access-Client-Id" not in h and "Authorization" not in h for h in anonymous))

    def test_worker_rejections_count_as_rejection(self) -> None:
        for status in (401, 403):
            with LiveServer(behind_access(lambda path, s=status: (s, {}, b"Authentication required."))) as live:
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

    def test_a_login_page_served_with_200_is_not_a_rejection(self) -> None:
        # What following the redirect used to produce: 200 with a login page.
        with LiveServer(behind_access(lambda path: (200, {}, LOGIN_PAGE))) as live:
            with self.assertRaisesRegex(RuntimeError, "returned HTTP 200"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

    def test_publicly_readable_private_content_fails(self) -> None:
        with LiveServer(lambda path, headers: content(path)) as live:
            with self.assertRaisesRegex(RuntimeError, "returned HTTP 200"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

        # release.json protected but the page itself open.
        def half_open(path):
            return (403, {}, b"") if path == "/release.json" else content(path)

        with LiveServer(behind_access(half_open)) as live:
            with self.assertRaisesRegex(RuntimeError, "/index.html of a protected dashboard returned HTTP 200"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

    def test_a_redirect_that_is_not_the_access_login_is_not_a_rejection(self) -> None:
        for location in (
            "/login",
            "https://example.test/cdn-cgi/access/login",
            "http://fri-test.cloudflareaccess.com/login",
            "https://cloudflareaccess.com.attacker.test/login",
            "https://notcloudflareaccess.com/login",
            "",
        ):
            headers = {"Location": location} if location else {}
            with LiveServer(behind_access(lambda path, h=headers: (302, h, b""))) as live:
                with self.assertRaisesRegex(RuntimeError, "other than the Cloudflare Access login"):
                    self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

    def test_protected_content_is_never_reported_verified_without_credentials(self) -> None:
        with LiveServer(lambda path, headers: (403, {}, b"")) as live:
            with self.assertRaisesRegex(RuntimeError, "cannot be verified"):
                self.verify(live.url, verify_anon_rejected=True)
            self.assertEqual(live.requests, [])

    def test_rejected_credentials_fail_instead_of_following_the_login_redirect(self) -> None:
        with LiveServer(behind_access(lambda path: (302, {"Location": ACCESS_LOGIN}, b""))) as live:
            with self.assertRaisesRegex(RuntimeError, "credentials were not accepted"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers={"Authorization": "Bearer wrong"})
        with LiveServer(behind_access(lambda path: (403, {}, b""))) as live:
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers={"Authorization": "Bearer wrong"})

    def test_protected_content_with_a_public_cache_header_fails(self) -> None:
        def respond(path, headers):
            if headers.get("CF-Access-Client-Id"):
                return content(path, "public, max-age=300")
            return 401, {}, b""

        with LiveServer(respond) as live:
            with self.assertRaisesRegex(RuntimeError, "public Cache-Control"):
                self.verify(live.url, verify_anon_rejected=True, auth_headers=SERVICE_TOKEN)

    def test_publish_rolls_back_and_records_nothing_when_the_live_check_fails(self) -> None:
        client = FakeR2Client()
        with tempfile.TemporaryDirectory() as tmp:
            site = make_site(Path(tmp) / "s", "r1", "<h1>new</h1>")
            with LiveServer(lambda path, headers: (200, {}, b"something else")) as live:
                with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                    publish_r2.publish(client, "airo", site, verify_url=live.url)
        self.assertNotIn("airo/current.json", client.objects)
        self.assertEqual(client.list_keys("airo/releases/"), [])

    def test_verify_live_picks_up_proxy_env_changes_at_runtime(self) -> None:
        def proxy_respond(path: str, headers) -> tuple[int, dict[str, str], bytes]:
            if path == "http://airo.example.test/release.json":
                return 200, {"Cache-Control": "public, max-age=0"}, RELEASE
            if path == "http://airo.example.test/index.html":
                return 200, {"Cache-Control": "public, max-age=0"}, INDEX
            return 404, {}, b"Not Found"

        with LiveServer(proxy_respond) as proxy_srv:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": proxy_srv.url, "NO_PROXY": ""}, clear=False):
                os.environ.pop("http_proxy", None)
                os.environ.pop("no_proxy", None)
                self.verify("http://airo.example.test/")
            self.assertEqual(
                [p for p, _ in proxy_srv.requests],
                ["http://airo.example.test/release.json", "http://airo.example.test/index.html"],
            )


class ScriptedClient(publish_r2.R2Client):
    """R2Client whose HTTPS exchange is a script; signing, retries and parsing are the real code."""

    def __init__(self, respond) -> None:
        super().__init__("acct", "key", "secret", "fri-sites")
        self.respond = respond
        self.calls: list[tuple[str, str, bytes]] = []
        self.sleeps: list[float] = []
        self._sleep = self.sleeps.append

    def _send(self, method, path, body, headers):
        self.calls.append((method, path, body))
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        reply = self.respond(method, path, body, len(self.calls))
        if isinstance(reply, BaseException):
            raise reply
        return reply


class R2ClientTests(unittest.TestCase):
    def test_transient_failures_are_retried_with_backoff(self) -> None:
        # Item 8: network errors and 5xx/429 are retried; the request then succeeds.
        script = [ConnectionResetError("reset"), (503, {}, b"busy"), TimeoutError("slow"), (429, {}, b""), (200, {}, b"")]
        client = ScriptedClient(lambda m, p, b, n: script[n - 1])
        client.put_object("blobs/abc", b"data")
        self.assertEqual(len(client.calls), 5)
        self.assertEqual(client.sleeps, [1.0, 2.0, 4.0, 8.0])
        self.assertTrue(all(call == ("PUT", "/fri-sites/blobs/abc", b"data") for call in client.calls))

    def test_retries_are_bounded(self) -> None:
        client = ScriptedClient(lambda m, p, b, n: (500, {}, b"down"))
        with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
            client.put_object("blobs/abc", b"data")
        self.assertEqual(len(client.calls), publish_r2.RETRY_ATTEMPTS)

        client = ScriptedClient(lambda m, p, b, n: ConnectionRefusedError("no"))
        with self.assertRaisesRegex(RuntimeError, "failed after 5 attempts"):
            client.get_object("airo/current.json")
        self.assertEqual(len(client.calls), publish_r2.RETRY_ATTEMPTS)

    def test_definite_answers_are_not_retried(self) -> None:
        client = ScriptedClient(lambda m, p, b, n: (404, {}, b""))
        self.assertIsNone(client.get_object("airo/current.json"))
        self.assertEqual(client.head_object("blobs/x"), (False, 0))
        client = ScriptedClient(lambda m, p, b, n: (403, {}, b"denied"))
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            client.put_object("blobs/abc", b"data")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.sleeps, [])

    def multipart(self, respond, size=25):
        client = ScriptedClient(respond)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(publish_r2, "SINGLE_PUT_LIMIT", 10), \
                mock.patch.object(publish_r2, "MULTIPART_CHUNK_SIZE", 10):
            path = Path(tmp) / "big.zip"
            path.write_bytes(bytes(range(size)))
            try:
                client.upload_file("blobs/big", path, "application/zip", size)
            finally:
                self.calls = client.calls
        return client

    @staticmethod
    def s3(method, path, body, fail_part=None, complete=(200, {}, b"<CompleteMultipartUploadResult/>"), head=(404, {}, b"")):
        if method == "POST" and path.endswith("?uploads="):
            return 200, {}, b'<InitiateMultipartUploadResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><UploadId>u-1</UploadId></InitiateMultipartUploadResult>'
        if method == "PUT":
            number = path.split("partNumber=")[1].split("&")[0]
            if number == fail_part:
                return 403, {}, b"denied"
            return 200, {"etag": f'"etag-{number}"'}, b""
        if method == "POST":
            return complete
        if method == "HEAD":
            return head
        if method == "DELETE":
            return 204, {}, b""
        raise AssertionError((method, path))

    def test_multipart_upload_sends_every_part_and_completes_in_order(self) -> None:
        self.multipart(lambda m, p, b, n: self.s3(m, p, b))
        parts = {p.split("partNumber=")[1].split("&")[0]: b for m, p, b in self.calls if m == "PUT"}
        self.assertEqual(parts, {"1": bytes(range(0, 10)), "2": bytes(range(10, 20)), "3": bytes(range(20, 25))})
        self.assertTrue(all("uploadId=u-1" in p for m, p, b in self.calls if m == "PUT"))
        method, path, body = self.calls[-1]
        self.assertEqual((method, path), ("POST", "/fri-sites/blobs/big?uploadId=u-1"))
        self.assertEqual(
            body.decode(),
            "<CompleteMultipartUpload>"
            '<Part><PartNumber>1</PartNumber><ETag>"etag-1"</ETag></Part>'
            '<Part><PartNumber>2</PartNumber><ETag>"etag-2"</ETag></Part>'
            '<Part><PartNumber>3</PartNumber><ETag>"etag-3"</ETag></Part>'
            "</CompleteMultipartUpload>",
        )

    def test_small_files_use_a_single_put(self) -> None:
        self.multipart(lambda m, p, b, n: (200, {}, b""), size=10)
        self.assertEqual([(m, p) for m, p, b in self.calls], [("PUT", "/fri-sites/blobs/big")])

    def test_a_failed_part_aborts_the_upload(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "UploadPart 2"):
            self.multipart(lambda m, p, b, n: self.s3(m, p, b, fail_part="2"))
        self.assertEqual(self.calls[-1][:2], ("DELETE", "/fri-sites/blobs/big?uploadId=u-1"))
        self.assertFalse(any(m == "POST" and "uploadId" in p for m, p, b in self.calls))

    def test_a_failed_completion_is_an_error_unless_the_object_is_there(self) -> None:
        gone = (404, {}, b"<Error><Code>NoSuchUpload</Code></Error>")
        with self.assertRaisesRegex(RuntimeError, "CompleteMultipartUpload"):
            self.multipart(lambda m, p, b, n: self.s3(m, p, b, complete=gone))
        self.assertEqual(self.calls[-1][0], "DELETE")
        # The first completion succeeded but its reply was lost: the object is whole.
        self.multipart(lambda m, p, b, n: self.s3(m, p, b, complete=gone, head=(200, {"content-length": "25"}, b"")))
        self.assertEqual(self.calls[-1][0], "HEAD")
        # Wrong size is still a failure.
        with self.assertRaisesRegex(RuntimeError, "CompleteMultipartUpload"):
            self.multipart(lambda m, p, b, n: self.s3(m, p, b, complete=gone, head=(200, {"content-length": "24"}, b"")))
        with self.assertRaisesRegex(RuntimeError, "CompleteMultipartUpload"):
            self.multipart(lambda m, p, b, n: self.s3(m, p, b, complete=(200, {}, b"<Error><Code>InternalError</Code></Error>")))

    def test_listing_follows_continuation_tokens_and_reads_timestamps(self) -> None:
        pages = {
            None: "<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
                  "<Contents><Key>blobs/a</Key><LastModified>2026-11-01T00:00:00.000Z</LastModified></Contents>"
                  "<IsTruncated>true</IsTruncated><NextContinuationToken>t+1/=</NextContinuationToken></ListBucketResult>",
            "t%2B1%2F%3D": "<ListBucketResult><Contents><Key>blobs/b</Key></Contents>"
                           "<IsTruncated>false</IsTruncated></ListBucketResult>",
        }

        def respond(method, path, body, n):
            token = path.split("continuation-token=")[1].split("&")[0] if "continuation-token=" in path else None
            return 200, {}, pages[token].encode()

        client = ScriptedClient(respond)
        listed = client.list_objects("blobs/")
        self.assertEqual(listed, [("blobs/a", datetime.datetime(2026, 11, 1, tzinfo=datetime.timezone.utc)), ("blobs/b", None)])
        self.assertEqual(ScriptedClient(respond).list_keys("blobs/"), ["blobs/a", "blobs/b"])

        truncated = "<ListBucketResult><Contents><Key>blobs/a</Key></Contents><IsTruncated>true</IsTruncated></ListBucketResult>"
        with self.assertRaisesRegex(RuntimeError, "truncated"):
            ScriptedClient(lambda m, p, b, n: (200, {}, truncated.encode())).list_objects("")

    @staticmethod
    def _mock_https_conn(status: int = 200, resp_headers: list[tuple[str, str]] | None = None, body: bytes = b""):
        conn = mock.MagicMock()
        resp = mock.MagicMock()
        resp.status = status
        resp.read.return_value = body
        resp.getheaders.return_value = list(resp_headers or [])
        conn.getresponse.return_value = resp
        return conn

    def test_send_connects_directly_when_no_proxy_is_configured(self) -> None:
        client = publish_r2.R2Client("acct", "AKIA_TEST", "SECRET_TEST", "fri-sites", timeout=45)
        conn = self._mock_https_conn(status=200, resp_headers=[("Content-Length", "5")])
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
        ):
            exists, size = client.head_object("blobs/abc")

        self.assertEqual((exists, size), (True, 5))
        https_cls.assert_called_once_with(
            "acct.r2.cloudflarestorage.com",
            timeout=45,
            context=client._ssl_ctx,
        )
        conn.set_tunnel.assert_not_called()
        conn.request.assert_called_once()
        method, path = conn.request.call_args.args[:2]
        req_headers = conn.request.call_args.kwargs["headers"]
        self.assertEqual((method, path), ("HEAD", "/fri-sites/blobs/abc"))
        self.assertEqual(req_headers["host"], "acct.r2.cloudflarestorage.com")
        conn.close.assert_called_once()

    def test_send_tunnels_via_https_proxy_and_keeps_sigv4_host_on_r2_endpoint(self) -> None:
        client = publish_r2.R2Client("acct", "AKIA_TEST", "SECRET_TEST", "fri-sites", timeout=60)
        events: list[str] = []
        conn = self._mock_https_conn(status=200)
        conn.set_tunnel.side_effect = lambda *a, **kw: events.append("set_tunnel")
        conn.request.side_effect = lambda *a, **kw: events.append("request")

        with (
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://192.0.2.1:3128"}, clear=True),
            mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
        ):
            client.put_object("blobs/abc", b"payload", content_type="text/plain")

        https_cls.assert_called_once_with(
            "192.0.2.1",
            3128,
            timeout=60,
            context=client._ssl_ctx,
        )
        conn.set_tunnel.assert_called_once_with("acct.r2.cloudflarestorage.com", 443, headers=None)
        self.assertEqual(events, ["set_tunnel", "request"])

        method, path = conn.request.call_args.args[:2]
        self.assertEqual((method, path), ("PUT", "/fri-sites/blobs/abc"))
        self.assertEqual(conn.request.call_args.kwargs["body"], b"payload")
        sent_headers = conn.request.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["host"], "acct.r2.cloudflarestorage.com")

        # Verify the SigV4 signature matches signing against the R2 host, NOT 192.0.2.1.
        amz_dt = datetime.datetime.strptime(sent_headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
        expected_sigv4 = publish_r2._sigv4_headers(
            "PUT",
            "acct.r2.cloudflarestorage.com",
            "/fri-sites/blobs/abc",
            [],
            hashlib.sha256(b"payload").hexdigest(),
            "AKIA_TEST",
            "SECRET_TEST",
            extra_headers={"content-type": "text/plain"},
            now=amz_dt,
        )
        self.assertEqual(sent_headers["authorization"], expected_sigv4["authorization"])
        conn.close.assert_called_once()

    def test_send_passes_proxy_authorization_only_on_connect_tunnel(self) -> None:
        client = publish_r2.R2Client("acct", "AKIA_TEST", "SECRET_TEST", "fri-sites")
        conn = self._mock_https_conn(status=200, body=b"ok")
        proxy_url = "http://cell%40user:s3cr%3At@192.0.2.1:3128"
        expected_auth = "Basic " + base64.b64encode(b"cell@user:s3cr:t").decode("ascii")

        with (
            mock.patch.dict(os.environ, {"https_proxy": proxy_url, "HTTPS_PROXY": "http://ignored:9999"}, clear=True),
            mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
        ):
            data = client.get_object("airo/current.json")

        self.assertEqual(data, b"ok")
        https_cls.assert_called_once_with("192.0.2.1", 3128, timeout=client.timeout, context=client._ssl_ctx)
        conn.set_tunnel.assert_called_once_with(
            "acct.r2.cloudflarestorage.com",
            443,
            headers={"Proxy-Authorization": expected_auth},
        )
        sent_headers = conn.request.call_args.kwargs["headers"]
        self.assertNotIn("proxy-authorization", {k.lower() for k in sent_headers})
        self.assertNotIn("proxy-authorization", sent_headers["authorization"].lower())

    def test_send_respects_no_proxy_and_lowercase_precedence(self) -> None:
        client = publish_r2.R2Client("acct", "AKIA_TEST", "SECRET_TEST", "fri-sites")

        for env in (
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "*"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "localhost, .r2.cloudflarestorage.com"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "cloudflarestorage.com"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "acct.r2.cloudflarestorage.com:443"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "localhost", "no_proxy": "cloudflarestorage.com"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "https_proxy": ""},
        ):
            conn = self._mock_https_conn(status=404)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
            ):
                self.assertEqual(client.head_object("blobs/missing"), (False, 0))
            https_cls.assert_called_once_with(
                "acct.r2.cloudflarestorage.com",
                timeout=client.timeout,
                context=client._ssl_ctx,
            )
            conn.set_tunnel.assert_not_called()

        for env in (
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "localhost,127.0.0.1,example.com"},
            {"HTTPS_PROXY": "http://192.0.2.1:3128", "NO_PROXY": "*", "no_proxy": "localhost"},
        ):
            conn = self._mock_https_conn(status=404)
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
            ):
                self.assertEqual(client.head_object("blobs/missing"), (False, 0))
            https_cls.assert_called_once_with("192.0.2.1", 3128, timeout=client.timeout, context=client._ssl_ctx)
            conn.set_tunnel.assert_called_once_with("acct.r2.cloudflarestorage.com", 443, headers=None)

    def test_invalid_https_proxy_fails_fast_without_leaking_credentials(self) -> None:
        client = publish_r2.R2Client("acct", "AKIA_TEST", "SECRET_TEST", "fri-sites")
        for bad_proxy in (
            "https://user:TOP_SECRET_PASS@192.0.2.1:8443",
            "socks5://user:TOP_SECRET_PASS@192.0.2.1:1080",
            "http://",
            "http:/192.0.2.1:3128",
        ):
            with (
                mock.patch.dict(os.environ, {"HTTPS_PROXY": bad_proxy}, clear=True),
                mock.patch("publish_r2.http.client.HTTPSConnection") as https_cls,
            ):
                with self.assertRaises(ValueError) as ctx:
                    client.head_object("blobs/abc")
                self.assertNotIn("TOP_SECRET_PASS", str(ctx.exception))
                https_cls.assert_not_called()

    def test_client_from_env_forwards_proxy_settings(self) -> None:
        env = {
            "R2_ACCOUNT_ID": "acct",
            "R2_ACCESS_KEY_ID": "AKIA_TEST",
            "R2_SECRET_ACCESS_KEY": "SECRET_TEST",
            "HTTPS_PROXY": "http://192.0.2.1:3128",
        }
        conn = self._mock_https_conn(status=404)
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("publish_r2.http.client.HTTPSConnection", return_value=conn) as https_cls,
        ):
            client = publish_r2.client_from_env(env, "airo")
            self.assertEqual(client.head_object("blobs/x"), (False, 0))
        https_cls.assert_called_once_with("192.0.2.1", 3128, timeout=client.timeout, context=client._ssl_ctx)
        conn.set_tunnel.assert_called_once_with("acct.r2.cloudflarestorage.com", 443, headers=None)


class GarbageCollectionTests(ClockedCase):
    def setUp(self) -> None:
        super().setUp()
        self.a = self.publish("airo", "r-a", "<h1>A</h1>", csv_text="a\n")
        self.b = self.publish("airo", "r-b", "<h1>B</h1>", csv_text="b\n")
        self.rsi = self.publish("rsi", "r-x", "<h1>X</h1>", csv_text="x\n")
        self.live = {k for k in self.client.objects if k.startswith("blobs/")}
        self.orphan = "blobs/" + "d" * 64
        self.young = "blobs/" + "e" * 64
        self.unknown_age = "blobs/" + "f" * 64
        self.client.objects[self.orphan] = b"orphan"
        self.client.objects[self.young] = b"upload in progress"
        self.client.objects[self.unknown_age] = b"?"
        self.client.modified[self.young] = NOW + datetime.timedelta(minutes=1)
        self.client.modified[self.unknown_age] = None

    def test_report_only_by_default(self) -> None:
        before = dict(self.client.objects)
        report = publish_r2.collect_garbage(self.client)
        self.assertEqual(self.client.objects, before)
        self.assertEqual(
            {k: report[k] for k in ("unreferenced", "kept_too_young", "deleted", "dry_run")},
            {"unreferenced": 1, "kept_too_young": 2, "deleted": 0, "dry_run": True},
        )

    def test_deletes_only_old_blobs_no_manifest_in_the_bucket_refers_to(self) -> None:
        report = publish_r2.collect_garbage(self.client, delete=True)
        self.assertEqual(report["deleted"], 1)
        blobs = {k for k in self.client.objects if k.startswith("blobs/")}
        # Every blob of the current and the rollback-eligible publications, of every dashboard, survives.
        self.assertEqual(blobs, self.live | {self.young, self.unknown_age})
        publish_r2.rollback(self.client, "airo")
        for entry in self.client.current("airo")["files"].values():
            self.assertIn(f"blobs/{entry['sha256']}", self.client.objects)

    def test_blobs_of_pruned_publications_become_collectable(self) -> None:
        for i in range(3):
            self.publish("airo", f"r-n{i}", f"<h1>N{i}</h1>", csv_text=f"n{i}\n", keep_releases=1)
        report = publish_r2.collect_garbage(self.client, delete=True)
        self.assertGreater(report["deleted"], 1)
        kept = set()
        for key in self.client.list_keys(""):
            if key.endswith(".json") and not key.startswith("blobs/"):
                kept |= {f"blobs/{e['sha256']}" for e in json.loads(self.client.objects[key])["files"].values()}
        self.assertTrue(kept <= set(self.client.objects))

    def test_refuses_when_the_manifests_cannot_all_be_read(self) -> None:
        before = dict(self.client.objects)
        self.client.objects["rsi/releases/broken.json"] = b"{not json"
        with self.assertRaises(ValueError):
            publish_r2.collect_garbage(self.client, delete=True)
        self.client.objects["rsi/releases/broken.json"] = b'{"files": {"x": {"sha256": "nope"}}}'
        with self.assertRaisesRegex(RuntimeError, "malformed"):
            publish_r2.collect_garbage(self.client, delete=True)
        self.client.objects["rsi/releases/broken.json"] = b'{"release": "r"}'
        with self.assertRaisesRegex(RuntimeError, "no file list"):
            publish_r2.collect_garbage(self.client, delete=True)
        del self.client.objects["rsi/releases/broken.json"]
        self.assertEqual(self.client.objects, before)

    def test_refuses_an_empty_or_unlistable_bucket(self) -> None:
        empty = FakeR2Client()
        empty.objects[self.orphan] = b"orphan"
        with self.assertRaisesRegex(RuntimeError, "No current.json"):
            publish_r2.collect_garbage(empty, delete=True)
        self.assertIn(self.orphan, empty.objects)


if __name__ == "__main__":
    unittest.main()
