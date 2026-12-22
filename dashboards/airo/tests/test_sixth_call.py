"""A synthetic combined-v10 launch run WITH the sixth call: 4 panel models x
(5 pooled prompts + the unpooled "ai-banned"), through run_one_joint with a
fake loop, then the launch validator and the views over those rows.

What this pins (the owner's decisions of 2026-10-19):
  * the validator accepts 24 calls, and the day with a sixth call missing;
    a missing pooled call still fails it;
  * the Timeline shows the five prompts and never the sixth (2026-10-21),
    and every published number -- each model's point, the
    ensemble median, Graph 1's latest reading, the Policy-levers baseline --
    is the mean of the FIVE prompts, the sixth never in it.
No model or search is called (the loop is a fake)."""
import importlib.util
import json
import statistics
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from redlines import conditional, experiments, runlog  # noqa: E402
from redlines.registry import published_panel, record_snapshot  # noqa: E402
from redlines.views import timeline  # noqa: E402


def _runner():
    spec = importlib.util.spec_from_file_location("run_unified", REPO / "code" / "run_unified.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ru = _runner()
AIRO = experiments.load("airo")
POOLED = AIRO["pooled"]
TODAY = date(2026, 10, 19)
RUN_ID = "2026-10-19T1200Z"
# Each model's five prompts differ a little; the sixth sits well apart, so a
# mean that let it in would be visibly wrong.
OFFSET = {"none": 0.0, "independent": 0.001, "recent": 0.002, "critical": 0.003, "two-step": 0.004,
          "ai-banned": 0.05}


def synthetic_rows():
    """Every row of a day's run: 4 panel models x airo's six conditions,
    through run_one_joint with a fake loop. -> rows"""
    pol = ru.load_policies(ru.COMBINED)
    g, b, h, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
    h = ru.set_horizons(pol, h)
    cond_ids = [c["id"] for c in ru.resolve_set(pol, TODAY)["conditions"]]
    labels = [m["label"] for m, _ in published_panel()]
    panel = {"set": "eci_topk", "k": len(labels), "snapshot": record_snapshot()[0].isoformat()}
    base = {label: 0.01 * (i + 1) for i, label in enumerate(labels)}

    def fake_for(label, variant):
        p = base[label] + OFFSET[variant]

        def fake(model, prompt, *, files, **kw):
            cells = [{"question_id": q["id"], "horizon": hz, "probabilities": {k: p for k in ["unconditional"] + cond_ids}}
                     for gg in g for q in b[gg["key"]] for hz in h if hz in q["horizons"]]
            ws_dir = tempfile.mkdtemp(prefix="airo-sixth-ws-")
            Path(ws_dir, "forecast.json").write_text(json.dumps({
                "forecasts": cells, "rationale": "synthetic", "key_sources": [],
                "eci_forecast": {"p10": 168, "p25": 170, "p50": 172, "p75": 175, "p90": 178},
            }), encoding="utf-8")
            return {"rationale": "synthetic", "key_sources": []}, [], ws_dir
        return fake

    rows = []
    for c in AIRO["conditions"].values():
        if not c["publish"]:
            continue
        legacy_c = {**c, "model_set": "eci_topk"}
        legacy_c["sha256"] = experiments.condition_sha256(legacy_c)
        for label in labels:
            with patch.object(ru, "call_workspace", fake_for(label, c["id"])):
                rows += ru.run_one_joint(label, "x/" + label, g, b, h, RUN_ID, 0, spec, pol["conditions"], pol,
                                         legacy_c, "airo", panel=panel, today=TODAY)
    return rows


def write_run(results, rows, drop=()):
    """Write a day's run under `results` (results/runs/<id>.jsonl and
    results/conditional_runs_combined/<id>.jsonl), minus the (label, condition)
    calls in `drop`."""
    rows = [r for r in rows if (r["label"], r["condition"]) not in set(drop)]
    runs, cond = results / "runs", results / "conditional_runs_combined"
    runs.mkdir(parents=True), cond.mkdir(parents=True)
    with open(runs / f"{RUN_ID}.jsonl", "w") as f, open(cond / f"{RUN_ID}.jsonl", "w") as fc:
        for r in rows:
            fc.write(json.dumps(r) + "\n")
            if r["scenario"] is None:
                f.write(json.dumps(r) + "\n")
    return rows


def validate(results):
    out = results / "report.json"
    r = subprocess.run([sys.executable, str(REPO / "code" / "validate_launch_run.py"), "--results", str(results),
                        "--date", TODAY.isoformat(), "--out", str(out)], capture_output=True, text=True, cwd=REPO)
    assert out.exists(), r.stdout + r.stderr
    return r.returncode, json.loads(out.read_text()), r.stdout + r.stderr


class TestSideOnlyLaunch(unittest.TestCase):
    """A day whose every question x horizon cell has an accepted outcome while
    the ECI forecast is open: one side-only call per model per condition, in
    results/side_runs_combined/, and the validator audits that day as asked."""

    def side_day(self, results, drop=()):
        import os
        from dashboard import resolutions
        pol = ru.load_policies(ru.COMBINED)
        g, b, h, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
        db = str(results / "resolutions.sqlite")
        results.mkdir(parents=True)
        for qs in b.values():
            for q in qs:
                for hz in q["horizons"]:
                    resolutions.record(db, q["id"], ru.resolves_on(hz, TODAY, spec), {"version": 1},
                                       {"vintage": "2026-10-01", "value": 0})
        seq, resolved = resolutions.forecast_snapshot(db)
        spec["resolution_snapshot"] = seq
        b = ru.open_batch(b, h, spec, TODAY, resolved)
        pol = dict(ru.open_elicits(pol, TODAY, resolved), conditions=[])
        self.assertFalse(any(b.values()))
        labels = [m["label"] for m, _ in published_panel()]
        panel = {"set": "eci_topk", "k": len(labels), "snapshot": record_snapshot()[0].isoformat()}

        def fake(model, prompt, *, files, **kw):
            ws_dir = tempfile.mkdtemp(prefix="airo-side-ws-")
            Path(ws_dir, "forecast.json").write_text(json.dumps({
                "rationale": "synthetic", "key_sources": [],
                "eci_forecast": {"p10": 168, "p25": 170, "p50": 172, "p75": 175, "p90": 178},
            }), encoding="utf-8")
            return {"rationale": "synthetic", "key_sources": []}, [], ws_dir
        rows = []
        conds = [c for c in AIRO["conditions"].values()
                 if c["publish"] and not any(c.get(k) for k in ru.SIDE_UNSUPPORTED)]
        with patch.object(ru, "call_workspace", fake), patch.dict(os.environ, {"DASHBOARD_RESOLUTIONS_DB": db}):
            for c in conds:
                legacy_c = {**c, "model_set": "eci_topk"}
                legacy_c["sha256"] = experiments.condition_sha256(legacy_c)
                for label in labels:
                    if (label, c["id"]) not in drop:
                        rows += ru.run_one_joint(label, "x/" + label, g, b, h, RUN_ID, 0, spec, [], pol,
                                                 legacy_c, "airo", panel=panel, today=TODAY)
        side = results / "side_runs_combined"
        side.mkdir()
        (side / f"{RUN_ID}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        with patch.dict(os.environ, {"DASHBOARD_RESOLUTIONS_DB": db}):
            return validate(results), rows, labels, conds

    def test_validator_accepts_a_side_only_day_and_misses_a_missing_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            (rc, report, log), rows, labels, conds = self.side_day(Path(tmp) / "side")
            self.assertEqual(len(rows), len(labels) * len(conds))
            self.assertEqual(rc, 0, log + json.dumps(report["errors"])[:2000])
            airo = report["experiments"]["airo"]
            self.assertTrue(airo["side_only"])
            self.assertEqual((airo["probabilities"], airo["expected_probabilities"], len(airo["calls"])),
                             (0, 0, len(rows)))
            (rc, report, _), *_ = self.side_day(Path(tmp) / "short", drop=[(labels[0], POOLED[0])])
            self.assertEqual(rc, 1)
            self.assertEqual([e["check"] for e in report["errors"]], ["side_only_call"])


class TestSixthCallLaunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.results = Path(cls.tmp.name) / "full"
        cls.rows = synthetic_rows()
        write_run(cls.results, cls.rows)
        cls.labels = [m["label"] for m, _ in published_panel()]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def replay(self, rows=None, conditions=None):
        sys.path.insert(0, str(REPO / 'code'))
        try:
            import validate_launch_run as validator
            return validator.historical_inputs(
                rows if rows is not None else [r for r in self.rows if r.get('prompt')],
                ru.load_policies(ru.COMBINED), conditions or AIRO['conditions'], TODAY)
        finally:
            sys.path.pop(0)

    def test_replay_recovers_old_search_without_changing_current_config(self):
        old = [{**r, 'condition_sha256': experiments.condition_sha256(
            {**AIRO['conditions'][r['condition']], 'model_set': 'eci_topk', 'search': 'tavily'})}
            for r in self.rows if r.get('prompt')]
        current = {cid: {**c, 'search': 'exa'} for cid, c in AIRO['conditions'].items()}
        policies, recovered, labels, provenance = self.replay(old, current)
        self.assertEqual(set(provenance['search'].values()), {'tavily'})
        self.assertEqual(set(c['search'] for c in current.values()), {'exa'})
        # This fixture deliberately has a September panel and October prompt
        # history: replay must not substitute one vintage for the other.
        self.assertNotEqual(provenance['snapshot'], provenance['prompt_snapshot'])
        self.assertEqual(policies['conditioning']['definitions'],
                         ru.load_policies(ru.COMBINED)['conditioning']['definitions'])
        self.assertEqual(labels, set(self.labels))

    def test_a_date_from_before_the_self_lookup_guard_replays_and_validates(self):
        # Until 2026-12-08 (v12) the five ran without a URL guard and without
        # 2035: their rows carry the unguarded hash, no `url_block_patterns`,
        # six horizons, and protocol v12, and still pass as recorded.
        from redlines import workspace_mode
        pol_v12 = {**ru.load_policies(ru.COMBINED), 'protocol': 'unified-joint-combined-v12'}
        pol_v12 = ru.resolve_set(pol_v12, TODAY)
        g, b, h, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
        h_pre = [hz for hz in ru.set_horizons(pol_v12, h) if hz != '2035']
        b_pre = {
            gk: [dict(q, horizons=[hz for hz in q['horizons'] if hz != '2035'],
                      text=q['text'].replace(' / by the end of 2035', ''))
                 for q in qs]
            for gk, qs in b.items()
        }
        v12_ws = {}
        for cid, c in AIRO['conditions'].items():
            if not c['publish']:
                continue
            c_v12 = {**c, 'model_set': 'eci_topk', **({'url_block_patterns': None} if cid in POOLED else {})}
            p, _, _ = ru.build_prompt_joint(g, b_pre, h_pre, spec, pol_v12['conditions'], pol_v12, TODAY)
            ws_files, _ = workspace_mode.build_workspace_files(
                today=TODAY, inline_prompt=ru.condition_prompt(p, c_v12),
                groups=g, by_group=b_pre, horizons=h_pre, spec=spec,
                scenarios=pol_v12['conditions'], policies=pol_v12, condition=c_v12,
                elicits=ru.set_elicits(pol_v12), side_only=False,
            )
            shas = workspace_mode.readonly_files_sha256(ws_files)
            v12_ws[cid] = (shas, ws_files[workspace_mode.SURVEY_MD_FILE])

        def strip_2035(r, ws_map, proto):
            shas, survey_md = ws_map[r['condition']]
            out = {
                **r,
                'protocol': proto,
                'forecasts': [f for f in r['forecasts'] if f['horizon'] != '2035'],
                'resolves_on': {k: v for k, v in r['resolves_on'].items() if k != '2035'},
                'counting_window': ({k: v for k, v in r['counting_window'].items() if k != '2035'}
                                    if r.get('counting_window') else None),
            }
            if out.get('survey_sha256') is not None:
                out['survey_sha256'] = shas[workspace_mode.SURVEY_MD_FILE]
            if out.get('survey_md') is not None:
                out['survey_md'] = survey_md
            if out.get('workspace_files_sha256') is not None:
                out['workspace_files_sha256'] = shas
            return out

        def before(r):
            out = strip_2035(r, v12_ws, 'unified-joint-combined-v12')
            if r['condition'] not in POOLED:
                return out
            c = {**AIRO['conditions'][r['condition']], 'model_set': 'eci_topk', 'url_block_patterns': None}
            return {**{k: v for k, v in out.items() if k != 'url_block_patterns'},
                    'condition_sha256': experiments.condition_sha256(c)}
        old = [before(r) for r in self.rows]
        self.assertFalse(any('url_block_patterns' in r for r in old if r['condition'] in POOLED))
        policies, recovered, _, _ = self.replay([r for r in old if r.get('prompt')])
        self.assertEqual(policies['protocol'], 'unified-joint-combined-v12')
        self.assertEqual({recovered[c]['url_block_patterns'] for c in POOLED}, {None})
        self.assertTrue(recovered['ai-banned']['url_block_patterns'])
        self.assertTrue(all(AIRO['conditions'][c]['url_block_patterns'] for c in POOLED))   # today's config is untouched
        results = Path(self.tmp.name) / 'before-guard'
        write_run(results, old)
        rc, report, log = validate(results)
        self.assertEqual((rc, report['errors']), (0, []), log)
        # An unguarded run falsely tagged v13 fails protocol validation.
        unguarded_v13 = [{**r, 'protocol': 'unified-joint-combined-v13'} for r in old]
        results = Path(self.tmp.name) / 'unguarded-v13'
        write_run(results, unguarded_v13)
        rc, report, _ = validate(results)
        self.assertEqual(rc, 1)
        self.assertEqual({e['check'] for e in report['errors']}, {'protocol'})
        # A guarded v14 run falsely tagged v12 fails protocol validation.
        guarded_v12 = [{**r, 'protocol': 'unified-joint-combined-v12'} for r in self.rows]
        results = Path(self.tmp.name) / 'guarded-v12'
        write_run(results, guarded_v12)
        rc, report, _ = validate(results)
        self.assertEqual(rc, 1)
        self.assertEqual({e['check'] for e in report['errors']}, {'protocol'})
        # A v13 run (guarded, before 2035) replays and validates cleanly.
        v13_ws = {}
        pol_v13 = {**pol_v12, 'protocol': 'unified-joint-combined-v13'}
        for cid, c in AIRO['conditions'].items():
            if not c['publish']:
                continue
            c_v13 = {**c, 'model_set': 'eci_topk'}
            p, _, _ = ru.build_prompt_joint(g, b_pre, h_pre, spec, pol_v13['conditions'], pol_v13, TODAY)
            ws_files, _ = workspace_mode.build_workspace_files(
                today=TODAY, inline_prompt=ru.condition_prompt(p, c_v13),
                groups=g, by_group=b_pre, horizons=h_pre, spec=spec,
                scenarios=pol_v13['conditions'], policies=pol_v13, condition=c_v13,
                elicits=ru.set_elicits(pol_v13), side_only=False,
            )
            v13_ws[cid] = (workspace_mode.readonly_files_sha256(ws_files), ws_files[workspace_mode.SURVEY_MD_FILE])
        v13_rows = [strip_2035(r, v13_ws, 'unified-joint-combined-v13') for r in self.rows]
        results = Path(self.tmp.name) / 'v13-pre-2035'
        write_run(results, v13_rows)
        rc, report, log = validate(results)
        self.assertEqual((rc, report['errors']), (0, []), log)
        # Mixed 2035 presence on one day fails closed.
        mixed_2035 = [strip_2035(r, v13_ws, 'unified-joint-combined-v13') if r['condition'] == 'none' else r
                      for r in self.rows if r.get('prompt')]
        with self.assertRaisesRegex(ValueError, 'Mixed 2035 horizon'):
            self.replay(mixed_2035)
        # Mixed guarded and unguarded pooled conditions on one day fail closed.
        mixed = [before(r) if r['condition'] == 'none' else r for r in v13_rows if r.get('prompt')]
        with self.assertRaisesRegex(ValueError, 'Mixed self-lookup guard'):
            self.replay(mixed)
        # An unpooled condition that never ran unguarded cannot pass without its guard.
        unguarded_sixth = [{**r, 'condition_sha256': experiments.condition_sha256(
            {**AIRO['conditions']['ai-banned'], 'url_block_patterns': None})}
            if r['condition'] == 'ai-banned' else r
            for r in self.rows if r.get('prompt')]
        with self.assertRaisesRegex(ValueError, 'Unknown historical condition'):
            self.replay(unguarded_sixth)
        # A guard the condition never had is still refused.
        other = [{**r, 'condition_sha256': experiments.condition_sha256(
            {**AIRO['conditions'][r['condition']], 'url_block_patterns': 'example'})}
            for r in self.rows if r.get('prompt')]
        with self.assertRaisesRegex(ValueError, 'Unknown historical condition'):
            self.replay(other)

    def test_unknown_condition_or_missing_snapshot_still_fail(self):
        retained = [r for r in self.rows if r.get('prompt')]
        bad = [{**r, 'condition_sha256': '0' * 64} for r in retained]
        with self.assertRaisesRegex(ValueError, 'Unknown historical condition'):
            self.replay(bad)
        missing = [{**r, 'panel': {**r['panel'], 'snapshot': '2026-09-09'}} for r in retained]
        with self.assertRaisesRegex(ValueError, 'Missing recorded Epoch snapshot'):
            self.replay(missing)
        mixed = [*retained[:-1], {**retained[-1], 'panel': None}]
        with self.assertRaisesRegex(ValueError, 'panel provenance'):
            self.replay(mixed)

    def test_altered_prompt_is_rejected_even_with_a_matching_saved_hash(self):
        import copy, hashlib
        rows = copy.deepcopy(self.rows)
        first = next(r for r in rows if r.get('prompt'))
        first['prompt'] += '\nTampered instruction.'
        digest = hashlib.sha256(first['prompt'].encode()).hexdigest()
        for row in rows:
            if row['call_id'] == first['call_id']:
                row['prompt_sha256'] = digest
        results = Path(self.tmp.name) / 'tampered-prompt'
        write_run(results, rows)
        rc, report, log = validate(results)
        self.assertNotEqual(rc, 0, log)
        kinds = {e['check'] for e in report['errors']}
        self.assertIn('prompt_hash', kinds)
        self.assertIn('exact_prompt_replay', kinds)

    def test_the_run_is_24_calls_with_the_sixth_stamped(self):
        calls = {r["call_id"] for r in self.rows}
        self.assertEqual(len(calls), 24)
        sixth = [r for r in self.rows if r["condition"] == "ai-banned"]
        five = [r for r in self.rows if r["condition"] != "ai-banned"]
        self.assertEqual(len({r["call_id"] for r in sixth}), 4)
        self.assertTrue(all(r["pooled"] is False and r["url_block_patterns"] for r in sixth))
        self.assertFalse(any("pooled" in r for r in five))
        # Since 2026-12 the five carry the self-lookup guard, each row saying so.
        self.assertEqual({r.get("url_block_patterns") for r in five},
                         {AIRO["conditions"]["none"]["url_block_patterns"]})
        self.assertEqual({r["protocol"] for r in self.rows}, {"unified-joint-combined-v14"})

    def test_the_validator_passes_the_full_day(self):
        rc, report, log = validate(self.results)
        self.assertEqual(rc, 0, log)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["condition_warnings"], [])
        inst = report["experiments"]["airo"]
        self.assertEqual((inst["expected_calls"], inst["pooled_calls"], inst["unpooled_calls"]), (24, 20, 4))
        self.assertEqual(len(inst["calls"]), 24)
        self.assertEqual(inst["probabilities"], inst["expected_probabilities"])
        self.assertEqual(sum(1 for c in inst["calls"] if not c["pooled"]), 4)

    def test_a_missing_sixth_call_is_a_warning_and_a_missing_pooled_call_an_error(self):
        results = Path(self.tmp.name) / "no-sixth"
        write_run(results, self.rows, drop=[(self.labels[0], "ai-banned")])
        rc, report, log = validate(results)
        self.assertEqual(rc, 0, log)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["condition_warnings"],
                         [{"experiment": "airo", "condition": "ai-banned", "label": self.labels[0], "problem": "no call"}])
        self.assertEqual(report["experiments"]["airo"]["unpooled_calls"], 3)
        self.assertEqual(report["experiments"]["airo"]["probabilities"],
                         report["experiments"]["airo"]["expected_probabilities"])
        results = Path(self.tmp.name) / "no-fifth"
        write_run(results, self.rows, drop=[(self.labels[0], "two-step")])
        rc, report, _ = validate(results)
        self.assertEqual(rc, 1)
        self.assertEqual([e["check"] for e in report["errors"]][:1], ["complete_unique_grid"])

    def test_a_sixth_not_due_and_not_run_is_no_warning(self):
        # 2026-10-19 is a Monday, a day airo's cadence (tue, fri) runs nothing:
        # the five were run by hand, the sixth was not, and nothing is owed.
        results = Path(self.tmp.name) / "sixth-not-due"
        write_run(results, self.rows, drop=[(label, "ai-banned") for label in self.labels])
        rc, report, log = validate(results)
        self.assertEqual(rc, 0, log)
        self.assertEqual(report["condition_warnings"], [])
        self.assertEqual(report["experiments"]["airo"]["unpooled_calls"], 0)

    def test_a_defective_sixth_call_is_a_warning_and_a_defective_pooled_call_an_error(self):
        """What a call returned -- no rationale, an ECI elicit that never
        came back ordered, a probability out of bounds, a short grid -- is
        a condition warning on the sixth and an error on a pooled call; the
        day publishes without a defective sixth (the reviewer of 1f9d0c6
        reproduced the first two blocking it)."""
        import copy
        label = self.labels[0]

        def mutate(rows, condition, how):
            rows = copy.deepcopy(rows)
            for r in rows:
                if r["label"] == label and r["condition"] == condition:
                    if how == "rationale":
                        r["rationale"] = None
                    elif how == "elicit":      # run_one_joint writes rows after retries with the elicit unordered
                        r["elicited"]["eci_forecast"] = None
                    elif how == "bounds":
                        r["forecasts"] = [{**f, "probability": 1.5} for f in r["forecasts"]]
                    elif how == "short":
                        r["forecasts"] = r["forecasts"][:1]
            return rows

        for how, kind in (("rationale", "rationale_present"), ("elicit", "elicited_metadata"),
                          ("bounds", "bounded_probability"), ("short", "complete_horizons")):
            results = Path(self.tmp.name) / f"sixth-{how}"
            write_run(results, mutate(self.rows, "ai-banned", how))
            rc, report, log = validate(results)
            self.assertEqual(rc, 0, (how, log))
            self.assertEqual(report["errors"], [], how)
            self.assertTrue(report["condition_warnings"], how)
            self.assertEqual({w["problem"] for w in report["condition_warnings"]}, {kind}, how)
            self.assertEqual({(w["condition"], w["label"]) for w in report["condition_warnings"]}, {("ai-banned", label)}, how)
            self.assertEqual(report["experiments"]["airo"]["unpooled_calls"], 4, how)   # every row is there
            results = Path(self.tmp.name) / f"pooled-{how}"
            write_run(results, mutate(self.rows, "critical", how))
            rc, report, _ = validate(results)
            self.assertEqual(rc, 1, how)
            self.assertIn(kind, {e["check"] for e in report["errors"]}, how)
            self.assertEqual(report["condition_warnings"], [], how)

    def _load(self, **kw):
        return runlog.load_runlog(runlog=self.results / "none.jsonl", runs_dir=self.results / "runs", **kw)

    def test_the_published_number_is_the_mean_of_the_five(self):
        rows = self._load()                                     # the views' default read
        self.assertEqual({r["condition"] for r in rows}, set(POOLED))
        latest = runlog.latest_pooled(runlog.current_rows(runlog.complete_panel_rows(runlog.latest_instrument_rows(rows))))
        for label in self.labels:
            pooled = latest[("catastrophe:ai", label)]
            self.assertEqual(pooled["replicates"], 5)
            want = statistics.mean(0.01 * (self.labels.index(label) + 1) + OFFSET[v] for v in POOLED)
            got = next(f["probability"] for f in pooled["forecasts"] if f["horizon"] == "2030")
            self.assertAlmostEqual(got, want, places=12)
        self.assertEqual({r["condition"] for r in self._load(panel_only=False)} - set(AIRO["conditions"]), set())
        self.assertIn("ai-banned", {r["condition"] for r in self._load(panel_only=False)})   # the download keeps it

    def test_the_timeline_shows_the_five_prompts_and_never_the_sixth(self):
        with patch.object(timeline, "load_runlog", self._load):
            blob = timeline.build()
        snap = blob["snapshots"][-1]
        self.assertEqual((snap["date"], snap["draws"], snap["calls"]), (TODAY.isoformat(), 5, 20))
        self.assertEqual([v["id"] for v in blob["variants"]], list(POOLED))
        q = next(q for q in blob["questions"] if q["id"] == "catastrophe:ai")
        i = len(blob["snapshots"]) - 1
        self.assertEqual(set(q["variants"]), set(POOLED))                        # five dots, no sixth
        self.assertEqual(set(q["variantModels"]), set(POOLED))
        self.assertEqual(set(q["variantModels"]["none"]["2030"][i]), set(self.labels))
        means = {}
        for s in q["series"]:
            if s["ps"]["2030"][i] is None:
                continue
            want = 100 * statistics.mean(0.01 * (self.labels.index(s["label"]) + 1) + OFFSET[v] for v in POOLED)
            self.assertAlmostEqual(s["ps"]["2030"][i], want, places=3)
            self.assertEqual(len(s["draws"]["2030"][i]), 5)
            self.assertNotIn("ci", s)                                       # prompts, not re-asks: no interval
            means[s["label"]] = s["ps"]["2030"][i]
        self.assertEqual(set(means), set(self.labels))
        self.assertAlmostEqual(q["median"]["2030"][i], statistics.median(means.values()), places=3)
        self.assertIsNone(q["rerun"]["2030"][i])                             # the draws are prompts, not re-asks

    def test_the_policy_levers_baseline_is_five_calls(self):
        rows = conditional.load_conditional(self.results / "conditional_runs_combined.jsonl")
        self.assertNotIn("ai-banned", {r["condition"] for r in rows})
        pol = conditional.group_view(ru.load_policies(ru.COMBINED), "policy")
        s = conditional.summarize(conditional.group_rows(rows, "policy"), pol, horizons=("2030",))
        cell = s["questions"]["catastrophe:ai"]["2030"]
        for label in self.labels:
            self.assertEqual(cell["models"][label]["baseline_n"], 5)
        all_rows = conditional.load_conditional(self.results / "conditional_runs_combined.jsonl", pooled_only=False)
        self.assertEqual(len({r["call_id"] for r in all_rows}), 24)


if __name__ == "__main__":
    unittest.main()
