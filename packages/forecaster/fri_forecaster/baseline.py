"""The Baseline condition: how a dashboard asks the panel.

One call per panel member (fri_forecaster.panel), with nothing in it but the
dashboard's own prompt:

  no system prompt      one space, because pi puts its own coding-assistant
                        prompt in place of an empty one.
  research is offered,  web_search and read_page (Tavily, tools.py), described
  never required        by what they do; no research floor, no coverage rule.
  no debrief            the call ends with the answer.
  reasoning at the top  panel.reasoning_for.
  no turn or time limit calls run until they submit (or hit the harness's
                        repeated-failure stop); `withhold_final` keeps the
                        harness's nudge on so a reply cut at the output limit
                        with no submission does not end the call.

This is AIRO's published condition `none` (its minimal instrument,
combined-v10, 2026-10-19: the prompt-variant experiments of 2026-10-14..19
found the instrument's guidance moved no headline forecast), labelled
"Baseline" on its dashboard. AIRO's runner reads the constants below, so the
two cannot drift; a dashboard that asks something other than probabilities
calls run() with its own answer schema.
"""
import copy
import os
import tempfile

from . import panel
from .tools import READ_PAGE_TOOL, WEB_SEARCH_TOOL

SYSTEM = " "
WEB_SEARCH = ("Search the web. Returns titled snippets with URLs and publication dates. "
              "recent_days limits results to the last N days.")
LOOP = {"min_research": 0, "floor_counts": "returned", "withhold_final": True,
        "warn_missing_keys": False}


def research_tools():
    """web_search and read_page as the condition offers them: {name,
    description, parameters}. web_search loses `cause`, which serves only a
    coverage rule."""
    search = {k: copy.deepcopy(WEB_SEARCH_TOOL[k]) for k in ("name", "description", "parameters")}
    search["description"] = WEB_SEARCH
    search["parameters"]["properties"].pop("cause", None)
    read = {k: copy.deepcopy(READ_PAGE_TOOL[k]) for k in ("name", "description", "parameters")}
    return [search, read]


def run(model, prompt, *, workdir, cell_schema, key_fields, allowed_keys, submit_forecast, submit_cells=None,
        env=None, timeout=None, cwd=None, retries=0, pi=None, harness_run=None, max_turns=None,
        flat_context=None, extra_tools=None, submit_validator=None, thinking=None):
    """One Baseline call. `model` is a panel row's `model`; `submit_cells` and
    `submit_forecast` are the dashboard's two answer tools as {description,
    parameters} (the pieces along the way, and the final answer); the cells
    they carry are `cell_schema`, keyed by `key_fields`, and only
    `allowed_keys` are kept. A dashboard whose answer fits one call leaves
    `submit_cells` out, and a tool without `parameters` keeps the harness's
    own. `pi`: another pi than the harness's default. `max_turns` and
    `timeout`: unlimited (`None` / `0`) by default; a caller with a specific
    reason (such as a short probe) may pass an explicit cap. `flat_context`
    (pi_tools.ts) keeps large deliveries from filling the context;
    `extra_tools`: optional declarative dashboard tools (validated and passed
    to harness.run); `thinking`: optional `--thinking` override (defaults to
    `panel.reasoning_for(model)`); everything else about the condition stays.
    -> harness.run's result."""
    from . import harness
    if harness_run is None:
        harness_run = harness.run
    research = research_tools()
    specs = {**{t["name"]: t for t in research}, **({"submit_cells": submit_cells} if submit_cells else {}),
             "submit_forecast": submit_forecast}
    # pi writes its working directory into its system prompt: run it from an
    # empty directory whose name says nothing about the project.
    cwd = harness.neutral_cwd(cwd, env=env)
    resolved_thinking = panel.reasoning_for(model) if thinking is None else thinking
    return harness_run(model=panel.pi_model(model), system=SYSTEM, prompt=prompt, workdir=workdir, cwd=cwd,
                       cell_schema=cell_schema, key_fields=list(key_fields), allowed_keys=list(allowed_keys),
                       tool_descriptions={n: s["description"] for n, s in specs.items()},
                       tool_parameters={n: s["parameters"] for n, s in specs.items() if s.get("parameters")},
                       research_tools=tuple(t["name"] for t in research), cells_tool=bool(submit_cells),
                       thinking=resolved_thinking, timeout=timeout, env=env, retries=retries,
                       **({"pi": pi} if pi else {}), **dict(LOOP, max_turns=max_turns or 0),
                       **({"flat_context": flat_context} if flat_context else {}),
                       **({"extra_tools": extra_tools} if extra_tools is not None else {}),
                       **({"submit_validator": submit_validator} if submit_validator is not None else {}))


def default_panel(**kwargs):
    """Resolve the default forecasting panel (Rule B: top 4 by ECI, <=1/lab, H=5 weights)."""
    return panel.panel(**kwargs)


def aggregate(values, members=None, *, weights=None, eci_scores=None,
              half_life=panel.ECI_WEIGHT_HALF_LIFE, method="eci_weighted_mean"):
    """Aggregate panel forecasts under the default Rule B H=5 ECI-gap weighting."""
    if weights is None and eci_scores is None and members is not None:
        weights = panel.member_weights(members, half_life=half_life)
    return panel.aggregate(values, weights=weights, eci_scores=eci_scores, half_life=half_life, method=method)
