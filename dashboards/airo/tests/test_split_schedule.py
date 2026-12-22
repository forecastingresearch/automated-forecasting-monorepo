"""The split schedule (2026-12; experiments/airo.toml, redlines/experiments.py).

Every Tuesday and Friday the five pooled prompts ask the headline question
("Probability of an AI catastrophe") and the baseline also asks the severity
ladders ("How risk scales with severity"); every fourth week the baseline asks
the whole survey instead. The prior-forecast shadows are off the schedule.

What this pins:
  * the schedule itself: which day asks what, from the date alone;
  * the scoped prompts, tools and rows;
  * four synthetic days through the real runner (run()) with a fake loop --
    a whole-survey day as before the split, a front-page day, a full-survey
    day, a front-page day after it -- then the launch validator on each and
    every view over the days as they accrue: nothing below the front page's
    two graphs goes blank on a front-page day, and each panel says the date
    its numbers are of.
No model or search is called.
"""
import datetime as dt
import importlib.util
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from redlines import conditional, experiments, runlog  # noqa: E402
from redlines.questions import all_questions, load_ladder  # noqa: E402
from redlines.registry import published_panel, record_snapshot  # noqa: E402
from redlines.views import conditional as conditional_view  # noqa: E402
from redlines.views import databank, graph1, graph2, method, rationales, timeline  # noqa: E402


def _runner():
    spec = importlib.util.spec_from_file_location("run_unified", REPO / "code" / "run_unified.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ru = _runner()
AIRO = experiments.load("airo")
POOLED = AIRO["pooled"]
OTHERS = [c for c in POOLED if c != "none"]
HEADLINE = "catastrophe:ai"
LADDER = [q["id"] for q in load_ladder()["questions"]]
EVERY = list(all_questions())
ANCHOR = AIRO["full_survey"]["anchor"]

# The pooled conditions' hashes on main before the run day moved (6fd65ef,
# experiments/airo.toml as loaded there): the first twelve hex digits.
PINNED = {"none": "b5ad6662c4e9", "independent": "940270894039", "recent": "abef05b831f4",
          "critical": "665875fec9d2", "two-step": "3f3861056327"}

# The four days, oldest first. BEFORE is a run as every run was before the
# split (every prompt, the whole survey); the others are what the schedule
# asks on their dates.
BEFORE, FRONT, FULL, AFTER = date(2026, 12, 18), date(2026, 12, 22), date(2026, 12, 29), date(2027, 1, 1)
DAYS = (BEFORE, FRONT, FULL, AFTER)
OFFSET = {"none": 0.0, "independent": 0.001, "recent": 0.002, "critical": 0.003, "two-step": 0.004}
# Each day's answers sit a little above the last, so a panel showing the
# wrong date shows a visibly wrong number.
SHIFT = {BEFORE: 0.0, FRONT: 0.1, FULL: 0.2, AFTER: 0.3}


def labels():
    return [m["label"] for m, _ in published_panel()]


def answer(label, condition, day):
    return 0.01 * (labels().index(label) + 1) + OFFSET[condition] + SHIFT.get(day, 0.0)


def variant_of(prompt):
    """Which of the five prompts this is, from the instruction it carries."""
    found = [v for v in OTHERS if experiments.VARIANTS[v] in prompt]
    assert len(found) <= 1, found
    return found[0] if found else "none"


def fake_loop(day, seen=None):
    """A workspace loop stub that fills every cell in survey.json under every key."""
    def fake(model, prompt, *, files, readonly, submit_forecast, **kw):
        import tempfile
        spec = json.loads(files["survey.json"])
        if seen is not None:
            seen.append(dict(model=model, prompt=prompt, files=files, survey_spec=spec, **kw))
        p = answer(model.removeprefix("x/"), spec["variant"], day)
        payload = {"rationale": f"synthetic {spec['variant']} {day}", "key_sources": []}
        if not spec.get("side_only"):
            prob_keys = spec["probability_keys"]
            payload["forecasts"] = [
                {"question_id": c["question_id"], "horizon": c["horizon"],
                 "probabilities": {k: p for k in prob_keys}}
                for c in spec["cells"]
            ]
        for el in spec.get("elicits") or []:
            if el["key"] == "eci_forecast":
                payload["eci_forecast"] = {"p10": 168, "p25": 170, "p50": 172, "p75": 175, "p90": 178}
        ws_dir = tempfile.mkdtemp(prefix="airo-split-ws-")
        Path(ws_dir, "forecast.json").write_text(json.dumps(payload), encoding="utf-8")
        return {"rationale": payload["rationale"], "key_sources": []}, [], ws_dir
    return fake


def run_day(results, day, scope=None, conditions=POOLED, seen=None, dry_run=False):
    """One scheduled run of the published five on `day`, through run(): the
    unconditional slice to results/runs/, every row to the instrument log."""
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, 12, tzinfo=tz)

    run_id = f"{day.isoformat()}T1200Z"
    args = types.SimpleNamespace(
        out=str(results / "runs" / f"{run_id}.jsonl"),
        conditional_out=str(results / "conditional_runs_combined.jsonl"), smoke=False, dry_run=dry_run,
        models=None, allow_ungrounded=True, news_snapshot=None, prior_publication=None,
        seed_prior_baseline=False, retries=0, workers=4, scope=scope)
    models = [(label, "x/" + label) for label in labels()]
    stamp = {"set": "eci_topk", "k": len(models), "snapshot": record_snapshot()[0].isoformat()}
    legacy_conds = []
    for cid in conditions:
        lc = {**AIRO["conditions"][cid], "model_set": "eci_topk"}
        lc["sha256"] = experiments.condition_sha256(lc)
        legacy_conds.append(lc)
    env = {"DASHBOARD_RESOLUTIONS_DB": str(results / "resolutions.sqlite")}
    with patch.dict(os.environ, env), patch.object(ru, "datetime", Clock), \
            patch.object(ru, "load_keys", lambda: None), \
            patch.object(ru, "select_models", lambda model_set, a: (models, stamp)), \
            patch.object(ru, "call_workspace", fake_loop(day, seen)):
        os.environ.pop("AIRO_PAIRED_RATIONALE", None)
        return ru.run(args, AIRO, legacy_conds, ru.COMBINED, True)


def day_rows(results, day, log="runs"):
    path = (results / "runs" if log == "runs" else results / "conditional_runs_combined") / f"{day.isoformat()}T1200Z.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def validate(results, day):
    out = results / f"report-{day}.json"
    r = subprocess.run([sys.executable, str(REPO / "code" / "validate_launch_run.py"), "--results", str(results),
                        "--date", day.isoformat(), "--out", str(out)], capture_output=True, text=True, cwd=REPO)
    assert out.exists(), r.stdout + r.stderr
    return r.returncode, json.loads(out.read_text()), r.stdout + r.stderr


def copy_days(source, target, days):
    """`target`: a results folder holding only `days` of `source`."""
    for log in ("runs", "conditional_runs_combined"):
        (target / log).mkdir(parents=True)
        for day in days:
            name = f"{day.isoformat()}T1200Z.jsonl"
            shutil.copy(source / log / name, target / log / name)
    return target


# ---------------------------------------------------------------- the schedule


class TestTheSchedule(unittest.TestCase):
    def scopes(self, day, exp=AIRO):
        return {cid: experiments.scope_on(exp, exp["conditions"][cid], day) for cid in POOLED}

    def test_an_ordinary_run_day_is_the_front_page(self):
        for day in (date(2026, 12, 1), date(2026, 12, 4), FRONT, date(2026, 12, 25), AFTER, date(2027, 1, 22)):
            self.assertIn(day.weekday(), (1, 4))                  # Tuesdays and Fridays
            self.assertEqual(self.scopes(day), {"none": "front-page", **{c: "headline" for c in OTHERS}}, day)

    def test_every_fourth_week_the_baseline_asks_the_whole_survey(self):
        full = [ANCHOR + dt.timedelta(days=28 * i) for i in range(6)]
        self.assertEqual(full[:3], [date(2026, 12, 29), date(2027, 1, 26), date(2027, 2, 23)])
        for day in full:
            self.assertTrue(experiments.is_full_survey(AIRO, day))
            self.assertEqual(self.scopes(day), {"none": "full", **{c: "headline" for c in OTHERS}}, day)
        # One run in eight: no other day of the half year is a full-survey day.
        run_days = [ANCHOR + dt.timedelta(days=i) for i in range(-60, 168)]
        run_days = [d for d in run_days if experiments.is_due(AIRO["conditions"]["none"], d)]
        self.assertEqual([d for d in run_days if experiments.is_full_survey(AIRO, d)], full)
        self.assertEqual(len([d for d in run_days if d >= ANCHOR]), 8 * len(full))

    def test_the_answer_depends_on_the_date_alone(self):
        # A rerun of a day, or a run after a missed one, asks what the date says.
        for day in DAYS:
            self.assertEqual(self.scopes(day), self.scopes(day))
        self.assertFalse(experiments.is_full_survey(AIRO, ANCHOR - dt.timedelta(days=28)))   # none before the first
        self.assertFalse(experiments.is_full_survey(AIRO, ANCHOR + dt.timedelta(days=3)))    # that week's Friday

    def test_the_anchor_is_a_day_the_published_five_run(self):
        self.assertTrue(experiments.is_due(AIRO["conditions"]["none"], ANCHOR))
        self.assertEqual(AIRO["full_survey"]["every_days"], 28)
        # Tuesdays and Fridays since 2026-12: the anchor is a Tuesday, so every full-survey day is.
        self.assertEqual((ANCHOR, ANCHOR.weekday()), (date(2026, 12, 29), 1))
        self.assertEqual({tuple(AIRO["conditions"][c]["cadence"]) for c in POOLED}, {("tue", "fri")})
        for i in range(26):
            day = ANCHOR + dt.timedelta(days=28 * i)
            self.assertEqual(day.weekday(), 1)
            self.assertTrue(experiments.is_due(AIRO["conditions"]["none"], day))

    def test_moving_the_run_day_moved_no_hash(self):
        # The cadence is when the cron runs, not what a call is asked: with the
        # old Wednesday cadence every condition hashes as it does now, whole
        # survey and scoped alike, so the Wednesday rows already stored replay.
        text = (REPO / "experiments" / "airo.toml").read_text()
        self.assertEqual(text.count('cadence = ["tue", "fri"]'), 1)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "airo.toml")
            path.write_text(text.replace('cadence = ["tue", "fri"]', 'cadence = ["wed", "fri"]')
                            .replace('anchor = "2026-12-29"', 'anchor = "2026-12-30"'))
            old = experiments.load(str(path))
        for cid, c in AIRO["conditions"].items():
            self.assertEqual(old["conditions"][cid]["sha256"], c["sha256"], cid)
            for scope in ("full", "headline", "front-page"):
                if scope != "full" and c["instrument"] != "minimal":
                    continue
                self.assertEqual(experiments.asking(old, old["conditions"][cid], scope)["sha256"],
                                 experiments.asking(AIRO, c, scope)["sha256"], (cid, scope))
        # The five's hashes as main carried them before the run day moved (6fd65ef).
        # They ran without a URL guard and under legacy eci_topk then; without those
        # changes each still matches what the stored rows carry.
        def unguarded(c):
            return experiments.condition_sha256({**{k: c[k] for k in experiments.DEFAULTS},
                                                 "model_set": "eci_topk", "url_block_patterns": None})
        self.assertEqual({c: unguarded(AIRO["conditions"][c])[:12] for c in POOLED}, PINNED)
        self.assertTrue(all(AIRO["conditions"][c]["sha256"][:12] != PINNED[c] for c in POOLED))

    def test_the_scopes_are_the_front_page_s_two_graphs(self):
        self.assertEqual(experiments.scope_questions(AIRO, "headline", EVERY), [HEADLINE])
        self.assertEqual(set(experiments.scope_questions(AIRO, "front-page", EVERY)), {HEADLINE, *LADDER})
        self.assertEqual(experiments.scope_questions(AIRO, "full", EVERY), EVERY)
        self.assertGreater(len(EVERY), len(LADDER) + 1)       # the whole survey asks more than the front page

    def test_what_is_due_is_the_published_five_and_no_shadow(self):
        for day in DAYS + (date(2026, 12, 1), date(2026, 12, 4)):
            self.assertEqual(experiments.due(day), [("airo", True, list(POOLED))], day)
        for day in (date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 26), date(2026, 12, 30)):    # Wednesdays too, now
            self.assertEqual(experiments.due(day), [], day)
        for name in ("prior-baseline-shadow", "prior-recent-shadow"):
            exp = experiments.load(name)
            self.assertEqual({c["cadence"] for c in exp["conditions"].values()}, {"manual"})
            self.assertEqual(experiments.due(FRONT, [name]), [(name, False, [name])])        # still runs by hand
        self.assertEqual(AIRO["conditions"]["recent-shadow-noairo"]["cadence"], "manual")
        self.assertEqual(AIRO["conditions"]["ai-banned"]["cadence"], "manual")

    def test_the_shipped_job_no_longer_schedules_the_paired_rationale(self):
        jobs = json.loads((REPO.parents[1] / "packages" / "ops" / "jobs.json").read_text())
        airo = [j for j in jobs if j["id"] == "airo"]
        self.assertEqual(airo, [{"id": "airo", "kind": "forecast", "daily_utc": "12:00"}])

    def test_a_whole_survey_call_keeps_the_hash_every_earlier_row_carries(self):
        for cid, c in AIRO["conditions"].items():
            whole = experiments.asking(AIRO, c, "full")
            self.assertEqual((whole["sha256"], whole["asks"]), (c["sha256"], "full"))
            # The schedule's settings are not what a call is asked.
            plain = {k: v for k, v in c.items() if k in experiments.DEFAULTS}
            self.assertEqual(experiments.condition_sha256({**plain, "scope": "full", "full_survey": False}), c["sha256"])
        # Where the tracked log holds rows of the five (results/runs/), their hashes are the ones
        # loaded now (tests/test_news_shadow.py pins the values themselves).
        tracked = sorted((REPO / "results" / "runs").glob("*.jsonl"))
        seen = {}
        for path in tracked[-3:]:
            for line in path.read_text().splitlines():
                row = json.loads(line)
                if row.get("experiment") == "airo" and row.get("condition") in POOLED and row.get("search") is None:
                    seen[row["condition"]] = row["condition_sha256"]
        for cid, sha in seen.items():
            self.assertEqual(AIRO["conditions"][cid]["sha256"], sha, cid)

    def test_a_scoped_call_has_its_own_hash(self):
        c = AIRO["conditions"]["none"]
        hashes = {experiments.asking(AIRO, c, s)["sha256"] for s in ("full", "headline", "front-page")}
        self.assertEqual(len(hashes), 3)
        self.assertEqual(experiments.asking(AIRO, c, "headline")["asks"], "headline")
        with self.assertRaisesRegex(ValueError, "unknown scope"):
            experiments.asking(AIRO, c, "below-the-fold")

    def test_the_schedule_cli_lists_the_days_ahead(self):
        r = subprocess.run([sys.executable, "-m", "redlines.experiments", "schedule", "--date", "2026-12-28",
                            "--days", "5"], capture_output=True, text=True, cwd=REPO)
        self.assertEqual(r.stdout, "2026-12-29 tue airo full: none\n"
                                   "2026-12-29 tue airo headline: independent recent critical two-step\n"
                                   "2027-01-01 fri airo front-page: none\n"
                                   "2027-01-01 fri airo headline: independent recent critical two-step\n", r.stderr)


class TestChangingTheSchedule(unittest.TestCase):
    """The edits experiments/airo.toml says are one line each."""

    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "x.toml")
            path.write_text(text)
            return experiments.load(str(path))

    def edited(self, old, new, count=1):
        text = (REPO / "experiments" / "airo.toml").read_text()
        self.assertEqual(text.count(old), count, old)
        return self.load(text.replace(old, new))

    def test_all_five_prompts_on_the_whole_survey_is_one_moved_line(self):
        exp = self.edited('scope = "headline"\n', 'scope = "headline"\nfull_survey = true\n')
        self.assertEqual({experiments.scope_on(exp, exp["conditions"][c], FULL) for c in POOLED}, {"full"})
        self.assertEqual({c: experiments.scope_on(exp, exp["conditions"][c], FRONT) for c in POOLED},
                         {"none": "front-page", **{c: "headline" for c in OTHERS}})
        # ... and it moves no hash: the whole-survey rows are the same condition as ever.
        self.assertEqual({c: exp["conditions"][c]["sha256"] for c in POOLED},
                         {c: AIRO["conditions"][c]["sha256"] for c in POOLED})

    def test_the_cadence_of_the_whole_survey_is_one_number(self):
        exp = self.edited("every_days = 28", "every_days = 14")
        days = [ANCHOR + dt.timedelta(days=i) for i in range(57)]
        self.assertEqual([d for d in days if experiments.is_full_survey(exp, d)],
                         [ANCHOR + dt.timedelta(days=14 * i) for i in range(5)])

    def test_without_a_scope_every_prompt_asks_everything_as_before(self):
        text = (REPO / "experiments" / "airo.toml").read_text()
        for line in ('scope = "headline"\n', 'scope = "front-page"\n'):
            self.assertEqual(text.count(line), 1)
            text = text.replace(line, "")
        exp = self.load(text)
        for day in DAYS:
            self.assertEqual({experiments.scope_on(exp, exp["conditions"][c], day) for c in POOLED}, {"full"})

    def test_a_schedule_that_cannot_be_kept_is_refused(self):
        head = ('scenarios = "data/combined_conditions.json"\ninstrument = "minimal"\npublish = true\n'
                'cadence = ["wed", "fri"]\npooled = ["a"]\n')
        scopes = '[scopes.headline]\nquestions = ["catastrophe:ai"]\n'
        ok = head + scopes + '[full_survey_days]\nevery_days = 28\nanchor = "2026-12-30"\n[conditions.a]\nscope = "headline"\nfull_survey = true\n'
        self.load(ok)
        for old, new, why in (
                ('anchor = "2026-12-30"', 'anchor = "2026-12-29"', "not a day"),               # a Tuesday
                ("every_days = 28", "every_days = 30", "whole number of weeks"),
                ("every_days = 28", "every_days = 0", "whole number of weeks"),
                ('anchor = "2026-12-30"', 'anchor = "soon"', "first full-survey day"),
                ('anchor = "2026-12-30"\n', 'anchor = "2026-12-30"\nweekday = "wed"\n', "needs `every_days`"),
                ('scope = "headline"', 'scope = "graph-9"', "is not 'full' or one of"),
                ("full_survey = true", 'full_survey = "monthly"', "must be boolean"),
                ('[full_survey_days]\nevery_days = 28\nanchor = "2026-12-30"\n', "", "needs the experiment's"),
                ('questions = ["catastrophe:ai"]', "questions = []", "a scope is `questions`"),
                ("[scopes.headline]", "[scopes.full]", "a scope is `questions`"),
                ('instrument = "minimal"', 'instrument = "standard"', "minimal instrument"),
        ):
            self.assertIn(old, ok)
            with self.assertRaisesRegex(ValueError, why, msg=new):
                self.load(ok.replace(old, new))


# ---------------------------------------------------------------- what a call is asked


class TestScopedPrompts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pol = ru.load_policies(ru.COMBINED)
        cls.groups, cls.batch, horizons, _, cls.spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
        cls.horizons = ru.set_horizons(cls.pol, horizons)

    def prompt(self, scope, condition="none", day=FRONT):
        c = experiments.asking(AIRO, AIRO["conditions"][condition], scope)
        if scope == "full":
            base, n, cells = ru.build_prompt_joint(self.groups, self.batch, self.horizons, self.spec,
                                                   self.pol["conditions"], self.pol, day)
        else:
            ids = experiments.scope_questions(AIRO, scope, EVERY)
            base, n, cells = ru.build_prompt_joint(self.groups, ru.scope_batch(self.batch, ids), self.horizons,
                                                   self.spec, [], ru.scope_set(self.pol), day)
        return ru.condition_prompt(base, c), n, cells

    def test_the_headline_prompt_is_the_one_question_and_no_scenario(self):
        prompt, n, cells = self.prompt("headline")
        self.assertEqual((n, cells), (1, 7))
        self.assertIn("--- catastrophe:ai (", prompt)
        self.assertEqual(prompt.count("\n--- "), 1)
        for gone in ("ladder:", "CONDITIONS", "eci_forecast", "Step 1", "catastrophe:general (", "INCIDENT"):
            self.assertNotIn(gone, prompt)
        self.assertTrue(prompt.startswith(f"Today is {FRONT.isoformat()}.\n\nBelow is 1 question."))
        self.assertIn('keyed "unconditional"', prompt)
        self.assertLess(len(prompt), 6000)

    def test_the_front_page_prompt_is_the_headline_and_the_ladders(self):
        prompt, n, cells = self.prompt("front-page")
        self.assertEqual(n, 1 + len(LADDER))
        self.assertEqual(cells, 7 * n)
        for q in [HEADLINE, *LADDER]:
            self.assertIn(f"--- {q} (", prompt)
        for gone in ("--- catastrophe:general (", "--- disempowerment (", "--- extinction:ai (",
                     "===== CONDITIONS =====", "eci_forecast"):
            self.assertNotIn(gone, prompt)
        # The incident definitions and onset windows the ladders are read under still travel.
        self.assertIn("APPLIES TO EVERY INCIDENT QUESTION ABOVE", prompt)
        self.assertIn(f"6mo: {FRONT.isoformat()} through", prompt)

    def test_a_question_is_worded_exactly_as_the_whole_survey_words_it(self):
        whole, _, _ = self.prompt("full")
        front, _, _ = self.prompt("front-page")
        head, _, _ = self.prompt("headline")

        def block(prompt, qid):
            at = prompt.index(f"--- {qid} (")
            ends = [e for e in (prompt.find("\n--- ", at + 1), prompt.find("\n=====", at + 1),
                                prompt.find("\nHorizons: ", at + 1)) if e != -1]
            return prompt[at:min(ends)].rstrip()
        self.assertEqual(block(head, HEADLINE), block(whole, HEADLINE))
        self.assertEqual(block(front, HEADLINE), block(whole, HEADLINE))
        for q in (LADDER[0], LADDER[-1]):
            self.assertEqual(block(front, q), block(whole, q))

    def test_each_prompt_s_instruction_is_the_whole_survey_s_and_sits_before_delivery(self):
        for cid in POOLED:
            prompt, _, _ = self.prompt("headline", cid)
            text = experiments.VARIANTS[AIRO["conditions"][cid]["variant"]]
            if cid == "none":
                self.assertEqual([v for v in OTHERS if experiments.VARIANTS[v] in prompt], [])
                continue
            self.assertEqual(prompt.count(text), 1)
            self.assertLess(prompt.index(text), prompt.index("Deliver the probabilities with submit_cells"))
            self.assertIn(text, self.prompt("full", cid)[0])
        self.assertEqual(len({self.prompt("headline", cid)[0] for cid in POOLED}), 5)

    def test_the_whole_survey_prompt_did_not_change(self):
        # The same text whether or not the condition has a scope on other days.
        whole, n, cells = self.prompt("full")
        base, _, _ = ru.build_prompt_joint(self.groups, self.batch, self.horizons, self.spec,
                                           self.pol["conditions"], self.pol, FRONT)
        self.assertEqual(whole, ru.minimal_joint_prompt(base, "none"))
        self.assertEqual(n, len(EVERY))
        self.assertIn("===== CONDITIONS =====", whole)

    def test_a_prompt_that_needs_the_whole_survey_has_no_scoped_form(self):
        base, _, _ = ru.build_prompt_joint(self.groups, ru.scope_batch(self.batch, [HEADLINE]), self.horizons,
                                           self.spec, [], ru.scope_set(self.pol), FRONT)
        shadow = experiments.load("prior-baseline-shadow")["conditions"]["prior-baseline-shadow"]
        with self.assertRaisesRegex(ValueError, "no scoped form"):
            ru.condition_prompt(base, shadow)

    def test_the_dry_run_prints_what_a_date_would_ask(self):
        args = [sys.executable, str(REPO / "code" / "run_unified.py"), "--experiment", "airo", "--dry-run"]
        for c in POOLED:
            args += ["--condition", c]
        heads = {}
        for day in (FRONT, FULL):
            r = subprocess.run(args + ["--date", day.isoformat()], capture_output=True, text=True, cwd=REPO)
            self.assertEqual(r.returncode, 0, r.stderr)
            heads[day] = [line for line in r.stdout.splitlines() if line.startswith("##### airo /")]
            self.assertEqual(len(heads[day]), 5)
        self.assertIn("scope front-page", heads[FRONT][0])
        self.assertIn(f"{1 + len(LADDER)} questions", heads[FRONT][0])
        self.assertNotIn("scope", heads[FULL][0])
        self.assertIn(f"{len(EVERY)} questions", heads[FULL][0])
        for day in (FRONT, FULL):
            for line in heads[day][1:]:
                self.assertIn("scope headline", line)
                self.assertIn("= 7 probabilities", line)
        r = subprocess.run(args + ["--date", FRONT.isoformat(), "--scope", "full"], capture_output=True, text=True, cwd=REPO)
        by_hand = [line for line in r.stdout.splitlines() if line.startswith("##### airo /")]
        self.assertEqual(len(by_hand), 5)                    # by hand: every prompt, the whole survey
        self.assertFalse(any("scope" in line for line in by_hand))
        self.assertTrue(all(f"{len(EVERY)} questions" in line for line in by_hand))
        r = subprocess.run(args[:-1] + ["--date", FRONT.isoformat()], capture_output=True, text=True, cwd=REPO)
        self.assertNotEqual(r.returncode, 0)                 # a real run is made on its own day
        r = subprocess.run(args + ["--scope", "graph-9"], capture_output=True, text=True, cwd=REPO)
        self.assertIn("unknown --scope", r.stderr)


# ---------------------------------------------------------------- the days, end to end


class SplitDays(unittest.TestCase):
    """The four days, run once for every test below."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.results = Path(cls.tmp.name) / "results"
        cls.results.mkdir()
        cls.labels = labels()
        cls.seen = {day: [] for day in DAYS}
        run_day(cls.results, BEFORE, scope="full", seen=cls.seen[BEFORE])
        for day in (FRONT, FULL, AFTER):
            run_day(cls.results, day, seen=cls.seen[day])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def through(self, *days):
        """A results folder holding only these days, as the log stood then."""
        target = Path(self.tmp.name) / ("only-" + "-".join(d.isoformat() for d in days))
        return target if target.exists() else copy_days(self.results, target, days)

    def loader(self, results):
        return lambda **kw: runlog.load_runlog(runlog=results / "none.jsonl", runs_dir=results / "runs", **kw)

    def expected(self, label, day, conditions=POOLED):
        return statistics.mean(answer(label, c, day) for c in conditions)


class TestTheRuns(SplitDays):
    def calls(self, day):
        out = {}
        for r in day_rows(self.results, day, "instrument"):
            out.setdefault((r["label"], r["condition"]), []).append(r)
        return out

    def test_a_front_page_day_is_twenty_calls_headline_by_five_and_ladders_by_baseline(self):
        for day in (FRONT, AFTER):
            calls = self.calls(day)
            self.assertEqual(set(calls), {(l, c) for l in self.labels for c in POOLED})
            self.assertEqual(len(self.seen[day]), 20)
            for (label, condition), rows in calls.items():
                want = {HEADLINE, *LADDER} if condition == "none" else {HEADLINE}
                self.assertEqual({r["question_id"] for r in rows}, want)
                self.assertEqual(len(rows), len(want))                           # no scenario rows
                self.assertEqual({r["scope"] for r in rows}, {"front-page" if condition == "none" else "headline"})
                for r in rows:
                    self.assertEqual((r["scenario"], r["joint_scenarios"], r["elicited"]), (None, ["unconditional"], None))
                    self.assertEqual(r["batch_size"], len(want))
                    self.assertEqual(r["run_date"], day.isoformat())
                    self.assertEqual({f["horizon"] for f in r["forecasts"]}, set(r["resolves_on"]))
                    legacy_c = {**AIRO["conditions"][condition], "model_set": "eci_topk"}
                    legacy_c["sha256"] = experiments.condition_sha256(legacy_c)
                    self.assertEqual(r["condition_sha256"],
                                     experiments.asking(AIRO, legacy_c, r["scope"])["sha256"])
            # The series file and the instrument log hold the same rows: a scoped call has no scenario.
            self.assertEqual(len(day_rows(self.results, day)), len(day_rows(self.results, day, "instrument")))

    def test_no_shadow_and_no_sixth_call_runs(self):
        for day in DAYS:
            rows = day_rows(self.results, day, "instrument")
            self.assertEqual({r["condition"] for r in rows}, set(POOLED))
            self.assertEqual({r["experiment"] for r in rows}, {"airo"})
            self.assertFalse(any("pooled" in r for r in rows))
        self.assertFalse((self.results / "experiments").exists())

    def test_a_full_survey_day_is_the_whole_survey_by_baseline_and_the_headline_by_four(self):
        calls = self.calls(FULL)
        self.assertEqual(len(self.seen[FULL]), 20)
        scenarios = {None} | {c["id"] for c in ru.load_policies(ru.COMBINED)["conditions"]}
        for (label, condition), rows in calls.items():
            if condition != "none":
                self.assertEqual(({r["question_id"] for r in rows}, {r["scope"] for r in rows}), ({HEADLINE}, {"headline"}))
                continue
            self.assertFalse(any("scope" in r for r in rows))
            self.assertEqual({r["question_id"] for r in rows}, set(EVERY))
            self.assertEqual({(r["scenario"] or {}).get("id") for r in rows}, scenarios)
            self.assertEqual(len(rows), len(EVERY) * len(scenarios))
            legacy_none = {**AIRO["conditions"]["none"], "model_set": "eci_topk"}
            self.assertEqual({r["condition_sha256"] for r in rows}, {experiments.condition_sha256(legacy_none)})
            self.assertTrue(all(r["elicited"]["eci_forecast"]["p50"] == 172 for r in rows))

    def test_the_whole_survey_rows_are_what_a_run_before_the_split_wrote(self):
        before = {(r["label"], r["condition"]): r for r in day_rows(self.results, BEFORE) if r["question_id"] == HEADLINE}
        full = next(r for r in day_rows(self.results, FULL) if r["condition"] == "none" and r["question_id"] == HEADLINE)
        self.assertEqual(len(before), 20)
        for r in before.values():
            self.assertNotIn("scope", r)
        # Same fields, same condition hash: nothing reads a full-survey day as a new kind of row.
        self.assertEqual(set(full), set(before[(full["label"], "none")]))
        self.assertEqual(full["condition_sha256"], before[(full["label"], "none")]["condition_sha256"])

    def test_the_tools_ask_only_what_the_scope_asks(self):
        from redlines import workspace_mode
        for call in self.seen[FRONT]:
            spec = call["survey_spec"]
            want = [HEADLINE] if spec["variant"] != "none" else [HEADLINE, *LADDER]
            self.assertEqual({c["question_id"] for c in spec["cells"]}, set(want))
            self.assertEqual(spec["probability_keys"], ["unconditional"])
            self.assertEqual(spec["elicits"], [])      # no ECI forecast
            self.assertEqual(call["max_iters"], workspace_mode.DEFAULT_MAX_TURNS)

    def test_a_rerun_of_a_day_asks_what_the_first_run_asked(self):
        with tempfile.TemporaryDirectory() as d:
            again = Path(d) / "results"
            again.mkdir()
            for day in (FRONT, FULL):
                run_day(again, day)
                first = {(r["label"], r["condition"], r["question_id"], (r["scenario"] or {}).get("id"), r["prompt_sha256"],
                          r["condition_sha256"], r.get("scope")) for r in day_rows(self.results, day, "instrument")}
                second = {(r["label"], r["condition"], r["question_id"], (r["scenario"] or {}).get("id"), r["prompt_sha256"],
                           r["condition_sha256"], r.get("scope")) for r in day_rows(again, day, "instrument")}
                self.assertEqual(first, second)


class TestTheValidator(SplitDays):
    def test_every_day_passes_as_what_it_asked(self):
        cells = {"headline": 7, "front-page": 7 * (1 + len(LADDER))}
        k = 1 + len(ru.load_policies(ru.COMBINED)["conditions"])
        whole = 7 * len(EVERY) * k
        for day, scopes, probabilities in (
                (BEFORE, {c: "full" for c in POOLED}, 5 * whole),
                (FRONT, {"none": "front-page", **{c: "headline" for c in OTHERS}}, cells["front-page"] + 4 * cells["headline"]),
                (FULL, {"none": "full", **{c: "headline" for c in OTHERS}}, whole + 4 * cells["headline"]),
                (AFTER, {"none": "front-page", **{c: "headline" for c in OTHERS}}, cells["front-page"] + 4 * cells["headline"])):
            rc, report, log = validate(self.results, day)
            self.assertEqual(rc, 0, log + json.dumps(report["errors"][:5]))
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["condition_warnings"], [])
            inst = report["experiments"]["airo"]
            self.assertEqual({c: inst["scopes"][c] for c in POOLED}, scopes, day)
            self.assertEqual((inst["pooled_calls"], len(inst["calls"])), (20, 20))
            self.assertEqual(inst["probabilities"], 4 * probabilities, day)
            self.assertEqual(inst["probabilities"], inst["expected_probabilities"], day)
            self.assertTrue(report["passed_integrity_checks"])

    def one_day(self, name, day, calls):
        """A results folder with one day run as `calls`: [(conditions, scope or None for the schedule's)]."""
        results = Path(self.tmp.name) / name / "results"
        results.mkdir(parents=True)
        for conditions, scope in calls:
            run_day(results, day, scope=scope, conditions=conditions)
        rc, report, log = validate(results, day)
        return rc, report["errors"], report

    def test_a_full_survey_day_run_as_the_front_page_fails(self):
        # Every call complete for what it asked -- and the baseline asked less than the date owes.
        rc, errors, _ = self.one_day("full-as-front", FULL, [(["none"], "front-page"), (OTHERS, None)])
        self.assertEqual(rc, 1)
        self.assertEqual(errors, [{"check": "scheduled_scope", "detail": {
            "experiment": "airo", "condition": "none", "scheduled": "full", "asked": "front-page"}}])
        rc, errors, _ = self.one_day("full-as-headline", FULL, [(POOLED, "headline")])
        self.assertEqual((rc, [(e["check"], e["detail"]["condition"]) for e in errors]), (1, [("scheduled_scope", "none")]))

    def test_a_front_page_day_whose_baseline_asked_the_headline_alone_fails(self):
        rc, errors, _ = self.one_day("front-as-headline", FRONT, [(POOLED, "headline")])
        self.assertEqual((rc, [(e["check"], e["detail"]) for e in errors]), (1, [("scheduled_scope", {
            "experiment": "airo", "condition": "none", "scheduled": "front-page", "asked": "headline"})]))

    def test_a_call_that_asked_more_than_the_date_owes_passes(self):
        # By hand: the whole survey under every prompt on a front-page day; the front page under every prompt.
        for name, calls in (("front-as-full", [(POOLED, "full")]), ("front-all-front", [(POOLED, "front-page")]),
                            ("front-baseline-full", [(["none"], "full"), (OTHERS, None)])):
            rc, errors, report = self.one_day(name, FRONT, calls)
            self.assertEqual((rc, errors), (0, []), name)
        self.assertEqual(report["experiments"]["airo"]["scopes"]["none"], "full")

    def test_the_wednesday_runs_already_made_still_validate(self):
        # Before the split: a Wednesday, every prompt on the whole survey (the rows of 2026-09-16 on).
        # After it, under the Wednesday cadence: a Wednesday front-page run. Neither is a day the
        # cron runs any more, and both are complete for what their date owes.
        wednesday = date(2026, 12, 2)
        self.assertEqual(wednesday.weekday(), 2)
        self.assertFalse(experiments.is_due(AIRO["conditions"]["none"], wednesday))
        for name, calls in (("wed-before-split", [(POOLED, "full")]),
                            ("wed-split", [(["none"], "front-page"), (OTHERS, "headline")])):
            rc, errors, report = self.one_day(name, wednesday, calls)
            self.assertEqual((rc, errors), (0, []), name)
            self.assertEqual(report["experiments"]["airo"]["pooled_calls"], 20)
        # The old anchor's Wednesday is an ordinary day now; a whole survey run on it by hand passes.
        rc, errors, _ = self.one_day("old-anchor", date(2026, 12, 30), [(["none"], "full"), (OTHERS, "headline")])
        self.assertEqual((rc, errors), (0, []))

    def test_a_front_page_day_validates_whichever_day_came_before(self):
        # After a full-survey day, after another front-page day, and as the log's first day.
        for days, day in (((FULL, AFTER), AFTER), ((BEFORE, FRONT), FRONT), ((FRONT,), FRONT), ((FRONT, AFTER), AFTER),
                          ((AFTER, FULL), FULL), ((FULL,), FULL)):
            rc, report, log = validate(self.through(*days), day)
            self.assertEqual(rc, 0, (days, log, report["errors"][:3]))

    def broken(self, name, day, change):
        results = Path(self.tmp.name) / name
        copy_days(self.results, results, (day,))
        for log in ("runs", "conditional_runs_combined"):
            path = results / log / f"{day.isoformat()}T1200Z.jsonl"
            rows = change([json.loads(line) for line in path.read_text().splitlines()])
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        rc, report, _ = validate(results, day)
        return rc, {e["check"] for e in report["errors"]}

    def test_a_missing_headline_call_fails_the_day(self):
        label = self.labels[1]
        for day in (FRONT, FULL):
            rc, kinds = self.broken(f"no-recent-{day}", day, lambda rows: [
                r for r in rows if (r["label"], r["condition"]) != (label, "recent")])
            self.assertEqual((rc, kinds), (1, {"complete_unique_grid"}), day)

    def test_a_baseline_short_of_a_ladder_question_fails_the_day(self):
        rc, kinds = self.broken("short-ladder", FRONT, lambda rows: [
            r for r in rows if (r["label"], r["condition"], r["question_id"]) != (self.labels[0], "none", LADDER[5])])
        self.assertEqual((rc, kinds), (1, {"complete_unique_grid"}))

    def test_a_full_survey_baseline_short_of_a_scenario_fails_the_day(self):
        def drop(rows):
            return [r for r in rows if not (r["label"] == self.labels[2] and r["condition"] == "none"
                                            and (r["scenario"] or {}).get("id") == "eci_p50")]
        rc, kinds = self.broken("short-scenario", FULL, drop)
        self.assertEqual((rc, kinds), (1, {"complete_unique_grid"}))

    def test_a_row_that_misstates_its_scope_fails_the_day(self):
        def relabel(rows):
            return [dict(r, scope="front-page") if r["condition"] == "critical" else r for r in rows]
        # The rows' hash is the headline call's: no condition of the experiment asks
        # the front page under it, so the replay refuses the day outright.
        rc, kinds = self.broken("wrong-scope", FRONT, relabel)
        self.assertEqual((rc, kinds), (1, {"historical_inputs"}))

        def unstamp(rows):
            return [{k: v for k, v in r.items() if k != "scope"} if r["condition"] == "critical" else r for r in rows]
        rc, kinds = self.broken("no-scope", FRONT, unstamp)                # an unstamped call is a whole-survey call
        self.assertEqual((rc, kinds), (1, {"historical_inputs"}))

        def unstamp_and_rehash(rows):
            sha = AIRO["conditions"]["critical"]["sha256"]
            return [dict({k: v for k, v in r.items() if k != "scope"}, condition_sha256=sha)
                    if r["condition"] == "critical" else r for r in rows]
        # ... whose prompt must quote the Epoch history: even with the whole survey's hash it is refused.
        rc, kinds = self.broken("no-scope-rehashed", FRONT, unstamp_and_rehash)
        self.assertEqual((rc, kinds), (1, {"historical_inputs"}))

        def mix(rows):
            return [dict(r, scope="headline") if (r["condition"], r["question_id"]) == ("none", HEADLINE) else r for r in rows]
        rc, kinds = self.broken("mixed-scope", FRONT, mix)
        self.assertEqual((rc, kinds), (1, {"historical_inputs"}))

    def test_an_altered_scoped_prompt_or_answer_fails_the_day(self):
        def reword_survey(rows):
            return [dict(r, survey_md=r["survey_md"].replace("Below is 1 question.", "Below is one question."))
                    if r.get("survey_md") and r["condition"] == "two-step" else r for r in rows]
        rc, kinds = self.broken("reworded-survey", FRONT, reword_survey)
        self.assertEqual((rc, kinds), (1, {"exact_survey_replay"}))

        def reword_prompt(rows):
            return [dict(r, prompt=r["prompt"].replace("workspace:", "workspace!"))
                    if r.get("prompt") and r["condition"] == "two-step" else r for r in rows]
        rc, kinds = self.broken("reworded-prompt", FRONT, reword_prompt)
        self.assertEqual((rc, kinds), (1, {"exact_prompt_replay"}))

        def out_of_range(rows):
            return [dict(r, forecasts=[dict(f, probability=1.5) for f in r["forecasts"]])
                    if (r["condition"], r["label"]) == ("independent", self.labels[0]) else r for r in rows]
        rc, kinds = self.broken("out-of-range", FRONT, out_of_range)
        self.assertEqual((rc, kinds), (1, {"bounded_probability"}))


class TestTheViews(SplitDays):
    """The page as it stands after each day, the log holding the days so far."""

    def blobs(self, *days):
        results = self.through(*days)
        load = self.loader(results)
        out = {}
        with patch.object(timeline, "load_runlog", load), patch.object(graph1, "load_runlog", load), \
                patch.object(graph2, "load_runlog", load), patch.object(databank, "load_runlog", load), \
                patch.object(rationales, "load_runlog", load), patch.object(method, "load_runlog", load):
            out["timeline"], out["g1"], out["g2"] = timeline.build(), graph1.build(), graph2.build()
            out["databank"], out["rationales"], out["method"] = databank.build(), rationales.build(), method.build()
        sources = ((results / "conditional_runs_combined.jsonl", REPO / "data" / "combined_conditions.json", "policy",
                    conditional.protocol_line(conditional.COMBINED_PROTOCOL)),)
        out["policy"] = conditional_view.pick_source(sources)
        out["capability"] = conditional.latest_conditional(
            str(results / "conditional_runs_combined.jsonl"),
            conditional.protocol_line(conditional.COMBINED_PROTOCOL), prefer_protocol=True)
        return out

    def headline(self, blob):
        return next(q for q in blob["timeline"]["questions"] if q["id"] == HEADLINE)

    def g2_median(self, blob, horizon="2030"):
        side = blob["g2"]["byHorizon"][horizon]["legs"]["deaths"]
        return side["causes"][0]["rungs"][0]["median"]

    def bank(self, blob):
        return {r["question"]: r for r in blob["databank"]["rows"]}

    def test_the_timeline_gains_a_point_for_every_day_with_the_mean_of_five(self):
        blob = self.blobs(*DAYS)
        self.assertEqual([s["date"] for s in blob["timeline"]["snapshots"]], [d.isoformat() for d in DAYS])
        q = self.headline(blob)
        self.assertEqual(set(q["variants"]), set(POOLED))
        for i, day in enumerate(DAYS):
            snap = blob["timeline"]["snapshots"][i]
            self.assertEqual((snap["draws"], snap["calls"]), (5, 20), day)
            for s in q["series"]:
                self.assertAlmostEqual(s["ps"]["2030"][i], 100 * self.expected(s["label"], day), places=3)
                self.assertEqual(len(s["draws"]["2030"][i]), 5)
            self.assertAlmostEqual(q["median"]["2030"][i],
                                   statistics.median(100 * self.expected(l, day) for l in self.labels), places=3)
            for v in POOLED:
                self.assertEqual(set(q["variantModels"][v]["2030"][i]), set(self.labels), (day, v))
        self.assertEqual(blob["timeline"]["latest"][:10], AFTER.isoformat())

    def test_a_question_the_day_did_not_ask_has_a_gap_not_a_borrowed_number(self):
        blob = self.blobs(*DAYS)
        general = next(q for q in blob["timeline"]["questions"] if q["id"] == "catastrophe:general")
        asked = [day in (BEFORE, FULL) for day in DAYS]
        self.assertEqual([m is not None for m in general["median"]["2030"]], asked)
        for s in general["series"]:
            self.assertEqual([p is not None for p in s["ps"]["2030"]], asked)
        i = DAYS.index(FULL)
        # On the full-survey day it is the baseline's answer, drawn as the baseline's.
        self.assertAlmostEqual(general["median"]["2030"][i],
                               statistics.median(100 * answer(l, "none", FULL) for l in self.labels), places=3)
        self.assertEqual({v for v, hs in general["variants"].items() if hs["2030"][i] is not None}, {"none"})
        self.assertEqual({v for v, hs in general["variants"].items() if hs["2030"][0] is not None}, set(POOLED))
        # The expected-loss rows fold the ladders, which every day asks.
        loss = next(q for q in blob["timeline"]["questions"] if q["value_kind"] == "loss")
        self.assertTrue(all(m is not None for m in loss["median"]["2030"]))

    def test_graph_2_is_on_the_headline_s_date_after_every_run(self):
        for days, day, conditions in (((BEFORE,), BEFORE, POOLED), ((BEFORE, FRONT), FRONT, ["none"]),
                                      ((BEFORE, FRONT, FULL), FULL, ["none"]), (DAYS, AFTER, ["none"])):
            blob = self.blobs(*days)
            self.assertEqual(blob["g2"]["instrumentInfo"]["runDate"], day.isoformat())
            self.assertEqual(blob["timeline"]["snapshots"][-1]["date"], day.isoformat())
            self.assertAlmostEqual(self.g2_median(blob),
                                   statistics.median(100 * self.expected(l, day, conditions) for l in self.labels), places=3)
            windows = blob["g2"]["instrumentInfo"]["countingWindows"]["2030"]
            self.assertEqual([w["start"] for w in windows], [day.isoformat()])
        # Its comparison with earlier dates still has them, front-page days included.
        self.assertEqual([h["date"] for h in self.blobs(*DAYS)["g2"]["history"]], [FRONT.isoformat(), FULL.isoformat()])

    def test_a_front_page_day_leaves_the_panels_below_on_the_last_full_survey_date(self):
        for days, full in (((BEFORE, FRONT), BEFORE), ((BEFORE, FRONT, FULL), FULL), (DAYS, FULL), ((FULL, AFTER), FULL)):
            blob = self.blobs(*days)
            # Graph 1's chart (every question): the whole survey's date, and its numbers.
            self.assertEqual(blob["g1"]["instrumentInfo"]["runDate"], full.isoformat(), days)
            self.assertTrue(blob["g1"]["questions"])
            # Policy levers and Capability: that date's whole-survey rows, never a scoped row.
            self.assertEqual(blob["policy"]["day"], full.isoformat(), days)
            self.assertTrue(blob["policy"]["rows"])
            self.assertEqual({r["run_date"] for r in blob["capability"]}, {full.isoformat()})
            self.assertFalse(any(r.get("scope") for r in blob["policy"]["rows"] + blob["capability"]))
            self.assertEqual({r["label"] for r in blob["capability"]}, set(self.labels))
            self.assertTrue(conditional_view.current_forecast_rows(blob["policy"]["rows"]))
            self.assertTrue(runlog.complete_panel_rows(blob["capability"]))
            conds = {r["condition"] for r in blob["capability"]}
            self.assertEqual(conds, set(POOLED) if full == BEFORE else {"none"})
            # The FAQ shows the whole survey's prompt as it was sent that day.
            self.assertEqual((blob["method"]["today"], blob["method"]["promptRecorded"]), (full.isoformat(), True))
            self.assertEqual(blob["method"]["nQuestions"], len(EVERY))
            self.assertIn("===== CONDITIONS =====", blob["method"]["prompt"])

    def test_the_data_bank_keeps_every_question_and_says_which_date_each_is_of(self):
        blob = self.blobs(*DAYS)
        rows = blob["databank"]["rows"]
        self.assertEqual(len(rows), len(EVERY))
        self.assertEqual({r["asOf"] for r in rows}, {AFTER.isoformat(), FULL.isoformat()})
        fresh = [r for r in rows if r["asOf"] == AFTER.isoformat()]
        self.assertEqual(len(fresh), 1 + len(LADDER))
        self.assertEqual({r["source"] for r in rows if r["asOf"] == FULL.isoformat()}, {"cross-cutting"})
        for r in rows:
            self.assertEqual(r["n_models"], 4)
        top = next(r for r in fresh if r["source"] == "cross-cutting")
        self.assertAlmostEqual(top["byHorizon"]["2030"]["median"],
                               statistics.median(100 * self.expected(l, AFTER) for l in self.labels), places=3)
        self.assertAlmostEqual(self.headline(blob)["median"]["2030"][-1], top["byHorizon"]["2030"]["median"], places=3)
        old = next(r for r in rows if r["asOf"] == FULL.isoformat())
        self.assertAlmostEqual(old["byHorizon"]["2030"]["median"],
                               statistics.median(100 * answer(l, "none", FULL) for l in self.labels), places=3)
        self.assertEqual(blob["databank"]["instrumentInfo"]["runDate"], AFTER.isoformat())
        # One date in the table: no per-row date, the blob as it always was.
        for days in ((BEFORE,), (BEFORE, FRONT, FULL)):
            self.assertFalse(any("asOf" in r for r in self.blobs(*days)["databank"]["rows"]), days)
            self.assertEqual(len(self.blobs(*days)["databank"]["rows"]), len(EVERY))

    def test_the_rationales_follow_each_question_s_date(self):
        blob = self.blobs(*DAYS)["rationales"]
        self.assertEqual(set(blob["questions"]), set(EVERY))
        dates = lambda qid: {blob["calls"][c]["date"] for ids in blob["questions"][qid].values() for c in ids}
        self.assertEqual(dates(HEADLINE), {AFTER.isoformat()})
        self.assertEqual(dates(LADDER[0]), {AFTER.isoformat()})
        self.assertEqual(dates("catastrophe:general"), {FULL.isoformat()})
        for label in self.labels:
            self.assertEqual(len(blob["questions"][HEADLINE][label]), 5)
            self.assertEqual(len(blob["questions"][LADDER[0]][label]), 1)
            self.assertEqual(len(blob["questions"]["catastrophe:general"][label]), 1)
        prompts = [blob["prompts"][blob["calls"][c]["promptId"]]["user"]
                   for c in blob["questions"][HEADLINE][self.labels[0]]]
        self.assertEqual([c for c in (blob["calls"][c]["condition"] for c in blob["questions"][HEADLINE][self.labels[0]])],
                         list(POOLED))
        self.assertEqual(["Below is 1 question." in p for p in prompts], [False, True, True, True, True])
        self.assertIn(f"Below are {1 + len(LADDER)} questions.", prompts[0])

    def test_the_download_has_every_row_of_every_day(self):
        from redlines import export
        k = 1 + len(ru.load_policies(ru.COMBINED)["conditions"])
        front, whole = 7 * (1 + len(LADDER)) + 4 * 7, 7 * len(EVERY) * k
        with tempfile.TemporaryDirectory() as d, \
                patch.object(export, "iter_runlog", lambda: runlog.iter_runlog(self.results / "none.jsonl",
                                                                               self.results / "runs")), \
                patch.object(export, "conditional_logs", lambda: []):
            log = self.results / "conditional_runs_combined.jsonl"
            n = export.forecasts_csv(Path(d) / "forecasts.csv", conditional_log=Path(d) / "none.jsonl", combined_log=log)
            self.assertEqual(n, 4 * (5 * whole + front + (whole + 4 * 7) + front))
            import csv
            with open(Path(d) / "forecasts.csv", newline="") as fh:
                lines = list(csv.DictReader(fh))
            by_day = {day.isoformat(): [line for line in lines if line["run_date"] == day.isoformat()] for day in DAYS}
            self.assertEqual({line["question_id"] for line in by_day[AFTER.isoformat()]}, {HEADLINE, *LADDER})
            self.assertEqual({line["scenario"] for line in by_day[AFTER.isoformat()]}, {""})
            self.assertEqual(len({line["scenario"] for line in by_day[FULL.isoformat()]}), k)
            self.assertEqual(export.rationales_csv(Path(d) / "rationales.csv", conditional_log=Path(d) / "none.jsonl",
                                                   combined_log=log),
                             sum(len(self.seen[day]) for day in DAYS))

    def test_an_incomplete_front_page_day_blanks_its_own_panels_and_borrows_nothing(self):
        results = Path(self.tmp.name) / "short-front"
        copy_days(self.results, results, (BEFORE, FRONT))
        path = results / "runs" / f"{FRONT.isoformat()}T1200Z.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows
                                if (r["label"], r["condition"]) != (self.labels[0], "none")))
        load = self.loader(results)
        with patch.object(timeline, "load_runlog", load), patch.object(graph2, "load_runlog", load), \
                patch.object(databank, "load_runlog", load), patch.object(graph1, "load_runlog", load):
            tl, g2, bank, g1 = timeline.build(), graph2.build(), databank.build(), graph1.build()
        self.assertEqual([s["date"] for s in tl["snapshots"]], [BEFORE.isoformat()])      # the day is not drawn
        self.assertIsNone(g2["instrumentInfo"]["runDate"])                                # not the older date's ladders
        # The questions the short day asked stay out; the rest keep their last complete reading.
        self.assertEqual(len(bank["rows"]), len(EVERY) - 1 - len(LADDER))
        self.assertEqual(g1["instrumentInfo"]["runDate"], BEFORE.isoformat())


class TestTheReaders(unittest.TestCase):
    """redlines.runlog's readers on hand-made rows."""

    def rows(self, day, questions, scope=None, condition="none", labels_=None, horizons=("2030", "2050")):
        ls = labels_ or labels()
        resolves = {h: f"{h}-12-31" for h in horizons}
        return [{"run_id": f"{day}T1200Z", "elicited_at": f"{day}T12:00:0{i}+00:00", "run_date": day,
                 "question_id": q, "label": label, "model": "x/" + label, "condition": condition,
                 "call_id": f"{day}:{label}:{condition}", "batch_size": len(questions),
                 "instrument_version": runlog.CURRENT_INSTRUMENT, "resolves_on": resolves, "scenario": None,
                 "forecasts": [{"horizon": h, "probability": 0.1} for h in horizons],
                 **({"scope": scope} if scope else {})}
                for i, label in enumerate(ls) for q in questions]

    def test_a_scoped_day_is_complete_for_what_it_asked(self):
        day = self.rows("2026-12-23", [HEADLINE], "headline") + self.rows("2026-12-23", [HEADLINE], "headline", "recent")
        self.assertEqual(len(runlog.complete_panel_rows(day)), len(day))
        self.assertEqual(runlog.asked_questions(day), {HEADLINE})
        self.assertEqual(runlog.complete_panel_rows([r for r in day if r["label"] != labels()[0]]), [])
        self.assertEqual(runlog.complete_panel_rows(self.rows("2026-12-23", ["not-a-question"], "headline")), [])
        # A call that returned fewer questions than it was handed.
        short = self.rows("2026-12-23", [HEADLINE], "front-page")
        self.assertEqual(runlog.complete_panel_rows([dict(r, batch_size=2) for r in short]), [])

    def test_an_unstamped_day_still_owes_the_whole_set(self):
        day = self.rows("2026-12-18", [HEADLINE])
        self.assertIsNone(runlog.asked_questions(day))
        self.assertEqual(runlog.complete_panel_rows(day), [])
        whole = self.rows("2026-12-18", EVERY)
        self.assertEqual(len(runlog.complete_panel_rows(whole)), len(whole))
        # A whole-survey call beside scoped ones: the day owes the whole set.
        mixed = whole + self.rows("2026-12-18", [HEADLINE], "headline", "recent")
        self.assertIsNone(runlog.asked_questions(mixed))
        self.assertEqual(len(runlog.complete_panel_rows(mixed)), len(mixed))

    def test_latest_reading_is_the_newest_date_that_asked_the_questions(self):
        old = self.rows("2026-12-18", EVERY)
        new = self.rows("2026-12-23", [HEADLINE, *LADDER], "front-page")
        rows = old + new
        date_of = lambda rs: {r["run_date"] for r in rs}
        self.assertEqual(date_of(runlog.latest_reading(rows)), {"2026-12-18"})
        self.assertEqual(date_of(runlog.latest_reading(rows, LADDER)), {"2026-12-23"})
        self.assertEqual(date_of(runlog.latest_reading(rows, [HEADLINE])), {"2026-12-23"})
        self.assertEqual(date_of(runlog.latest_reading(rows, ["catastrophe:general"])), {"2026-12-18"})
        self.assertEqual(date_of(runlog.latest_reading(old)), {"2026-12-18"})
        self.assertEqual(runlog.latest_reading(new), [])                    # the whole survey was never asked
        self.assertEqual(runlog.latest_reading([]), [])
        # The newest date that asked them came back short: blank, not the older date.
        self.assertEqual(runlog.latest_reading(old + new[1:], LADDER), [])

    def test_latest_readings_is_each_question_s_newest_date(self):
        old = self.rows("2026-12-18", EVERY)
        new = self.rows("2026-12-23", [HEADLINE, *LADDER], "front-page")
        got = {(r["question_id"], r["run_date"]) for r in runlog.latest_readings(old + new)}
        self.assertEqual(got, {(q, "2026-12-23" if q == HEADLINE or q in LADDER else "2026-12-18") for q in EVERY})
        # With whole-survey dates alone it is the newest date, as latest_reading is.
        older = self.rows("2026-12-16", EVERY)
        self.assertEqual(runlog.latest_readings(older + old), runlog.latest_reading(older + old))
        self.assertEqual({r["run_date"] for r in runlog.latest_readings(older + old)}, {"2026-12-18"})
        # A short newest date takes its questions out and leaves the others.
        got = {(r["question_id"], r["run_date"]) for r in runlog.latest_readings(old + new[1:])}
        self.assertEqual(got, {(q, "2026-12-18") for q in EVERY if q != HEADLINE and q not in LADDER})

    def test_the_conditional_panels_never_read_a_scoped_row(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "conditional_runs_combined"
            log.mkdir()
            proto = conditional.COMBINED_PROTOCOL
            old = [dict(r, protocol=proto) for r in self.rows("2026-12-18", [HEADLINE])]
            new = [dict(r, protocol=proto) for r in self.rows("2026-12-23", [HEADLINE], "headline")]
            for name, rows in (("2026-12-18T1200Z", old), ("2026-12-23T1200Z", new)):
                (log / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            for prefer in (False, True):
                got = conditional.latest_conditional(str(log) + ".jsonl", conditional.protocol_line(proto),
                                                     prefer_protocol=prefer)
                self.assertEqual({r["run_date"] for r in got}, {"2026-12-18"})
            # The download still has every row.
            self.assertEqual(len(conditional.load_conditional(str(log) + ".jsonl")), len(old) + len(new))


if __name__ == "__main__":
    unittest.main()
