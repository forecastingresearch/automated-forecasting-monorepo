"""Ask the panel the composed instrument: one Baseline call per panel member, one row per component.

    eeai="python3 -m eeai run --instrument composed"
    $eeai                          # the panel; PAID: model and search calls
    $eeai --smoke                  # the panel's top model only
    $eeai --model anthropic/claude-sonnet-5-5   # a test: one model outside the panel
    $eeai --workspace-dir DIR      # keep each model's workspace in DIR/<model key>
    $eeai --resume RUN_ID          # the models that run does not have yet
    $eeai --synthetic --out DIR    # no calls: made-up answers

Each call runs in workspace mode (workspace.ask_workspace): the model
reads the task from files, writes its forecasts to files, and checks them with
validate.py in a networkless Python sandbox. A call whose files still fail
validate.py is asked again to fix them.

Rows go to the run's folder (eeai/runs.py) as each model finishes. A model's first row carries `call`: the scenario
probabilities, the rationales, the prompts, the research evidence, the cost.
A call the harness stops because it cannot go on (a full context, reply after
reply failing) says so: `fatal` in its usage. The call gets the model's own
turn limit (config.COMPOSED_MAX_TURNS) and no time limit; everything else is the
Baseline condition, as in the direct instrument.
"""
import concurrent.futures as cf
import os
import sys
import threading
from datetime import date, datetime, timezone

from ... import config, runs as R
from ..direct.run import select_members
from . import clean
from . import spec as M
from . import workspace


def _blocked(env):
    from fri_forecaster.tools import BLOCK_ENV
    blocked = [p for p in (os.environ.get(BLOCK_ENV) or "").replace(",", "\n").split("\n") if p.strip()]
    blocked += [p for p in config.BLOCKED_URLS if p not in blocked]
    return dict(env or {}, **{BLOCK_ENV: "\n".join(blocked)}), blocked


def ask(member, spec, record, today, run_id, *, panel=None, retries=1, harness_run=None, env=None,
        synthetic=False, workspace_dir=None):
    """The call for one model, in workspace mode. `workspace_dir`: where to
    keep the model's workspace (default: a new directory under EEAI_PI_DIR).
    -> rows, one per component, the first carrying `call`."""
    return workspace.ask_workspace(member, spec, record, today, run_id, panel=panel, retries=retries,
                            harness_run=harness_run, env=env, synthetic=synthetic, workspace_dir=workspace_dir,
                            max_turns=config.COMPOSED_MAX_TURNS, timeout=None)


def workspace_for(root, member, resume=False):
    """DIR/<model key> for --workspace-dir DIR. A workspace keeps whatever
    files it holds, so one that already has output is refused unless the run
    is resumed: the model would find another run's forecasts there."""
    path = os.path.join(root, member["key"])
    out = os.path.join(path, "output")
    if not resume and os.path.isdir(out) and os.listdir(out):
        sys.exit(f"--workspace-dir: {out} already holds output from another run. "
                 "Give an empty directory, or pass --resume to continue that run.")
    return path


def require_bwrap():
    """Stop before any paid call unless bwrap works here. The models' code runs
    in bwrap only (workspace.ask_workspace): it isolates the files as well as
    the network, and the fallback, unshare, isolates only the network."""
    from fri_forecaster.workspace import detect_sandbox_backend
    if detect_sandbox_backend("bwrap") is None:
        sys.exit("composed runs need bwrap, to run the models' code in a sandbox: install bubblewrap")


def record_for(synthetic, spec):
    """The 2025 record: data/baselines.csv, or, for synthetic rows only, the placeholder economy."""
    record = clean.load_baselines()
    if not record and synthetic:
        from . import synthetic as syn
        record = syn.placeholder_record(spec)
    return record


def off_panel(model):
    """One model outside the panel, for a test run (--model PROVIDER/ID): no
    index, no autoreg. -> (members, provenance), as select_members gives them.
    The provenance says `off_panel`, and the simulation's summary carries it, so
    a publication refuses the run (forecasts.check_publishable)."""
    from fri_forecaster import panel
    if "/" not in model:
        sys.exit(f"--model {model}: give it as PROVIDER/ID, e.g. anthropic/claude-sonnet-5-5")
    known = next((m for m in panel.models(snapshot_dir=config.ECI_DIR)
                  if model in (m["model"], panel.pi_model(m["model"]))), None)
    key = known["key"] if known else model.rsplit("/", 1)[-1]
    label = known["label"] if known else key
    member = {"key": key, "label": label, "model": model,
              "pi_model": panel.pi_model(model), "reasoning": panel.reasoning_for(model)}
    provenance = {"set": "off-panel", "off_panel": True, "k": 1, "snapshot": None, "age_days": None,
                  "members": [{"label": label, "eci": None, "rank": None}], "warnings": []}
    return [member], provenance


def main(args):
    spec = M.load()
    if not args.synthetic:
        require_bwrap()
    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    record = record_for(args.synthetic, spec)
    if not record:
        sys.exit(f"{config.COMPOSED_BASELINES} is missing: the prompt would offer no 2025 data. "
                 "Build it first (python3 -m eeai composed-baselines).")
    if getattr(args, "model", None):
        if args.smoke or args.models:
            sys.exit("--model runs one model outside the panel: leave out --smoke and --models")
        members, provenance = off_panel(args.model)
    else:
        members, provenance = select_members(args)
    from fri_forecaster.tool_cli import SEARCH_ENV, SEARCH_KEYS, search_name
    search = search_name()
    harness_run = None
    if args.synthetic:
        if not args.out:
            sys.exit("--synthetic rows are made up: give them a directory with --out (never results/)")
        from . import synthetic
        harness_run = synthetic.harness_run(spec, record, today)
    runs = args.out or config.RUNS
    if not args.resume:
        run_id, path = R.start(runs, "composed", today, args.synthetic)
    else:
        run_id = args.resume
        path, have = R.reopen(runs, run_id, [spec["instrument"]])
        today = date.fromisoformat(have[0]["run_date"])
        # The models still to answer search where the first ones did.
        search = next(r["call"] for r in have if r.get("call")).get("search", "tavily")
        done = {r["key"] for r in have}
        members = [m for m in members if m["key"] not in done]
        if not members:
            sys.exit(f"--resume {args.resume}: every selected model has already answered")
    if not args.synthetic:
        from fri_forecaster import keys
        key = SEARCH_KEYS.get(search)
        if key and key not in keys.load_keys() and not args.allow_ungrounded:
            sys.exit(f"{key} is not set: the models would answer from memory with no search ({search}). "
                     "Set it (fri_forecaster.keys says where) or pass --allow-ungrounded.")
    root = getattr(args, "workspace_dir", None)
    workspaces = {m["key"]: workspace_for(root, m, resume=bool(args.resume)) if root else None for m in members}
    print(f"{config.COMPOSED_EXPERIMENT} / {config.CONDITION} [{spec['instrument']}]: {M.n_sets(spec)} quantile sets, "
          f"one workspace call per model, {len(members)} model(s): {', '.join(m['label'] for m in members)}"
          f"{' -- SYNTHETIC, no calls' if args.synthetic else ''}", flush=True)
    lock, failed, spent = threading.Lock(), [], 0.0

    def one(member):
        rows = ask(member, spec, record, today, run_id, panel=provenance, retries=args.retries,
                   harness_run=harness_run, env={SEARCH_ENV: search}, synthetic=args.synthetic,
                   workspace_dir=workspaces[member["key"]])
        with lock:
            R.append(path, rows)
        return rows

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(one, m): m for m in members}
        for fut in cf.as_completed(futures):
            m = futures[fut]
            try:
                call = fut.result()[0]["call"]
            except Exception as exc:
                failed.append(m["label"])
                print(f"  FAILED {m['label']:16} {type(exc).__name__}: {str(exc)[:300]}", flush=True)
                continue
            spent += call["cost_usd"]
            print(f"  done   {m['label']:16} {call['values']}/{call['values_asked']} sets, "
                  f"{call['search_hits']} search hits, ${call['cost_usd']:.2f}", flush=True)
    print(f"{path}: {len(members) - len(failed)} of {len(members)} models, ${spent:.2f}"
          + (f"; FAILED: {', '.join(failed)}" if failed else ""), flush=True)
    return 1 if failed else 0
