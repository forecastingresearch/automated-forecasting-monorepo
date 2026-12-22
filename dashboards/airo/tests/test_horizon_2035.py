"""The 2035 horizon addendum: data/auto-arc/addendum-horizon-2035-2026-12-22.json.

Pins the end-to-end behavior of adding 2035 alongside the existing horizons
(keeping 2100):
  * 2035 appears in autoarc_ladder.json and autoarc_crosscutting.json in sorted
    chronological order (6mo, 12mo, 2028, 2030, 2035, 2050, 2100), with 2100 kept;
  * resolution date and incident counting windows handle 2035 through the
    shared machinery;
  * coherence checks audit 2030 -> 2035 -> 2050 -> 2100 horizon monotonicity
    and cross-question relations at 2035;
  * historical 6-horizon runs (without 2035) remain complete and render cleanly
    without empty 2035 tabs, invented values, or errors;
  * once a 7-horizon run lands beside 6-horizon history, 2035 appears in
    Timeline (with None for earlier dates), Graph 1, Graph 2, DataBank,
    Policy levers, and Capability.
"""
import copy
import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from redlines import conditional, runlog
from redlines.coherence import audit, load_spec
from redlines.instrument import CURRENT_INSTRUMENT, counting_windows
from redlines.questions import (
    all_questions,
    load_crosscutting,
    load_crosscutting_doc,
    load_ladder,
    resolves_on,
)
from redlines.registry import published_panel
from redlines.views import capability, conditional as conditional_view
from redlines.views import databank, graph1, graph2, timeline

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HORIZONS = ["6mo", "12mo", "2028", "2030", "2035", "2050", "2100"]


def _panel_labels():
    return [m["label"] for m, _ in published_panel()]


def _make_day_rows(day, horizons, *, protocol="unified-joint-combined-v14", with_scenarios=False):
    """Build a complete synthetic day's rows for the published panel."""
    spec = load_ladder()
    d = date.fromisoformat(day)
    resolves = {h: resolves_on(h, d, spec) for h in horizons}
    all_qs = list(all_questions())
    rows = []
    scenarios = [None]
    if with_scenarios:
        cb = json.loads((ROOT / "data" / "combined_conditions.json").read_text())
        scenarios += [
            {"id": c["id"], "group": c["group"], "label": c["label"],
             **({"leap_id": c["leap_id"]} if c.get("leap_id") else {}),
             **({"field": c["field"]} if c.get("field") else {})}
            for c in cb["conditions"]
        ]
    for i, label in enumerate(_panel_labels()):
        base_p = 0.02 * (i + 1)
        for scen in scenarios:
            mult = 1.0 if scen is None else 0.8
            for qid in all_qs:
                forecasts = []
                for idx, h in enumerate(horizons):
                    p = min(0.95, base_p * mult * (1 + 0.1 * idx))
                    forecasts.append({"horizon": h, "probability": round(p, 6)})
                rows.append({
                    "run_id": f"{day}T1200Z",
                    "elicited_at": f"{day}T12:00:0{i}+00:00",
                    "run_date": day,
                    "question_id": qid,
                    "label": label,
                    "model": "x/" + label,
                    "condition": "none",
                    "variant": "none",
                    "arm": "joint#0",
                    "call_id": f"{day}:{label}:none",
                    "batch_size": len(all_qs),
                    "instrument_version": CURRENT_INSTRUMENT,
                    "protocol": protocol,
                    "resolves_on": resolves,
                    "scenario": scen,
                    "grounded": True,
                    "elicited": {"eci_forecast": {"p10": 168, "p25": 170, "p50": 172, "p75": 175, "p90": 178},
                                 "target_date": "2027-06-29"} if with_scenarios else None,
                    "forecasts": forecasts,
                })
    return rows


class TestHorizon2035DataAndCoherence(unittest.TestCase):

    def test_ladder_and_crosscutting_include_2035_and_keep_2100(self):
        ladder = load_ladder()
        cross_doc = load_crosscutting_doc()
        self.assertEqual(ladder["horizons"], EXPECTED_HORIZONS)
        self.assertEqual(ladder["fixed_horizons"], ["2028", "2030", "2035", "2050", "2100"])
        self.assertEqual(ladder.get("horizon_since"), {"2035": "2026-12-22"})
        for q in ladder["questions"] + load_crosscutting():
            self.assertEqual(q["horizons"], EXPECTED_HORIZONS, q["id"])
            self.assertIn("/ by the end of 2030 / by the end of 2035 / by the end of 2050 / by the end of 2100?", q["text"], q["id"])
        addenda = [a["file"] for a in cross_doc["provenance"]["addenda"]]
        self.assertIn("data/auto-arc/addendum-horizon-2035-2026-12-22.json", addenda)

    def test_resolves_on_and_counting_windows_cover_2035(self):
        spec = load_ladder()
        self.assertEqual(resolves_on("2035", date(2026, 12, 22), spec), "2035-12-31")
        q = spec["questions"][0]
        win = counting_windows(q, EXPECTED_HORIZONS, date(2026, 12, 22), spec)
        self.assertEqual(win["2035"], {"start": "2026-12-22", "end": "2035-12-31", "timezone": "UTC", "harm_years": 3})

    def test_coherence_audits_2035_monotonicity_and_relations(self):
        spec = load_spec()
        # Horizon monotonicity: 2030 > 2035 flags a violation; 2035 > 2050 flags a violation.
        bad_lo = {("catastrophe:ai", "m"): {"2030": 10.0, "2035": 5.0, "2050": 20.0, "2100": 30.0}}
        self.assertGreaterEqual(audit(bad_lo, spec, labels=["m"], horizons=["2030", "2035", "2050", "2100"])["HORIZON"]["bad"], 1)
        bad_hi = {("catastrophe:ai", "m"): {"2030": 5.0, "2035": 25.0, "2050": 20.0, "2100": 30.0}}
        self.assertGreaterEqual(audit(bad_hi, spec, labels=["m"], horizons=["2030", "2035", "2050", "2100"])["HORIZON"]["bad"], 1)
        good = {("catastrophe:ai", "m"): {"2030": 5.0, "2035": 15.0, "2050": 20.0, "2100": 30.0}}
        self.assertEqual(audit(good, spec, labels=["m"], horizons=["2030", "2035", "2050", "2100"])["HORIZON"]["bad"], 0)
        # Subset relation at 2035: catastrophe:ai > catastrophe:general flags a violation.
        bad_sub = {("catastrophe:ai", "m"): {"2035": 20.0}, ("catastrophe:general", "m"): {"2035": 10.0}}
        self.assertGreaterEqual(audit(bad_sub, spec, labels=["m"], horizons=["2035"])["SUBSET"]["bad"], 1)


class TestHorizon2035ViewsAndHistory(unittest.TestCase):

    def test_six_horizon_history_stays_complete_and_views_omit_unanswered_2035(self):
        six = [h for h in EXPECTED_HORIZONS if h != "2035"]
        rows = _make_day_rows("2026-12-18", six, protocol="unified-joint-combined-v13")
        self.assertEqual(len(runlog.complete_panel_rows(rows)), len(rows))
        with patch.object(timeline, "load_runlog", return_value=rows), \
                patch.object(graph1, "load_runlog", return_value=rows), \
                patch.object(graph2, "load_runlog", return_value=rows), \
                patch.object(databank, "load_runlog", return_value=rows):
            tl, g1, g2, bank = timeline.build(), graph1.build(), graph2.build(), databank.build()
        self.assertNotIn("2035", tl["questions"][0]["horizons"])
        self.assertNotIn("2035", g1["questions"][0]["horizons"])
        self.assertNotIn("2035", g2["horizons"])
        self.assertNotIn("2035", [h["key"] for h in bank["horizons"]])
        # 2100 stays present.
        self.assertIn("2100", tl["questions"][0]["horizons"])
        self.assertIn("2100", g2["horizons"])

    def test_views_handle_2035_landing_beside_six_horizon_history(self):
        six = [h for h in EXPECTED_HORIZONS if h != "2035"]
        old_rows = _make_day_rows("2026-12-18", six, protocol="unified-joint-combined-v13")
        new_rows = _make_day_rows("2026-12-25", EXPECTED_HORIZONS, protocol="unified-joint-combined-v14")
        self.assertEqual(len(runlog.complete_panel_rows(old_rows)), len(old_rows))
        self.assertEqual(len(runlog.complete_panel_rows(new_rows)), len(new_rows))
        combined_rows = old_rows + new_rows

        with patch.object(timeline, "load_runlog", return_value=combined_rows), \
                patch.object(graph1, "load_runlog", return_value=combined_rows), \
                patch.object(graph2, "load_runlog", return_value=combined_rows), \
                patch.object(databank, "load_runlog", return_value=combined_rows):
            tl, g1, g2, bank = timeline.build(), graph1.build(), graph2.build(), databank.build()

        self.assertEqual(tl["questions"][0]["horizons"], EXPECTED_HORIZONS)
        self.assertEqual(g1["questions"][0]["horizons"], EXPECTED_HORIZONS)
        self.assertEqual(g2["horizons"], EXPECTED_HORIZONS)
        self.assertEqual([h["key"] for h in bank["horizons"]], EXPECTED_HORIZONS)

        q = next(x for x in tl["questions"] if x["id"] == "catastrophe:ai")
        # Historical 2026-12-18 snapshot has None for 2035 (never invented); 2026-12-25 has real numbers.
        self.assertIsNone(q["median"]["2035"][0])
        self.assertIsNotNone(q["median"]["2035"][1])
        for s in q["series"]:
            self.assertIsNone(s["ps"]["2035"][0])
            self.assertIsNotNone(s["ps"]["2035"][1])
        # Existing 2030 and 2100 series remain intact at both dates.
        for h in ("2030", "2100"):
            self.assertIsNotNone(q["median"][h][0])
            self.assertIsNotNone(q["median"][h][1])
        # Graph 2 and DataBank carry 2035 and 2100.
        self.assertIn("2035", g2["byHorizon"])
        self.assertIn("2100", g2["byHorizon"])
        self.assertTrue(bank["rows"])
        self.assertIn("2035", bank["rows"][0]["byHorizon"])
        self.assertIn("2100", bank["rows"][0]["byHorizon"])

    def test_conditional_and_capability_views_include_2035_only_when_answered(self):
        six = [h for h in EXPECTED_HORIZONS if h != "2035"]
        cb = json.loads((ROOT / "data" / "combined_conditions.json").read_text())
        pol_spec = conditional.group_view(cb, "policy")
        cap_spec = conditional.group_view(cb, "capability")

        old_cond = _make_day_rows("2026-12-18", six, protocol="unified-joint-combined-v13", with_scenarios=True)
        new_cond = _make_day_rows("2026-12-29", EXPECTED_HORIZONS, protocol="unified-joint-combined-v14", with_scenarios=True)

        # Pre-2035 combined run: Policy levers and Capability omit 2035 cleanly.
        picked_old = {"rows": old_cond, "spec": pol_spec, "day": "2026-12-18",
                      "protocol": "unified-joint-combined-v13",
                      "source": {"set": "data/combined_conditions.json", "group": "policy", "slug": "combined",
                                 "log": "results/conditional_runs_combined.jsonl"}}
        with patch.object(conditional_view, "pick_source", return_value=picked_old):
            c_old = conditional_view.build()
        self.assertEqual(c_old["horizons"], ["2030", "2050"])
        self.assertEqual(c_old["questions"][0]["horizons"], ["2030", "2050"])

        cap_pick_old = (cap_spec, conditional.group_rows(old_cond, "capability"),
                        "combined", "capability", "data/combined_conditions.json",
                        "unified-joint-combined-v13")
        with patch.object(capability, "_pick", return_value=cap_pick_old):
            cap_old = capability.build()["variants"][0]
        self.assertEqual(cap_old["horizons"], ["2030", "2050"])

        # Post-2035 combined run: Policy levers and Capability include 2030, 2035, 2050.
        picked_new = {"rows": new_cond, "spec": pol_spec, "day": "2026-12-29",
                      "protocol": "unified-joint-combined-v14",
                      "source": {"set": "data/combined_conditions.json", "group": "policy", "slug": "combined",
                                 "log": "results/conditional_runs_combined.jsonl"}}
        with patch.object(conditional_view, "pick_source", return_value=picked_new):
            c_new = conditional_view.build()
        self.assertEqual(c_new["horizons"], ["2030", "2035", "2050"])
        self.assertEqual(c_new["questions"][0]["horizons"], ["2030", "2035", "2050"])

        cap_pick_new = (cap_spec, conditional.group_rows(new_cond, "capability"),
                        "combined", "capability", "data/combined_conditions.json",
                        "unified-joint-combined-v14")
        with patch.object(capability, "_pick", return_value=cap_pick_new):
            cap_new = capability.build()["variants"][0]
        self.assertEqual(cap_new["horizons"], ["2030", "2035", "2050"])
        self.assertEqual(cap_new["questions"][0]["horizons"], ["2030", "2035", "2050"])


if __name__ == "__main__":
    unittest.main()
