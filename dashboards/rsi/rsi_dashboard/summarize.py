"""Synthesize a weekly summary of key developments from RSI panel rationales.

Runs through `fri_forecaster.harness.run` (direct lab API keys via `pi`, no
OpenRouter, no consumer CLIs, no web search tools). By default uses the top
model from the run's own Rule B panel so no separate model config or key is
required.
"""
import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

from fri_forecaster import harness, keys, panel

from . import prior, substitution, workspace_mode
from .instrument import fields, parse, selected_sections

SUMMARY_FILE = "weekly_summary.json"
SUMMARY_SCHEMA = "rsi-weekly-summary-v1"
SUMMARY_SYSTEM = (
    "You are an editor for the Forecasting Research Institute's Recursive Self-Improvement "
    "(RSI) dashboard. Write a concise, accurate, neutral synthesis of the key developments "
    "and forecast drivers from this week's panel rationales. Stay strictly grounded in the "
    "supplied rationales and forecast numbers: never invent news events, dates, or claims "
    "not supported by the panel's rationales."
)


def _required_object(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def summary_tool():
    item = _required_object({
        "title": {
            "type": "string",
            "description": "Short 3-8 word heading for this development or forecast driver.",
        },
        "summary": {
            "type": "string",
            "description": "1-2 concise sentences summarizing the evidence and how it moved or confirmed panel forecasts.",
        },
        "questions": {
            "type": "array",
            "description": "Relevant RSI question IDs (e.g. Q1.1, Q3.2) affected or discussed.",
            "items": {"type": "string"},
        },
    })
    return {
        "description": "Submit the structured weekly summary of key developments from the RSI panel rationales.",
        "parameters": _required_object({
            "headline": {
                "type": "string",
                "description": "One concise sentence (under ~25 words) capturing the main takeaway from this week's update.",
            },
            "overview": {
                "type": "string",
                "description": "One short paragraph (2-4 sentences) synthesizing how this week's evidence moved or held steady the panel's RSI outlook, noting consensus and key disagreements.",
            },
            "developments": {
                "type": "array",
                "description": "3 to 5 key developments, evidence updates, or major forecast movements synthesized across the panel.",
                "items": item,
                "minItems": 1,
                "maxItems": 6,
            },
        }),
    }


def _fmt_answer(answer, names):
    if names == ("probability",):
        return f"{answer['probability']:g}%"
    return f"P50={answer['p50']:g} (P10={answer['p10']:g}, P90={answer['p90']:g})"


def _prior_answers_map(prior_payload):
    if not prior_payload:
        return {}
    return {q["id"]: q["forecast"] for q in prior_payload.get("questions", []) if "id" in q and "forecast" in q}


def build_summary_prompt(date_str, sections, ensemble_answers, member_records, *, prior_payload=None):
    """Build the grounded summarization prompt from one completed RSI run."""
    prior_date = prior_payload.get("forecast_date") if prior_payload else None
    prior_map = _prior_answers_map(prior_payload)
    lines = [
        f"RSI Weekly Forecast Run Date: {date_str}",
        f"Previous Ensemble Date: {prior_date or 'none (initial run)'}",
        "",
        "## Ensemble Forecast Levels & Moves",
    ]
    for section in sections:
        for q in section["questions"]:
            qid = q["id"]
            if qid not in ensemble_answers:
                continue
            names = fields(q)
            now_ans = ensemble_answers[qid]
            now_str = _fmt_answer(now_ans, names)
            if qid in prior_map:
                prev_ans = prior_map[qid]
                prev_str = _fmt_answer(prev_ans, names)
                key = "probability" if names == ("probability",) else "p50"
                delta = round(now_ans[key] - prev_ans[key], 2)
                sign = "+" if delta > 0 else ""
                unit = " pp" if names == ("probability",) or "in percent" in q["answer"] else ""
                lines.append(f"- {qid} ({q['label']}): {prev_str} -> {now_str} ({sign}{delta:g}{unit})")
            else:
                lines.append(f"- {qid} ({q['label']}): {now_str}")

    lines.extend(["", "## Panel Section Rationales"])
    for section in sections:
        lines.append(f"\n### Section {section['id']}. {section['title']}")
        for rec in member_records:
            label = rec.get("label") or rec["model"]
            rationale = (rec.get("rationales") or {}).get(section["id"], "").strip()
            if rationale:
                lines.append(f"\n**{label}**:\n{rationale}")

    lines.extend([
        "",
        "## Instructions",
        "Synthesize the key developments and evidence updates from the past week based strictly on the",
        "panel rationales and forecast numbers above. Highlight what drove the largest forecast updates",
        "(or why forecasts held steady despite news) and note any meaningful model disagreements.",
        "Call `submit_forecast` with a crisp headline, short overview paragraph, and 3-5 structured developments.",
    ])
    return "\n".join(lines)


def validate_summary_payload(payload, *, valid_qids=None):
    """Validate the structured summary fields returned by the LLM."""
    if not isinstance(payload, dict):
        raise ValueError("Weekly summary payload must be an object")
    headline = payload.get("headline")
    overview = payload.get("overview")
    developments = payload.get("developments")
    if not isinstance(headline, str) or not headline.strip():
        raise ValueError("Weekly summary requires a non-empty headline")
    if not isinstance(overview, str) or not overview.strip():
        raise ValueError("Weekly summary requires a non-empty overview")
    if not isinstance(developments, list) or not (1 <= len(developments) <= 6):
        raise ValueError("Weekly summary requires 1 to 6 developments")
    cleaned = []
    for idx, item in enumerate(developments):
        if not isinstance(item, dict):
            raise ValueError(f"Development {idx} must be an object")
        title = item.get("title")
        summary = item.get("summary")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"Development {idx} requires a non-empty title")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError(f"Development {idx} requires a non-empty summary")
        qids = item.get("questions", [])
        if not isinstance(qids, list) or not all(isinstance(q, str) for q in qids):
            raise ValueError(f"Development {idx} questions must be a list of strings")
        seen = []
        for qid in qids:
            q = qid.strip()
            if not q or q in seen:
                continue
            if valid_qids is not None and q not in valid_qids:
                continue
            seen.append(q)
        cleaned.append({"title": title.strip(), "summary": summary.strip(), "questions": seen})
    return {
        "headline": headline.strip(),
        "overview": overview.strip(),
        "developments": cleaned,
    }


def validate_summary_record(record, *, expected_date=None, expected_source_sha=None):
    """Validate a saved `weekly_summary.json` record and return its public view."""
    if not isinstance(record, dict):
        raise ValueError("weekly_summary.json must be a JSON object")
    if expected_date is not None and record.get("date") != expected_date:
        raise ValueError("weekly_summary.json date does not match run date")
    if expected_source_sha is not None and record.get("source_prompt_sha256") != expected_source_sha:
        raise ValueError("weekly_summary.json does not match this run's prompt hash")
    model = record.get("model")
    model_label = record.get("model_label")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("weekly_summary.json missing model")
    if not isinstance(model_label, str) or not model_label.strip():
        raise ValueError("weekly_summary.json missing model_label")
    prior_date = record.get("prior_date")
    if prior_date is not None and not isinstance(prior_date, str):
        raise ValueError("weekly_summary.json prior_date must be string or null")
    cleaned = validate_summary_payload(record)
    return {
        "date": record.get("date"),
        "prior_date": prior_date,
        "model": model.strip(),
        "model_label": model_label.strip(),
        **cleaned,
    }


def _save_json(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _require_direct_lab_model(model_id):
    prov = keys.route_provider(model_id)
    if prov == "openrouter":
        raise ValueError("OpenRouter models are disallowed; use a direct lab API model")
    if prov not in keys.LABS:
        raise ValueError(
            f"Summary model must use a direct lab API provider ({', '.join(keys.LABS)}); got {model_id!r}"
        )


def _select_summary_model(members, model_override=None):
    """The top seat's model, as it answered: a member the provider refused is
    not asked again over the same rationales."""
    if model_override:
        _require_direct_lab_model(model_override)
        return model_override, model_override
    if not members:
        raise ValueError("Run plan has no panel members to select a summarizer model")
    top = members[0]
    model = top["model"]
    _require_direct_lab_model(model)
    return model, top.get("label") or model


def summarize_run(run_dir, *, model_override=None, harness_run=None, force=False, cwd=None):
    """Generate and persist `weekly_summary.json` for a completed RSI run directory."""
    out = Path(run_dir)
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    ensemble = json.loads((out / "ensemble.json").read_text(encoding="utf-8"))
    summary_path = out / SUMMARY_FILE
    if summary_path.is_file() and not force:
        existing = json.loads(summary_path.read_text(encoding="utf-8"))
        validate_summary_record(existing, expected_date=plan["date"], expected_source_sha=plan["prompt_sha256"])
        return existing

    sections = parse(plan["survey"])
    if plan.get("excluded_questions"):
        sections = selected_sections(sections, plan["excluded_questions"])
    valid_qids = {q["id"] for s in sections for q in s["questions"]}

    member_records, members = [], []
    for seat in plan["members"]:
        rec = json.loads((out / f"{seat['key']}.json").read_text(encoding="utf-8"))
        member = substitution.seated(plan, seat, rec)
        members.append(member)
        member_records.append({
            "model": member["model"],
            "label": member.get("label") or member["model"],
            "rationales": rec["response"]["rationales"],
        })

    prior_payload = None
    prior_meta = plan.get("prior_snapshot")
    if prior_meta is not None:
        prior_path = prior.verify_frozen(out, prior_meta)
        prior_payload = json.loads(prior_path.read_text(encoding="utf-8"))
    elif plan.get("prior_history") is not None:
        _, cfg = workspace_mode.verify_frozen_history(out, plan["prior_history"])
        rounds = cfg.get("rounds") or []
        if rounds and isinstance((rounds[-1].get("ensemble") or {}).get("answers"), dict):
            latest_rnd = rounds[-1]
            prior_payload = {
                "forecast_date": latest_rnd["date"],
                "questions": [
                    {"id": qid, "forecast": ans}
                    for qid, ans in latest_rnd["ensemble"]["answers"].items()
                ],
            }

    prompt = build_summary_prompt(
        plan["date"], sections, ensemble["answers"], member_records, prior_payload=prior_payload,
    )
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    model_id, model_label = _select_summary_model(members, model_override=model_override)

    tool = summary_tool()
    runner = harness_run or harness.run
    cwd = cwd or os.path.join(tempfile.gettempdir(), "w")
    os.makedirs(cwd, exist_ok=True)
    result = runner(
        model=panel.pi_model(model_id),
        system=SUMMARY_SYSTEM,
        prompt=prompt,
        workdir=str(out / "attempts" / "weekly-summary"),
        cwd=cwd,
        cell_schema={"type": "object"},
        key_fields=[],
        allowed_keys=[],
        tool_descriptions={"submit_forecast": tool["description"]},
        tool_parameters={"submit_forecast": tool["parameters"]},
        research_tools=(),
        cells_tool=False,
        min_research=0,
        withhold_final=True,
        warn_missing_keys=False,
        max_turns=6,
        thinking=panel.reasoning_for(model_id),
        timeout=600,
        retries=2,
    )
    cleaned = validate_summary_payload(result.get("answer"), valid_qids=valid_qids)
    record = {
        "schema": SUMMARY_SCHEMA,
        "date": plan["date"],
        "prior_date": prior_payload.get("forecast_date") if prior_payload else None,
        "model": model_id,
        "model_label": model_label,
        "prompt_sha256": prompt_sha,
        "source_prompt_sha256": plan["prompt_sha256"],
        **cleaned,
        "usage": result.get("usage") or {},
    }
    _save_json(summary_path, record)
    return record


def synthetic_summary(sections):
    """Clearly labeled synthetic weekly summary for `--synthetic` local previews."""
    qids = [q["id"] for s in sections for q in s["questions"]]
    pick = lambda *wanted: [q for q in wanted if q in qids]
    return {
        "date": None,
        "prior_date": None,
        "model": "example",
        "model_label": "Example model",
        "headline": "Synthetic preview: example weekly synthesis of panel rationales.",
        "overview": (
            "This example summary demonstrates the weekly key-developments dropdown. "
            "On live runs, the top-ranked panel model synthesizes the evidence and forecast "
            "updates cited across all panel members' section rationales."
        ),
        "developments": [
            {
                "title": "AI R&D automation benchmarks",
                "summary": "Example development illustrating how new benchmark evaluations feed into AL5 share and CRUX 2 forecasts.",
                "questions": pick("Q1.1", "Q1.3"),
            },
            {
                "title": "Frontier capability progress & fast-year odds",
                "summary": "Example development showing how recent frontier model releases affect the 2027 and 2030 fast-year outlook.",
                "questions": pick("Q2.1", "Q3.1", "Q3.2"),
            },
        ],
    }


def _latest_run_dir(results_dir):
    root = Path(results_dir)
    candidates = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        if (folder / "ensemble.json").is_file() and (folder / "plan.json").is_file():
            plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
            if plan.get("survey") and plan.get("date"):
                candidates.append((plan["date"], folder.name, folder))
    if not candidates:
        raise ValueError(f"No completed single-condition runs found in {results_dir}")
    candidates.sort()
    return candidates[-1][2]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Generate weekly_summary.json for a completed RSI run.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--run", type=Path, help="completed RSI run directory containing plan.json and ensemble.json")
    target.add_argument("--results", type=Path, help="results directory; summarizes its newest completed run")
    parser.add_argument("--model", help="override direct lab API model (provider/id); defaults to top Rule B panel model")
    parser.add_argument("--force", action="store_true", help="overwrite an existing weekly_summary.json")
    args = parser.parse_args(argv)
    keys.load_keys()
    run_dir = args.run if args.run else _latest_run_dir(args.results)
    record = summarize_run(run_dir, model_override=args.model, force=args.force)
    print(f"{run_dir / SUMMARY_FILE}: {record['headline']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
