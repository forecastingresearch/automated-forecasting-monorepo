"""Made-up answers in the harness's shape, so the page and the tests need no calls.

Not forecasts: each value is the series' last point plus a fixed step per
scenario and a little noise seeded by the model and the date. Rows made this
way are stamped `synthetic` (run.py) and the page says so across the top.
"""
import hashlib
import random
import statistics

from ..human import human
from . import questions as S

NOTE = "Synthetic placeholder, not a model's forecast."
STEP = {S.UNCONDITIONAL: 0.25, "slow": -0.4, "moderate": 0.15, "rapid": 1.1}


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def answer(survey, history, today, model):
    rng = random.Random(int(hashlib.sha256(f"{model}|{today}".encode()).hexdigest()[:12], 16))
    cells = {}
    surveyed = {s["id"]: s for s in human.questions()}
    for q in survey["questions"]:
        # A series FRI added has no points until `eeai refresh` reads it; the
        # survey question's own series is a close enough level for made-up answers.
        series = [v for _, v in history.get(q["history"])
                  or history.get(surveyed.get(q.get("survey_question"), {}).get("history"), [])]
        last = series[-1]
        spread = statistics.pstdev(series[-15:]) if len(series) > 3 else abs(last) * 0.4
        spread = spread or abs(last) * 0.1 or 1.0
        lo, hi = q["bounds"]
        forecasts = {}
        for h in q["horizons"]:
            n = min((int(h["id"]) - 2025) / 5, 2)       # further out, further from the last point
            for s in S.scenario_ids(survey):
                mid = _clamp(last + spread * n * (STEP[s] + rng.uniform(-0.15, 0.15)), lo, hi)
                vals = {"p50": round(mid, 3)}
                if "p10" in S.percentiles(q, s):
                    vals["p10"] = round(_clamp(mid - 1.2 * spread * n, lo, hi), 3)
                    vals["p90"] = round(_clamp(mid + 1.4 * spread * n, lo, hi), 3)
                forecasts.setdefault(h["id"], {})[s] = vals
        cells[q["id"]] = {"question_id": q["id"], "forecasts": forecasts, "rationale": NOTE}
    slow = round(25 + rng.uniform(-6, 6), 1)
    rapid = round(22 + rng.uniform(-6, 6), 1)
    final = {"scenario_probabilities": {"slow": slow, "moderate": round(100 - slow - rapid, 1), "rapid": rapid},
             "indicator_importance": {"research": 30, "problem_solving": 30, "creativity": 5, "agency": 20, "robotics": 15},
             "household_robot": round(rng.uniform(4, 15), 1), "reliability": round(rng.uniform(35, 65), 1),
             "rationale": NOTE, "key_sources": []}
    return cells, final


def harness_run(survey, history, today):
    """A stand-in for fri_forecaster.harness.run that makes no call."""
    def run(*, model, workdir, **_):
        cells, final = answer(survey, history, today, model)
        return {"rc": 0, "seconds": 0.0, "evidence": [], "cells": cells, "answer": final,
                "usage": {"turns": 0, "cost_usd": 0.0, "harness": "synthetic"},
                "delivery": {"cells_calls": 1, "cells_in_pieces": len(cells), "cells_in_final": 0},
                "forced": False, "debrief": None, "trace": None, "workdir": workdir}
    return run


def forecast_payload(survey, history, today, model, *, survey_spec=None):
    """Build a synthetic `forecast.json` payload matching EEAI workspace validation."""
    cells, final = answer(survey, history, today, model)
    if survey_spec is not None:
        want_part1 = [p["id"] for p in (survey_spec.get("part1") or [])]
        want_questions = {q["id"]: list(q.get("horizons") or []) for q in (survey_spec.get("questions") or [])}
    else:
        want_part1 = [p["id"] for p in survey["part1"]]
        want_questions = {q["id"]: [h["id"] for h in S.horizons(q, today)] for q in survey["questions"]}

    part1 = {pid: final[pid] for pid in want_part1 if pid in final}
    questions = {}
    for qid, horizons in want_questions.items():
        cell = cells.get(qid) or {}
        raw_forecasts = cell.get("forecasts") or {}
        questions[qid] = {
            "forecasts": {h: raw_forecasts[h] for h in horizons if h in raw_forecasts},
            "rationale": cell.get("rationale") or NOTE,
        }
    return {"part1": part1, "questions": questions}


def workspace_harness_run(survey, history, today):
    """A stand-in for fri_forecaster.harness.run in workspace mode that writes `forecast.json`."""
    import json
    from pathlib import Path
    from fri_forecaster import workspace as ws_mod

    def run(*, model, workdir, extra_tools=None, **_):
        tools_by_name = {t["name"]: t for t in (extra_tools or ())}
        write_tool = tools_by_name.get("write")
        if not write_tool:
            raise RuntimeError("workspace_harness_run expected workspace 'write' tool in extra_tools")
        ws_dir = write_tool["handler"]["kwargs"]["workspace_dir"]
        readonly = write_tool["handler"]["kwargs"].get("readonly", ())
        survey_spec_path = Path(ws_dir) / "survey.json"
        survey_spec = json.loads(survey_spec_path.read_text(encoding="utf-8")) if survey_spec_path.is_file() else None
        payload = forecast_payload(survey, history, today, model, survey_spec=survey_spec)
        ws_mod.tool_write(
            {"path": "forecast.json", "content": json.dumps(payload, indent=2, ensure_ascii=False) + "\n"},
            workspace_dir=ws_dir,
            readonly=readonly,
        )
        return {"rc": 0, "seconds": 0.0, "evidence": [], "cells": {},
                "answer": {"rationale": NOTE, "key_sources": []},
                "usage": {"turns": 0, "cost_usd": 0.0, "harness": "synthetic-workspace"},
                "delivery": {"mode": "workspace", "forecast_file": "forecast.json"},
                "forced": False, "debrief": None, "trace": None, "workdir": workdir}
    return run
