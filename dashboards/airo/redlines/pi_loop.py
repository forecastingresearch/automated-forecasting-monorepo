"""The Forecast-in-Environment workspace loop every AIRO call runs through:
FRI's agent-box (`fri_forecaster.workspace.run`, backed by `fri_forecaster.baseline`
and `pi`).

The survey, cell cleaning, and row emission are AIRO's own (`code/run_unified.py`
and `redlines/workspace_mode.py`). Every AIRO workspace call is strictly blind
(no prior forecasts or rationales mounted) and gates `submit_forecast` on the
sandboxed `validate.py` validator.

Needs fri-forecaster (`pip install -e ./packages/forecaster`) and pi:
FORECASTER_PI names its cli.js unless packages/forecaster's own `npm ci` put it
in place.
"""
import os
import tempfile
import time
from pathlib import Path

from .llm import reasoning_for

# A whole call, research and submission included.
DEFAULT_TIMEOUT = 3 * 3600


# The registry's id -> pi's: the registry's ids name OpenAI's Responses API by a
# path segment (`openai/responses/...`, what rows and data/auto_models.json
# record); pi picks the API itself. Shared with every dashboard's panel.
from fri_forecaster.panel import pi_model  # noqa: E402,F401


def _base_dir():
    return os.environ.get("REDLINES_PI_DIR") or os.path.join(tempfile.gettempdir(), "redlines-pi")


def _folder_prefix(model):
    return f"ws-{model.replace('/', '_')}-"


def call_folders(model):
    """The saved folder of every workspace call to `model`: one per attempt,
    named by when it started (nanoseconds)."""
    prefix = _folder_prefix(model)
    return [p for p in Path(_base_dir()).glob(prefix + "*") if p.name[len(prefix):].isdigit()]


def call_workspace(model, prompt, *, files, readonly, submit_forecast, submit_validator=None,
                   max_iters=150, usage=None, env=None, timeout=None, run=None,
                   workdir=None, workspace_dir=None, sandbox_backend="bwrap",
                   allow_python=True):
    """Run one strictly-blind Forecast-in-Environment workspace call through
    `fri_forecaster.workspace.run` (backed by `fri_forecaster.baseline` + `pi`).

    Never mounts or accepts `prior_history`. Preserves per-call `env` (including
    `FORECASTER_BLOCK_URL_PATTERNS` and `FORECASTER_SEARCH`) and `PI_CODING_AGENT_DIR`.
    -> (submit_answer, evidence, workspace_dir); fills `usage` in place.
    """
    from fri_forecaster import harness, refusals as refusals_mod, workspace as ws_mod

    base = _base_dir()
    call_workdir = workdir or os.path.join(base, f"{_folder_prefix(model)}{time.time_ns()}")
    ws_dir = workspace_dir or os.path.join(call_workdir, "workspace")
    if submit_validator is None:
        from . import workspace_mode
        submit_validator = workspace_mode.build_submit_validator(
            ws_dir, readonly=readonly, sandbox_backend=sandbox_backend,
        )
    thinking = reasoning_for(model) or "off"
    res = ws_mod.run(
        model,
        prompt,
        workdir=call_workdir,
        workspace_dir=ws_dir,
        files=files,
        readonly=readonly,
        prior_history=None,
        submit_forecast=submit_forecast,
        submit_validator=submit_validator,
        allow_python=allow_python,
        sandbox_backend=sandbox_backend,
        max_turns=max_iters,
        timeout=int(timeout or os.environ.get("REDLINES_PI_TIMEOUT", DEFAULT_TIMEOUT)),
        env={"PI_CODING_AGENT_DIR": os.environ.get("PI_CODING_AGENT_DIR") or os.path.join(base, "agent"),
             **(env or {})},
        harness_run=run,
    )
    if usage is not None:
        u = res.get("usage") or {}
        for k in ("turns", "input_tokens", "output_tokens", "cached_tokens"):
            usage[k] = usage.get(k, 0) + (u.get(k) or 0)
        refusals, refusal_details = harness.refusal_record(u)
        if refusals:
            usage["refusals"] = usage.get("refusals", 0) + refusals
        if u.get("refused"):
            usage["refused"] = True
        if refusal_details:
            usage["refusal_details"] = usage.get("refusal_details", []) + refusal_details
        usage["cost_usd"] = round(usage.get("cost_usd", 0.0) + (u.get("cost_usd") or 0.0), 6)
        usage.update(reasoning_effort=thinking, reasoning_requested=thinking,
                     harness={"name": "pi", "execution_mode": "workspace", "pi_model": pi_model(model),
                              "forced": res.get("forced"), "rc": res.get("rc"),
                              "seconds": round(res.get("seconds") or 0)})
    if not res.get("answer"):
        limit = f"within {max_iters + 2} turns" if max_iters else "before the run ended (no forced-turn cap)"
        raise refusals_mod.call_failure(
            res,
            model=model,
            reason=f"submit_forecast not called {limit}",
            usages=None if usage is None else [usage],   # every attempt's so far
            suffix=f"; recorded usage={usage}",
        )
    evidence = [{k: e.get(k) for k in ("tool", "args", "result")} for e in (res.get("evidence") or [])]
    return res["answer"], evidence, res["workspace_dir"]
