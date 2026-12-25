"""How the composed instrument is asked: each model works in its own folder, its *workspace*.

    workspace/
      README.md                          # [read-only] task, scenarios, schema, file specs
      spec/components.json               # [read-only] the instrument's definition
      data/baselines.csv                 # [read-only] official 2025 values from BEA, BLS and CPS
      validate.py                        # [read-only] checks the files in output/
      output/                            # [writable] what the model delivers:
        forecasts.csv                    #   every quantile set
        rationales.json                  #   one rationale per group
        scenario_probabilities.json      #   one percentage per scenario, summing to 100

IMPORTANT: `validate.py` deliberately omits `identities.py` and `simulate.py` so EEAI's
direct macro cross-checks (`x_gdp`, `x_unemployment`, `x_lfpr`, `x_productivity`, `x_tfp`)
stay independent of the bottom-up accounting identities.

The files are read and cleaned (`clean.py`), then returned as the run's rows: one per
component, as `simulate.py`, `forecasts.py` and `export.py` expect.

The README and the prompt take every count and scenario name from the definition, so
changing components.json is enough to change what is asked.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from ... import config
from . import clean
from . import spec as M
from . import validate as V

WORKSPACE_READONLY = ("README.md", "spec", "data", "validate.py")
WORKSPACE_ENSURE_DIRS = ("output",)
WORKSPACE_PYTHON_TIMEOUT = 180.0
VALIDATE_SCRIPT_PATH = Path(__file__).resolve().with_name("validate.py")


def render_baselines_csv(record: dict[str, dict[str, Any]]) -> str:
    """Serialize a baseline record dict `{id: {value, source, vintage}}` to CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["id", "value", "source", "vintage"])
    for key in sorted(record):
        entry = record[key]
        writer.writerow([
            key,
            repr(float(entry["value"])) if isinstance(entry["value"], (int, float)) else str(entry["value"]),
            entry.get("source") or "",
            entry.get("vintage") or "",
        ])
    return buf.getvalue()


def render_workspace_readme(spec: dict[str, Any], record: dict[str, dict[str, Any]], today: date) -> str:
    """Build the neutral, Baseline-faithful README.md placed in the EEAI workspace."""
    scenarios = M.scenario_ids(spec)
    n_sets = M.n_sets(spec)
    n_why = M.n_rationales(spec)
    n_future, n_base = len(M.components(spec)), len(M.baselines(spec))
    per_industry = len(spec["industries"]) * len(scenarios)
    per_occupation = len(spec["occupations"]) * len(scenarios)
    whole = [b["id"] for b in spec["blocks"] if b["rationale_per"] not in ("industry", "occupation")]
    totals = [
        f"- `{k.removeprefix('official.')}`: {clean._g(v['value'])} ({v['source']})"
        for k, v in sorted(record.items())
        if k.startswith("official.")
    ]

    lines: list[str] = [
        "# US Economy Model Forecast Workspace",
        "",
        f"Forecast date: **{today.isoformat()}**",
        f"Instrument: `{spec['instrument']}`",
        "",
        "This workspace defines a model of the US economy built from accounting identities over "
        f"{len(spec['industries'])} industries and {len(spec['occupations'])} occupation groups. "
        "You forecast its components; every top-line outcome (real GDP growth, unemployment, labor "
        "force participation, productivity, the labor share, real pay) is computed externally from "
        f"your components. You are asked for **{n_sets:,} quantile sets** (five quantiles each), "
        f"**{n_why} group rationales**, and **scenario probabilities**.",
        "",
        "## Workspace Files",
        "",
        "- `README.md` *(read-only)* — this specification.",
        "- `spec/components.json` *(read-only)* — full machine-readable list of scenarios, "
        f"industries, occupations, blocks, {n_future} future components, and {n_base} 2025 baselines "
        "(symbols, units, transforms, bounds, sources).",
        "- `data/baselines.csv` *(read-only)* — official 2025 baseline values (`id,value,source,vintage`) "
        "plus official 2025 reference totals (`official.*`). Automation baselines (`sA0`, `sM0`, `rA0`, `rM0`) "
        "have no official source and are not in `data/baselines.csv`.",
        "- `validate.py` *(read-only)* — standalone validator checking output schema, completeness, "
        "bounds, strict quantile monotonicity, local share sums, and rationale quality. "
        "Run it with `run_python(script=\"validate.py\")`.",
        "- `output/` *(writable)* — place your three final deliverables here.",
        "",
        "You may create your own working files or Python scripts in the workspace (e.g. `model.py`, "
        "`params.json`, etc.) and execute them with `run_python`. All web research uses `web_search` "
        "and `read_page` (Python runs in a networkless sandbox).",
        "",
        "## AI Scenarios",
        "",
        spec["scenarios"]["preamble"],
        "",
    ]
    for s in spec["scenarios"]["items"]:
        lines.append(f"### `{s['id']}` — {s['label']}")
        lines.append("")
        for ind in s["indicators"]:
            lines.append(f"- **{ind['name']}:** {ind['text']}")
        lines.append("")
    if spec["scenarios"].get("footnote"):
        lines += [f"**Note on Level-5 autonomy:** {spec['scenarios']['footnote']}", ""]

    lines += [
        "## Definitions & Conventions",
        "",
        "- Each component is answered with five strictly increasing quantiles: `q05 < q25 < q50 < q75 < q95` "
        "in the component's unit (`spec/components.json`).",
        "- A share (`transform: \"logit\"`) must satisfy `0 < v < 1` strictly (never 0 or 1).",
        "- A positive quantity (`transform: \"log\"`) must satisfy `0 < v <= hi`.",
        "- An untransformed quantity (`transform: \"none\"`) must satisfy `lo <= v <= hi`.",
        f"- **2025 baselines (`base.*`):** asked once for year `{spec['base_year']}` and scenario `base`. "
        "Where an official 2025 figure is provided in `data/baselines.csv`, your quantiles represent your belief "
        "about the final annual value (accounting for any revision uncertainty).",
        f"- **Future components:** asked for every year in `{', '.join(spec['years'])}` and every scenario in "
        f"`{', '.join(scenarios)}`, conditional on that scenario occurring. All values are annual (annual totals "
        "for output and hours; annual averages for labor market and wages). Indices are relative to 2025 = 1 "
        "(1.10 means 10% above 2025).",
        "- Industries follow BEA sector-level industries. Every civilian government employee is counted in "
        "`federal` or `state_local`, whatever their work (e.g., a public school teacher is in `state_local`, "
        "not `education`). Employment and hours are for civilians only.",
        "- Occupation mix shares (`sigma.<industry>.<occupation>` and `base.sigma0.<industry>.<occupation>`) "
        "within each industry should sum to about 1 (they are rescaled to 1 externally).",
        "- Automation shares (`sA.<occupation>` and `sM.<occupation>`, plus `base.sA0` / `base.sM0`): "
        "the share done by a human alone is `1 - sA - sM`, so `sA + sM` should not exceed 1.",
        "",
        f"### Industries ({len(spec['industries'])})",
        "",
        "; ".join(f"`{i['id']}` ({i['name']}, NAICS {i['naics']})" for i in spec["industries"]) + ".",
        "",
        f"### Occupations ({len(spec['occupations'])} SOC major groups, military excluded)",
        "",
        "; ".join(f"`{o['id']}` ({o['name']}, SOC {o['soc']})" for o in spec["occupations"]) + ".",
        "",
    ]

    if totals:
        lines += ["### Official 2025 Reference Totals", ""] + totals + [""]

    lines += [
        "## Required Deliverables in `output/`",
        "",
        "### 1. `output/forecasts.csv`",
        "",
        "UTF-8 CSV with exact header:",
        "",
        "```csv",
        "question_id,year,scenario,q05,q25,q50,q75,q95",
        "```",
        "",
        f"Must contain all **{n_sets:,}** expected `(question_id, year, scenario)` rows with no missing, "
        "duplicate, or unknown keys:",
        f"- {n_base} rows for `base.*` components with `year={spec['base_year']}` and `scenario=base`.",
        f"- {n_sets - n_base:,} rows for the {n_future} future components across {len(spec['years'])} years × "
        f"{len(scenarios)} scenarios.",
        "",
        "### 2. `output/rationales.json`",
        "",
        f"JSON object mapping all **{n_why}** rationale IDs to substantive text rationales:",
        "- `why.base` — the 2025 baselines.",
        f"- `why.<scenario>.output.<industry>` — output (`Q`, `P`, `pi`) for each industry and scenario ({per_industry} IDs).",
        f"- `why.<scenario>.mix.<industry>` — occupation mix (`sigma`) for each industry and scenario ({per_industry} IDs).",
        "- `why.<scenario>.automation.<occupation>` — automation (`sA`, `sM`, `rA`, `rM`) for each occupation and "
        f"scenario ({per_occupation} IDs).",
        "- " + ", ".join(f"`why.<scenario>.{b}`" for b in whole) + f" ({len(whole) * len(scenarios)} IDs).",
        "",
        "Each rationale should be a genuine, specific explanation (at least a few sentences) stating what drives "
        "your forecasts for that specific group and scenario and the sources or empirical evidence behind them. "
        "Do not generate boilerplate or templated `for`-loop rationales with swapped names/numbers.",
        "",
        "### 3. `output/scenario_probabilities.json`",
        "",
        "JSON object giving the percent probability (0–100, summing to 100) that each scenario best describes "
        "AI capability at the end of 2030:",
        "",
        "```json",
        "{" + ", ".join(f'"{s}": ...' for s in scenarios) + "}",
        "```",
        "",
        "## Validation & Submission",
        "",
        "1. Run `run_python(script=\"validate.py\")` and fix every reported issue until it prints `VALIDATION PASSED`.",
        "2. Call `submit_forecast` ONCE with the same `scenario_probabilities`, a concise overall `rationale`, "
        "and `key_sources`.",
        "",
    ]
    return "\n".join(lines)


def build_minimal_prompt(spec: dict[str, Any], today: date) -> str:
    """Minimal prompt pointing the agent to the workspace files."""
    n_sets = M.n_sets(spec)
    scenarios = ", ".join(M.scenario_ids(spec))
    return (
        f"Today is {today.isoformat()}.\n\n"
        f"Complete the US economy forecast ({n_sets:,} quantile sets across scenarios {scenarios}, "
        f"{M.n_rationales(spec)} group rationales, and scenario probabilities) defined in this workspace.\n\n"
        "Start by listing the workspace (`ls`) and reading `README.md`, `spec/components.json`, "
        "and `data/baselines.csv`. You have `web_search` and `read_page` for research, "
        "workspace file tools (`read`, `write`, `edit`, `ls`, `grep`), and a networkless Python "
        "sandbox (`run_python`).\n\n"
        "Write your deliverables to `output/forecasts.csv`, `output/rationales.json`, and "
        "`output/scenario_probabilities.json`. Run `run_python(script=\"validate.py\")` until "
        "validation passes with zero errors, then call `submit_forecast` once."
    )


def seed_eeai_workspace(
    workspace_dir: str | Path,
    spec: dict[str, Any],
    record: dict[str, dict[str, Any]],
    today: date,
    *,
    preserve_existing: bool = False,
) -> str:
    """Write the read-only files, the validator included, into a model's workspace."""
    from fri_forecaster.workspace import prepare_workspace

    files: dict[str, str | bytes | Path] = {
        "README.md": render_workspace_readme(spec, record, today),
        "spec/components.json": json.dumps(spec, indent=2, ensure_ascii=False) + "\n",
        "data/baselines.csv": render_baselines_csv(record),
        "validate.py": VALIDATE_SCRIPT_PATH.read_text(encoding="utf-8"),
    }
    return prepare_workspace(
        workspace_dir,
        files=files,
        readonly=WORKSPACE_READONLY,
        ensure_dirs=WORKSPACE_ENSURE_DIRS,
        preserve_existing=preserve_existing,
    )


def validate_submission(answer: dict[str, Any], *, workspace_dir: str) -> list[str]:
    """Host-side submission validator invoked by `pi_tools.ts` before accepting `submit_forecast`.

    Runs the host's own copy of `validate.py` (a model can change its workspace copy,
    never this one) and checks that `submit_forecast.scenario_probabilities`
    agrees with `output/scenario_probabilities.json`.
    """
    report = V.validate_workspace(workspace_dir)
    problems = list(report.get("problems") or [])

    probs_path = Path(workspace_dir) / "output" / "scenario_probabilities.json"
    if V.link_problem(Path(workspace_dir), probs_path) is None and probs_path.is_file() and isinstance(answer, dict) and isinstance(answer.get("scenario_probabilities"), dict):
        try:
            disk_probs = json.loads(probs_path.read_text(encoding="utf-8"))
        except Exception:
            disk_probs = None
        if isinstance(disk_probs, dict):
            sub_probs = answer["scenario_probabilities"]
            for k, dv in disk_probs.items():
                sv = sub_probs.get(k)
                if isinstance(dv, (int, float)) and isinstance(sv, (int, float)):
                    if abs(float(dv) - float(sv)) > 0.1:
                        problems.append(
                            f"submit_forecast scenario_probabilities[{k!r}]={sv} disagrees with "
                            f"output/scenario_probabilities.json ({dv})"
                        )
    return problems


def submit_forecast_tool(spec: dict[str, Any]) -> dict[str, Any]:
    """Schema for `submit_forecast` in EEAI workspace mode."""
    scens = M.scenario_ids(spec)
    return {
        "description": (
            "Call ONCE after `output/forecasts.csv`, `output/rationales.json`, and "
            "`output/scenario_probabilities.json` pass `validate.py`. Pass the same "
            "scenario_probabilities, a short overall rationale, and key sources."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "scenario_probabilities": {
                    "type": "object",
                    "description": "percent for each scenario, summing to 100",
                    "properties": {s: {"type": "number", "minimum": 0, "maximum": 100} for s in scens},
                    "required": scens,
                },
                "rationale": {"type": "string", "description": "Concise overall summary of methodology and key drivers"},
                "key_sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key sources or URLs consulted",
                },
            },
            "required": ["scenario_probabilities", "rationale"],
        },
    }


def load_workspace_outputs(
    workspace_dir: str | Path,
    spec: dict[str, Any],
    answer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read and clean `output/` deliverables into EEAI's internal structures.
    A file that is a link, or is in a linked folder, is not read
    (validate.link_problem): validate.py reports it instead."""
    ws = Path(workspace_dir)
    out_dir = ws / "output"
    every = M.by_id(spec)
    quantiles = list(spec["quantiles"])

    def readable(path: Path) -> bool:
        return V.link_problem(ws, path) is None and path.is_file()

    # 1. forecasts.csv -> nested raw dict per component -> clean.clean_cell
    raw_by_cid: dict[str, dict[str, dict[str, dict[str, float]]]] = {}
    forecasts_path = out_dir / "forecasts.csv"
    if readable(forecasts_path):
        with forecasts_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                cid = (row.get("question_id") or "").strip()
                year = (row.get("year") or "").strip()
                scen = (row.get("scenario") or "").strip()
                if not cid or not year or not scen:
                    continue
                cell: dict[str, Any] = {}
                for q in quantiles:
                    raw_v = row.get(q)
                    try:
                        cell[q] = float(raw_v) if raw_v is not None and raw_v != "" else None
                    except ValueError:
                        cell[q] = None
                raw_by_cid.setdefault(cid, {}).setdefault(year, {})[scen] = cell

    forecasts: dict[str, dict[str, dict[str, dict[str, float]]]] = {}
    problems: dict[str, list[str]] = {}
    for cid, comp in every.items():
        pairs = M.asked(spec, comp)
        if cid not in raw_by_cid:
            problems[cid] = ["not delivered"]
            continue
        got, probs = clean.clean_cell(spec, comp, {"forecasts": raw_by_cid[cid]}, pairs)
        if got:
            forecasts[cid] = got
        problems[cid] = probs

    # 2. rationales.json
    why: dict[str, str] = {}
    why_path = out_dir / "rationales.json"
    if readable(why_path):
        try:
            loaded_why = json.loads(why_path.read_text(encoding="utf-8"))
            if isinstance(loaded_why, dict):
                for k, v in loaded_why.items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        why[k] = v.strip()
        except Exception:
            pass

    # 3. scenario_probabilities.json (falling back to submit_forecast answer)
    prob_source: dict[str, Any] = {}
    probs_path = out_dir / "scenario_probabilities.json"
    if readable(probs_path):
        try:
            disk_p = json.loads(probs_path.read_text(encoding="utf-8"))
            if isinstance(disk_p, dict):
                prob_source = {"scenario_probabilities": disk_p}
        except Exception:
            pass
    if not prob_source and isinstance(answer, dict):
        prob_source = answer
    probabilities, prob_problems = clean.clean_probabilities(spec, prob_source)

    # 4. List model-authored workspace artifacts (excluding read-only seeds) for auditability.
    seeded = {"README.md", "spec/components.json", "data/baselines.csv", "validate.py"}
    artifacts: list[str] = []
    if ws.is_dir():
        for p in sorted(ws.rglob("*")):
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(ws).as_posix()
                if rel not in seeded and not rel.startswith(".tmp-ws-"):
                    artifacts.append(rel)

    validation = V.validate_workspace(ws)
    return {
        "forecasts": forecasts,
        "problems": problems,
        "rationales": why,
        "scenario_probabilities": probabilities,
        "probability_problems": prob_problems,
        "workspace_artifacts": artifacts,
        "validation": validation,
    }


def incomplete(call: dict[str, Any], synthetic: bool = False) -> list[str]:
    """Why a model's answer is incomplete; [] when it is complete. `run --resume`
    asks an incomplete model again, in its workspace. A synthetic answer's made-up
    rationales always fail validate.py, so validate.py is not counted for one."""
    why = []
    if call["values"] < call["values_asked"]:
        why.append(f"{call['values_asked'] - call['values']} of {call['values_asked']} quantile sets missing")
    if not call.get("scenario_probabilities"):
        why.append("no scenario probabilities")
    if not synthetic and not call["validation"]["ok"]:
        why.append(f"validate.py finds {call['validation']['problem_count']} problem(s)")
    return why


def ask_workspace(
    member: dict[str, Any],
    spec: dict[str, Any],
    record: dict[str, dict[str, Any]],
    today: date,
    run_id: str,
    *,
    panel: dict[str, Any] | None = None,
    retries: int = 1,
    harness_run=None,
    env: dict[str, str] | None = None,
    synthetic: bool = False,
    workspace_dir: str | Path | None = None,
    max_turns: int = config.COMPOSED_MAX_TURNS,
    timeout: float | None = None,
    python_timeout: float = WORKSPACE_PYTHON_TIMEOUT,
    sandbox_backend: str = "bwrap",
    resume: bool = False,
) -> list[dict[str, Any]]:
    """Ask one model the composed instrument, in its workspace. The model's
    code runs in `sandbox_backend`: bwrap, unless a test names another.

    The workspace is `workspace_dir`, or by default EEAI_PI_DIR/<run id>/<model key>/workspace,
    so a later `run --resume` finds it. With `resume`, a workspace that already holds
    output is kept, and the model is asked to finish it (the continuation prompt).
    Synthetic answers get a new folder each time.

    Returns the run's rows, one per component (`rows[0]["call"]` carries metadata,
    rationales, scenario probabilities, evidence, usage, and workspace audit pointers).
    """
    from fri_forecaster import baseline, refusals, workspace
    from fri_forecaster.tool_cli import SEARCH_ENV, search_name
    from .run import _blocked

    search = (env or {}).get(SEARCH_ENV) or search_name()
    call_env, blocked = _blocked(dict(env or {}, **{SEARCH_ENV: search}))

    base_dir = os.environ.get("EEAI_PI_DIR") or os.path.join(tempfile.gettempdir(), "eeai-pi")
    run_workdir = (os.path.join(base_dir, f"{member['key']}-workspace-{run_id}-{time.time_ns()}") if synthetic
                   else os.path.join(base_dir, run_id, member["key"]))
    ws_dir = os.path.realpath(
        os.fspath(workspace_dir) if workspace_dir else os.path.join(run_workdir, "workspace")
    )
    out_dir = os.path.join(ws_dir, "output")
    has_output = os.path.isdir(out_dir) and bool(os.listdir(out_dir))
    if has_output and not resume and not workspace_dir:
        raise RuntimeError(f"{ws_dir} already holds output: pass --resume {run_id} to finish it")
    continuing = resume and has_output

    seed_eeai_workspace(ws_dir, spec, record, today, preserve_existing=bool(workspace_dir) or continuing)
    prompt = build_minimal_prompt(spec, today)
    continuation = prompt + (
        "\n\nThis is a continuation attempt: inspect existing files in `output/`, "
        "run `run_python(script=\"validate.py\")` to see remaining issues, fix them, and call `submit_forecast`."
    )

    prompts_log: list[dict[str, Any]] = []
    usage_log: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    last_answer: dict[str, Any] = {}

    attempts = 0
    while True:
        attempts += 1
        attempt_prompt = prompt if attempts == 1 and not continuing else continuation
        prompts_log.append({
            "call": "workspace",
            "attempt": attempts,
            "prompt": attempt_prompt,
            "sha256": hashlib.sha256(attempt_prompt.encode("utf-8")).hexdigest(),
        })
        res = workspace.run(
            member["model"],
            attempt_prompt,
            workdir=run_workdir,
            workspace_dir=ws_dir,
            readonly=WORKSPACE_READONLY,
            ensure_dirs=WORKSPACE_ENSURE_DIRS,
            preserve_existing=True,
            submit_forecast=submit_forecast_tool(spec),
            submit_validator={
                "module": "eeai.instruments.composed.workspace",
                "function": "validate_submission",
                "kwargs": {"workspace_dir": ws_dir},
            },
            allow_python=True,
            python_timeout=python_timeout,
            sandbox_backend=sandbox_backend,
            max_turns=max_turns,
            timeout=timeout,
            env=call_env,
            harness_run=harness_run,
        )
        usage_log.append(res.get("usage") or {})
        if res.get("fatal"):
            print(f"  stopped {member['label']:16} workspace attempt {attempts}: {res['fatal'][:300]}", flush=True)
        evidence += [{k: e.get(k) for k in ("tool", "args", "result")} for e in res.get("evidence") or []]
        last_answer = res.get("answer") or {}
        answers.append({
            "call": "workspace",
            "attempt": attempts,
            "rationale": last_answer.get("rationale"),
            "key_sources": last_answer.get("key_sources"),
            "delivery": res.get("delivery"),
            "forced": bool(res.get("forced")),
        })

        loaded = load_workspace_outputs(ws_dir, spec, answer=last_answer)
        # Synthetic answers carry placeholder rationales, which validate.py
        # rejects. Asking again would not change them.
        if loaded["validation"]["ok"] or attempts > retries or synthetic:
            break
        print(
            f"  retry {member['label']:16} workspace attempt {attempts}: "
            f"{loaded['validation']['stats']['sets_valid']}/{loaded['validation']['stats']['sets_expected']} valid sets, "
            f"{len(loaded['validation']['problems'])} problem(s)",
            flush=True,
        )

    forecasts = loaded["forecasts"]
    problems = loaded["problems"]
    why = loaded["rationales"]
    probabilities = loaded["scenario_probabilities"]
    prob_problems = loaded["probability_problems"]

    values = sum(len(ps) for f in forecasts.values() for ps in f.values())
    # A model its provider stopped before its files passed has no valid forecast either.
    if not values or (not loaded["validation"]["ok"] and refusals.ended_refused(res)):
        raise refusals.call_failure(
            res,
            model=member["model"],
            reason=(f"no forecasts produced in workspace after {attempts} attempt(s)" if not values
                    else f"only {values}/{M.n_sets(spec)} sets, or files that do not validate, after {attempts} attempt(s)"),
            usages=usage_log,
        )

    hits = sum(len((e.get("result") or {}).get("results") or []) for e in evidence if e["tool"] == "web_search")
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    call = {
        "search": search,
        "scenario_probabilities": probabilities,
        "probability_problems": prob_problems,
        "rationales": why,
        "answers": answers,
        "evidence": evidence,
        "search_hits": hits,
        "grounded": hits > 0,
        "usage": usage_log,
        "cost_usd": round(sum(u.get("cost_usd") or 0 for u in usage_log), 6),
        "attempts": {"workspace": attempts},
        "values": values,
        "values_asked": M.n_sets(spec),
        "split": "workspace",
        "prompts": prompts_log,
        "system_prompt": baseline.SYSTEM,
        "reasoning": member.get("reasoning"),
        "blocked_urls": blocked,
        "max_turns": max_turns,
        "timeout": timeout,
        # Paths relative to the workspace only: run files go into the public
        # download, so they carry no host paths.
        "workspace_artifacts": loaded["workspace_artifacts"],
        "validation": {
            "ok": loaded["validation"]["ok"],
            "stats": loaded["validation"]["stats"],
            "problem_count": len(loaded["validation"]["problems"]),
            "problems_sample": loaded["validation"]["problems"][:20],
        },
        "record": "placeholder" if any("PLACEHOLDER" in v["source"] for v in record.values()) else "baselines.csv",
    }
    call["incomplete"] = incomplete(call, synthetic)

    every = M.by_id(spec)
    rows: list[dict[str, Any]] = []
    for i, cid in enumerate(every):
        rows.append({
            "run_id": run_id,
            "run_date": today.isoformat(),
            "elicited_at": stamp,
            "experiment": config.COMPOSED_EXPERIMENT,
            "condition": config.CONDITION,
            "instrument": spec["instrument"],
            "model": member["model"],
            "key": member["key"],
            "label": member["label"],
            "question_id": cid,
            "forecasts": forecasts.get(cid, {}),
            "problems": problems.get(cid, []),
            "panel": panel,
            "call_id": f"{run_id}:{member['key']}",
            **({"synthetic": True} if synthetic else {}),
            "call": call if i == 0 else None,
        })
    return rows
