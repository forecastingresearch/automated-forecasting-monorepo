"""python3 -m eeai {prompt,run,simulate,build,...}

Two instruments are asked of the panel: `direct` (the default) and `composed`.
Choose one with --instrument on `prompt` and `run`.
"""
import argparse
import sys
from datetime import date, datetime, timezone

from . import config
from .instruments.direct import instrument, questions as S
from .outcomes import past_values


def _today(args):
    return date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()


def prompt_direct(args):
    from fri_forecaster import baseline, panel
    survey = S.load()
    today = _today(args)
    history = past_values.history(past_values.current(today))
    members, _ = panel.panel(snapshot_dir=config.ECI_DIR)
    if getattr(args, "workspace", False):
        from .instruments.direct import workspace as workspace_mode
        scope = getattr(args, "history_scope", None) or "none"
        prompt = workspace_mode.build_workspace_prompt(survey, today, history_scope=scope)
        files = workspace_mode.build_workspace_files(survey, history, today, history_scope=scope)
        print(f"##### {config.EXPERIMENT} / {config.CONDITION} [{survey['instrument']}] (workspace, history={scope}): "
              f"{len(survey['questions'])} questions, {S.n_values(survey, today)} values + Part 1, {len(prompt)} chars #####")
        print(prompt)
        print("##### WORKSPACE FILES: " + ", ".join(
            f"{name} ({len(content.encode('utf-8')):,} bytes)" for name, content in files.items()
        ) + " #####")
        print("##### TOOLS: " + ", ".join(t["name"] for t in baseline.research_tools())
              + ", read, write, edit, ls, grep, run_python, submit_forecast; no system prompt; turn limit "
              + f"{workspace_mode.DEFAULT_MAX_TURNS} #####")
    else:
        prompt, qids = instrument.build_prompt(survey, history, today)
        print(f"##### {config.EXPERIMENT} / {config.CONDITION} [{survey['instrument']}]: {len(qids)} questions, "
              f"{S.n_values(survey, today)} values + Part 1, {len(prompt)} chars #####")
        print(prompt)
        print("##### TOOLS: " + ", ".join(t["name"] for t in baseline.research_tools())
              + ", submit_cells, submit_forecast; no system prompt; turn limit "
              + f"{baseline.MAX_TURNS} #####")
    print("##### PANEL: " + ", ".join(
        f"{m['label']} ({m['pi_model']}, lab {m.get('lab') or '?'}, ECI {m['eci']:.1f}, "
        f"w={m['weight']:.1%}, thinking {m['reasoning']})" for m in members
    ) + " #####")
    return 0


def prompt_composed(args):
    import tempfile
    from pathlib import Path
    from .instruments.composed import clean, run, spec as M, workspace
    spec = M.load()
    today = _today(args)
    if not clean.load_baselines():
        print(f"##### {config.COMPOSED_BASELINES.name} is missing: the workspace below offers the PLACEHOLDER economy #####")
    prompt = workspace.build_minimal_prompt(spec, today)
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(workspace.seed_eeai_workspace(Path(tmp) / "workspace", spec, run.record_for(True, spec), today))
        print(f"##### the prompt, {len(prompt):,} chars #####\n{prompt}")
        for p in sorted(p for p in ws.rglob("*") if p.is_file()):
            print(f"##### {p.relative_to(ws).as_posix()}: {p.stat().st_size:,} bytes #####")
        print(f"##### README.md #####\n{(ws / 'README.md').read_text(encoding='utf-8')}")
    print(f"##### per model: one workspace call, turn limit {config.COMPOSED_MAX_TURNS}, no time limit; "
          f"each run_python call stops after {workspace.WORKSPACE_PYTHON_TIMEOUT:g} s #####")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m eeai", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prompt", help="print what the panel would be sent; calls nothing")
    r = sub.add_parser("run", help="ask the panel (PAID unless --synthetic)")
    for x in (p, r):
        x.add_argument("--instrument", choices=("direct", "composed"), default="direct")
    p.add_argument("--today")
    p.add_argument("--workspace", action="store_true",
                   help="direct only: print the Forecast-in-Environment workspace prompt and files")
    p.add_argument("--history-scope", choices=["none", "ensemble", "self"], default=None,
                   help="direct only: optional prior history scope in --workspace mode (default: none)")
    r.add_argument("--smoke", action="store_true", help="the panel's top model only")
    r.add_argument("--models", help="panel members by key or label, comma-separated")
    r.add_argument("--resume", metavar="RUN_ID", help="add the models an earlier run file lacks, under its run id and date")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--retries", type=int, default=1, help="extra calls for a model whose answer is incomplete")
    r.add_argument("--out", help="directory for the run (default eeai/results/runs)")
    r.add_argument("--today", help="the run date, YYYY-MM-DD (default today, UTC)")
    r.add_argument("--synthetic", action="store_true", help="no calls: made-up answers (needs --out)")
    r.add_argument("--allow-ungrounded", action="store_true", help="allow a run without the selected search API key")
    r.add_argument("--model", metavar="PROVIDER/ID",
                   help="composed only: a test of one model outside the panel (e.g. anthropic/claude-sonnet-5-5); never published")
    r.add_argument("--workspace-dir", metavar="DIR",
                   help="keep each model's workspace (its scripts and output files) in DIR/<model key>")
    r.add_argument("--workspace", action="store_true",
                   help="direct only: run in Forecast-in-Environment workspace mode (read-only survey + history.csv + forecast.json + validate.py)")
    r.add_argument("--inline", action="store_true",
                   help="direct only: explicitly run in legacy inline prompt mode (overrides scheduled workspace default)")
    r.add_argument("--history-scope", choices=["none", "ensemble", "self"], default=None,
                   help="direct only: optional prior history scope in --workspace mode (default: none, blind)")
    r.add_argument("--max-history-rounds", type=int, default=None,
                   help="direct only: optional max prior rounds exposed when --history-scope is ensemble or self")
    r.add_argument("--prior-runs", metavar="DIR",
                   help="direct only: directory of prior runs for --history-scope (default: --out or EEAI_RESULTS/runs)")
    s = sub.add_parser("simulate", help="a composed run's answers -> its simulation.json, which the page draws (needs numpy)")
    s.add_argument("run_id")
    s.add_argument("--runs", help="directory of runs (default eeai/results/runs)")
    s.add_argument("--worlds", type=int, default=10000, help="simulated worlds per scenario and model")
    s.add_argument("--seed", type=int, default=20261118)
    cb = sub.add_parser("composed-baselines",
                        help="the hand-downloaded CPS extract + published figures -> the composed instrument's 2025 values")
    cb.add_argument("--cps", help="the IPUMS CPS extract, CSV (default instruments/composed/data/source/cps_2025.csv)")
    cb.add_argument("--published", help="the published 2025 figures, CSV (default instruments/composed/data/source/published_2025.csv)")
    cb.add_argument("--template", action="store_true", help="write a blank published-figures file to fill in, and stop")
    cb.add_argument("--out", help="where to write (default instruments/composed/data/baselines.csv)")
    b = sub.add_parser("build", help="the run files -> the page")
    b.add_argument("--publication", action="store_true", help="require complete real panel runs before export")
    b.add_argument("--runs", help="directory of runs, of every instrument (default eeai/results/runs)")
    b.add_argument("--out", help="write only the page, to this file (and the download beside it)")
    b.add_argument("--json", help="also write the page's data here")
    b.add_argument("--site", help="the site folder to write (default eeai/site): index.html, the download, web/")
    sub.add_parser("resolve", help="record due source revisions and reviewed outcomes under EEAI_RESULTS")
    sub.add_parser("refresh", help="refresh economic baselines and check due outcomes")
    replay = sub.add_parser("replay", help="inspect a historical FRED target without storing it")
    replay.add_argument("question")
    replay.add_argument("year", type=int)
    replay.add_argument("--as-of", required=True, type=date.fromisoformat)
    replay.add_argument("--history", action="store_true", help="show every distinct source vintage value")
    decision = sub.add_parser("decide", help="record an adjudication or a correction")
    decision.add_argument("file")
    human = sub.add_parser("summarize-human", aliases=["import-human"], help="compute the public summary from private weighted survey CSVs")
    human.add_argument("directory")
    human.add_argument("--extracted-on", required=True)
    human.add_argument("--survey", default="2025-10", help="which survey: a folder of instruments/human/surveys (default 2025-10)")
    human.add_argument("--out", help="write the public CSV here (default: the survey's tracked answers.csv)")
    args = ap.parse_args(argv)
    if args.cmd in ("summarize-human", "import-human"):
        from .instruments.human.human import summarize
        print(summarize(args.directory, args.extracted_on, args.out, args.survey))
        return 0
    if args.cmd == "replay":
        import json
        from .outcomes import resolve
        q = next((q for q in S.load()["questions"] if q["id"] == args.question), None)
        if not q or q["resolver"] != "fred":
            ap.error("replay requires an automated economic question")
        periods = resolve.dates(q["resolution"]["method"], args.year)
        day = args.as_of.isoformat()
        got = [] if args.history else None
        if day >= periods[0]:
            got = resolve.read_target(q, periods, day, history=args.history)
        print(json.dumps(got if got is not None else {"status": "awaiting_evidence"}, indent=2))
        return 0
    if args.cmd == "decide":
        from .outcomes.manual_resolutions import apply
        apply(args.file)
        return 0
    if args.cmd == "refresh":
        import json
        from .outcomes import resolve
        day = datetime.now(timezone.utc).date()
        resolved = resolve.refresh(day)
        # Forecasts read the latest completed dated baseline. Advance it only
        # once the resolution pass has finished.
        print(json.dumps(past_values.refresh(day), indent=2))
        print(f"{resolved} resolved target(s)")
        return 0
    if args.cmd == "resolve":
        from .outcomes.resolve import refresh
        print(f"{refresh()} resolved target(s)")
        return 0
    if args.cmd == "prompt":
        if args.instrument == "composed":
            if args.workspace or args.history_scope is not None:
                ap.error("--workspace and --history-scope are for the direct instrument (composed always uses a workspace)")
            return prompt_composed(args)
        if args.history_scope is not None and not args.workspace:
            ap.error("--history-scope requires --workspace")
        return prompt_direct(args)
    if args.cmd == "run":
        direct_only = [flag for flag, on in (("--workspace", args.workspace), ("--inline", args.inline),
                                             ("--history-scope", args.history_scope is not None),
                                             ("--max-history-rounds", args.max_history_rounds is not None),
                                             ("--prior-runs", args.prior_runs)) if on]
        if args.instrument == "composed":
            if direct_only:
                ap.error(f"{', '.join(direct_only)}: for the direct instrument only (composed always uses a workspace)")
            from .instruments.composed import run
        else:
            import os
            if args.model:
                ap.error("--model needs --instrument composed")
            if args.workspace and args.inline:
                ap.error("--workspace and --inline are mutually exclusive")
            if args.resume and (args.workspace or args.inline or args.history_scope is not None or args.max_history_rounds is not None):
                ap.error("a resumed run uses its frozen execution mode")
            scheduled = bool(os.environ.get("DASHBOARD_SCHEDULED_FORECAST", "").strip())
            use_ws = args.workspace or (not args.inline and scheduled)
            if not use_ws and not args.resume and (args.history_scope is not None or args.max_history_rounds is not None):
                ap.error("--history-scope and --max-history-rounds require --workspace")
            if args.max_history_rounds is not None and args.max_history_rounds < 1:
                ap.error("--max-history-rounds must be >= 1")
            from .instruments.direct import run
        return run.main(args)
    if args.cmd == "simulate":
        from .instruments.composed import simulate
        return simulate.main(args)
    if args.cmd == "composed-baselines":
        from .instruments.composed import make_baselines
        return make_baselines.main(args)
    from . import build
    return build.main(args)


if __name__ == "__main__":
    sys.exit(main())
