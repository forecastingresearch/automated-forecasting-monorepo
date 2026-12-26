"""The shared panel (top k by ECI, one seat per family) and the Baseline condition."""
import csv
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fri_forecaster import baseline, eci, panel


def _snapshot(tmp, day, rows):
    """A rank-format snapshot: rows are (model, eci)."""
    p = Path(tmp) / f"{eci.SNAPSHOT_PREFIX}{day}.csv"
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["rank", "model", "eci", "ci_low", "ci_high", "retrieved"])
        for i, (m, e) in enumerate(rows, 1):
            w.writerow([i, m, e, e - 3, e + 3, day])
    return date.fromisoformat(day), p


class TestRule(unittest.TestCase):
    TABLE = [{"epoch_name": "A 2", "family": "a"}, {"epoch_name": "A 1", "family": "a"},
             {"epoch_name": "B 1", "family": "b"}, {"epoch_name": "C 1", "family": "c"}]

    def _ranked(self, rows):
        return [{"model": m, "eci": e, "rank": i} for i, (m, e) in enumerate(rows, 1)]

    def test_top_k_one_seat_per_family_and_what_it_says(self):
        ranked = self._ranked([("A 2", 170), ("X 9", 169), ("A 1", 168), ("B 1", 160), ("C 1", 150)])
        members, warnings = panel.select(ranked, self.TABLE, 2, "snap.csv")
        self.assertEqual([m["epoch_name"] for m, _ in members], ["A 2", "B 1"])
        self.assertTrue(any("passed over A 1 (168)" in w and "A 2" in w for w in warnings), warnings)
        self.assertTrue(any("X 9" in w and "cannot run" in w for w in warnings), warnings)

    def test_a_tie_at_the_cut_and_a_short_panel(self):
        ranked = self._ranked([("B 1", 160), ("C 1", 160)])
        members, warnings = panel.select(ranked, self.TABLE, 1, "snap.csv")
        self.assertEqual(members[0][0]["epoch_name"], "B 1")
        self.assertTrue(any(w.startswith("tie at the cut") and "C 1" in w for w in warnings), warnings)
        _, warnings = panel.select(ranked, self.TABLE, 4, "snap.csv", stale="old")
        self.assertEqual(warnings[0], "old")
        self.assertTrue(any("only 2 of the top 4 in snap.csv" in w and "panel is short" in w for w in warnings))

    def test_a_new_run_refuses_a_top_model_it_holds_a_key_for_and_cannot_run(self):
        # X 9 ranks second, has no row, and its lab's key is held: no other model stands in for it.
        ranked = self._ranked([("A 2", 170), ("X 9", 169), ("B 1", 160)])
        ranked[1]["organization"] = "Google DeepMind"
        with self.assertRaises(panel.PanelError) as e:
            panel.require(ranked, self.TABLE, 2, "snap.csv", held=lambda provider: True)
        self.assertIn("X 9", str(e.exception))
        self.assertIn("GEMINI_API_KEY is set", str(e.exception))
        # Without that key X 9 is not in the ensemble at all: left out, and the run goes ahead.
        omitted = panel.require(ranked, self.TABLE, 2, "snap.csv", held=lambda provider: provider != "google")
        self.assertEqual(len(omitted), 1)
        self.assertIn("X 9 is left out of the ensemble: no API key for its lab (GEMINI_API_KEY)", omitted[0])
        # So is a model from a lab no key can be held for.
        ranked[1]["organization"] = "Moonshot"
        self.assertIn("Moonshot", panel.require(ranked, self.TABLE, 2, held=lambda provider: True)[0])

    def test_what_does_not_stop_a_new_run(self):
        held = lambda provider: True   # noqa: E731
        # A short panel is refused; a family pass-over or a tie is the rule working.
        self.assertRaises(panel.PanelError, panel.require, self._ranked([("B 1", 160)]), self.TABLE, 2, "snap.csv", held)
        ranked = self._ranked([("A 2", 170), ("A 1", 168), ("B 1", 160), ("C 1", 160)])
        self.assertTrue(panel.select(ranked, self.TABLE, 2)[1])
        self.assertEqual(panel.require(ranked, self.TABLE, 2, held=held), [])
        # An unrunnable model BELOW the cut costs nothing.
        ranked = self._ranked([("A 2", 170), ("B 1", 160), ("X 9", 150)])
        ranked[2]["organization"] = "OpenAI"
        self.assertEqual(panel.require(ranked, self.TABLE, 2, held=held), [])

    def test_gemini_goes_to_pi_under_its_own_provider_name(self):
        self.assertEqual(panel.pi_model("gemini/gemini-4-carbon"), "google/gemini-4-carbon")
        self.assertEqual(panel.pi_model("openai/responses/gpt-6-astra"), "openai/gpt-6-astra")
        self.assertEqual(panel.pi_model("anthropic/claude-fable-5-2"), "anthropic/claude-fable-5-2")

    def test_rows_come_back_as_given(self):
        table = [dict(r, color="#123456") for r in self.TABLE]
        members, _ = panel.select(self._ranked([("C 1", 150)]), table, 1)
        self.assertEqual(members[0][0]["color"], "#123456")


class TestPanel(unittest.TestCase):
    def test_live_panel_requires_todays_snapshot(self):
        today = datetime.now(timezone.utc).date()
        rows = [("Claude Opus 5.5", 167)]
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset), tempfile.TemporaryDirectory() as tmp:
                day = (today + timedelta(days=offset)).isoformat()
                _snapshot(tmp, day, rows)
                if offset:
                    with self.assertRaisesRegex(panel.PanelError, "Refresh the snapshot"):
                        panel.panel(1, snapshot_dir=tmp, require_today=True, env={"ANTHROPIC_API_KEY": "k"})
                else:
                    # Without the required key, live Rule B panel refuses cleanly.
                    with self.assertRaises(panel.MissingKeyError):
                        panel.panel(1, snapshot_dir=tmp, require_today=True, env={})
                    _, provenance = panel.panel(1, snapshot_dir=tmp, require_today=True, env={"ANTHROPIC_API_KEY": "k"})
                    self.assertEqual(provenance["snapshot"], day)
                    self.assertEqual(provenance["rule"], panel.RULE_LAB)

    def test_table_is_well_formed(self):
        keys = [m["key"] for m in panel.MODELS]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len({m["epoch_name"] for m in panel.MODELS}), len(panel.MODELS))
        for m in panel.MODELS:
            self.assertTrue(all(m[f] for f in panel._FIELDS), m)
            self.assertIn("/", m["model"])

    def test_panel_from_a_snapshot_directory_with_an_automatic_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = _snapshot(tmp, "2026-11-01", [("Nova 9", 180), ("Claude Opus 5.5", 167), ("Claude Opus 5", 163),
                                                 ("GPT-6 Astra", 166), ("Claude Fable 5.1", 164),
                                                 ("Gemini 3.1 Pro", 160)])
            # Default rule is Rule B (one per lab): Fable 5.1 is passed over because Anthropic holds a seat.
            members, prov = panel.panel(3, snapshot=snap, snapshot_dir=tmp, warn=False)
            self.assertEqual([m["key"] for m in members], ["claude-opus-5-5", "gpt-6-astra", "gemini-3.1-pro"])
            self.assertEqual(prov["rule"], panel.RULE_LAB)
            self.assertEqual(prov["set"], panel.PANEL_SET_RULE_B)
            self.assertTrue(any("Nova 9" in w for w in prov["warnings"]))
            # Legacy one-per-family rule (used by AIRO) seats Fable 5.1 beside Opus 5.5.
            legacy, legacy_prov = panel.panel(3, snapshot=snap, snapshot_dir=tmp, warn=False, rule=panel.RULE_FAMILY)
            self.assertEqual([m["key"] for m in legacy], ["claude-opus-5-5", "gpt-6-astra", "claude-fable-5-1"])
            self.assertEqual(legacy_prov["set"], panel.PANEL_SET)
            # A box's automatic row (AIRO's autoreg spells `model` litellm_id) makes Nova runnable.
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps([
                {"key": "nova-9", "family": "nova", "label": "Nova 9", "litellm_id": "openai/responses/nova-9",
                 "epoch_name": "Nova 9", "color": "#000000"},
                {"key": "claude-opus-5-5", "family": "x", "label": "x", "litellm_id": "x/x", "epoch_name": "Claude Opus 5.5"}]))
            members, prov = panel.panel(3, snapshot=snap, snapshot_dir=tmp, warn=False)
            # Nova 9 takes OpenAI's lab seat (so GPT-6 Astra is passed over under Rule B).
            self.assertEqual([m["key"] for m in members], ["nova-9", "claude-opus-5-5", "gemini-3.1-pro"])
            self.assertEqual(members[0]["pi_model"], "openai/nova-9")
            self.assertEqual(members[0]["reasoning"], "xhigh")
            self.assertEqual(members[1]["family"], "claude-opus")     # the hand row wins
            self.assertEqual(prov["snapshot"], "2026-11-01")
            self.assertEqual([m["label"] for m in prov["members"]], ["Nova 9", "Opus 5.5", "Gemini 3.1 Pro"])
            # Under RULE_FAMILY, Nova 9 and GPT-6 Astra both sit beside Opus 5.5.
            legacy, _ = panel.panel(3, snapshot=snap, snapshot_dir=tmp, warn=False, rule=panel.RULE_FAMILY)
            self.assertEqual([m["key"] for m in legacy], ["nova-9", "claude-opus-5-5", "gpt-6-astra"])

    def test_ids_and_reasoning(self):
        self.assertEqual(panel.pi_model("openai/responses/gpt-6-astra"), "openai/gpt-6-astra")
        self.assertEqual(panel.pi_model("openai/responses/gpt-6.3-astra"), "openai/gpt-6.3-astra")
        self.assertEqual(panel.pi_model("openai/gpt-6.3-astra"), "openai/gpt-6.3-astra")
        self.assertEqual(panel.pi_model("anthropic/claude-opus-5-5"), "anthropic/claude-opus-5-5")
        self.assertEqual(panel.reasoning_for("openai/responses/gpt-6.3-astra"), "xhigh")
        self.assertEqual(panel.reasoning_for("openai/gpt-6.3-astra"), "xhigh")
        self.assertEqual(panel.reasoning_for("anthropic/claude-opus-5-5"), "max")
        self.assertEqual(panel.reasoning_for("gemini/gemini-3.1-pro-preview"), "high")


class TestBaseline(unittest.TestCase):
    def test_research_is_offered_plainly(self):
        search, read = baseline.research_tools()
        self.assertEqual((search["name"], read["name"]), ("web_search", "read_page"))
        self.assertEqual(search["description"], baseline.WEB_SEARCH)
        self.assertNotIn("cause", search["parameters"]["properties"])
        self.assertEqual(search["parameters"]["required"], ["query"])

    def test_run_is_the_minimal_loop(self):
        seen = {}

        def fake(**kw):
            seen.update(kw)
            return {"cells": {}}
        tool = {"description": "d", "parameters": {"type": "object"}}
        with tempfile.TemporaryDirectory() as tmp:
            baseline.run("openai/responses/gpt-6-astra", "P", workdir=tmp, cell_schema={"type": "object"},
                         key_fields=["question_id"], allowed_keys=["a"], submit_cells=tool, submit_forecast=tool,
                         cwd=tmp, harness_run=fake)
        self.assertEqual(seen["model"], "openai/gpt-6-astra")
        self.assertEqual(seen["system"], " ")
        self.assertEqual(seen["thinking"], "xhigh")
        self.assertEqual(seen["research_tools"], ("web_search", "read_page"))
        self.assertEqual({k: seen[k] for k in baseline.LOOP},
                         {"min_research": 0, "floor_counts": "returned", "withhold_final": True,
                          "warn_missing_keys": False})
        self.assertEqual((seen["max_turns"], seen["timeout"]), (0, None))
        self.assertEqual(set(seen["tool_parameters"]), {"web_search", "read_page", "submit_cells", "submit_forecast"})
        self.assertNotIn("extra_tools", seen)
        # Explicit caps still forward cleanly when a caller needs them (e.g. probes).
        with tempfile.TemporaryDirectory() as tmp:
            baseline.run("openai/responses/gpt-6-astra", "P", workdir=tmp, cell_schema={"type": "object"},
                         key_fields=["question_id"], allowed_keys=["a"], submit_cells=tool, submit_forecast=tool,
                         cwd=tmp, harness_run=fake, max_turns=500, timeout=7)
        self.assertEqual((seen["max_turns"], seen["timeout"], seen["min_research"]), (500, 7, 0))

    def test_run_forwards_extra_tools(self):
        seen = {}

        def fake(**kw):
            seen.update(kw)
            return {"cells": {}}
        tool = {"description": "d", "parameters": {"type": "object"}}
        extra = [{"name": "calc", "description": "calc", "parameters": {"type": "object"},
                  "handler": {"module": "math", "function": "sqrt"}}]
        with tempfile.TemporaryDirectory() as tmp:
            baseline.run("openai/responses/gpt-6-astra", "P", workdir=tmp, cell_schema={"type": "object"},
                         key_fields=["question_id"], allowed_keys=["a"], submit_forecast=tool,
                         cwd=tmp, harness_run=fake, extra_tools=extra)
        self.assertEqual(seen["extra_tools"], extra)


def _published_snapshot(tmp, day, rows):
    """Epoch published-format snapshot: rows are (model, eci, organization[, accessibility[, group]])."""
    p = Path(tmp) / f"{eci.SNAPSHOT_PREFIX}{day}.csv"
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                    "Organization", "Country (of organization)", "Model accessibility",
                    "Accessibility group", "model_versions"])
        for row in rows:
            model, score, org = row[0], row[1], row[2]
            acc = row[3] if len(row) > 3 else "API access"
            grp = row[4] if len(row) > 4 else "Closed weights"
            w.writerow([model, model, score, score - 3, score + 3, day, org, "United States of America",
                        acc, grp, ""])
    return date.fromisoformat(day), p


class TestRuleBAndMissingKeyAlerting(unittest.TestCase):
    def test_canonical_lab_groups_org_variants(self):
        from fri_forecaster import keys
        self.assertEqual(keys.canonical_lab("Google DeepMind"), "Google DeepMind")
        self.assertEqual(keys.canonical_lab("Google"), "Google DeepMind")
        self.assertEqual(keys.canonical_lab("Google DeepMind,Google"), "Google DeepMind")
        self.assertEqual(keys.canonical_lab("Meta AI"), "Meta")
        self.assertEqual(keys.canonical_lab("Z.ai (Zhipu AI)"), "Z.ai")
        self.assertEqual(keys.canonical_lab("DeepSeek,Peking University"), "DeepSeek")
        self.assertEqual(keys.canonical_lab("Anthropic"), "Anthropic")
        self.assertEqual(keys.canonical_lab("OpenAI"), "OpenAI")
        self.assertEqual(keys.canonical_lab("xAI"), "xAI")
        self.assertEqual(keys.canonical_lab("Moonshot"), "Moonshot")
        self.assertEqual(keys.canonical_lab(model="openrouter/meta-llama/llama-4-maverick"), "Meta")
        self.assertEqual(keys.canonical_lab(model="deepinfra/deepseek-ai/DeepSeek-V3"), "DeepSeek")

    def test_rule_b_selection_top4_one_per_lab_and_tie_breaking(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [
                ("Claude Fable 5.2", 172.87, "Anthropic"),
                ("Gemini 4 Neon", 171.58, "Google DeepMind"),
                ("GPT-6.2 Astra", 171.38, "OpenAI"),
                ("Gemini 4 Carbon", 168.89, "Google"),
                ("GPT-6 Astra", 168.87, "OpenAI"),
                ("Claude Opus 5.5", 168.27, "Anthropic"),
                ("Muse Wonder", 161.66, "Meta AI"),
                ("Kimi K3.1 Pro", 160.92, "Moonshot"),
                ("Grok 4.6", 157.63, "xAI"),
            ]
            _, path = _published_snapshot(tmp, "2026-12-04", rows)
            ranked = eci.ranked(path)
            roster = panel.rule_b_roster(ranked, 4)
            self.assertEqual(
                [(r["model"], lab) for r, lab in roster],
                [("Claude Fable 5.2", "Anthropic"),
                 ("Gemini 4 Neon", "Google DeepMind"),
                 ("GPT-6.2 Astra", "OpenAI"),
                 ("Muse Wonder", "Meta")],
            )
            # Tie at the cut between two distinct labs breaks deterministically by Epoch rank (model name).
            tied_rows = [
                ("Claude Opus 5.5", 170.0, "Anthropic"),
                ("GPT-6 Astra", 168.0, "OpenAI"),
                ("Gemini 3.1 Pro", 160.0, "Google DeepMind"),
                ("Grok 4.20", 160.0, "xAI"),
                ("Claude Sonnet 5.5", 160.0, "Anthropic"),  # same ECI but lab already seated
            ]
            _, tpath = _published_snapshot(tmp, "2026-12-04", tied_rows)
            tranked = eci.ranked(tpath)
            chosen, warnings = panel.select(tranked, panel.MODELS, 3, tpath.name, rule=panel.RULE_LAB)
            self.assertEqual([m["epoch_name"] for m, _ in chosen],
                             ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro"])
            tie_warns = [w for w in warnings if w.startswith("tie at the cut")]
            self.assertEqual(len(tie_warns), 1)
            self.assertIn("Grok 4.20", tie_warns[0])
            self.assertNotIn("Claude Sonnet 5.5", tie_warns[0])

    def test_eci_gap_h5_weighting_math_and_renormalization(self):
        # Equal scores -> exact equal weights.
        self.assertEqual(panel.eci_weights([170, 170, 170, 170]), [0.25, 0.25, 0.25, 0.25])
        # Gap of 5 points = exact half-life (2:1 ratio -> 2/3, 1/3).
        w2 = panel.eci_weights([170.0, 165.0], half_life=5.0)
        self.assertAlmostEqual(w2[0], 2.0 / 3.0, places=9)
        self.assertAlmostEqual(w2[1], 1.0 / 3.0, places=9)
        # Gap of 10 points = 4:1 ratio -> 4/5, 1/5.
        w10 = panel.eci_weights([170.0, 160.0], half_life=5.0)
        self.assertAlmostEqual(w10[0], 0.8, places=9)
        self.assertAlmostEqual(w10[1], 0.2, places=9)
        # Current 2026-12-04 Rule B top-4 exact values.
        scores = [172.87, 171.58, 171.38, 161.66]
        ws = panel.eci_weights(scores, half_life=5.0)
        raw = [2.0 ** (-(172.87 - s) / 5.0) for s in scores]
        expected = [r / sum(raw) for r in raw]
        for got, exp in zip(ws, expected):
            self.assertAlmostEqual(got, exp, places=9)
        self.assertAlmostEqual(sum(ws), 1.0, places=9)
        # Weighted mean matches direct dot product and renormalizes cleanly over missing values.
        vals = [0.80, 0.60, 0.40, 0.20]
        self.assertAlmostEqual(panel.weighted_mean(vals, weights=ws), sum(v * w for v, w in zip(vals, ws)), places=9)
        sub_mean = panel.weighted_mean([0.80, None, 0.40, 0.20], weights=ws)
        sub_exp = (0.80 * ws[0] + 0.40 * ws[2] + 0.20 * ws[3]) / (ws[0] + ws[2] + ws[3])
        self.assertAlmostEqual(sub_mean, sub_exp, places=9)
        # Renormalizing precomputed weights equals recomputing ECI-gap weights on the subset!
        self.assertAlmostEqual(sub_mean, panel.weighted_mean([0.80, None, 0.40, 0.20], eci_scores=scores), places=9)
        # baseline.aggregate defaults to H=5 ECI-weighted mean.
        self.assertAlmostEqual(baseline.aggregate(vals, eci_scores=scores), sum(v * w for v, w in zip(vals, ws)), places=9)

    def test_missing_key_validation_direct_only_and_alert_payload(self):
        import io
        import os
        from contextlib import redirect_stdout
        from unittest.mock import patch
        today = datetime.now(timezone.utc).date().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            rows = [
                ("Claude Opus 5.5", 172.0, "Anthropic"),
                ("GPT-6 Astra", 171.0, "OpenAI"),
                ("Gemini 3.1 Pro", 168.0, "Google DeepMind"),
                ("Muse Wonder", 162.0, "Meta AI"),
                ("Grok 4.20", 158.0, "xAI"),
            ]
            _, path = _published_snapshot(tmp, today, rows)
            ranked = eci.ranked(path)
            table = panel.models(snapshot_dir=tmp)
            self.assertTrue(any(m["model"] == "meta/muse-wonder-1.0" and m["epoch_name"] == "Muse Wonder" for m in table))
            base_env = {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o", "GEMINI_API_KEY": "g"}

            # New lab (Meta / Muse Wonder) enters top-4 without META_API_KEY;
            # OPENROUTER_API_KEY must NEVER satisfy it or be recommended.
            check = panel.validate_ensemble_keys(
                ranked, table, 4, path.name,
                env={**base_env, "OPENROUTER_API_KEY": "sk-or-must-not-satisfy"},
            )
            self.assertFalse(check["ok"])
            self.assertEqual(len(check["missing_keys"]), 1)
            mk = check["missing_keys"][0]
            self.assertEqual(mk["model"], "Muse Wonder")
            self.assertEqual(mk["lab"], "Meta")
            self.assertEqual(mk["eci"], 162.0)
            self.assertEqual(mk["seat"], 4)
            self.assertEqual(mk["route"], "meta/muse-wonder-1.0")
            self.assertEqual(mk["env_vars"], ["META_API_KEY"])
            self.assertEqual(mk["routing"], "direct")
            self.assertIn("Muse Wonder", mk["message"])
            self.assertIn("Meta", mk["message"])
            self.assertIn("162.00", mk["message"])
            self.assertIn("META_API_KEY", mk["message"])
            self.assertNotIn("OPENROUTER", mk["message"])

            # Providing direct META_API_KEY makes the Rule B ensemble ready.
            ok_check = panel.validate_ensemble_keys(
                ranked, table, 4, path.name,
                env={**base_env, "META_API_KEY": "m"},
            )
            self.assertTrue(ok_check["ok"])
            self.assertEqual(ok_check["missing_keys"], [])
            self.assertEqual(ok_check["unrunnable_with_key"], [])

            # Explicit openrouter/... routes are disallowed even when OPENROUTER_API_KEY is set.
            or_table = [*panel.MODELS, {"key": "muse-wonder", "family": "muse", "label": "Muse Wonder",
                                        "model": "openrouter/meta/muse-wonder", "epoch_name": "Muse Wonder"}]
            or_check = panel.validate_ensemble_keys(
                ranked, or_table, 4, path.name,
                env={**base_env, "OPENROUTER_API_KEY": "or"},
            )
            self.assertFalse(or_check["ok"])
            self.assertEqual(or_check["missing_keys"][0]["routing"], "disallowed_openrouter")
            self.assertEqual(or_check["missing_keys"][0]["env_vars"], [])

            # Direct xai/grok-4.20 requires XAI_API_KEY even if OPENROUTER_API_KEY is set.
            xai_rows = rows[:3] + [("Grok 4.20", 162.0, "xAI")]
            _, xpath = _published_snapshot(tmp, "2026-12-03", xai_rows)
            xcheck = panel.validate_ensemble_keys(
                eci.ranked(xpath), table, 4, xpath.name,
                env={**base_env, "OPENROUTER_API_KEY": "or"},
            )
            self.assertFalse(xcheck["ok"])
            self.assertEqual(xcheck["missing_keys"][0]["env_vars"], ["XAI_API_KEY"])
            self.assertEqual(xcheck["missing_keys"][0]["routing"], "direct")

            # Rank-format snapshot lacking `organization` still resolves direct lab key via model_name.
            _, rpath = _snapshot(tmp, "2026-12-02", [("Claude Opus 5.5", 172), ("GPT-6 Astra", 171),
                                                     ("Gemini 3.1 Pro", 168), ("Kimi K3.1 Pro", 161)])
            rcheck = panel.validate_ensemble_keys(eci.ranked(rpath), table, 4, rpath.name, env=base_env)
            self.assertFalse(rcheck["ok"])
            self.assertEqual(rcheck["missing_keys"][0]["model"], "Kimi K3.1 Pro")
            self.assertEqual(rcheck["missing_keys"][0]["lab"], "Moonshot")
            self.assertEqual(rcheck["missing_keys"][0]["env_vars"], ["MOONSHOT_API_KEY"])

            # Isolate FRI_ALERTS_FILE, FORECASTER_ENV_FILE, and provider key env vars
            # so pytest never leaks live env or dispatches real alerts.
            ledger = Path(tmp) / "alerts.jsonl"
            empty_env_file = Path(tmp) / "empty.env"
            empty_env_file.write_text("", encoding="utf-8")
            isolated_env = {
                "FRI_ALERT_LEDGER": str(ledger),
                "FRI_ALERTS_FILE": str(Path(tmp) / "nonexistent-alerts.json"),
                "FORECASTER_ENV_FILE": str(empty_env_file),
            }
            cleared_keys = {
                k: "" for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                                "XAI_API_KEY", "META_API_KEY", "OPENROUTER_API_KEY")
            }
            with patch.dict(os.environ, {**cleared_keys, **isolated_env}):
                for k in cleared_keys:
                    os.environ.pop(k, None)

                # 1) 3 of 4 keyed labs (missing META_API_KEY): runs on the 3 keyed labs
                #    with renormalized H=5 ECI weights summing to 1.0, NEVER backfills
                #    with a 5th lab (even when XAI_API_KEY is set!), and alerts on Meta.
                big3_plus_xai = {**base_env, "XAI_API_KEY": "x-must-not-backfill"}
                members3, prov3 = panel.panel(
                    4, snapshot_dir=tmp, require_today=True, env=big3_plus_xai,
                    warn=False, alert_deployment="rsi",
                )
                self.assertEqual([m["epoch_name"] for m in members3],
                                 ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro"])
                self.assertNotIn("Grok 4.20", [m["epoch_name"] for m in members3])
                exp_w3 = panel.eci_weights([172.0, 171.0, 168.0], half_life=5.0)
                for m, ew in zip(members3, exp_w3):
                    self.assertAlmostEqual(m["weight"], ew, places=9)
                self.assertAlmostEqual(sum(m["weight"] for m in members3), 1.0, places=9)
                self.assertEqual(len(prov3["missing_keys"]), 1)
                self.assertEqual(prov3["missing_keys"][0]["model"], "Muse Wonder")
                self.assertEqual(prov3["missing_keys"][0]["env_vars"], ["META_API_KEY"])
                entries = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["deployment"], "rsi")
                self.assertEqual(entries[0]["severity"], "page")
                self.assertIn("missing API key", entries[0]["title"])

                # 2) Strict opt-in require_all_keys=True still raises MissingKeyError.
                ledger.unlink()
                with self.assertRaises(panel.MissingKeyError) as exc:
                    panel.panel(4, snapshot_dir=tmp, require_today=True, env=base_env,
                                require_all_keys=True, warn=False, alert_deployment="rsi")
                self.assertEqual(len(exc.exception.missing_keys), 1)
                self.assertIn("Muse Wonder", str(exc.exception))
                self.assertIn("META_API_KEY", str(exc.exception))
                self.assertNotIn("OPENROUTER", str(exc.exception))
                self.assertEqual(len(ledger.read_text().splitlines()), 1)

                # 3) All 4 keys present (+ META_API_KEY): automatically includes Muse Wonder
                #    with full 4-lab weights and NO missing-key alert.
                ledger.unlink()
                members4, prov4 = panel.panel(
                    4, snapshot_dir=tmp, require_today=True,
                    env={**base_env, "META_API_KEY": "m"},
                    warn=False, alert_deployment="rsi",
                )
                self.assertEqual([m["epoch_name"] for m in members4],
                                 ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 3.1 Pro", "Muse Wonder"])
                exp_w4 = panel.eci_weights([172.0, 171.0, 168.0, 162.0], half_life=5.0)
                for m, ew in zip(members4, exp_w4):
                    self.assertAlmostEqual(m["weight"], ew, places=9)
                self.assertAlmostEqual(sum(m["weight"] for m in members4), 1.0, places=9)
                self.assertEqual(prov4["missing_keys"], [])
                self.assertFalse(ledger.exists())

                # 4) 0 keyed labs: hard error (MissingKeyError) + alert.
                with self.assertRaises(panel.MissingKeyError) as exc0:
                    panel.panel(4, snapshot_dir=tmp, require_today=True, env={},
                                warn=False, alert_deployment="rsi")
                self.assertEqual(len(exc0.exception.missing_keys), 4)
                self.assertTrue(ledger.exists())

                # 5) Exact live 2026-12-07 Big-3 shares renormalize cleanly (~37.74% / 31.56% / 30.70%).
                with tempfile.TemporaryDirectory() as live_tmp:
                    _published_snapshot(live_tmp, today, [
                        ("Claude Fable 5.2", 172.87, "Anthropic"),
                        ("Gemini 4 Neon", 171.58, "Google DeepMind"),
                        ("GPT-6.2 Astra", 171.38, "OpenAI"),
                        ("Muse Wonder", 161.66, "Meta AI"),
                        ("Grok 4.20", 157.63, "xAI"),
                    ])
                    (Path(live_tmp) / panel.AUTO_MODELS).write_text(json.dumps([
                        {"key": "claude-fable-5-2", "family": "claude-fable", "label": "Fable 5.2",
                         "litellm_id": "anthropic/claude-fable-5-2", "epoch_name": "Claude Fable 5.2"},
                        {"key": "gemini-4-neon", "family": "gemini-neon", "label": "Gemini 4 Neon",
                         "litellm_id": "gemini/gemini-4-neon", "epoch_name": "Gemini 4 Neon"},
                        {"key": "gpt-6.2-astra", "family": "gpt-astra", "label": "GPT-6.2 Astra",
                         "litellm_id": "openai/responses/gpt-6.2-astra", "epoch_name": "GPT-6.2 Astra"},
                    ]))
                    live3, live_prov3 = panel.panel(4, snapshot_dir=live_tmp, require_today=True,
                                                    env=big3_plus_xai, warn=False)
                    self.assertEqual([m["epoch_name"] for m in live3],
                                     ["Claude Fable 5.2", "Gemini 4 Neon", "GPT-6.2 Astra"])
                    self.assertAlmostEqual(live3[0]["weight"], 0.3774, places=3)
                    self.assertAlmostEqual(live3[1]["weight"], 0.3156, places=3)
                    self.assertAlmostEqual(live3[2]["weight"], 0.3070, places=3)
                    self.assertAlmostEqual(sum(m["weight"] for m in live3), 1.0, places=9)
                    self.assertEqual([m["model"] for m in live_prov3["missing_keys"]], ["Muse Wonder"])

                # CLI --check-keys returns exit 1 + structured JSON when keys are missing.
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = panel.main(["--dir", tmp, "--check-keys", "--no-require-today"])
                self.assertEqual(rc, 1)
                payload = json.loads(buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["rule"], panel.RULE_LAB)
                self.assertTrue(any(m["model"] == "Muse Wonder" and m["env_vars"] == ["META_API_KEY"]
                                    for m in payload["missing_keys"]))


class TestRuleBGatedModels(unittest.TestCase):
    AUTO_LIVE = [
        {"key": "gpt-6.3-astra", "family": "gpt-astra", "label": "GPT-6.3 Astra",
         "model": "openai/responses/gpt-6.3-astra", "litellm_id": "openai/responses/gpt-6.3-astra",
         "epoch_name": "GPT-6.3 Astra"},
        {"key": "claude-fable-5-2", "family": "claude-fable", "label": "Fable 5.2",
         "model": "anthropic/claude-fable-5-2", "litellm_id": "anthropic/claude-fable-5-2",
         "epoch_name": "Claude Fable 5.2"},
        {"key": "gemini-4-neon", "family": "gemini-neon", "label": "Gemini 4 Neon",
         "model": "gemini/gemini-4-neon", "litellm_id": "gemini/gemini-4-neon",
         "epoch_name": "Gemini 4 Neon"},
    ]
    FULL_ENV = {
        "OPENAI_API_KEY": "o",
        "ANTHROPIC_API_KEY": "a",
        "GEMINI_API_KEY": "g",
        "META_API_KEY": "m",
    }

    def test_is_gated_model_classifications(self):
        for acc in ("Limited access", "Unreleased", "Hosted access (no API)", " limited access "):
            self.assertTrue(panel.is_gated_model({"model_accessibility": acc}), acc)
        for acc in (
            "API access",
            "Open weights (unrestricted)",
            "Open weights (restricted use)",
            "Open weights (non-commercial)",
            "Unknown",
            "",
            None,
        ):
            self.assertFalse(panel.is_gated_model({"model_accessibility": acc}), repr(acc))
        self.assertFalse(panel.is_gated_model({"model": "NoField"}))

    def test_gated_unavailable_top_model_skips_to_labs_next_eci_model(self):
        today = datetime.now(timezone.utc).date().isoformat()
        for gated_label in ("Limited access", "Unreleased", "Hosted access (no API)"):
            with self.subTest(accessibility=gated_label), tempfile.TemporaryDirectory() as tmp:
                rows = [
                    ("GPT-Ada", 177.39, "OpenAI", gated_label, "Other"),
                    ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                    ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                    ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                    ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
                ]
                _, path = _published_snapshot(tmp, today, rows)
                (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")

                ranked = eci.ranked(path)
                self.assertEqual(ranked[0]["model_accessibility"], gated_label)
                table = panel.models(snapshot_dir=tmp)

                check = panel.validate_ensemble_keys(ranked, table, 4, path.name, env=self.FULL_ENV)
                self.assertTrue(check["ok"])
                self.assertEqual(check["missing_keys"], [])
                self.assertEqual(check["unrunnable_with_key"], [])
                self.assertEqual(
                    [e["model"] for e in check["roster"]],
                    ["GPT-6.3 Astra", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
                )
                self.assertEqual(len(check["skipped_gated"]), 1)
                sg = check["skipped_gated"][0]
                self.assertEqual(sg["model"], "GPT-Ada")
                self.assertEqual(sg["lab"], "OpenAI")
                self.assertEqual(sg["model_accessibility"], gated_label)
                self.assertEqual(sg["replaced_by"], "GPT-6.3 Astra")
                self.assertIn("GPT-Ada", sg["message"])
                self.assertIn("GPT-6.3 Astra", sg["message"])

                # Live panel() seats GPT-6.3 Astra with H=5 weights starting from 174.75.
                members, prov = panel.panel(
                    4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False,
                )
                self.assertEqual(
                    [m["epoch_name"] for m in members],
                    ["GPT-6.3 Astra", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
                )
                expected_ws = panel.eci_weights([174.75, 172.11, 170.90, 161.67], half_life=5.0)
                for m, ew in zip(members, expected_ws):
                    self.assertAlmostEqual(m["weight"], ew, places=9)
                self.assertAlmostEqual(sum(m["weight"] for m in members), 1.0, places=9)
                self.assertEqual(len(prov["skipped_gated"]), 1)
                self.assertTrue(any("skipped gated model GPT-Ada" in w for w in prov["warnings"]))

                # Static / offline inspection mode (require_keys=False) matches cleanly.
                insp_members, insp_prov = panel.panel(
                    4, snapshot_dir=tmp, require_today=False, require_keys=False, env={}, warn=False,
                )
                self.assertEqual(
                    [m["epoch_name"] for m in insp_members],
                    ["GPT-6.3 Astra", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
                )
                self.assertEqual(len(insp_prov["skipped_gated"]), 1)
                self.assertTrue(any("skipped gated model GPT-Ada" in w for w in insp_prov["warnings"]))

    def test_gated_model_available_on_key_is_seated_auto_promotion(self):
        today = datetime.now(timezone.utc).date().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            rows = [
                ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
                ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
            ]
            _published_snapshot(tmp, today, rows)
            auto_with_ada = self.AUTO_LIVE + [{
                "key": "gpt-ada", "family": "gpt-ada", "label": "GPT-Ada",
                "model": "openai/responses/gpt-ada", "litellm_id": "openai/responses/gpt-ada",
                "epoch_name": "GPT-Ada",
            }]
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(auto_with_ada), encoding="utf-8")

            members, prov = panel.panel(
                4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False,
            )
            self.assertEqual(
                [m["epoch_name"] for m in members],
                ["GPT-Ada", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
            )
            self.assertEqual(prov["skipped_gated"], [])
            expected_ws = panel.eci_weights([177.39, 172.11, 170.90, 161.67], half_life=5.0)
            for m, ew in zip(members, expected_ws):
                self.assertAlmostEqual(m["weight"], ew, places=9)

    def test_multiple_consecutive_gated_models_skip_and_gated_only_lab_does_not_block(self):
        today = datetime.now(timezone.utc).date().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            rows = [
                ("Secret Lab Model", 180.00, "SecretLab", "Unreleased", "Other"),
                ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
                ("GPT-Ada-Chat", 176.50, "OpenAI", "Hosted access (no API)", "Closed weights"),
                ("GPT-Ada-Internal", 175.80, "OpenAI", "Unreleased", "Closed weights"),
                ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
            ]
            _published_snapshot(tmp, today, rows)
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")

            members, prov = panel.panel(
                4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False,
            )
            self.assertEqual(
                [m["epoch_name"] for m in members],
                ["GPT-6.3 Astra", "Claude Fable 5.2", "Gemini 4 Neon", "Muse Wonder"],
            )
            skipped = {s["model"]: s for s in prov["skipped_gated"]}
            self.assertEqual(
                set(skipped),
                {"Secret Lab Model", "GPT-Ada", "GPT-Ada-Chat", "GPT-Ada-Internal"},
            )
            self.assertIsNone(skipped["Secret Lab Model"]["replaced_by"])
            for name in ("GPT-Ada", "GPT-Ada-Chat", "GPT-Ada-Internal"):
                self.assertEqual(skipped[name]["replaced_by"], "GPT-6.3 Astra")

    def test_ga_top_model_unavailable_still_raises_panel_error(self):
        today = datetime.now(timezone.utc).date().isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            # Gated GPT-Ada is skipped, then GA GPT-6.4 Astra is unrunnable -> MUST fail loudly
            # (never silently downgrade to GPT-6.3 Astra).
            rows = [
                ("GPT-Ada", 177.39, "OpenAI", "Limited access", "Other"),
                ("GPT-6.4 Astra", 175.50, "OpenAI", "API access", "Closed weights"),
                ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
            ]
            _published_snapshot(tmp, today, rows)
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")

            with self.assertRaises(panel.PanelError) as ctx:
                panel.panel(4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False)
            self.assertIn("GPT-6.4 Astra", str(ctx.exception))
            self.assertNotIn("GPT-Ada", str(ctx.exception))

        # Open-weights models (e.g. Kimi K3.1 Pro) are NOT gated: missing key alerts rather than skipping.
        with tempfile.TemporaryDirectory() as tmp:
            rows = [
                ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                ("Kimi K3.1 Pro", 165.00, "Moonshot", "Open weights (restricted use)", "Open weights"),
                ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
            ]
            _, path = _published_snapshot(tmp, today, rows)
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")
            check = panel.validate_ensemble_keys(
                eci.ranked(path), panel.models(snapshot_dir=tmp), 4, path.name, env=self.FULL_ENV,
            )
            self.assertFalse(check["ok"])
            self.assertEqual([m["model"] for m in check["missing_keys"]], ["Kimi K3.1 Pro"])
            self.assertEqual(check["skipped_gated"], [])

    def test_missing_or_blank_model_accessibility_preserves_loud_failure(self):
        today = datetime.now(timezone.utc).date().isoformat()
        for acc in ("", "Unknown"):
            with self.subTest(accessibility=acc), tempfile.TemporaryDirectory() as tmp:
                rows = [
                    ("GPT-Mystery", 177.0, "OpenAI", acc, "Other"),
                    ("GPT-6.3 Astra", 174.75, "OpenAI", "API access", "Closed weights"),
                    ("Claude Fable 5.2", 172.11, "Anthropic", "API access", "Closed weights"),
                    ("Gemini 4 Neon", 170.90, "Google DeepMind", "API access", "Closed weights"),
                    ("Muse Wonder", 161.67, "Meta AI", "API access", "Closed weights"),
                ]
                _published_snapshot(tmp, today, rows)
                (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")
                with self.assertRaises(panel.PanelError) as ctx:
                    panel.panel(4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False)
                self.assertIn("GPT-Mystery", str(ctx.exception))

        # CSV completely omitting the "Model accessibility" column.
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / f"{eci.SNAPSHOT_PREFIX}{today}.csv"
            with open(p, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                            "Organization", "Country (of organization)"])
                for name, score, org in [
                    ("GPT-Mystery", 177.0, "OpenAI"),
                    ("GPT-6.3 Astra", 174.75, "OpenAI"),
                    ("Claude Fable 5.2", 172.11, "Anthropic"),
                    ("Gemini 4 Neon", 170.90, "Google DeepMind"),
                    ("Muse Wonder", 161.67, "Meta AI"),
                ]:
                    w.writerow([name, name, score, score - 3, score + 3, today, org, "United States of America"])
            (Path(tmp) / panel.AUTO_MODELS).write_text(json.dumps(self.AUTO_LIVE), encoding="utf-8")
            with self.assertRaises(panel.PanelError) as ctx:
                panel.panel(4, snapshot_dir=tmp, require_today=True, env=self.FULL_ENV, warn=False)
            self.assertIn("GPT-Mystery", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
