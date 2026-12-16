"""Validation tests for Phase 1 forecast-prod job service ops templates."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from fri_forecaster.service.auth import CallerRegistry

OPS_DIR = Path(__file__).resolve().parents[1]
EXAMPLES = OPS_DIR / "examples"


class TestForecastServiceOpsTemplates(unittest.TestCase):
    def test_callers_example_valid_and_enforces_cos_main_guardrails(self):
        path = EXAMPLES / "callers.json.example"
        data = json.loads(path.read_text(encoding="utf-8"))
        reg = CallerRegistry(data=data)
        cos = reg.policy_for_caller_id("<cos-main-service-token-common-name>")
        self.assertIsNotNone(cos)
        self.assertEqual(cos.name, "cos-main")
        self.assertEqual(cos.auto_approve_usd, 50.0)
        self.assertEqual(cos.monthly_budget_usd, 500.0)
        self.assertEqual(cos.max_concurrent_jobs, 2)
        self.assertIn("raw_prompt", cos.scopes)

        staff = reg.policy_for_caller_id("researcher@forecastingresearch.org")
        self.assertIsNotNone(staff)
        self.assertEqual(staff.name, "fri-staff")
        self.assertNotIn("raw_prompt", staff.scopes)

    def test_service_config_example_binds_loopback(self):
        cfg = json.loads((EXAMPLES / "service.json.example").read_text(encoding="utf-8"))
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 8787)
        self.assertEqual(cfg["max_concurrent_jobs"], 2)
        self.assertEqual(cfg["panel_freshness_ttl_sec"], 300)

    def test_systemd_units_and_cloudflared_template(self):
        daemon_unit = (EXAMPLES / "fri-forecastd.service").read_text(encoding="utf-8")
        worker_unit = (EXAMPLES / "fri-forecast-worker.service").read_text(encoding="utf-8")
        refresh_unit = (EXAMPLES / "fri-panel-refresh.service").read_text(encoding="utf-8")
        refresh_timer = (EXAMPLES / "fri-panel-refresh.timer").read_text(encoding="utf-8")
        cf_cfg = (EXAMPLES / "cloudflared-forecast.yml").read_text(encoding="utf-8")

        self.assertIn("fri-forecastd", daemon_unit)
        self.assertIn("FRI_ALERTS_FILE=/srv/dashboards/airo/home/.config/fri-forecaster/alerts.json", daemon_unit)
        self.assertIn("/srv/dashboards/airo/state", daemon_unit)
        self.assertIn("fri-forecast-worker", worker_unit)
        self.assertIn("fri_forecaster.panel_refresh", refresh_unit)
        self.assertIn("OnCalendar=", refresh_timer)
        self.assertIn("http://127.0.0.1:8787", cf_cfg)
        self.assertIn("forecast.<utility-domain>", cf_cfg)
        self.assertTrue((OPS_DIR / "FORECAST_SERVICE.md").is_file())


if __name__ == "__main__":
    unittest.main()
