# dashboards/airo/tests/test_refused_seat.py
"""A panel member whose provider refuses a pooled call gives its seat, for that
run, to its lab's next model: code/run_unified.py execute_calls, the panel
stamp (redlines.registry.reseat), the launch validator, and the views'
weights. A whole front-page day goes through the real runner; the loop is a
fake, so no model or search is called."""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from redlines import experiments, pi_loop, registry  # noqa: E402
from fri_forecaster import harness, panel as fpanel  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_unified", REPO / "code" / "run_unified.py")
ru = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ru)

DAY, RUN_ID = date(2026, 12, 11), "2026-12-11T1200Z"   # an ordinary Friday: the headline and the ladders
BIO = {"refusals": 3, "refused": True, "refusal_details": [{"stop_reason": "refusal", "stop_details_category": "bio"}] * 3}
PROBABILITY = {"Opus 5.5": 0.09, "Sonnet 5.5": 0.05, "Fable 5.1": 0.04, "GPT-6 Astra": 0.01}
ID = {m["label"]: m["litellm_id"] for m in registry.MODELS}


def stamp():
    """The panel as chosen from the tracked 2026-10-01 snapshot, on the two labs it has rows for."""
    seats = {m["label"]: registry._seat(m, r) for m, r in registry._snapshot_seats({"snapshot": "2026-10-01"})}
    members = [seats["Opus 5.5"], seats["GPT-6 Astra"]]
    return {"set": registry.PANEL_SET, "rule": registry.PANEL_RULE, "k": 4, "snapshot": "2026-10-01",
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{**m, "weight": round(w, 6)} for m, w in zip(members, fpanel.eci_weights([m["eci"] for m in members]))]}


def run_day(results, fails):
    """The day's pooled calls through execute_calls. `fails(label, condition)`
    -> the exception a call raises, or None. -> (exit code, calls made, log)"""
    airo = experiments.load("airo")
    pol = ru.load_policies(ru.COMBINED)
    g, b, h, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
    h = ru.set_horizons(pol, h)
    conditions = [experiments.asking(airo, airo["conditions"][cid], experiments.scope_on(airo, airo["conditions"][cid], DAY))
                  for cid in airo["pooled"]]
    parts = {c["asks"]: (ru.scope_batch(b, experiments.scope_questions(airo, c["asks"], [q["id"] for qs in b.values() for q in qs])),
                         [], ru.scope_set(pol)) for c in conditions}
    names = {v: k for k, v in ID.items()}
    made, one_call = [], ru.run_one_joint

    def called(label, model, *a, **kw):
        condition = a[8]
        made.append((label, condition["id"]))
        batch = a[1]

        def loop(model_id, prompt, *, files, **_):
            error = fails(names[model_id], condition["id"])
            if error:
                raise error
            folder = tempfile.mkdtemp(prefix="ws-", dir=results)
            Path(folder, "forecast.json").write_text(json.dumps({"rationale": "synthetic", "key_sources": [], "forecasts": [
                {"question_id": q["id"], "horizon": hz, "probabilities": {"unconditional": PROBABILITY[names[model_id]]}}
                for gg in g for q in batch[gg["key"]] for hz in h if hz in q["horizons"]]}))
            return {"rationale": "synthetic", "key_sources": []}, [], folder
        with mock.patch.dict(one_call.__globals__, call_workspace=loop):
            return one_call(label, model, *a, **kw)

    out, cond_out = results / "runs" / f"{RUN_ID}.jsonl", results / "conditional_runs_combined" / f"{RUN_ID}.jsonl"
    out.parent.mkdir(), cond_out.parent.mkdir()
    models = [(label, ID[label]) for label in ("Opus 5.5", "GPT-6 Astra")]
    args = types.SimpleNamespace(workers=1, retries=0, smoke=False, models=None)
    log = io.StringIO()
    with mock.patch.object(ru, "run_one_joint", called), contextlib.redirect_stdout(log):
        try:
            ru.execute_calls(args, airo, conditions, {ru.PANEL_SET: (models, stamp())},
                             [(c, "joint#1", label, m) for c in conditions for label, m in models],
                             str(out), str(cond_out), g, b, h, RUN_ID, spec, pol["conditions"], pol, DAY, True, parts=parts)
            code = 0
        except SystemExit as e:
            code = e.code
    return code, made, log.getvalue()


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def validate(results):
    out = results / "report.json"
    subprocess.run([sys.executable, str(REPO / "code" / "validate_launch_run.py"), "--results", str(results),
                    "--date", DAY.isoformat(), "--out", str(out)], capture_output=True, text=True, cwd=REPO)
    return json.loads(out.read_text())


def refusal(*labels, only=None):
    return lambda label, cid: (harness.ProviderRefusal("refused (fictional)", BIO)
                               if label in labels and (only is None or cid == only) else None)


class TestRefusedSeat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.results = Path(tmp.name)
        self.pooled = experiments.load("airo")["pooled"]

    def rows(self):
        return read(self.results / "conditional_runs_combined" / f"{RUN_ID}.jsonl")

    def test_one_refused_prompt_moves_the_whole_seat_and_the_day_validates(self):
        code, made, log = run_day(self.results, refusal("Opus 5.5", only="recent"))
        self.assertEqual(code, 0, log)
        self.assertEqual([c for c in made if c[0] == "Sonnet 5.5"], [("Sonnet 5.5", cid) for cid in self.pooled])
        self.assertIn("SEATED Sonnet 5.5 for Opus 5.5", log)

        rows = self.rows()
        self.assertEqual({r["label"] for r in rows}, {"Sonnet 5.5", "GPT-6 Astra"})
        self.assertEqual({r["model"] for r in rows}, {ID["Sonnet 5.5"], ID["GPT-6 Astra"]})
        self.assertEqual(rows, read(self.results / "runs" / f"{RUN_ID}.jsonl"))
        # The four prompts Opus 5.5 did answer were paid for: kept, and read by no view.
        aside = read(self.results / "refused" / f"{RUN_ID}.jsonl")
        self.assertEqual({(r["label"], r["condition"]) for r in aside},
                         {("Opus 5.5", cid) for cid in self.pooled if cid != "recent"})

        # One stamp on every row, whichever call wrote it, with the panel's weights over the models that answered.
        stamps = {json.dumps(r["panel"], sort_keys=True) for r in rows}
        self.assertEqual(len(stamps), 1)
        panel = rows[0]["panel"]
        self.assertEqual([m["label"] for m in panel["members"]], ["GPT-6 Astra", "Sonnet 5.5"])
        want = fpanel.eci_weights([m["eci"] for m in panel["members"]])
        for label, w in zip(("GPT-6 Astra", "Sonnet 5.5"), want):
            self.assertAlmostEqual(registry.row_weights(rows)[label], w, places=5)
        sub, = panel["substitutions"]
        self.assertEqual((sub["reason"], sub["refused"]["label"], sub["seated"]["label"]),
                         ("provider_refusal", "Opus 5.5", "Sonnet 5.5"))
        self.assertEqual(sub["refusals"], [{"model": ID["Opus 5.5"], "replies": 3, "categories": ["bio"]}])
        self.assertEqual([m["label"] for m, _ in registry.published_panel(rows=rows)], ["GPT-6 Astra", "Sonnet 5.5"])

        report = validate(self.results)
        self.assertTrue(report["passed_integrity_checks"], report["errors"])
        self.assertEqual(report["models"], ["GPT-6 Astra", "Sonnet 5.5"])

    def test_the_validator_rejects_a_substitution_the_snapshot_does_not_bear_out(self):
        run_day(self.results, refusal("Opus 5.5"))
        path = self.results / "conditional_runs_combined" / f"{RUN_ID}.jsonl"
        rows = self.rows()

        def tampered(change):
            out = json.loads(json.dumps(rows))
            for r in out:
                change(r["panel"])
            path.write_text("".join(json.dumps(r) + "\n" for r in out))
            report = validate(self.results)
            return report["passed_integrity_checks"], json.dumps(report["errors"])
        for change, why in [
            (lambda p: p.pop("substitutions"), "disagree with snapshot top-k roster"),
            (lambda p: p["substitutions"][0].update(reason="slow"), "disagrees with the snapshot"),
            (lambda p: p["substitutions"][0].update(refusals=[]), "disagrees with the snapshot"),
            (lambda p: p["substitutions"][0]["refused"].update(p["members"][0]), "disagrees with the snapshot"),
            (lambda p: p["substitutions"][0]["seated"].update(eci=180.0), "disagrees with the snapshot"),
            (lambda p: [m.update(weight=0.5) for m in p["members"]], "weights disagree"),
        ]:
            ok, errors = tampered(change)
            self.assertFalse(ok)
            self.assertIn(why, errors)

    def test_a_refused_substitute_gives_way_to_the_labs_next_model(self):
        code, _, log = run_day(self.results, refusal("Opus 5.5", "Sonnet 5.5"))
        self.assertEqual(code, 0, log)
        rows = self.rows()
        self.assertEqual({r["label"] for r in rows}, {"Fable 5.1", "GPT-6 Astra"})
        self.assertEqual([r["model"] for r in rows[0]["panel"]["substitutions"][0]["refusals"]], [ID["Opus 5.5"], ID["Sonnet 5.5"]])
        self.assertTrue(validate(self.results)["passed_integrity_checks"])

    def test_a_lab_with_every_model_refused_fails_the_run(self):
        code, made, _ = run_day(self.results, refusal("Opus 5.5", "Sonnet 5.5", "Fable 5.1"))
        self.assertEqual(code, 1)
        self.assertEqual({label for label, _ in made}, {"Opus 5.5", "Sonnet 5.5", "Fable 5.1", "GPT-6 Astra"})
        self.assertTrue(all("substitutions" not in r["panel"] for r in self.rows()))

    def test_no_other_failure_seats_another_model(self):
        code, made, _ = run_day(self.results, lambda label, cid: RuntimeError("overloaded") if label == "Opus 5.5" else None)
        self.assertEqual((code, {label for label, _ in made}), (1, {"Opus 5.5", "GPT-6 Astra"}))

    def test_a_day_that_cannot_publish_anyway_spends_nothing_on_a_substitute(self):
        def fails(label, cid):
            return RuntimeError("overloaded") if label == "GPT-6 Astra" else harness.ProviderRefusal("refused", BIO)
        code, made, _ = run_day(self.results, fails)
        self.assertEqual((code, {label for label, _ in made}), (1, {"Opus 5.5", "GPT-6 Astra"}))

    def test_a_day_without_a_refusal_is_written_as_before(self):
        code, made, _ = run_day(self.results, lambda label, cid: None)
        self.assertEqual((code, len(made)), (0, 2 * len(self.pooled)))
        self.assertEqual({json.dumps(r["panel"], sort_keys=True) for r in self.rows()}, {json.dumps(stamp(), sort_keys=True)})
        self.assertFalse((self.results / "refused").exists())


class TestLoopSaysWhichFailureItWas(unittest.TestCase):
    def test_a_refused_call_and_any_other_empty_one(self):
        from fri_forecaster import workspace
        for usage, kind in ((BIO, harness.ProviderRefusal), ({"api_error": "overloaded"}, RuntimeError),
                            ({"refusals": 2, "refused": False}, RuntimeError)):
            with mock.patch.object(workspace, "run", lambda *a, **kw: {"answer": {}, "usage": usage, "rc": 0}):
                with self.assertRaises(RuntimeError) as e, tempfile.TemporaryDirectory() as tmp:
                    pi_loop.call_workspace("anthropic/x", "prompt", files={}, readonly=(), submit_forecast={},
                                           submit_validator={}, usage={}, workdir=tmp)
            self.assertIs(type(e.exception), kind)


if __name__ == "__main__":
    unittest.main()
