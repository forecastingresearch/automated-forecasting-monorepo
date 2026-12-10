"""python3 -m eeai {prompt,run,build}"""
import argparse
import sys
from datetime import date, datetime, timezone

from . import config, instrument, survey as S


def cmd_prompt(args):
    from fri_forecaster import baseline, panel
    from .baselines import current
    survey = S.load()
    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    prompt, qids = instrument.build_prompt(survey, S.history(current(today)), today)
    members, _ = panel.panel(snapshot_dir=config.ECI_DIR)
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


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m eeai", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prompt", help="print the prompt, the tools and the panel; calls nothing")
    p.add_argument("--today")
    r = sub.add_parser("run", help="ask the panel (PAID unless --synthetic)")
    r.add_argument("--smoke", action="store_true", help="the panel's top model only")
    r.add_argument("--models", help="panel members by key or label, comma-separated")
    r.add_argument("--resume", metavar="RUN_ID", help="add the models an earlier run file lacks, under its run id and date")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--retries", type=int, default=1, help="extra calls for a model that delivers too little")
    r.add_argument("--out", help="directory for the run file (default eeai/results/runs)")
    r.add_argument("--today", help="the run date, YYYY-MM-DD (default today, UTC)")
    r.add_argument("--synthetic", action="store_true", help="no calls: made-up answers (needs --out)")
    r.add_argument("--allow-ungrounded", action="store_true", help="allow a run without the selected search API key")
    b = sub.add_parser("build", help="the run files -> the page")
    b.add_argument("--publication", action="store_true", help="require complete real panel runs before export")
    b.add_argument("--runs", help="directory of run files (default eeai/results/runs)")
    b.add_argument("--out", help="write only the page, to this file (and the download beside it)")
    b.add_argument("--json", help="also write the page's data here")
    b.add_argument("--site", help="the site folder to write (default eeai/site): index.html, the download, web/")
    b.add_argument("--model-sims", help="the economy model's summaries, for the detailed forecasts (default eeai/results/model/sims)")
    b.add_argument("--model-runs", help="the economy model's run files, for their rationales and the download (default eeai/results/model/runs)")
    _model_parser(sub)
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
    human.add_argument("--out", help="write the public CSV here (default: the tracked dashboard summary)")
    args = ap.parse_args(argv)
    if args.cmd in ("summarize-human", "import-human"):
        from .human import SUMMARY, summarize
        print(summarize(args.directory, args.extracted_on, args.out or SUMMARY))
        return 0
    if args.cmd == "replay":
        import json
        from . import resolve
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
        from .decisions import apply
        apply(args.file)
        return 0
    if args.cmd == "refresh":
        import json
        from . import baselines, resolve
        day = datetime.now(timezone.utc).date()
        resolved = resolve.refresh(day)
        # Forecasts read the latest completed dated baseline. Advance it only
        # once the resolution pass has finished.
        print(json.dumps(baselines.refresh(day), indent=2))
        print(f"{resolved} resolved target(s)")
        return 0
    if args.cmd == "resolve":
        from .resolve import refresh
        print(f"{refresh()} resolved target(s)")
        return 0
    if args.cmd == "prompt":
        return cmd_prompt(args)
    if args.cmd == "run":
        from . import run
        return run.main(args)
    if args.cmd == "model":
        return cmd_model(args)
    from . import build
    return build.main(args)


def _model_parser(sub):
    from .model.instrument import SPLITS
    splits = [s for s in SPLITS if s]
    m = sub.add_parser("model", help="the economy model: prompt, run, simulate, baselines")
    ms = m.add_subparsers(dest="model_cmd", required=True)
    p = ms.add_parser("prompt", help="print each call's prompt size and token estimate (--show: the prompt); calls nothing")
    p.add_argument("--today")
    p.add_argument("--split", choices=splits, help="a few calls per model instead of one")
    p.add_argument("--show", action="store_true", help="print the prompts themselves")
    r = ms.add_parser("run", help="ask the panel (PAID unless --synthetic)")
    r.add_argument("--smoke", action="store_true", help="the panel's top model only")
    r.add_argument("--models", help="panel members by key or label, comma-separated")
    r.add_argument("--model", metavar="PROVIDER/ID",
                   help="a test: one model outside the panel (e.g. anthropic/claude-sonnet-5-5); never published")
    r.add_argument("--resume", metavar="RUN_ID", help="add the models an earlier run file lacks (or resume phase-split checkpoints)")
    r.add_argument("--run-id", help="explicit run id (useful with --split phase and --checkpoint-dir)")
    r.add_argument("--split", choices=splits, help="a few calls per model instead of one ('phase' for Phase 1/Phase 2, 'workspace' for Forecast-in-Environment)")
    r.add_argument("--checkpoint-dir", help="directory for per-batch phase-split checkpoints")
    r.add_argument("--workspace-dir", help="directory for --split workspace files (preserved across retries)")
    r.add_argument("--batches", help="comma-separated Phase 2 batch ids to run (e.g. output.01,mix.01 for smoke tests)")
    r.add_argument("--batch-workers", type=int, default=4, help="parallel Phase 2 batch workers within each stage")
    r.add_argument("--backend", choices=("local", "forecastd"), default="local",
                   help="execution backend: local baseline.run or remote forecast-prod fri-forecastd")
    r.add_argument("--baselines", help="explicit path to 2025 baselines.csv")
    r.add_argument("--placeholder-baselines", action="store_true",
                   help="allow synthetic 2025 placeholder baselines for non-publishable test runs")
    r.add_argument("--force", action="store_true", help="re-run completed phase-split checkpoints")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--retries", type=int, default=1, help="extra calls, for the missing components only")
    r.add_argument("--out", help="directory for the run file (default eeai/results/model/runs)")
    r.add_argument("--today", help="the run date, YYYY-MM-DD (default today, UTC)")
    r.add_argument("--synthetic", action="store_true", help="no calls: made-up answers (needs --out)")
    r.add_argument("--allow-ungrounded", action="store_true", help="allow a run without the selected search API key")
    s = ms.add_parser("simulate", help="a run file -> the summaries the page draws (needs numpy)")
    s.add_argument("run_file")
    s.add_argument("--worlds", type=int, default=10000, help="simulated worlds per scenario and model")
    s.add_argument("--seed", type=int, default=20261118)
    s.add_argument("--out", help="directory for the summary (default eeai/results/model/sims)")
    b = ms.add_parser("baselines", help="the hand-downloaded CPS extract + published figures -> data/model/baselines.csv")
    b.add_argument("--cps", help="the IPUMS CPS extract, CSV (default data/model/source/cps_2025.csv)")
    b.add_argument("--published", help="the published 2025 figures, CSV (default data/model/source/published_2025.csv)")
    b.add_argument("--template", action="store_true", help="write a blank published-figures file to fill in, and stop")
    b.add_argument("--out", help="where to write (default data/model/baselines.csv)")


def cmd_model(args):
    from .model import spec as M
    if args.model_cmd == "prompt":
        from .model import instrument as I, run as mrun
        spec = M.load()
        today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
        record = mrun.record_for(True, spec)
        if not I.load_baselines():
            print("##### data/model/baselines.csv is missing: the prompt below offers the PLACEHOLDER economy #####")
        total = {"input_tokens": 0, "output_tokens": 0}
        if args.split == "workspace":
            from .model import workspace_adapter as WA
            ws_prompt = WA.build_minimal_prompt(spec, today)
            readme = WA.render_workspace_readme(spec, record, today)
            print(f"##### workspace: {M.n_sets(spec)} quantile sets, 211 rationales; "
                  f"prompt {len(ws_prompt):,} chars (~{len(ws_prompt) // 4:,} tokens), "
                  f"README.md {len(readme):,} chars (~{len(readme) // 4:,} tokens) #####")
            if args.show:
                print(ws_prompt)
                print("\n===== WORKSPACE README.md =====\n")
                print(readme)
            return 0
        if args.split == "phase":
            from .model import phase_split
            p1_prompt, p1_keys = phase_split.build_phase1_prompt(spec, record, today)
            p1_in = len(p1_prompt) // 4
            total["input_tokens"] += p1_in
            total["output_tokens"] += 6000
            print(f"##### phase1 (stage 0): 0 quantile sets, {len(p1_keys)} cell, "
                  f"{len(p1_prompt):,} chars, ~{p1_in:,} prompt tokens, ~6,000 output tokens #####")
            if args.show:
                print(p1_prompt)
            for batch in phase_split.plan_batches(spec):
                prompt, keys = phase_split.build_batch_prompt(
                    spec, batch, record, today, phase1_spec="(Phase 1 shared spec placeholder)"
                )
                n_s = phase_split.batch_n_sets(spec, batch)
                in_t = len(prompt) // 4
                out_t = n_s * (I.TOKENS_PER_SET + I.REASONING_PER_SET) + len(batch["rationales"]) * 120
                total["input_tokens"] += in_t
                total["output_tokens"] += out_t
                print(f"##### batch {batch['id']} (stage {batch['stage']}): {n_s} quantile sets, {len(keys)} cells, "
                      f"{len(prompt):,} chars, ~{in_t:,} prompt tokens, ~{out_t:,} output tokens #####")
                if args.show:
                    print(prompt)
            print(f"##### per model (phase-split): ~{total['input_tokens']:,} prompt tokens, "
                  f"~{total['output_tokens']:,} output tokens; turn limit {phase_split.PHASE_MAX_TURNS}, "
                  f"timeout {phase_split.PHASE_TIMEOUT // 3600} h per session #####")
            return 0
        for call in I.calls(spec, args.split):
            prompt, keys = I.build_prompt(spec, call, record, today)
            est = I.estimate(spec, call, prompt)
            total = {k: total[k] + est[k] for k in total}
            print(f"##### call {call['id']}: {I.n_sets(spec, call)} quantile sets, {len(keys)} cells, "
                  f"{est['prompt_chars']:,} chars, ~{est['input_tokens']:,} prompt tokens, ~{est['output_tokens']:,} output tokens #####")
            if args.show:
                print(prompt)
        print(f"##### per model: ~{total['input_tokens']:,} prompt tokens (before research and the context each turn re-reads), "
              f"~{total['output_tokens']:,} output tokens; turn limit {config.MODEL_MAX_TURNS}, timeout {config.MODEL_TIMEOUT // 3600} h #####")
        return 0
    if args.model_cmd == "run":
        from .model import run as mrun
        return mrun.main(args)
    if args.model_cmd == "simulate":
        from .model import simulate
        return simulate.main(args)
    from .model import make_baselines
    return make_baselines.main(args)


if __name__ == "__main__":
    sys.exit(main())
