"""Ask the panel: one Baseline call per panel member, one row per (model, question).

    python3 -m eeai run                 # the panel; PAID: model and search calls
    python3 -m eeai run --smoke         # the panel's top model only
    python3 -m eeai run --workspace     # each model in a workspace (workspace.py); production's command
    python3 -m eeai run --resume RUN_ID # the models that run does not have yet
    python3 -m eeai run --synthetic --out DIR   # no calls: made-up answers, for the page and tests

Rows go to the run's folder (eeai/runs.py) as each call lands, so one failed model does not lose the others; the run exits 1 if any call failed.
A call's first row carries what belongs to the whole call under `call`: the
Part 1 answers, the sources, the research evidence, what it cost, the prompt.

Search is not optional: without the selected search API key every model still answers, from
memory with no current evidence, and the run looks the same from outside, so
the runner refuses unless told --allow-ungrounded.
"""
import concurrent.futures as cf
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timezone

from dashboard import resolutions

from ... import config, runs as R
from ...outcomes import past_values
from . import instrument, prior_history as eeai_prior_history, questions as S, workspace as workspace_mode

# A call that delivers less than this share of the values is asked again.
COMPLETE = 0.9


def _prior_history_sha256(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def ask(member, survey, history, today, run_id, *, panel=None, retries=1, harness_run=None, env=None,
        synthetic=False, execution_mode="inline", history_scope="none", prior_history_cfg=None,
        workspace_dir=None, sandbox_backend="bwrap", max_turns=None):
    """One call. -> rows, one per question, the first carrying `call`."""
    from fri_forecaster import baseline, workspace as ws_mod
    from fri_forecaster.tool_cli import SEARCH_ENV, search_name

    if execution_mode not in ("inline", "workspace"):
        raise ValueError(f"execution_mode must be 'inline' or 'workspace', got {execution_mode!r}")

    search = (env or {}).get(SEARCH_ENV) or search_name()
    env = dict(env or {}, **{SEARCH_ENV: search})
    original = survey
    base = os.environ.get("EEAI_PI_DIR") or os.path.join(tempfile.gettempdir(), "eeai-pi")
    from fri_forecaster.tools import BLOCK_ENV
    blocked = [p for p in (os.environ.get(BLOCK_ENV) or "").replace(",", "\n").split("\n") if p.strip()]
    blocked += [p for p in config.BLOCKED_URLS if p not in blocked]
    env = dict(env or {}, **{BLOCK_ENV: "\n".join(blocked)})

    ws_root = None
    if execution_mode == "workspace":
        if workspace_dir is not None:
            ws_root = str((Path(workspace_dir) / member["key"]).resolve())
        else:
            ws_root = os.path.join(base, f"ws-{run_id}-{member['key']}-{time.time_ns()}")

    attempts, usage = 0, []
    ws_files = None
    ws_effective_scope = history_scope if (execution_mode == "workspace" and prior_history_cfg is not None) else "none"
    while True:
        survey = S.open_survey(original, today, resolutions.resolved_targets(config.RESULTS / "resolutions.sqlite"))
        want = S.n_values(survey, today)
        if not want and not survey["part1"]:
            return []
        attempts += 1
        if execution_mode == "workspace":
            ws_files = workspace_mode.build_workspace_files(
                survey,
                history,
                today,
                history_scope=ws_effective_scope,
            )
            prompt = workspace_mode.build_workspace_prompt(
                survey,
                today,
                history_scope=ws_effective_scope,
            )
            ro_paths = workspace_mode.workspace_readonly(history_scope=ws_effective_scope)
            submit_validator = workspace_mode.build_submit_validator(
                ws_root,
                readonly=ro_paths,
                sandbox_backend=sandbox_backend,
            )
            res = ws_mod.run(
                member["model"],
                prompt,
                workdir=os.path.join(base, f"{member['key']}-{time.time_ns()}"),
                workspace_dir=ws_root,
                files=ws_files,
                readonly=workspace_mode.BASE_READONLY,
                preserve_existing=True,
                prior_history=prior_history_cfg if ws_effective_scope != "none" else None,
                history_model=member,
                submit_forecast=workspace_mode.workspace_submission_tool(),
                submit_validator=submit_validator,
                sandbox_backend=sandbox_backend,
                max_turns=max_turns or workspace_mode.DEFAULT_MAX_TURNS,
                env=env,
                harness_run=harness_run,
            )
            usage.append(res.get("usage") or {})
            raw_part1, raw_questions, parse_errors = workspace_mode.read_workspace_forecast(ws_root)
            cleaned = {q["id"]: instrument.clean_cell(survey, q, raw_questions.get(q["id"]) or {}, today)
                       for q in survey["questions"]}
            got = sum(len(ps) for f, _, _ in cleaned.values() for scen in f.values() for ps in scen.values())
            part1, part1_problems = instrument.clean_part1(survey, raw_part1)
            if parse_errors:
                part1_problems = list(parse_errors) + list(part1_problems)
        else:
            prompt, qids = instrument.build_prompt(survey, history, today)
            submit_cells, submit_forecast = instrument.tools(survey)
            res = baseline.run(member["model"], prompt,
                               workdir=os.path.join(base, f"{member['key']}-{time.time_ns()}"),
                               cell_schema=instrument.cell_schema(survey) if qids else {"type": "object"}, key_fields=["question_id"],
                               allowed_keys=qids, submit_cells=submit_cells, submit_forecast=submit_forecast,
                               env=env, harness_run=harness_run)
            usage.append(res.get("usage") or {})
            cleaned = {q["id"]: instrument.clean_cell(survey, q, res["cells"].get(q["id"]) or {}, today)
                       for q in survey["questions"]}
            got = sum(len(ps) for f, _, _ in cleaned.values() for scen in f.values() for ps in scen.values())
            part1, part1_problems = instrument.clean_part1(survey, res.get("answer"))
        need_scenario = any(p["id"] == "scenario_probabilities" for p in survey["part1"])
        if (got >= COMPLETE * want and (not need_scenario or "scenario_probabilities" in part1)) or attempts > retries:
            break
        print(f"  retry {member['label']:16} attempt {attempts}: {got}/{want} values"
              f"{'' if 'scenario_probabilities' in part1 else ', no scenario probabilities'}", flush=True)
    if (want and not got) or (not want and not part1):
        raise RuntimeError(f"no forecasts after {attempts} attempt(s) (pi exit {res.get('rc')}; trace {res.get('trace')})")
    answer = res.get("answer") or {}
    evidence = [{k: e.get(k) for k in ("tool", "args", "result")} for e in res.get("evidence") or []]
    hits = sum(len((e.get("result") or {}).get("results") or []) for e in evidence if e["tool"] == "web_search")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    call = {"search": search, "part1": part1, "part1_problems": part1_problems, "rationale": answer.get("rationale"),
            "key_sources": answer.get("key_sources"), "evidence": evidence, "search_hits": hits,
            "grounded": hits > 0, "usage": usage, "cost_usd": round(sum(u.get("cost_usd") or 0 for u in usage), 6),
            "delivery": res.get("delivery"), "attempts": attempts, "values": got, "values_asked": want,
            "prompt": prompt, "system_prompt": baseline.SYSTEM, "reasoning": member.get("reasoning"),
            "history": history, "question_set": survey, "blocked_urls": blocked}
    if execution_mode == "workspace":
        call["execution_mode"] = "workspace"
        call["history_scope"] = ws_effective_scope
        call["workspace_files_sha256"] = workspace_mode.readonly_files_sha256(ws_files)
        if prior_history_cfg is not None and ws_effective_scope != "none":
            call["prior_history"] = {
                **(res.get("prior_history") or {}),
                "scope": ws_effective_scope,
                "sha256": _prior_history_sha256(prior_history_cfg),
                "source_runs": [r["run_id"] for r in prior_history_cfg.get("rounds") or ()],
            }
    if survey != original:
        call["original_question_set"] = original
    rows = []
    for i, q in enumerate(original["questions"]):
        forecasts, rationale, problems = cleaned.get(q["id"], ({}, "", []))
        rows.append({"run_id": run_id, "run_date": today.isoformat(), "elicited_at": stamp,
                     "experiment": config.EXPERIMENT, "condition": config.CONDITION,
                     "instrument": survey["instrument"],
                     **({"resolution_rule": q["resolution"]} if "resolution" in q else {}),
                     "model": member["model"], "key": member["key"], "label": member["label"],
                     "question_id": q["id"], "forecasts": forecasts, "rationale": rationale,
                     "problems": problems, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                     "panel": panel, "call_id": f"{run_id}:{member['key']}",
                     **({"synthetic": True} if synthetic else {}),
                     "call": call if i == 0 else None})
    return rows


def select_members(args):
    from fri_forecaster import panel
    members, provenance = panel.panel(snapshot_dir=config.ECI_DIR, require_today=not args.synthetic,
                                      require_keys=not args.synthetic,
                                      alert_deployment=None if args.synthetic else "eeai")
    if args.smoke:
        members = members[:1]
    if args.models:
        want = [m.strip() for m in args.models.split(",")]
        by = {m["key"]: m for m in members} | {m["label"]: m for m in members}
        unknown = [w for w in want if w not in by]
        if unknown:
            sys.exit(f"not in the panel: {', '.join(unknown)} (the panel is {', '.join(m['key'] for m in members)})")
        members = [by[w] for w in want]
    return members, provenance


def _build_prior_history_cfg(runs_dir, survey, history, today, *, scope, exclude_run_id=None,
                             max_rounds=None, source_runs=None):
    from fri_forecaster import prior_history

    if scope == "none":
        return None
    runs = R.load(runs_dir, S.instruments(survey))
    if exclude_run_id:
        runs = [(rid, rows) for rid, rows in runs if rid != exclude_run_id]
    if source_runs is not None:
        by_id = dict(runs)
        missing = [rid for rid in source_runs if rid not in by_id]
        if missing:
            sys.exit(f"Cannot reproduce prior history for resumed run: missing prior run(s) {', '.join(missing)}")
        runs = [(rid, by_id[rid]) for rid in source_runs]
    rounds = eeai_prior_history.rounds_from_runs(runs, survey)
    if not rounds:
        return None
    base_files = workspace_mode.build_workspace_files(survey, history, today, history_scope=scope)
    kept, _ = workspace_mode.fit_rounds_to_budget(
        rounds,
        base_files=base_files,
        scope=scope,
        max_rounds=max_rounds,
    )
    if not kept:
        sys.exit("Prior EEAI history exceeds workspace seed budget even for a single round")
    return prior_history.make_config(kept, scope=scope, append_prompt=False)


def main(args):
    flag_workspace = bool(getattr(args, "workspace", False))
    flag_inline = bool(getattr(args, "inline", False))
    flag_history_scope = getattr(args, "history_scope", None)
    flag_max_history_rounds = getattr(args, "max_history_rounds", None)
    flag_prior_runs = getattr(args, "prior_runs", None)
    flag_workspace_dir = getattr(args, "workspace_dir", None)

    if flag_workspace and flag_inline:
        sys.exit("--workspace and --inline are mutually exclusive")
    if args.resume and (flag_workspace or flag_inline or flag_history_scope is not None or flag_max_history_rounds is not None):
        sys.exit("a resumed run uses its frozen execution mode")

    scheduled_forecast = bool(os.environ.get("DASHBOARD_SCHEDULED_FORECAST", "").strip())
    use_workspace = flag_workspace or (not flag_inline and scheduled_forecast)
    if not use_workspace and not args.resume and (flag_history_scope is not None or flag_max_history_rounds is not None):
        sys.exit("--history-scope and --max-history-rounds require --workspace")
    if flag_max_history_rounds is not None and flag_max_history_rounds < 1:
        sys.exit("--max-history-rounds must be >= 1")

    execution_mode = "workspace" if use_workspace else "inline"
    history_scope = flag_history_scope if flag_history_scope is not None else "none"

    survey = S.load()
    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    if not args.resume:
        eligible = S.open_survey(survey, today, resolutions.resolved_targets(config.RESULTS / "resolutions.sqlite"))
        if not eligible["questions"] and not eligible["part1"]:
            return resolutions.no_open_targets()
    history = past_values.history(past_values.current(today))
    input_snapshot = {"baseline_sha256": hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest()}
    members, provenance = select_members(args)
    from fri_forecaster import keys
    from fri_forecaster.tool_cli import SEARCH_ENV, SEARCH_KEYS, search_name

    search = search_name()
    if args.synthetic:
        if not args.out:
            sys.exit("--synthetic rows are made up: give them a directory with --out (never results/)")
    else:
        # A series FRI added (gdp_growth's annual growth) exists only once `eeai refresh` has read it from FRED.
        empty = [q["id"] for q in survey["questions"] if not history.get(q["history"])]
        if empty:
            sys.exit(f"no history for {', '.join(empty)}: run `python3 -m eeai refresh` first, so the prompt has the record")
    runs = args.out or config.RUNS
    prior_history_cfg = None
    prior_runs_dir = flag_prior_runs or runs
    if not args.resume:
        run_id, path = R.start(runs, "direct", today, args.synthetic)
    else:
        # Finish an earlier run: same run id, same run date (so the same
        # prompt and execution mode), and only the models it does not have yet.
        run_id = args.resume
        path, have = R.reopen(runs, run_id, S.instruments(survey))
        today = date.fromisoformat(have[0]["run_date"])
        original_call = next(r["call"] for r in have if r.get("call"))
        search = original_call.get("search", "tavily")
        execution_mode = original_call.get("execution_mode", "inline")
        history_scope = original_call.get("history_scope", "none")
        input_snapshot = have[0].get("input_snapshot")
        survey = original_call.get("question_set") or dict(survey, instrument=have[0]["instrument"])
        history = original_call.get("history") or past_values.history(config.HISTORY)
        if execution_mode == "workspace":
            restored = workspace_mode.build_workspace_prompt(survey, today, history_scope=history_scope)
            if hashlib.sha256(restored.encode()).hexdigest() != have[0]["prompt_sha256"]:
                sys.exit("Cannot reproduce the original workspace prompt for this run")
            expected_ws_sha = original_call.get("workspace_files_sha256")
            if expected_ws_sha is not None:
                ws_files = workspace_mode.build_workspace_files(survey, history, today, history_scope=history_scope)
                if workspace_mode.readonly_files_sha256(ws_files) != expected_ws_sha:
                    sys.exit("Cannot reproduce the original workspace files for this run")
            if history_scope != "none":
                ph_meta = original_call.get("prior_history") or {}
                prior_history_cfg = _build_prior_history_cfg(
                    prior_runs_dir,
                    survey,
                    history,
                    today,
                    scope=history_scope,
                    exclude_run_id=run_id,
                    source_runs=ph_meta.get("source_runs"),
                )
                if prior_history_cfg is None or _prior_history_sha256(prior_history_cfg) != ph_meta.get("sha256"):
                    sys.exit("Cannot reproduce the original prior history for this run")
        else:
            restored, _ = instrument.build_prompt(survey, history, today)
            if hashlib.sha256(restored.encode()).hexdigest() != have[0]["prompt_sha256"]:
                sys.exit("Cannot reproduce the original prompt for this run")
        survey = original_call.get("original_question_set", survey)
        done = {r["key"] for r in have}
        members = [m for m in members if m["key"] not in done]
        if not members:
            sys.exit(f"--resume {args.resume}: every selected model has already answered")
    if not args.resume and execution_mode == "workspace" and history_scope != "none":
        open_s = S.open_survey(survey, today, resolutions.resolved_targets(config.RESULTS / "resolutions.sqlite"))
        prior_history_cfg = _build_prior_history_cfg(
            prior_runs_dir,
            open_s,
            history,
            today,
            scope=history_scope,
            exclude_run_id=run_id,
            max_rounds=flag_max_history_rounds,
        )
        if prior_history_cfg is None:
            history_scope = "none"

    harness_run = None
    if args.synthetic:
        from . import synthetic
        if execution_mode == "workspace":
            harness_run = synthetic.workspace_harness_run(survey, history, today)
        else:
            harness_run = synthetic.harness_run(survey, history, today)

    key = SEARCH_KEYS.get(search)
    have_keys = keys.load_keys() if not args.synthetic else ()
    if not args.synthetic and key and key not in have_keys and not args.allow_ungrounded:
        sys.exit(f"{key} is not set. Set it or pass --allow-ungrounded.")
    mode_tag = f" [workspace, history={history_scope}]" if execution_mode == "workspace" else ""
    print(f"{config.EXPERIMENT} / {config.CONDITION} [{survey['instrument']}]{mode_tag}: {len(survey['questions'])} questions, "
          f"{S.n_values(survey, today)} values + Part 1, {len(members)} model(s): {', '.join(m['label'] for m in members)}"
          f"{' -- SYNTHETIC, no calls' if args.synthetic else ''}", flush=True)
    lock, failed, spent = threading.Lock(), [], 0.0
    skipped = False

    def one(member):
        rows = ask(member, survey, history, today, run_id, panel=provenance, retries=args.retries,
                   harness_run=harness_run, env={SEARCH_ENV: search}, synthetic=args.synthetic,
                   execution_mode=execution_mode, history_scope=history_scope,
                   prior_history_cfg=prior_history_cfg, workspace_dir=flag_workspace_dir)
        if not rows:
            return rows
        if input_snapshot is not None:
            rows = [dict(r, input_snapshot=input_snapshot) for r in rows]
        with lock:
            R.append(path, rows)
        return rows

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(one, m): m for m in members}
        for fut in cf.as_completed(futures):
            m = futures[fut]
            try:
                rows = fut.result()
                if not rows:
                    skipped = True
                    continue
                call = rows[0]["call"]
            except Exception as exc:
                failed.append(m["label"])
                print(f"  FAILED {m['label']:16} {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                continue
            spent += call["cost_usd"]
            turns = sum(u.get("turns") or 0 for u in call["usage"])
            print(f"  done   {m['label']:16} {call['values']}/{call['values_asked']} values, "
                  f"{turns} turns, {call['search_hits']} search hits, ${call['cost_usd']:.2f}", flush=True)
    if skipped and not failed:
        return resolutions.no_open_targets()
    print(f"{path}: {len(members) - len(failed)} of {len(members)} calls, ${spent:.2f}"
          + (f"; FAILED: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0
