"""AIRO Rule B tests: top-4 <=1/lab selection, keyed-subset degradation with
missing-key alerting, H=5 ECI-weighted aggregation on Rule B dates, and strict
preservation of legacy unweighted medians on pre-Rule B dates."""
import contextlib
import csv
import importlib.util
import io
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO.parents[1] / "packages" / "forecaster"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from fri_forecaster import panel as fpanel  # noqa: E402
from redlines import conditional, eci, experiments, instrument, registry, runlog  # noqa: E402
from redlines.views import capability, databank, graph1, graph2, timeline  # noqa: E402


def _runner():
    spec = importlib.util.spec_from_file_location("run_unified", REPO / "code" / "run_unified.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_published_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                    "Organization", "Country (of organization)", "Model accessibility",
                    "Accessibility group", "model_versions"])
        for name, score, org in rows:
            w.writerow([name, name, score, score - 3, score + 3, "2026-11-18", org,
                        "United States of America", "API access", "Closed weights", ""])


class TestAiroRuleBLivePanel(unittest.TestCase):
    """Keyed-subset Rule B execution with soft missing-key alerts and no 5th-lab backfill."""

    def test_keyed_subset_renormalizes_weights_and_alerts_without_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "epoch_capabilities_index_2026-12-08.csv"
            _write_published_csv(snap_path, [
                ("Claude Opus 5.5", 173.0, "Anthropic"),
                ("Claude Fable 5.1", 172.0, "Anthropic"),     # 2nd Anthropic: passed over
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Muse Wonder", 164.0, "Meta AI"),            # 4th lab, unkeyed
                ("Grok 4.20", 163.0, "xAI"),                  # 5th lab: must NOT backfill
            ])
            snap = (date(2026, 12, 8), snap_path)
            alerts = []
            held = lambda provider: provider in ("anthropic", "openai", "google", "xai")
            with mock.patch.object(fpanel, "notify_missing_keys",
                                   side_effect=lambda dep, mk, sn: alerts.append((dep, mk, sn)) or 1):
                members, prov = registry.live_panel(
                    snapshot=snap, held=held, alert_deployment="airo", warn=False,
                )
            # Only the 3 keyed labs from the ideal top-4 roster run; Grok 4.20 does NOT backfill.
            self.assertEqual([m["label"] for m, _, _ in members],
                             ["Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro"])
            self.assertEqual(prov["set"], "eci_top4_1perlab")
            self.assertEqual(prov["rule"], "one_per_lab")
            self.assertEqual(prov["weighting"], {"method": "eci_gap_exp", "half_life": 5.0})
            expected_ws = fpanel.eci_weights([173.0, 171.0, 168.0], half_life=5.0)
            for (_, _, w), ew in zip(members, expected_ws):
                self.assertAlmostEqual(w, ew, places=9)
            self.assertAlmostEqual(sum(w for _, _, w in members), 1.0, places=9)
            self.assertEqual(len(prov["missing_keys"]), 1)
            self.assertEqual(prov["missing_keys"][0]["model"], "Muse Wonder")
            self.assertEqual(prov["missing_keys"][0]["env_vars"], ["META_API_KEY"])
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0][0], "airo")

    def test_zero_keyed_labs_raises_missing_key_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "epoch_capabilities_index_2026-12-08.csv"
            _write_published_csv(snap_path, [
                ("Claude Opus 5.5", 173.0, "Anthropic"),
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Grok 4.20", 163.0, "xAI"),
            ])
            snap = (date(2026, 12, 8), snap_path)
            with self.assertRaises(fpanel.MissingKeyError):
                registry.live_panel(snapshot=snap, held=lambda p: False, warn=False)


class TestAiroRuleBAggregationAndHistory(unittest.TestCase):
    """Rule B dates use H=5 ECI-weighted mean; legacy dates keep exact unweighted median."""

    def _rule_b_stamp(self, snapshot="2026-10-01"):
        # 3-of-4 keyed Rule B panel with distinct ECIs so weighted mean != median.
        # Weights with H=5 for [175, 170, 165] are [4/7, 2/7, 1/7].
        ws = fpanel.eci_weights([175.0, 170.0, 165.0], half_life=5.0)
        return {
            "set": registry.PANEL_SET,
            "rule": registry.PANEL_RULE,
            "k": 4,
            "snapshot": snapshot,
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [
                {"label": "Opus 5.5", "lab": "Anthropic", "eci": 175.0, "rank": 1, "weight": round(ws[0], 6)},
                {"label": "GPT-6 Astra", "lab": "OpenAI", "eci": 170.0, "rank": 2, "weight": round(ws[1], 6)},
                {"label": "Gemini 3.1 Pro", "lab": "Google", "eci": 165.0, "rank": 3, "weight": round(ws[2], 6)},
            ],
        }

    def test_row_weights_and_aggregate_values_distinguish_legacy_vs_rule_b(self):
        legacy_rows = [{"panel": {"set": "eci_topk", "k": 4, "snapshot": "2026-10-01"},
                        "run_date": "2026-12-08", "elicited_at": "2026-12-08T12:00:00Z"}]
        rule_b_rows = [{"panel": self._rule_b_stamp(),
                        "run_date": "2026-12-11", "elicited_at": "2026-12-11T12:00:00Z"}]
        self.assertIsNone(registry.row_weights(legacy_rows))
        w = registry.row_weights(rule_b_rows)
        self.assertIsNotNone(w)
        self.assertAlmostEqual(sum(w.values()), 1.0, places=6)

        vals = {"Opus 5.5": 80.0, "GPT-6 Astra": 50.0, "Gemini 3.1 Pro": 10.0}
        # Legacy: unweighted median = 50.0
        self.assertEqual(registry.aggregate_values(vals, None), 50.0)
        # Rule B: H=5 ECI-weighted mean = (80*4 + 50*2 + 10*1)/7 = 430/7 = 61.428571...
        expected = (80.0 * 4 + 50.0 * 2 + 10.0 * 1) / 7.0
        self.assertAlmostEqual(registry.aggregate_values(vals, w), expected, places=4)

    def test_complete_panel_rows_accepts_keyed_subset_rule_b_and_fails_closed_when_short(self):
        stamp = self._rule_b_stamp()
        rows = []
        for label, p in [("Opus 5.5", 0.08), ("GPT-6 Astra", 0.05), ("Gemini 3.1 Pro", 0.01)]:
            rows.append({
                "run_date": "2026-12-11",
                "elicited_at": "2026-12-11T12:00:00Z",
                "instrument_version": instrument.CURRENT_INSTRUMENT,
                "question_id": "catastrophe:ai",
                "label": label,
                "call_id": f"c:{label}",
                "batch_size": 1,
                "scope": "headline",
                "panel": stamp,
                "resolves_on": {"6mo": "2027-06-11", "12mo": "2027-12-11", "2028": "2028-12-31",
                                "2030": "2030-12-31", "2050": "2050-12-31", "2100": "2100-12-31"},
                "forecasts": [
                    {"horizon": h, "probability": p}
                    for h in ("6mo", "12mo", "2028", "2030", "2050", "2100")
                ],
            })
        # Complete 3-of-4 keyed-subset Rule B run passes completeness.
        self.assertEqual(len(runlog.complete_panel_rows(rows)), 3)
        # Missing 1 of the 3 seated keyed models fails closed.
        self.assertEqual(runlog.complete_panel_rows(rows[:-1]), [])

    def test_timeline_preserves_legacy_median_and_uses_rule_b_weighted_mean(self):
        rule_b_stamp = self._rule_b_stamp()
        legacy_stamp = {"set": "eci_topk", "k": 4, "snapshot": "2026-10-01"}

        def make_day(day, stamp, probs, condition="none"):
            out = []
            for label, p in probs.items():
                out.append({
                    "run_id": f"{day}T1200Z",
                    "run_date": day,
                    "elicited_at": f"{day}T12:00:00Z",
                    "instrument_version": instrument.CURRENT_INSTRUMENT,
                    "question_id": "catastrophe:ai",
                    "label": label,
                    "call_id": f"{day}:{condition}:{label}",
                    "batch_size": 1,
                    "scope": "headline",
                    "condition": condition,
                    "variant": condition,
                    "pooled": True,
                    "publish": True,
                    "protocol": "unified-joint-combined-v13",
                    "panel": stamp,
                    "resolves_on": {"2030": "2030-12-31"},
                    "forecasts": [{"horizon": "2030", "probability": p}],
                })
            return out

        legacy_probs = {"Opus 5.5": 0.80, "GPT-6 Astra": 0.50, "Sonnet 5.5": 0.10, "Fable 5.1": 0.10}
        rule_b_probs = {"Opus 5.5": 0.80, "GPT-6 Astra": 0.50, "Gemini 3.1 Pro": 0.10}
        # Give all 6 horizons for catastrophe:ai so complete_panel_rows passes.
        hs = ("6mo", "12mo", "2028", "2030", "2050", "2100")
        resolves = {"6mo": "2027-06-11", "12mo": "2027-12-11", "2028": "2028-12-31",
                    "2030": "2030-12-31", "2050": "2050-12-31", "2100": "2100-12-31"}
        rows = []
        for day, stamp, probs in [("2026-12-08", legacy_stamp, legacy_probs),
                                  ("2026-12-11", rule_b_stamp, rule_b_probs)]:
            for cond in ("none", "independent"):
                for r in make_day(day, stamp, probs, condition=cond):
                    r["resolves_on"] = resolves
                    r["forecasts"] = [{"horizon": h, "probability": r["forecasts"][0]["probability"]} for h in hs]
                    rows.append(r)

        with mock.patch.object(timeline, "load_runlog", return_value=rows):
            blob = timeline.build()
        q = next(q for q in blob["questions"] if q["id"] == "catastrophe:ai")
        self.assertEqual([s["date"] for s in blob["snapshots"]], ["2026-12-08", "2026-12-11"])
        self.assertEqual(blob["snapshots"][0]["panel"], ["eci_topk"])
        self.assertEqual(blob["snapshots"][1]["panel"], ["eci_top4_1perlab"])
        # Day 0 (legacy eci_topk): unweighted median of [80, 50, 10, 10] = 30.0%
        self.assertEqual(q["median"]["2030"][0], 30.0)
        self.assertEqual(q["variants"]["none"]["2030"][0], 30.0)
        # Day 1 (Rule B): H=5 ECI-weighted mean of [80, 50, 10] with [4/7, 2/7, 1/7] = 61.429%
        expected_rb = round((80.0 * 4 + 50.0 * 2 + 10.0 * 1) / 7.0, 3)
        self.assertEqual(q["median"]["2030"][1], expected_rb)
        self.assertEqual(q["variants"]["none"]["2030"][1], expected_rb)

    def test_conditional_summarize_uses_eci_weighted_geometric_mean_on_rule_b(self):
        stamp = self._rule_b_stamp()
        policies = {"slug": "test", "kind": "policy", "source": {}, "conditions": [
            {"id": "p1", "label": "Policy 1", "leap_id": "P1"},
        ]}
        # Ratios: Opus 5.5 -> 4x, GPT-6 Astra -> 2x, Gemini 3.1 Pro -> 1x
        rows = []
        for label, base, cond_p in [("Opus 5.5", 0.10, 0.40), ("GPT-6 Astra", 0.10, 0.20), ("Gemini 3.1 Pro", 0.10, 0.10)]:
            rows.append({
                "run_id": "2026-12-11T1200Z", "run_date": "2026-12-11", "elicited_at": "2026-12-11T12:00:00Z",
                "question_id": "catastrophe:ai", "label": label, "call_id": f"c:{label}",
                "grounded": True, "scenario": None, "panel": stamp,
                "forecasts": [{"horizon": "2030", "probability": base}],
            })
            rows.append({
                "run_id": "2026-12-11T1200Z", "run_date": "2026-12-11", "elicited_at": "2026-12-11T12:00:00Z",
                "question_id": "catastrophe:ai", "label": label, "call_id": f"c:{label}",
                "grounded": True, "scenario": {"id": "p1"}, "panel": stamp,
                "forecasts": [{"horizon": "2030", "probability": cond_p}],
            })
        summary = conditional.summarize(rows, policies=policies, horizons=("2030",), rungs=[])
        e = summary["questions"]["catastrophe:ai"]["2030"]["ensemble"]["p1"]
        expected_ratio = math.exp((math.log(4.0) * 4 + math.log(2.0) * 2 + math.log(1.0) * 1) / 7.0)
        self.assertAlmostEqual(e["ratio"], expected_ratio, places=5)
        self.assertNotAlmostEqual(e["ratio"], 2.0, places=2)  # unweighted median would be 2.0

    def test_validate_launch_run_accepts_keyed_subset_rule_b_and_rejects_bad_weights(self):
        ru = _runner()
        airo = experiments.load("airo")
        day = date(2026, 12, 11)   # Friday: ordinary front-page/headline day
        snap_day = date(2026, 10, 1)
        # On 2026-10-01 the ideal Rule B top-4 labs include Opus 5.5 (Anthropic) and
        # GPT-6 Astra (OpenAI) as runnable keyed seats (Moonshot/Google top models on
        # that older snapshot are not in the hand table). Simulate a keyed-subset Rule B run.
        ideal = fpanel.rule_b_roster(eci.ranked(eci.snapshot_path(snap_day)), 4, table=registry._panel_rows())
        by_epoch = {m["epoch_name"]: m for m in registry.MODELS}
        subset = [(by_epoch[r["model"]], r) for r, _ in ideal if r["model"] in by_epoch]
        self.assertGreaterEqual(len(subset), 2)
        ws = fpanel.eci_weights([r["eci"] for _, r in subset], half_life=5.0)
        stamp = {
            "set": registry.PANEL_SET,
            "rule": registry.PANEL_RULE,
            "k": 4,
            "snapshot": snap_day.isoformat(),
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [
                {"label": m["label"], "lab": fpanel._record_lab(r, {**m, "model": m["litellm_id"]}),
                 "eci": r["eci"], "rank": r["rank"], "weight": round(w, 6)}
                for (m, r), w in zip(subset, ws)
            ],
        }
        pol = ru.load_policies(ru.COMBINED)
        g, b, h, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
        h = ru.set_horizons(pol, h)
        rows = []
        for cid in airo["pooled"]:
            c = experiments.asking(airo, airo["conditions"][cid], experiments.scope_on(airo, airo["conditions"][cid], day))
            scope = c["asks"]
            ids = experiments.scope_questions(airo, scope, [q["id"] for qs in b.values() for q in qs])
            batch, asked, its_set = ru.scope_batch(b, ids), [], ru.scope_set(pol)

            def fake(model, prompt, *, files, **kw):
                cells = [{"question_id": q["id"], "horizon": hz, "probabilities": {"unconditional": 0.05}}
                         for gg in g for q in batch[gg["key"]] for hz in h if hz in q["horizons"]]
                ws_dir = tempfile.mkdtemp(prefix="airo-ruleb-ws-")
                Path(ws_dir, "forecast.json").write_text(
                    json.dumps({"forecasts": cells, "rationale": "rule-b synthetic", "key_sources": []}),
                    encoding="utf-8",
                )
                return {"rationale": "rule-b synthetic", "key_sources": []}, [], ws_dir

            for m, _ in subset:
                with mock.patch.object(ru, "call_workspace", fake):
                    rows += ru.run_one_joint(m["label"], m["litellm_id"], g, batch, h,
                                             "2026-12-11T1200Z", 0, spec, asked, its_set,
                                             c, "airo", panel=stamp, today=day)

        with tempfile.TemporaryDirectory() as tmp:
            res = Path(tmp)
            (res / "conditional_runs_combined").mkdir()
            log_file = res / "conditional_runs_combined" / "2026-12-11T1200Z.jsonl"
            log_file.write_text("".join(json.dumps(r) + "\n" for r in rows))
            out = res / "report.json"
            proc = subprocess.run(
                [sys.executable, str(REPO / "code" / "validate_launch_run.py"),
                 "--results", str(res), "--date", day.isoformat(), "--out", str(out)],
                capture_output=True, text=True, cwd=REPO,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr + out.read_text())
            report = json.loads(out.read_text())
            self.assertTrue(report["passed_integrity_checks"])
            self.assertEqual(report["models"], sorted(m["label"] for m, _ in subset))

            # Tamper weights -> validator must reject!
            bad_rows = [dict(r, panel={**r["panel"], "members": [
                {**mm, "weight": 1.0 / len(subset)} for mm in r["panel"]["members"]
            ]}) for r in rows]
            log_file.write_text("".join(json.dumps(r) + "\n" for r in bad_rows))
            proc_bad = subprocess.run(
                [sys.executable, str(REPO / "code" / "validate_launch_run.py"),
                 "--results", str(res), "--date", day.isoformat(), "--out", str(out)],
                capture_output=True, text=True, cwd=REPO,
            )
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn("weights disagree", out.read_text())

            # Tamper recorded ECI (even with self-consistent fake weights) -> must reject against snapshot!
            fake_ecis = [200.0, 100.0][:len(subset)]
            fake_ws = fpanel.eci_weights(fake_ecis, half_life=5.0)
            bad_eci_rows = [dict(r, panel={**r["panel"], "members": [
                {**mm, "eci": fe, "weight": round(fw, 6)}
                for mm, fe, fw in zip(r["panel"]["members"], fake_ecis, fake_ws)
            ]}) for r in rows]
            log_file.write_text("".join(json.dumps(r) + "\n" for r in bad_eci_rows))
            proc_bad_eci = subprocess.run(
                [sys.executable, str(REPO / "code" / "validate_launch_run.py"),
                 "--results", str(res), "--date", day.isoformat(), "--out", str(out)],
                capture_output=True, text=True, cwd=REPO,
            )
            self.assertNotEqual(proc_bad_eci.returncode, 0)
            self.assertIn("ECI score disagrees with snapshot", out.read_text())

            # Missing (None) recorded ECI -> must fail cleanly as ValueError, never TypeError!
            none_eci_rows = [dict(r, panel={**r["panel"], "members": [
                {**mm, "eci": None} for mm in r["panel"]["members"]
            ]}) for r in rows]
            log_file.write_text("".join(json.dumps(r) + "\n" for r in none_eci_rows))
            proc_none_eci = subprocess.run(
                [sys.executable, str(REPO / "code" / "validate_launch_run.py"),
                 "--results", str(res), "--date", day.isoformat(), "--out", str(out)],
                capture_output=True, text=True, cwd=REPO,
            )
            self.assertNotEqual(proc_none_eci.returncode, 0)
            self.assertNotIn("TypeError", proc_none_eci.stderr)
            self.assertIn("ECI score disagrees with snapshot", out.read_text())

    def test_standalone_bare_python_imports_without_installed_fri_forecaster(self):
        """Standalone scripts must work under bare python3 (-S, no PYTHONPATH / editable install)."""
        bare_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        # 1. validate_launch_run.py --help (relied on by code/publish_dashboard.sh)
        proc = subprocess.run(
            [sys.executable, "-S", str(REPO / "code" / "validate_launch_run.py"), "--help"],
            capture_output=True, text=True, cwd=REPO, env=bare_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("--results", proc.stdout)

        # 2. redlines.autoreg + fri_forecaster.panel_refresh import cleanly under bare python3 -S
        proc_snippet = subprocess.run(
            [sys.executable, "-S", "-c",
             "from redlines import eci, autoreg, registry\n"
             "from fri_forecaster import panel, panel_refresh\n"],
            capture_output=True, text=True, cwd=REPO, env=bare_env,
        )
        self.assertEqual(proc_snippet.returncode, 0, proc_snippet.stdout + proc_snippet.stderr)

    def test_registry_cli_respects_rule_b_no_backfill_when_unkeyed_lab_unregistered(self):
        """`python -m redlines.registry` must not backfill a 5th lab when a top-4 lab is unkeyed."""
        from fri_forecaster import keys
        with tempfile.TemporaryDirectory() as tmp:
            snap_dir = Path(tmp)
            snap_path = snap_dir / "epoch_capabilities_index_2026-12-08.csv"
            _write_published_csv(snap_path, [
                ("Claude Opus 5.5", 173.0, "Anthropic"),
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Kimi K2.5", 165.0, "Moonshot AI"),          # 4th lab: unkeyed & not in MODELS
                ("Grok 4.20", 163.0, "xAI"),                  # 5th lab: keyed, must NOT backfill
            ])
            held = lambda provider: provider in ("anthropic", "openai", "google", "xai")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(eci, "SNAPSHOT_DIR", snap_dir), \
                    mock.patch.object(keys, "held", held), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                registry.main(["4"])
            emitted = [line.split("\t")[0] for line in out.getvalue().splitlines()]
            self.assertEqual(emitted, ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro"])
            self.assertNotIn("Grok 4.20", emitted)
            self.assertIn("Kimi K2.5", err.getvalue())

    def test_registry_cli_respects_rule_b_no_backfill_when_unkeyed_lab_in_models(self):
        """Unkeyed top-4 lab present in MODELS (e.g. Muse Wonder) is omitted once without backfill."""
        from fri_forecaster import keys
        with tempfile.TemporaryDirectory() as tmp:
            snap_dir = Path(tmp)
            snap_path = snap_dir / "epoch_capabilities_index_2026-12-08.csv"
            _write_published_csv(snap_path, [
                ("Claude Opus 5.5", 173.0, "Anthropic"),
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Muse Wonder", 164.0, "Meta AI"),            # 4th lab: in MODELS, unkeyed
                ("Grok 4.20", 163.0, "xAI"),                  # 5th lab: keyed, must NOT backfill
            ])
            held = lambda provider: provider in ("anthropic", "openai", "google", "xai")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(eci, "SNAPSHOT_DIR", snap_dir), \
                    mock.patch.object(keys, "held", held), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                registry.main(["4"])
            emitted = [line.split("\t")[0] for line in out.getvalue().splitlines()]
            self.assertEqual(emitted, ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro"])
            self.assertNotIn("Grok 4.20", emitted)
            notes = [line for line in err.getvalue().splitlines() if "Muse Wonder" in line]
            self.assertEqual(len(notes), 1, err.getvalue())

    def test_redlines_eci_and_autoreg_honor_forecaster_eci_dir(self):
        """AIRO reads shared $FORECASTER_ECI_DIR snapshots/auto_models.json while keeping pinned vintages."""
        from redlines import autoreg
        with tempfile.TemporaryDirectory() as tmp:
            shared_dir = Path(tmp)
            snap_path = shared_dir / "epoch_capabilities_index_2026-12-19.csv"
            _write_published_csv(snap_path, [
                ("Claude Opus 5.5", 173.0, "Anthropic"),
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Grok 4.20", 164.0, "xAI"),
            ])
            with mock.patch.dict(os.environ, {"FORECASTER_ECI_DIR": str(shared_dir)}, clear=False):
                day, latest = eci.latest()
                self.assertEqual(day, date(2026, 12, 19))
                self.assertEqual(latest, snap_path)
                self.assertTrue(eci.snapshot_path(eci.PINNED).exists())
                self.assertEqual(autoreg.default_auto_models(), shared_dir / "auto_models.json")


if __name__ == "__main__":
    unittest.main()
