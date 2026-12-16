"""Freeze the previous completed RSI ensemble for sees-last-forecast runs."""
import hashlib
import json
from pathlib import Path
from statistics import median

from fri_forecaster import prior_forecast, prior_history

from .instrument import fields, selected_sections, survey_prompt

PRIOR_FILE = "prior-ensemble.json"
PRIOR_SCHEMA = "rsi-prior-ensemble-v1"
PRIOR_SENTENCE = f"The previous ensemble forecast is available at {prior_forecast.URL}."
REVISION_SENTENCE = (
    "For the judgments you reconsidered most, say which evidence mattered and why "
    "you moved away from the supplied forecast or kept it."
)
FIELDS = ("probability", "p10", "p50", "p90")


def build_prompt(day, survey, excluded=(), *, has_prior=False):
    """Build the dated RSI survey prompt; shared by runner and result verifier."""
    parts = [f"Today is {day}.", survey_prompt(survey, excluded)]
    if has_prior:
        parts.extend([PRIOR_SENTENCE, REVISION_SENTENCE])
    parts.append("Submit your answers using submit_forecast.")
    return "\n\n".join(parts)


def _save_bytes(path, raw):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)


def latest_ensemble(results_dir, survey, sections, *, exclude_run_id=None):
    """Return the latest completed RSI ensemble from `results_dir`, or None.

    When the newest completed run has multiple historical condition arms (e.g.
    a paired full-web + fri-blocked run), merges them field-by-field with the
    median so the prior matches the published headline ensemble.
    """
    from .results import load_runs

    root = Path(results_dir)
    if not root.is_dir():
        return None
    runs = [r for r in load_runs(root, survey, sections) if r["id"] != exclude_run_id]
    if not runs:
        return None
    batches = {}
    order = []
    for run in runs:
        key = (run["date"], run["id"])
        if key not in batches:
            batches[key] = []
            order.append(key)
        batches[key].append(run)
    latest_date, latest_id = order[-1]
    arms = batches[(latest_date, latest_id)]
    if len(arms) == 1:
        answers = arms[0]["answers"]
        aggregation = "Latest completed RSI ensemble"
    else:
        answers = {}
        qids = dict.fromkeys(qid for arm in arms for qid in arm["answers"])
        for qid in qids:
            merged = {}
            for field in FIELDS:
                vals = [arm["answers"][qid][field] for arm in arms
                        if qid in arm["answers"] and isinstance(arm["answers"][qid].get(field), (int, float))]
                if vals:
                    merged[field] = round(median(vals), 4)
            if merged:
                answers[qid] = merged
        aggregation = "Median across paired condition ensembles"
    return {
        "date": latest_date,
        "id": latest_id,
        "conditions": [arm["web_access"] for arm in arms],
        "aggregation": aggregation,
        "answers": answers,
    }


def freeze(results_dir, out_dir, survey, sections, *, excluded=(), exclude_run_id=None, prior_data=None):
    """Freeze the latest completed RSI ensemble into `out_dir / PRIOR_FILE`.

    Returns public metadata (no absolute paths), or None when `results_dir` has
    no prior completed run.
    """
    prior = prior_data if prior_data is not None else latest_ensemble(
        results_dir, survey, sections, exclude_run_id=exclude_run_id,
    )
    if prior is None:
        return None
    open_sections = selected_sections(sections, excluded)
    questions = []
    for section in open_sections:
        for q in section["questions"]:
            qid = q["id"]
            if qid not in prior["answers"]:
                continue
            names = fields(q)
            forecast = {f: prior["answers"][qid][f] for f in names if f in prior["answers"][qid]}
            if len(forecast) != len(names):
                raise ValueError(f"Prior ensemble is incomplete for {qid}")
            questions.append({
                "id": qid,
                "label": q["label"],
                "question": q["prompt"],
                "answer_format": q["answer"],
                "forecast": forecast,
            })
    if not questions:
        raise ValueError("Prior ensemble has no open questions in common with the current survey")
    payload = {
        "schema": PRIOR_SCHEMA,
        "forecast_date": prior["date"],
        "source_run": prior["id"],
        "source_conditions": prior["conditions"],
        "aggregation": prior["aggregation"],
        "questions": questions,
    }
    raw = (json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    target = Path(out_dir) / PRIOR_FILE
    _save_bytes(target, raw)
    return {
        "file": PRIOR_FILE,
        "sha256": sha,
        "forecast_date": prior["date"],
        "source_run": prior["id"],
        "source_conditions": prior["conditions"],
        "questions": len(questions),
    }


def verify_frozen(run_dir, prior_snapshot):
    """Verify the pinned prior snapshot inside `run_dir` and return its resolved Path."""
    if not isinstance(prior_snapshot, dict):
        raise ValueError("prior_snapshot must be an object")
    filename = prior_snapshot.get("file")
    expected_sha = prior_snapshot.get("sha256")
    if (not isinstance(filename, str) or not filename or Path(filename).name != filename
            or not isinstance(expected_sha, str) or len(expected_sha) != 64):
        raise ValueError("Invalid prior_snapshot metadata")
    path = Path(run_dir) / filename
    if not path.is_file():
        raise ValueError(f"Missing frozen prior ensemble snapshot: {filename}")
    actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(f"Frozen prior ensemble snapshot hash mismatch: {filename}")
    return path.resolve()


def _filter_answers(answers, open_qids):
    if open_qids is None:
        return dict(answers)
    return {qid: val for qid, val in answers.items() if qid in open_qids}


def _normalize_question_rationale(val):
    """Normalize legacy per-question rationales (plain string, list, or Oct-29 per-variant dict)."""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        return [str(item) for item in val if isinstance(item, str) and item.strip()]
    if isinstance(val, dict):
        parts = [f"[{variant}] {text.strip()}" for variant, text in val.items() if isinstance(text, str) and text.strip()]
        return "\n\n".join(parts)
    return str(val)


def load_workspace_history(
    results_dir,
    survey,
    sections,
    *,
    excluded=(),
    exclude_run_id=None,
    max_rounds=None,
):
    """Convert completed RSI runs in `results_dir` into canonical `fri_forecaster.prior_history` rounds.

    Preserves ensemble aggregates, per-model answers, full section/question rationales,
    and weekly summaries without modifying the legacy `file:///forecasts/prior-ensemble.json` flow.
    """
    from .results import load_runs

    root = Path(results_dir)
    if not root.is_dir():
        return []
    runs = [r for r in load_runs(root, survey, sections) if r["id"] != exclude_run_id]
    if not runs:
        return []

    open_sections = selected_sections(sections, excluded)
    open_qids = {q["id"] for s in open_sections for q in s["questions"]} if excluded else None
    question_meta = [
        {
            "id": q["id"],
            "label": q["label"],
            "question": q["prompt"],
            "answer_format": q["answer"],
        }
        for s in open_sections
        for q in s["questions"]
    ]

    counts = {}
    for run in runs:
        key = (run["date"], run["id"])
        counts[key] = counts.get(key, 0) + 1

    rounds = []
    for run in runs:
        key = (run["date"], run["id"])
        run_id = f"{run['id']}__{run['web_access']}" if counts[key] > 1 else run["id"]
        ens_answers = _filter_answers(run["answers"], open_qids)
        if not ens_answers:
            continue
        ens_payload = {"answers": ens_answers}
        if run.get("weekly_summary") is not None:
            ens_payload["summary"] = run["weekly_summary"]

        model_records = []
        for m in run.get("models") or ():
            m_answers = _filter_answers(m.get("answers") or {}, open_qids)
            if "rationales" in m and m["rationales"]:
                rats = dict(m["rationales"])
            elif "question_rationales" in m and m["question_rationales"]:
                rats = {}
                for qid, val in m["question_rationales"].items():
                    if open_qids is not None and qid not in open_qids:
                        continue
                    norm = _normalize_question_rationale(val)
                    if norm:
                        rats[qid] = norm
            else:
                rats = None
            model_records.append(
                prior_history.make_model_record(
                    model=m["id"],
                    label=m.get("label"),
                    answers=m_answers,
                    rationales=rats,
                )
            )

        rounds.append(
            prior_history.make_round(
                run_id=run_id,
                date=run["date"],
                instrument="rsi",
                aggregation=run.get("method"),
                conditions=[run["web_access"]] if run.get("web_access") else None,
                questions=question_meta,
                ensemble=ens_payload,
                models=model_records,
            )
        )

    if max_rounds is not None and len(rounds) > max_rounds:
        rounds = rounds[-max_rounds:]
    return rounds


def workspace_history_config(
    results_dir,
    survey,
    sections,
    *,
    scope="ensemble",
    excluded=(),
    exclude_run_id=None,
    max_rounds=None,
    history_dir=prior_history.DEFAULT_HISTORY_DIR,
    append_prompt=True,
):
    """Build a ready-to-pass `prior_history` config dict for `fri_forecaster.workspace.run`."""
    rounds = (
        []
        if scope == "none"
        else load_workspace_history(
            results_dir,
            survey,
            sections,
            excluded=excluded,
            exclude_run_id=exclude_run_id,
            max_rounds=max_rounds,
        )
    )
    return prior_history.make_config(
        rounds,
        scope=scope,
        history_dir=history_dir,
        max_rounds=max_rounds,
        append_prompt=append_prompt,
    )
