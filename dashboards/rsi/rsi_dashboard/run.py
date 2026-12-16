"""One shared Baseline call per RSI panel member."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys

from dashboard import resolutions
from fri_forecaster import alert, baseline, eci, keys, panel, prior_forecast, prior_history, workspace

from fri_forecaster.tool_cli import SEARCH_ENV, SEARCH_KEYS, search_name
from fri_forecaster.tools import BLOCK_ENV, BLOCK_DOMAINS_ENV

from . import prior, summarize, workspace_mode
from .conditions import DEFAULT_CONDITION, DOMAINS, HISTORICAL_PAIRED
from .instrument import SOURCE, fields, parse, selected_sections, validate

PROJECT = Path(__file__).resolve().parents[1]


def required_object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def submission_tool(sections):
    answers = {}
    for section in sections:
        for question in section["questions"]:
            answers[question["id"]] = required_object({name: {"type": "number"} for name in fields(question)})
    rationales = {section["id"]: {"type": "string", "description": section["title"]} for section in sections}
    return {"description": "Submit the survey answers and one rationale per section.",
            "parameters": required_object({"answers": required_object(answers),
                                           "rationales": required_object(rationales)})}


def save(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def execute(out, plan, harness_run=None, *, sandbox_backend="bwrap"):
    access = plan.get("web_access", "full-web")
    domains = DOMAINS[access]
    if plan.get("blocked_domains", []) != domains:
        raise ValueError("Frozen web access settings differ from this condition")
    search = plan.get("search", "tavily")
    execution_mode = plan.get("execution_mode", "inline")
    env = {
        SEARCH_ENV: search,
        BLOCK_ENV: "",
        BLOCK_DOMAINS_ENV: " ".join(domains),
        prior_forecast.PATH_ENV: "",
        prior_forecast.HASH_ENV: "",
    }
    prior_snapshot = plan.get("prior_snapshot")
    prior_history_meta = plan.get("prior_history")
    prior_sha = None
    prior_history_cfg = None
    prior_history_sha = None
    history_scope = plan.get("history_scope", "none")
    history_dir = prior_history.DEFAULT_HISTORY_DIR

    if execution_mode == "workspace":
        if prior_snapshot is not None:
            raise ValueError("Workspace RSI runs use prior_history, not legacy prior_snapshot")
        if prior_history_meta is not None:
            _, prior_history_cfg = workspace_mode.verify_frozen_history(out, prior_history_meta)
            prior_history_sha = prior_history_meta["sha256"]
            history_scope = prior_history_meta["scope"]
            history_dir = prior_history_meta["dir"]
    elif prior_snapshot is not None:
        prior_path = prior.verify_frozen(out, prior_snapshot)
        prior_sha = prior_snapshot["sha256"]
        env[prior_forecast.PATH_ENV] = str(prior_path)
        env[prior_forecast.HASH_ENV] = prior_sha

    all_sections = parse(plan["survey"])
    excluded = plan.get("excluded_questions", [])
    sections = selected_sections(all_sections, excluded)
    tool = workspace_mode.workspace_submission_tool() if execution_mode == "workspace" else submission_tool(sections)
    base_ws_files = (
        workspace_mode.build_workspace_files(
            plan["date"],
            plan["survey"],
            all_sections,
            excluded=excluded,
            history_scope=history_scope,
            history_dir=history_dir,
        )
        if execution_mode == "workspace"
        else None
    )
    ws_ro_paths = (
        workspace_mode.workspace_readonly(history_scope=history_scope, history_dir=history_dir)
        if execution_mode == "workspace"
        else ()
    )

    def one(member):
        key = member["key"]
        receipt = out / f"{key}.json"
        if receipt.exists():
            record = json.loads(receipt.read_text(encoding="utf-8"))
            if record["model"] != member["model"] or record["prompt_sha256"] != plan["prompt_sha256"]:
                raise ValueError(f"{receipt} does not match this run")
            if record.get("web_access") != plan.get("web_access") or record.get("blocked_domains", []) != domains:
                raise ValueError(f"{receipt} belongs to a different web access condition")
            if record.get("search", "tavily") != search:
                raise ValueError(f"{receipt} belongs to a different search backend")
            if record.get("execution_mode", "inline") != execution_mode:
                raise ValueError(f"{receipt} belongs to a different execution mode")
            if record.get("prior_snapshot_sha256") != prior_sha:
                raise ValueError(f"{receipt} belongs to a different prior forecast snapshot")
            if record.get("prior_history_sha256") != prior_history_sha:
                raise ValueError(f"{receipt} belongs to a different prior history snapshot")
            validate(sections, record["response"])
            return record
        settled = resolutions.resolved_targets()
        if any(resolutions.Target(q["id"], "", 1) in settled for s in sections for q in s["questions"]):
            raise ValueError("A target in the frozen RSI plan has resolved. Start a fresh run for the remaining questions.")

        if execution_mode == "workspace":
            ws_dir = (out / "workspaces" / key).resolve()
            ws_dir.parent.mkdir(parents=True, exist_ok=True)
            submit_validator = workspace_mode.build_submit_validator(
                ws_dir,
                readonly=ws_ro_paths,
                sandbox_backend=sandbox_backend,
            )
            result = workspace.run(
                member["model"],
                plan["prompt"],
                workdir=str(out / "attempts" / key),
                workspace_dir=str(ws_dir),
                files=base_ws_files,
                readonly=workspace_mode.BASE_READONLY,
                preserve_existing=True,
                prior_history=prior_history_cfg,
                history_model=member,
                submit_forecast=tool,
                submit_validator=submit_validator,
                sandbox_backend=sandbox_backend,
                env=env,
                harness_run=harness_run,
            )
            try:
                response = workspace_mode.load_workspace_forecast(ws_dir, sections)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{key}: invalid workspace forecast ({exc}); trace: {result.get('trace')}") from exc
            record = {
                "execution_mode": "workspace",
                "search": search,
                "web_access": plan.get("web_access"),
                "blocked_domains": domains,
                "model": member["model"],
                "prompt_sha256": plan["prompt_sha256"],
                "response": response,
                "submit_summary": result.get("answer") or {},
                "usage": result.get("usage") or {},
                "evidence": result.get("evidence") or [],
            }
            if prior_history_sha is not None:
                record["prior_history_sha256"] = prior_history_sha
            if result.get("prior_history") is not None:
                record["prior_history"] = result["prior_history"]
        else:
            result = baseline.run(member["model"], plan["prompt"], workdir=str(out / "attempts" / key),
                                  cell_schema={"type": "object"}, key_fields=[], allowed_keys=[],
                                  submit_forecast=tool, env=env, harness_run=harness_run)
            response = result["answer"]
            try:
                validate(sections, response)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{key}: invalid submission ({exc}); trace: {result.get('trace')}") from exc
            record = {"search": search, "web_access": plan.get("web_access"), "blocked_domains": domains, "model": member["model"], "prompt_sha256": plan["prompt_sha256"],
                      "response": response, "usage": result["usage"], "evidence": result["evidence"]}
            if prior_sha is not None:
                record["prior_snapshot_sha256"] = prior_sha
        save(receipt, record)
        print(f"{key}: validated", flush=True)
        return record

    with ThreadPoolExecutor(max_workers=len(plan["members"])) as pool:
        records = list(pool.map(one, plan["members"]))
    aggregation = plan.get("aggregation") or ("eci_weighted_mean" if (plan.get("panel") or {}).get("rule") == panel.RULE_LAB else "median")
    weights = panel.member_weights(plan["members"], plan.get("panel")) if aggregation == "eci_weighted_mean" else None
    ensemble = {}
    for section in sections:
        for q in section["questions"]:
            qid = q["id"]
            if aggregation == "eci_weighted_mean":
                ensemble[qid] = {field: round(panel.weighted_mean([r["response"]["answers"][qid][field] for r in records],
                                                                  weights=weights), 4)
                                 for field in fields(q)}
            else:
                ensemble[qid] = {field: median(r["response"]["answers"][qid][field] for r in records)
                                 for field in fields(q)}
    record = {"condition": "baseline", "search": search, "web_access": plan.get("web_access"),
              "blocked_domains": domains, "date": plan["date"], "prompt_sha256": plan["prompt_sha256"],
              "models": [r["model"] for r in records], "answers": ensemble}
    if execution_mode == "workspace":
        record["execution_mode"] = "workspace"
        record["history_scope"] = history_scope
    if prior_snapshot is not None:
        record["prior_snapshot"] = prior_snapshot
    if prior_history_meta is not None:
        record["prior_history"] = prior_history_meta
    if aggregation == "eci_weighted_mean":
        half_life = ((plan.get("panel") or {}).get("weighting") or {}).get("half_life", panel.ECI_WEIGHT_HALF_LIFE)
        record.update(aggregation=aggregation, half_life=half_life,
                      weights={m["model"]: round(w, 6) for m, w in zip(plan["members"], weights)})
    save(out / "ensemble.json", record)


def _prior_results_dir(args):
    if args.prior_results is not None:
        return args.prior_results
    env_dir = os.environ.get("RSI_RESULTS", "").strip()
    return Path(env_dir) if env_dir else args.out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instrument", type=Path, default=SOURCE)
    parser.add_argument("--eci-dir", type=Path, default=eci.default_dir())
    parser.add_argument("--out", type=Path, default=PROJECT / "results", help="directory for new runs")
    parser.add_argument("--prior-results", type=Path, help="directory of completed runs to freeze as prior ensemble (default: $RSI_RESULTS or --out)")
    parser.add_argument("--allow-no-prior", action="store_true", help="allow sees-last-forecast to bootstrap when no prior completed run exists")
    parser.add_argument("--no-summary", action="store_true", help="skip generating weekly_summary.json after the ensemble completes")
    parser.add_argument("--summary-model", help="override direct lab API model for weekly_summary.json")
    parser.add_argument("--resume", type=Path, help="complete a previously started run from its frozen plan")
    parser.add_argument("--condition", choices=[*DOMAINS, "both"], help=f"default {DEFAULT_CONDITION}; both pairs historical full-web and fri-blocked")
    parser.add_argument("--workspace", action="store_true", help="run in Forecast-in-Environment workspace mode (read-only survey + forecast.json + validate.py + optional prior_history/)")
    parser.add_argument("--inline", action="store_true", help="explicitly run in legacy inline prompt mode (overrides scheduled workspace default)")
    parser.add_argument("--history-scope", choices=["ensemble", "self", "none"], default=None, help="prior history scope in --workspace mode (default: ensemble for sees-last-forecast, none otherwise)")
    parser.add_argument("--max-history-rounds", type=int, default=None, help="optional max prior rounds exposed in --workspace mode (default: all rounds within 6 MiB seed budget)")
    args = parser.parse_args()
    if args.workspace and args.inline:
        parser.error("--workspace and --inline are mutually exclusive")
    if args.resume and (args.condition or args.workspace or args.inline or args.history_scope is not None or args.max_history_rounds is not None):
        parser.error("a resumed run uses its frozen conditions and execution mode")
    scheduled_forecast = bool(os.environ.get("DASHBOARD_SCHEDULED_FORECAST", "").strip())
    use_workspace = args.workspace or (not args.inline and scheduled_forecast)
    if not use_workspace and (args.history_scope is not None or args.max_history_rounds is not None):
        parser.error("--history-scope and --max-history-rounds require --workspace")
    if args.max_history_rounds is not None and args.max_history_rounds < 1:
        parser.error("--max-history-rounds must be >= 1")
    if any(os.environ.get(key, "").strip() for key in (BLOCK_ENV, BLOCK_DOMAINS_ENV)):
        parser.error("RSI sets its URL filters per condition; clear ambient forecast URL filters")
    now = datetime.now(timezone.utc)
    out = (args.resume or args.out / now.strftime("%Y%m%dT%H%M%S.%fZ")).resolve()
    prior_dir = _prior_results_dir(args)
    selected_conditions = None
    existing_prior = None
    existing_ws_rounds = None
    requested_history_scope = None
    if not args.resume:
        survey = args.instrument.read_text(encoding="utf-8")
        sections = parse(survey)
        settled = resolutions.resolved_targets()
        excluded = [q["id"] for s in sections for q in s["questions"]
                    if resolutions.Target(q["id"], "", 1) in settled]
        if not selected_sections(sections, excluded):
            return resolutions.no_open_targets()
        selected_conditions = list(HISTORICAL_PAIRED) if args.condition == "both" else [args.condition or DEFAULT_CONDITION]
        if use_workspace:
            requested_history_scope = (
                args.history_scope
                if args.history_scope is not None
                else ("ensemble" if selected_conditions == ["sees-last-forecast"] else "none")
            )
            if len(selected_conditions) > 1 and requested_history_scope != "none":
                parser.error("paired --condition both runs must use --history-scope none")
            if requested_history_scope != "none":
                existing_ws_rounds = prior.load_workspace_history(
                    prior_dir, survey, sections, excluded=excluded, exclude_run_id=out.name,
                )
                if not existing_ws_rounds and not args.allow_no_prior:
                    raise ValueError(
                        f"workspace history_scope={requested_history_scope!r} requires a prior completed run in {prior_dir} "
                        "(pass --allow-no-prior to bootstrap without one)"
                    )
        elif selected_conditions == ["sees-last-forecast"]:
            existing_prior = prior.latest_ensemble(prior_dir, survey, sections, exclude_run_id=out.name)
            if existing_prior is None and not args.allow_no_prior:
                raise ValueError(
                    f"sees-last-forecast requires a prior completed run in {prior_dir} "
                    "(pass --allow-no-prior to bootstrap without one)"
                )
        out.mkdir(parents=True)
    with (out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.resume:
            plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
            if plan.get("conditions") and plan.get("web_access"):
                parser.error(f"resume a paired run from {out.parent}")
        else:
            members, provenance = panel.panel(snapshot_dir=args.eci_dir, require_today=True,
                                              require_keys=True, alert_deployment="rsi")
            today = now.date().isoformat()
            prior_snapshot = None
            prior_history_meta = None
            if use_workspace:
                effective_scope = requested_history_scope
                if effective_scope != "none":
                    base_ws_files = workspace_mode.build_workspace_files(
                        today, survey, sections, excluded=excluded, history_scope=effective_scope,
                    )
                    prior_history_meta, _ = workspace_mode.freeze_prior_history(
                        prior_dir,
                        out,
                        survey,
                        sections,
                        scope=effective_scope,
                        excluded=excluded,
                        exclude_run_id=out.name,
                        max_rounds=args.max_history_rounds,
                        base_files=base_ws_files,
                        rounds_data=existing_ws_rounds,
                    )
                    if prior_history_meta is None:
                        if not args.allow_no_prior:
                            raise ValueError(
                                f"workspace history_scope={effective_scope!r} requires a prior completed run in {prior_dir} "
                                "(pass --allow-no-prior to bootstrap without one)"
                            )
                        effective_scope = "none"
                prompt = workspace_mode.build_workspace_prompt(today, history_scope=effective_scope)
                plan = {
                    "condition": "baseline",
                    "execution_mode": "workspace",
                    "history_scope": effective_scope,
                    "search": search_name(),
                    "date": today,
                    "survey": survey,
                    "prompt": prompt,
                    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                    "system_prompt": baseline.SYSTEM,
                    "aggregation": "eci_weighted_mean",
                    "members": members,
                    "panel": provenance,
                }
                if prior_history_meta is not None:
                    plan["prior_history"] = prior_history_meta
            else:
                if selected_conditions == ["sees-last-forecast"]:
                    prior_snapshot = prior.freeze(
                        prior_dir, out, survey, sections, excluded=excluded,
                        exclude_run_id=out.name, prior_data=existing_prior,
                    )
                    if prior_snapshot is None and not args.allow_no_prior:
                        raise ValueError(
                            f"sees-last-forecast requires a prior completed run in {prior_dir} "
                            "(pass --allow-no-prior to bootstrap without one)"
                        )
                prompt = prior.build_prompt(today, survey, excluded, has_prior=prior_snapshot is not None)
                plan = {"condition": "baseline", "search": search_name(), "date": today, "survey": survey, "prompt": prompt,
                        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "system_prompt": baseline.SYSTEM,
                        "aggregation": "eci_weighted_mean", "members": members, "panel": provenance}
                if prior_snapshot is not None:
                    plan["prior_snapshot"] = prior_snapshot
            if excluded:
                plan["excluded_questions"] = excluded
            if len(selected_conditions) == 1:
                plan.update(web_access=selected_conditions[0], blocked_domains=DOMAINS[selected_conditions[0]])
            else:
                plan["conditions"] = selected_conditions
            save(out / "plan.json", plan)
        print(out, flush=True)
        key = SEARCH_KEYS.get(plan.get("search", "tavily"))
        have_keys = keys.load_keys()
        if key and key not in have_keys:
            parser.exit(1, f"{key} is required for Baseline research tools\n")
        conditions = plan.get("conditions")
        for access in conditions or [plan.get("web_access")]:
            directory = out
            member_plan = plan
            if conditions:
                directory = out / access
                directory.mkdir(exist_ok=True)
                member_plan = dict(plan, web_access=access, blocked_domains=DOMAINS[access])
                save(directory / "plan.json", member_plan)
            pending = any(not (directory / (m["key"] + ".json")).exists() for m in plan["members"])
            if pending and plan["panel"].get("snapshot") != datetime.now(timezone.utc).date().isoformat():
                parser.exit(1, "The frozen panel is from a different UTC day. Start a fresh run.\n")
            execute(directory, member_plan)
        if not conditions and not args.no_summary:
            try:
                summarize.summarize_run(out, model_override=args.summary_model)
                print("weekly_summary: validated", flush=True)
            except Exception as exc:
                msg = f"RSI weekly summary generation failed ({type(exc).__name__}: {exc}); forecasts were still saved."
                print(f"WARN: {msg}", file=sys.stderr, flush=True)
                if os.environ.get("DASHBOARD_SCHEDULED_FORECAST"):
                    alert.send("rsi", "weekly summary failed", msg, severity="notice")


if __name__ == "__main__":
    raise SystemExit(main())
