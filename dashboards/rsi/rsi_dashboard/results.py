"""Public dashboard fields from completed RSI Baseline runs."""
import hashlib
import json
from datetime import date
from statistics import median

from fri_forecaster import panel as forecaster_panel, prior_history, refusals

from . import prior, summarize, workspace_mode
from .conditions import DOMAINS, HISTORICAL_PAIRED
from .instrument import fields, original_survey, parse, selected_sections, validate


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_run(folder, source, sections):
    plan = read(folder / "plan.json")
    ensemble = read(folder / "ensemble.json")
    digest = hashlib.sha256(plan["prompt"].encode()).hexdigest()
    if plan["survey"] != source:
        if not original_survey(plan["survey"]):
            raise ValueError(f"{folder}: unrecognized frozen survey")
        sections = parse(plan["survey"])
    if (plan["condition"] != "baseline" or ensemble["condition"] != "baseline"
            or digest != plan["prompt_sha256"]
            or digest != ensemble["prompt_sha256"] or plan["date"] != ensemble["date"]):
        raise ValueError(f"{folder}: instrument or run metadata mismatch")
    execution_mode = plan.get("execution_mode", "inline")
    if execution_mode not in ("inline", "workspace"):
        raise ValueError(f"{folder}: unrecognized execution mode {execution_mode!r}")
    if ensemble.get("execution_mode", "inline") != execution_mode:
        raise ValueError(f"{folder}: inconsistent execution mode on ensemble")
    prior_snapshot = plan.get("prior_snapshot")
    prior_history_meta = plan.get("prior_history")
    if execution_mode == "workspace":
        if prior_snapshot is not None or ensemble.get("prior_snapshot") is not None:
            raise ValueError(f"{folder}: workspace run must not carry legacy prior_snapshot")
        if prior_history_meta is not None:
            if ensemble.get("prior_history") != prior_history_meta:
                raise ValueError(f"{folder}: inconsistent prior history metadata on ensemble")
            workspace_mode.verify_frozen_history(folder, prior_history_meta)
            expected_scope = prior_history_meta["scope"]
            expected_dir = prior_history_meta["dir"]
        else:
            if ensemble.get("prior_history") is not None:
                raise ValueError(f"{folder}: unexpected prior history metadata on ensemble")
            expected_scope = plan.get("history_scope", "none")
            expected_dir = prior_history.DEFAULT_HISTORY_DIR
        if plan.get("history_scope", "none") != expected_scope:
            raise ValueError(f"{folder}: plan history_scope disagrees with prior_history metadata")
        expected_prompt = workspace_mode.build_workspace_prompt(
            plan["date"], history_scope=expected_scope, history_dir=expected_dir,
        )
        if expected_prompt != plan["prompt"]:
            raise ValueError(f"{folder}: frozen workspace prompt disagrees with run metadata")
        if "excluded_questions" in plan:
            sections = selected_sections(sections, plan["excluded_questions"])
    else:
        if prior_history_meta is not None or ensemble.get("prior_history") is not None:
            raise ValueError(f"{folder}: unexpected workspace prior_history on inline run")
        if "excluded_questions" in plan:
            excluded = plan["excluded_questions"]
            expected = prior.build_prompt(plan["date"], plan["survey"], excluded, has_prior=prior_snapshot is not None)
            if expected != plan["prompt"]:
                raise ValueError(f"{folder}: eligibility differs from the frozen prompt")
            sections = selected_sections(sections, excluded)
    access = plan.get("web_access")
    domains = plan.get("blocked_domains", [])
    expected_domains = DOMAINS.get(access, [])
    if ((access is not None and access not in DOMAINS) or domains != expected_domains
            or ensemble.get("web_access") != access or ensemble.get("blocked_domains", []) != domains):
        raise ValueError(f"{folder}: inconsistent web access condition")
    if execution_mode != "workspace":
        if prior_snapshot is not None:
            if ensemble.get("prior_snapshot") != prior_snapshot:
                raise ValueError(f"{folder}: inconsistent prior forecast snapshot metadata")
            prior.verify_frozen(folder, prior_snapshot)
        elif ensemble.get("prior_snapshot") is not None:
            raise ValueError(f"{folder}: unexpected prior forecast snapshot on ensemble")
        if (prior.PRIOR_SENTENCE in plan["prompt"]) != (prior_snapshot is not None):
            raise ValueError(f"{folder}: frozen prompt disagrees with prior forecast snapshot")
    date.fromisoformat(plan["date"])
    panel_meta, dropped = plan.get("panel"), ensemble.get("dropped")
    if dropped:
        # The ensemble names who left the panel and why; the rest is recomputed from the frozen plan.
        extra = {"details": dropped["details"]} if "details" in dropped else {}
        panel_meta = refusals.drop(panel_meta, dropped["label"], refusals=dropped["refusals"],
                                   category=dropped["category"], **extra)
        if panel_meta["dropped"] != dropped:
            raise ValueError(f"{folder}: the dropped panel member disagrees with the frozen plan")
    members = refusals.remaining(panel_meta, plan["members"])
    ids = [m["model"] for m in members]
    if not ids or len(set(ids)) != len(ids) or ids != ensemble["models"]:
        raise ValueError(f"{folder}: inconsistent panel")
    models = []
    prior_sha = prior_snapshot["sha256"] if prior_snapshot is not None else None
    prior_history_sha = prior_history_meta["sha256"] if prior_history_meta is not None else None
    for member in members:
        record = read(folder / (member["key"] + ".json"))
        if record["model"] != member["model"] or record["prompt_sha256"] != digest:
            raise ValueError(f"{folder}: mismatched model receipt")
        if record.get("web_access") != access or record.get("blocked_domains", []) != domains:
            raise ValueError(f"{folder}: mismatched model web access condition")
        if record.get("execution_mode", "inline") != execution_mode:
            raise ValueError(f"{folder}: mismatched model execution mode")
        if record.get("prior_snapshot_sha256") != prior_sha:
            raise ValueError(f"{folder}: mismatched model prior forecast snapshot")
        if record.get("prior_history_sha256") != prior_history_sha:
            raise ValueError(f"{folder}: mismatched model prior history snapshot")
        response = record["response"]
        validate(sections, response)
        models.append({"id": member["model"], "label": member.get("label", member["model"]),
                       "answers": response["answers"], "rationales": response["rationales"]})
    aggregation = ensemble.get("aggregation") or plan.get("aggregation") or "median"
    if aggregation == "eci_weighted_mean":
        weights = forecaster_panel.member_weights(members, plan.get("panel"))
        answers = {q["id"]: {f: round(forecaster_panel.weighted_mean(
            [m["answers"][q["id"]][f] for m in models], weights=weights), 4) for f in fields(q)}
            for s in sections for q in s["questions"]}
    else:
        answers = {q["id"]: {f: median(m["answers"][q["id"]][f] for m in models) for f in fields(q)}
                   for s in sections for q in s["questions"]}
    if answers != ensemble["answers"]:
        raise ValueError(f"{folder}: ensemble disagrees with model receipts")
    run_record = {"id": folder.parent.name if plan.get("conditions") else folder.name,
                  "web_access": access or "legacy", "date": plan["date"], "answers": answers, "models": models}
    if dropped:
        warnings = refusals.warnings([panel_meta])
        if warnings:
            run_record["refusal_warnings"] = warnings
    summary_path = folder / summarize.SUMMARY_FILE
    if summary_path.is_file():
        run_record["weekly_summary"] = summarize.validate_summary_record(
            read(summary_path), expected_date=plan["date"], expected_source_sha=digest,
        )
    return run_record


# The original delivery used per-question rationales and five prompts per model.
OCTOBER_DELIVERY = "2026-10-29-airo-forecasts.json"
OCTOBER_SHA256 = "a39f338a44cddc62d698fde78ec62210ab53e454c3805d907769ea8973ba74b8"


def load_october_delivery(path, sections):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != OCTOBER_SHA256:
        raise ValueError("October 29 forecast delivery checksum mismatch")
    delivery = json.loads(data)
    labels = {"anthropic/claude-opus-5-5": "Opus 5.5", "openai/responses/gpt-6-astra": "GPT-6 Astra",
              "anthropic/claude-sonnet-5-5": "Sonnet 5.5", "anthropic/claude-fable-5-1": "Fable 5.1"}
    models = []
    answers = {}
    for model, forecasts in delivery["models"].items():
        model_answers, reasons = {}, {}
        for section in sections:
            for q in section["questions"]:
                if q["id"] == "Q3.5":  # Introduced after the October delivery.
                    continue
                key = q["id"].lower().replace(".", "_")
                model_answers[q["id"]] = {f: forecasts[key][f] for f in fields(q)}
                reasons[q["id"]] = forecasts[key]["rationales"]
                answers[q["id"]] = delivery["ensemble"][key]
        models.append({"id": model, "label": labels[model], "answers": model_answers,
                       "question_rationales": reasons})
    return {"id": "2026-10-29-airo", "date": "2026-10-29", "web_access": "full-web",
            "method": "AIRO five-prompt average per model, then median across models",
            "models": models, "answers": answers}


def load_runs(root, source, sections, publication=False):
    """Read single-condition runs and paired batches from the runner's output."""
    delivery = root / OCTOBER_DELIVERY
    runs = [load_october_delivery(delivery, sections)] if delivery.exists() else []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        plan_path = folder / "plan.json"
        if not plan_path.is_file():
            if publication:
                raise ValueError(f"{folder}: missing frozen run plan")
            continue
        plan = read(plan_path)
        conditions = plan.get("conditions")
        if conditions and list(conditions) != list(HISTORICAL_PAIRED):
            raise ValueError(f"{folder}: unexpected paired conditions")
        for access in conditions or [None]:
            part = folder / access if access else folder
            if not (part / "ensemble.json").exists():
                if publication:
                    raise ValueError(f"{part}: incomplete run in publication data")
                continue
            if access:
                subplan = read(part / "plan.json")
                expected = dict(plan, web_access=access, blocked_domains=DOMAINS[access])
                if subplan != expected:
                    raise ValueError(f"{part}: condition differs from frozen paired plan")
            runs.append(load_run(part, source, sections))
    return sorted(runs, key=lambda r: (r["date"], r["id"]))
