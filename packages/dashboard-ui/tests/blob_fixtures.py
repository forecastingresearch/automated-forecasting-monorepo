"""The blob fixtures the TypeScript tests read, made by the real Python builders.

    python packages/dashboard-ui/tests/blob_fixtures.py      # rewrite fixtures/

Every fixture is what a dashboard's own build puts in its page for fictional
runs, so the schemas in src/schemas/ are checked against the builders rather
than against a hand-written guess. test_blob_contracts.py fails when a builder
and its tracked fixture disagree; rerun this script and fix the schema.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import re
import sys
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
REPO = Path(__file__).resolve().parents[3]


def _save(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


# --- RSI: window.__SURVEY__ ---

RSI_MEMBERS = [{"key": "alpha", "model": "example/alpha", "label": "Example Alpha"},
               {"key": "beta", "model": "example/beta"}]


def _rsi_response(sections, shift):
    """A valid submission whose numbers move with `shift`, so medians, ranges
    and week-on-week changes are all non-trivial."""
    from rsi_dashboard.instrument import fields
    answers = {}
    for s_index, section in enumerate(sections):
        for q_index, q in enumerate(section["questions"]):
            step = (s_index + 2 * q_index + shift) % 7
            if fields(q) == ("probability",):
                answers[q["id"]] = {"probability": 10 + 9 * step + shift % 3}
            else:
                low = 1 + step / 4
                answers[q["id"]] = {"p10": low, "p50": low + 0.5, "p90": low + 1.25}
    rationales = {s["id"]: f"Fictional rationale {shift} for section {s['id']}.\n\nSecond paragraph." for s in sections}
    return {"answers": answers, "rationales": rationales}


def _rsi_arm(folder, plan, sections, shift):
    from statistics import median
    from rsi_dashboard.instrument import fields
    access = plan.get("web_access")
    extra = {"web_access": access, "blocked_domains": plan["blocked_domains"]} if access else {}
    responses = []
    for index, member in enumerate(plan["members"]):
        response = _rsi_response(sections, shift + 2 * index)
        responses.append(response)
        _save(folder / f"{member['key']}.json", dict(extra, model=member["model"],
                                                      prompt_sha256=plan["prompt_sha256"], response=response))
    answers = {q["id"]: {f: median(r["answers"][q["id"]][f] for r in responses) for f in fields(q)}
               for s in sections for q in s["questions"]}
    _save(folder / "ensemble.json", dict(extra, condition="baseline", date=plan["date"],
                                         prompt_sha256=plan["prompt_sha256"],
                                         models=[m["model"] for m in plan["members"]], answers=answers))


def rsi_results(root):
    """Run folders as rsi_dashboard.run writes them: an original-instrument run
    with no recorded web access, two historical paired runs a week apart, then
    a sees-last-forecast run with a pinned prior snapshot and weekly summary."""
    from rsi_dashboard import prior, summarize
    from rsi_dashboard.conditions import DOMAINS, HISTORICAL_PAIRED
    from rsi_dashboard.instrument import SOURCE, parse
    source = SOURCE.read_text(encoding="utf-8")
    sections = parse(source)
    original = re.sub(r"### Q3\.5 .*?(?=## 4\.)", "", source, flags=re.S).replace(
        "19 forecasting questions", "18 forecasting questions")

    def plan(day, survey, *, has_prior=False):
        prompt = prior.build_prompt(day, survey, has_prior=has_prior)
        return {"condition": "baseline", "date": day, "survey": survey, "prompt": prompt,
                "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "members": RSI_MEMBERS}

    first = plan("2026-11-06", original)
    _save(root / "20261106T093000.000000Z" / "plan.json", first)
    _rsi_arm(root / "20261106T093000.000000Z", dict(first, blocked_domains=[]), parse(original), 1)
    for shift, day in ((2, "2026-11-13"), (4, "2026-11-20")):
        folder = root / f"{day.replace('-', '')}T093000.000000Z"
        paired = dict(plan(day, source), conditions=list(HISTORICAL_PAIRED))
        _save(folder / "plan.json", paired)
        for offset, access in enumerate(HISTORICAL_PAIRED):
            arm = dict(paired, web_access=access, blocked_domains=DOMAINS[access])
            _save(folder / access / "plan.json", arm)
            _rsi_arm(folder / access, arm, sections, shift + offset)

    latest_day = "2026-11-27"
    latest_folder = root / "20261127T093000.000000Z"
    latest_folder.mkdir(parents=True, exist_ok=True)
    prior_snapshot = prior.freeze(root, latest_folder, source, sections, exclude_run_id=latest_folder.name)
    latest_plan = dict(
        plan(latest_day, source, has_prior=True),
        web_access="sees-last-forecast",
        blocked_domains=[],
        prior_snapshot=prior_snapshot,
    )
    _save(latest_folder / "plan.json", latest_plan)
    responses = []
    for index, member in enumerate(RSI_MEMBERS):
        response = _rsi_response(sections, 5 + 2 * index)
        responses.append(response)
        _save(latest_folder / f"{member['key']}.json", {
            "web_access": "sees-last-forecast",
            "blocked_domains": [],
            "prior_snapshot_sha256": prior_snapshot["sha256"],
            "model": member["model"],
            "prompt_sha256": latest_plan["prompt_sha256"],
            "response": response,
        })
    from statistics import median
    from rsi_dashboard.instrument import fields
    answers = {q["id"]: {f: median(r["answers"][q["id"]][f] for r in responses) for f in fields(q)}
               for s in sections for q in s["questions"]}
    _save(latest_folder / "ensemble.json", {
        "condition": "baseline",
        "web_access": "sees-last-forecast",
        "blocked_domains": [],
        "prior_snapshot": prior_snapshot,
        "date": latest_day,
        "prompt_sha256": latest_plan["prompt_sha256"],
        "models": [m["model"] for m in RSI_MEMBERS],
        "answers": answers,
    })
    _save(latest_folder / summarize.SUMMARY_FILE, {
        "schema": summarize.SUMMARY_SCHEMA,
        "date": latest_day,
        "prior_date": "2026-11-20",
        "model": RSI_MEMBERS[0]["model"],
        "model_label": RSI_MEMBERS[0]["label"],
        "prompt_sha256": "0" * 64,
        "source_prompt_sha256": latest_plan["prompt_sha256"],
        "headline": "Fictional weekly synthesis: panel nudged 2030 fast-year odds up on new automation evidence.",
        "overview": "Across section rationales, models cited incremental gains in autonomous coding agents while holding long-run catastrophe conditionals mostly steady.",
        "developments": [
            {
                "title": "Autonomous AI R&D benchmarks",
                "summary": "Panelists noted modest progress on open-ended research tasks, lifting near-term AL5 estimates.",
                "questions": ["Q1.1", "Q1.3"],
            },
            {
                "title": "Fast-year trajectory through 2030",
                "summary": "Models updated Q3.2 upward relative to the prior ensemble while keeping 2027 odds restrained.",
                "questions": ["Q3.1", "Q3.2"],
            },
        ],
    })
    return root


# The delivery keys each question's rationales by the prompt that produced them.
OCTOBER_PROMPTS = ("none", "independent", "critical", "recent", "two-step")


def _rsi_delivery(root):
    """A fictional file in the shape of the October delivery, which the page
    shows as a historical ensemble with per-question rationales."""
    from rsi_dashboard import results
    from rsi_dashboard.instrument import SOURCE, fields, parse
    sections = parse(SOURCE.read_text(encoding="utf-8"))
    models, ensemble = {}, {}
    for index, model in enumerate(("anthropic/claude-opus-5-5", "openai/responses/gpt-6-astra")):
        answers = _rsi_response(sections, 3 + index)["answers"]
        models[model] = {}
        for s in sections:
            for q in s["questions"]:
                key = q["id"].lower().replace(".", "_")
                models[model][key] = dict(answers[q["id"]], rationales={p: f"Fictional rationale, {p} prompt." for p in OCTOBER_PROMPTS})
                ensemble[key] = {f: answers[q["id"]][f] for f in fields(q)}
    data = json.dumps({"models": models, "ensemble": ensemble}).encode()
    (root / results.OCTOBER_DELIVERY).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _rsi_page_blob(argv):
    """What `python -m rsi_dashboard ARGV` embeds in its page."""
    from dashboard import page
    from rsi_dashboard import __main__ as build
    with tempfile.TemporaryDirectory() as site:
        saved = sys.argv
        sys.argv = ["rsi_dashboard", "--site", site, *argv]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                build.main()
        finally:
            sys.argv = saved
        return page.payload((Path(site) / "index.html").read_bytes(), "SURVEY")


def survey_fixtures():
    from rsi_dashboard import results
    out = {"SURVEY.empty": _rsi_page_blob([]), "SURVEY.synthetic": _rsi_page_blob(["--synthetic"])}
    with tempfile.TemporaryDirectory() as tmp:
        root = rsi_results(Path(tmp))
        saved = results.OCTOBER_SHA256
        results.OCTOBER_SHA256 = _rsi_delivery(root)
        try:
            out["SURVEY.history"] = _rsi_page_blob(["--results", str(root)])
        finally:
            results.OCTOBER_SHA256 = saved
    return out


# --- EEAI: window.__EEAI__ ---

EEAI_MEMBERS = [{"key": "m-a", "label": "Model A", "model": "example/m-a", "reasoning": "max"},
                {"key": "m-b", "label": "Model B", "model": "example/m-b", "reasoning": "xhigh"}]


def eeai_fixtures():
    """`python -m eeai build` over two synthetic runs: the whole page blob,
    with the human summary and baseline the build adds. Where numpy is
    installed, also over a composed run, which its simulation needs."""
    from datetime import date
    from types import SimpleNamespace
    from dashboard import page
    from eeai import build
    from eeai.instruments.direct import questions as S, run, synthetic
    from eeai.outcomes import past_values
    survey, history = S.load(), past_values.history()
    panel = {"members": [{"label": m["label"]} for m in EEAI_MEMBERS], "k": len(EEAI_MEMBERS)}
    with tempfile.TemporaryDirectory() as tmp:
        runs, site = Path(tmp) / "runs", Path(tmp) / "site"
        runs.mkdir()
        for day in (date(2026, 11, 4), date(2026, 11, 11)):
            fake = synthetic.harness_run(survey, history, day)
            rows = [row for m in EEAI_MEMBERS
                    for row in run.ask(m, survey, history, day, f"{day}T0000Z", panel=panel, harness_run=fake, synthetic=True)]
            (runs / f"{day}T0000Z.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            build.main(SimpleNamespace(runs=str(runs), out=None, json=None, site=str(site)))
        out = {"EEAI.synthetic": page.payload((site / "index.html").read_bytes(), "EEAI"),
               "EEAI.empty": build.build(survey, history, [])}
        if importlib.util.find_spec("numpy"):
            from eeai.__main__ import main
            day = ["--today", "2026-11-11", "--synthetic", "--smoke", "--out", str(runs)]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                main(["run", "--instrument", "composed", *day])
                main(["simulate", "2026-11-11T0000Z-composed", "--runs", str(runs), "--worlds", "50"])
                main(["build", "--runs", str(runs), "--site", str(site)])
            out["EEAI.composed"] = page.payload((site / "index.html").read_bytes(), "EEAI")
        return out


def airo_blobs():
    """AIRO's thirteen blobs as its tracked page carries them. CI's reproduce
    job proves that page is what `redlines build` + `assemble` write, so these
    are the builders' output without running them here."""
    from dashboard import page
    html = (REPO / "dashboards/airo/index.html").read_bytes()
    names = json.loads((REPO / "dashboards/airo/web/demo/manifest.json").read_text(encoding="utf-8"))["blobs"]
    return {name: page.payload(html, name) for name in names}


# The blobs a live run changes, for one fictional run; the other five
# (GRAPH3, GRAPH4, AXES, OBSERVATIONAL, CAUSAL) are frozen artifacts and read
# from the tracked page as they are.
AIRO_LIVE = ("TIMELINE", "GRAPH1", "GRAPH2", "DATABANK", "CONDITIONAL", "CAPABILITY", "METHOD", "RATIONALES")
AIRO_DAY = "2026-09-10"     # before the questions added on 2026-10-19 were owed


def _airo_stamp(rows, day=AIRO_DAY):
    """Tracked rows from before the two-leg ladder, re-shaped and stamped as a
    complete reading of the current instrument on `day`, as AIRO's own
    tests/test_instrument_views.py does."""
    import copy
    from redlines.instrument import CURRENT_INSTRUMENT, counting_windows
    from redlines.questions import all_questions, load_ladder
    spec, questions = load_ladder(), all_questions()
    out = []
    for row in rows:
        parts = row["question_id"].split(":")
        legs = ((("deaths",) if parts[2] == "extinction" else ("deaths", "damages"))
                if parts[0] == "ladder" and len(parts) == 3 else (None,))
        for leg in legs:
            r = copy.deepcopy(row)
            if leg:
                r["question_id"] = f"{row['question_id']}:{leg}"
            r.update(instrument_version=CURRENT_INSTRUMENT, run_date=day, run_id=f"{day}T2300Z",
                     elicited_at=f"{day}T23:59:00Z", protocol="unified-joint-combined-v5")
            q = questions[r["question_id"]]
            windows = counting_windows(q, q["horizons"], day, spec)
            if windows:
                r["counting_window"] = windows
            if r.get("elicited"):
                r["elicited"]["target_date"] = "2027-03-10"
            out.append(r)
    return out


def airo_fixtures():
    """What `redlines assemble` puts in the page after a complete run: the real
    builders over tracked rows re-stamped as the current instrument."""
    from datetime import date
    from unittest.mock import patch
    from redlines import __main__ as cli
    from redlines.logs import iter_rows
    from redlines.views import conditional, databank, graph1, graph2, method, rationales, timeline
    airo = REPO / "dashboards/airo"
    run = [json.loads(line) for line in (airo / "results/runs/2026-09-08T1717Z.jsonl").read_text(encoding="utf-8").splitlines()]
    runlog = _airo_stamp(run)
    paired = [r for r in iter_rows(airo / "results/conditional_runs_combined.jsonl")
              if r["elicited_at"][:10] == "2026-09-08" and r.get("protocol") == "unified-joint-combined-v4"]
    paired = _airo_stamp(paired)

    class Day(date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(AIRO_DAY)

    with contextlib.ExitStack() as stack:
        for view in (graph1, graph2, timeline, databank, rationales, method, conditional):
            stack.enter_context(patch.object(view, "load_runlog", side_effect=lambda *a, **k: copy_rows(runlog)))
        stack.enter_context(patch("redlines.conditional.iter_conditional", side_effect=lambda *a, **k: copy_rows(paired)))
        stack.enter_context(patch.object(method, "date", Day))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        blobs = cli._blobs_for_demo()
    # Through JSON, as the page receives them (a builder may hand back a defaultdict).
    return {f"{name}.current": json.loads(json.dumps(blobs[name])) for name in AIRO_LIVE}


def copy_rows(rows):
    import copy
    return copy.deepcopy(rows)


def fixtures():
    """Every blob a builder makes here. The tracked ones (TRACKED) are what the
    TypeScript tests read; the rest are checked against the schemas in Python only."""
    return {**survey_fixtures(), **eeai_fixtures(), **airo_fixtures()}


TRACKED = ("SURVEY.empty", "SURVEY.synthetic", "SURVEY.history", "EEAI.synthetic", *(f"{name}.current" for name in AIRO_LIVE))


def text(blob):
    return json.dumps(blob, ensure_ascii=False, separators=(",", ":")) + "\n"


if __name__ == "__main__":
    FIXTURES.mkdir(exist_ok=True)
    made = fixtures()
    for name in TRACKED:
        blob = made[name]
        (FIXTURES / f"{name}.json").write_text(text(blob), encoding="utf-8")
        print(FIXTURES / f"{name}.json")
