"""AIRO reads its panel and its Baseline condition from the harness (fri_forecaster.panel,
fri_forecaster.baseline), where other dashboards read them too: these pin that the two agree."""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO.parents[1] / "packages" / "forecaster"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from fri_forecaster import baseline, panel  # noqa: E402


class TestSharedWithAiro(unittest.TestCase):
    def test_airo_rows_are_the_shared_rows(self):
        from redlines import registry
        hand = [m for m in registry.MODELS if not m.get("auto") and not m.get("direct")]
        self.assertEqual([(m["key"], m["family"], m["label"], m["litellm_id"], m["epoch_name"]) for m in hand],
                         [tuple(m[f] for f in panel._FIELDS) for m in panel.MODELS])
        self.assertEqual(registry.PANEL_K, panel.PANEL_K)

    def test_airo_and_default_panel_both_use_rule_b(self):
        from redlines import eci as airo_eci, registry
        self.assertEqual(registry.PANEL_SET, panel.PANEL_SET_RULE_B)
        self.assertEqual(registry.PANEL_RULE, panel.RULE_LAB)
        self.assertEqual(panel.DEFAULT_RULE, panel.RULE_LAB)
        snap = airo_eci.latest()
        airo_members = registry.panel(snapshot=snap)
        rule_b_members, prov = panel.panel(snapshot=snap, snapshot_dir=airo_eci.SNAPSHOT_DIR, warn=False)
        self.assertEqual([m["label"] for m, _ in airo_members], [m["label"] for m in rule_b_members])
        self.assertEqual(prov["rule"], panel.RULE_LAB)
        self.assertEqual(prov["set"], panel.PANEL_SET_RULE_B)
        self.assertEqual(prov["weighting"], {"method": "eci_gap_exp", "half_life": 5.0})
        labs = [m["lab"] for m in rule_b_members]
        self.assertEqual(len(labs), len(set(labs)))
        self.assertEqual(labs.count("Anthropic"), 1)
        self.assertAlmostEqual(sum(m["weight"] for m in rule_b_members), 1.0, places=9)
        # Legacy one-per-family rule remains explicitly available for historical runs.
        legacy_members = registry.panel(snapshot=snap, rule=registry.LEGACY_PANEL_RULE)
        self.assertEqual([m["label"] for m, _ in legacy_members],
                         ["Opus 5.5", "GPT-6 Astra", "Sonnet 5.5", "Fable 5.1"])

    def test_airo_minimal_instrument_is_the_baseline_condition(self):
        sys.path.insert(0, str(REPO / "code"))
        import run_unified as ru
        self.assertEqual((ru.MINIMAL_SYSTEM, ru.MINIMAL_MAX_TURNS), (baseline.SYSTEM, baseline.MAX_TURNS))
        airo = ru.minimal_tools(ru.research_tools([{"key": "a", "label": "A"}])[0])
        self.assertEqual([{k: t[k] for k in ("name", "description", "parameters")} for t in airo], baseline.research_tools())


if __name__ == "__main__":
    unittest.main()
