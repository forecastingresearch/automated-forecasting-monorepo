#!/usr/bin/env python3
"""THE forecast runner: one call per model, every question, every horizon.

This replaces the per-question elicitation in code/run_forecasts.py. The
evidence is in docs/coherence-experiment.md; the short version:

  - asked one question per call, 46% of severity ladders come back incoherent
    (P rising as the death threshold rises), and 4.5% of cause/total pairs put a
    specific cause above "all causes"
  - asked all rungs of one cause per call, within-ladder violations go to ZERO
    but 0.6% of cross-cause pairs still break
  - asked ALL causes in one call, both go to zero, and the ">=99% pinned rung"
    count drops from 20 to 13
  - on FreeCiv chains, which resolve, batching also improves Brier
    (median -0.0073 per chain, p = 0.010) — so it is not buying tidiness with
    accuracy

So the unit of elicitation is THE WHOLE QUESTION SET. Every question the
dashboard plots is answered in one context, which is what makes the panels
mutually consistent instead of separately plausible.

THE PROMPT STATES NO RELATION BETWEEN THE QUESTIONS, AND MUST NOT (2026-08-18).
Shared context is the whole treatment; coherence is a MEASUREMENT taken after
the fact by redlines/coherence.py, never something the prompt buys. Nick told
the 2026-08-17 project call, verbatim: "nothing is being forced ... we do not
suggest in prompts that it should be, and we do not throw out results that do
not cohere." Until this change that was false — PROMPT carried a four-line
"your numbers must respect the logical relations" block, so every coherence
number the dashboard reported was contaminated by it.

What the evidence licenses, and where this goes past it: the ladder experiment's
arm C (joint + the monotonicity rule) beat arm B (joint, no rule) by nothing at
all, 0.0% violations either way, which is why docs/coherence-experiment.md's own
conclusion reads "Do not state the constraint." That covers the ladder, cross-
cause and subset lines. It does NOT cover the horizon line: arm B carried
"probabilities must be non-decreasing across horizons" too, so that constraint
was never run un-instructed and its 0.0% rate was manufactured — as
tests/test_coherence.py admitted in a comment, "(prompt-enforced both ways)".
Removing it as well is a deliberate step past the experiment, taken because a
rate the prompt dictated is not a rate worth publishing. Expect HORIZON to stop
reading zero. That is the measurement working, not a regression.

tests/test_coherence.py::test_prompt_states_no_constraint guards this file
against a quiet re-instruction.

Composition (Auto-ARC set, 2026-08-18):
  - the four incident causes, each spanning all nine severity rungs on the
    deaths ladder and eight on the damages ladder (one question per rung per
    leg since 2026-10-19; one deaths-OR-damages question per rung before)
  - the cross-cutting questions (five since 2026-09-15) as their own group; they belong to no
    cause, because a catastrophe at 10% of population is not a rung of any
    incident type
  - EXCLUDED: config.UNBATCHED (the P6-bio comparison rows, which sit at 2045 on
    a deaths-only severity and share neither grid)

Each question carries its own RESOLUTION CRITERIA into the prompt. Bridget's
definitions hold the measurement window, the but-for standard, what counts as
excess mortality, the QALY conversion and what counts as economic damages
— none of it stated in the question text, all of it changing the answer. The
retired set had no criteria to send, so this is new.

Horizons come from the SPEC, not from whichever question sorts first, because
the set has questions on different grids. Two of them are ROLLING (6mo, 12mo):
they move with the run date, so every row stamps `resolves_on` and `run_date`.
Without that a rolling forecast cannot be found or scored later, and two runs a
month apart would both say "6mo" and mean different weeks.

Output rows use the SAME schema as results/forecast_runs.jsonl — one row per
(question_id, model) — so every view, both pages and both golden tests read it
unchanged. Batch provenance rides along in extra fields.

Run with any interpreter that has fri-forecaster installed (`pip install -e
. -e ./packages/forecaster`) and pi 0.99.2 (FORECASTER_PI,
redlines/pi_loop.py); `python3 -m redlines build` still needs no third-party
dependency:

    python code/run_unified.py --smoke
    python code/run_unified.py
"""
import argparse
import concurrent.futures as cf
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import date, datetime, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from redlines.llm import load_keys, reasoning_for, research_coverage  # noqa: E402
from redlines.pi_loop import call_folders, call_workspace  # noqa: E402
from redlines.logs import run_file  # noqa: E402
from redlines import experiments, workspace_mode  # noqa: E402
from redlines.experiments import DEFAULT_VARIANT, VARIANTS, check_patterns  # noqa: E402
from redlines.tools import BLOCK_ENV     # noqa: E402
from fri_forecaster.tool_cli import (DEFAULT_SEARCH, SEARCH_ENV, SEARCH_KEYS, required_search_keys,  # noqa: E402
                                     search_name)
from redlines.registry import MODELS, MODEL_SETS, PANEL_SET, live_panel, panel_provenance  # noqa: E402
from redlines.instrument import counting_windows  # noqa: E402
from redlines.config import UNBATCHED                      # noqa: E402
from redlines.questions import (horizon_label, horizon_sort_key,  # noqa: E402
                                resolves_on, severity_label)
from fri_forecaster import baseline as _baseline, refusals  # noqa: E402  (on the path through redlines.eci)

LADDER = os.path.join(ROOT, "data", "autoarc_ladder.json")
CROSS = os.path.join(ROOT, "data", "autoarc_crosscutting.json")
RUNLOG = os.path.join(ROOT, "results", "forecast_runs_unified.jsonl")
# LEAP Wave 12 policy scenarios (code/make_leap_policies.py), and where a
# conditional run writes. Conditional rows never enter RUNLOG: the panels, the
# timeline and tests/test_coherence.py all read it as THE unconditional series.
POLICIES = os.path.join(ROOT, "data", "leap_policies.json")
CONDITIONAL_LOG = os.path.join(ROOT, "results", "conditional_runs.jsonl")
# The combined instrument -- the policies AND the capability scenarios in one
# call (code/make_combined_conditions.py). THE PUBLISHED SET since 2026-08-28
# evening (Nick: the dashboard shows the panel on the single instrument): its
# unconditional slice is the series every panel reads, results/runs/, and the
# whole instrument goes to its own log, which both tabs read.
COMBINED = os.path.join(ROOT, "data", "combined_conditions.json")
# Sets whose unconditional slice IS the published series. Rows of any other
# set are kept out of results/runs/ by run().
PUBLISHED_SETS = (COMBINED, POLICIES)

# How many model turns a call may take before the loop forces submit_forecast
# (redlines.pi_loop.call_tools max_iters). A turn is one model reply; it may carry
# several tool calls. This is a TERMINATION GUARD, not a budget -- the prompt
# does not mention it (Nick, 2026-09-02: the floor is fine, a stated maximum is
# not; the model stops when more searching would not move a number). 8 -> 20
# with the iterative-search prompt, then 40: the smokes stopped on their own at
# 4 and 16 calls, and the cap only has to sit below what the context holds --
# the ~30k-token instrument plus up to 8,000 characters per tool result plus
# the carried thinking blocks -- for every panel model.
MAX_ROUNDS = 40
# The RESEARCH FLOOR (redlines.pi_loop.call_tools min_evidence): submit_forecast is
# not offered until this many tool calls have returned. Asked nicely, with the
# prompt below and no floor, Fable 5 searched four times, read nothing and
# submitted (2026-09-02 smoke) -- the same behaviour as under the old one-pass
# prompt. Ten is a floor, not a target: 37 questions over six causes of
# catastrophe, so it is roughly one search and one read per cause before the
# model may answer. A turn may carry several calls, so the floor costs a
# handful of turns out of RESEARCH_ROUNDS.
MIN_RESEARCH = 10
# THE COVERAGE RULE (2026-09-11; redlines.pi_loop.call_tools coverage): beside the
# floor, submission is withheld until EVERY question group has had a
# web_search with recent_days tagged with the group's key (`cause`). The
# floor counts calls; this says what they must span. Why: of three GPT-6
# Astra draws of the combined instrument (2026-09-08, 09-10, a 09-11 smoke),
# the 09-10 draw ran eight searches and none on misalignment, and put its
# loss-of-control forecasts at half the other two's, which had each read a
# loss-of-control incident report -- run-to-run spread that was a gap in the
# reading, not a change of mind. The prompt had asked for a recent check on
# each cause all along; the loop now holds the model to it. The groups come
# from the batch (research_tools), so the rule follows the question set.

SYSTEM = f"""You are a careful probabilistic forecaster producing calibrated
probabilities for catastrophic-risk questions. Ground your forecast in evidence,
and gather it in steps: web_search for current events, expert reports, base
rates and published estimates; read_page to read the results that matter in
full; then search again on what you learned. Let each round shape the next
query. Before you estimate, check what has happened recently on EVERY question
group: for each group, at least one web_search with recent_days (counted back
from today's date in your prompt) tagged with that group's key as `cause`.
The submission tools (submit_cells, submit_forecast) are offered only after at
least {MIN_RESEARCH} tool calls have returned (searches or page reads) and every
group has had its recent search; stop once more searching would not move a
number. Reason from base rates first, then adjust. These are low-probability
questions — beware both dismissing tail risk as zero and inflating it for
vividness. When done, call submit_forecast."""

PROMPT = """Today is {today}.

Below are {n} forecasting questions, grouped by cause of catastrophe. Forecast
all of them together, in one pass.

{blocks}
Horizons: {horizons}. Each question names the ones it is asked over — answer
those and no others.

Research before answering, in rounds: search for the recent developments, base
rates and expert estimates that bear on each cause of catastrophe, read the
pages that matter most, and search again on what you learn. Then call
submit_forecast ONCE, with a probability in [0,1] for every question x horizon
cell ({cells} in total), a 3-6 sentence rationale covering the whole set, and the
key sources you relied on. After it is accepted you will be asked one more thing, per question: a short
rationale for its numbers naming the mechanism at that severity and the anchor
you used, the sources that mattered most to it, and the assumption you are least
sure of -- research with those questions in mind."""

# THE SINGLE INSTRUMENT -- the published protocol from 2026-08-27.
# One call per model that IS the survey: every question x horizon cell,
# answered unconditionally and under each policy scenario, in a single
# submission -- the way a LEAP panelist sees one table with Unconditional and
# every scenario side by side. Repeats of the whole instrument (--repeats,
# default 3) give the noise, on the conditionals as well as the unconditional.
#
# Two outputs per run. The UNCONDITIONAL slice goes to --out (the dated file
# under results/runs/ that every panel reads through redlines.runlog) and is
# the published series; the WHOLE instrument -- unconditional and every
# scenario, same call ids -- goes to results/conditional_runs.jsonl, which
# the Conditional-on panel reads. The unconditional rows are written twice on
# purpose: the series file must stand alone, and the conditional panel pairs
# each scenario with its own call's unconditional by call id.
#
# Rows carry their own protocol tag. An unconditional answered beside eight
# policy scenarios is a different elicitation from the plain batch that ran
# weekly until 2026-08-27 (same day, an hour apart, it came out ~2x lower on
# the headline cell), so the series marks the switch rather than hiding it.
# The plain batch, and its separate-call scenario arm, were retired on
# 2026-10-21: nothing had run them since 2026-08-27. PROMPT and build_prompt
# remain as the source of the question blocks every joint prompt quotes.
# v1 -> v2 on 2026-08-28, when the three cross-cutting questions moved onto the
# ladder's six-horizon grid (201 -> 210 cells). ADDITIVE, and checked: the 32
# ladder question blocks and the whole LEAP scenarios block are byte-identical
# across the bump. What is not additive is the two catastrophe questions'
# criteria, which gained a sentence scoping "the resolution year" to a rolling
# horizon -- so their 2030/2050/2100 numbers are the same question asked under
# slightly different rules, and a reader comparing those three cells across the
# bump should know it. The tag is how anyone can tell.
# This tag is the LEAP-only set's; the published set (COMBINED) carries its own
# in the file (unified-joint-combined-v2 since 2026-09-02, the agentic harness:
# code/make_combined_conditions.py).
# v3 -> v4 on 2026-09-15: the extinction pair (35 -> 37 questions, 210 -> 222
# cells; data/auto-arc/addendum-extinction-2026-09-15.json). Additive, like
# the v1 -> v2 bump: every existing block renders byte-identically.
# v5 -> v6 on 2026-10-01: the extinction pair's criteria stop naming their
# source (XPT, AIRO); docs/extinction-questions-2026-09-15.md.
PROTOCOL_JOINT = "unified-joint-v6"
RUNS_DIR = os.path.join(ROOT, "results", "runs")
UNCONDITIONAL_KEY = "unconditional"

PROMPT_JOINT = """Today is {today}.

Below are {n} forecasting questions, grouped by cause of catastrophe. Forecast
all of them together, in one pass -- and forecast every question x horizon cell
under each of the {k} conditions listed in the CONDITIONS section that follows
the questions: once unconditionally, and once under each {kind} condition.

{blocks}
{scenarios}
Horizons: {horizons}. Each question names the ones it is asked over -- answer
those and no others.

Research before answering, in rounds: search for the recent developments, base
rates and expert estimates that bear on each cause of catastrophe, read the
pages that matter most, and search again on what you learn. The conditions need
no searching of their own -- they are assumptions, applied to the same evidence.
Deliver the probabilities with submit_cells, in as many calls as you like: any
subset of the {cells} question x horizon cells per call, each cell with a
probability in [0,1] under each of the {k} conditions
({total} probabilities, keyed by condition id); a later call for a cell
replaces the earlier one. Then call submit_forecast ONCE,
with{extra} a 3-6 sentence rationale covering the whole set, the key sources
you relied on (only pages you read), and any cells not yet delivered. After it is accepted you will be asked one more thing, per question: a short
rationale for its numbers naming the mechanism at that severity and the anchor
you used, the sources that mattered most to it, and the assumption you are least
sure of -- research with those questions in mind."""

# The framing lines are ours; the instruction, the unconditional wording, the
# definitions and every policy description are LEAP's, verbatim. Nothing here
# says how the scenarios relate to each other or to any question.
SCENARIOS_BLOCK = """
===== CONDITIONS =====

Each question x horizon cell takes {k} probabilities, keyed by the condition ids
below.

{instruction}

{definitions}
Horizon: {horizon}

--- {uncond_key} ---
Unconditional: {unconditional}
{policy_blocks}
=====
"""

SCENARIO_ITEM = """
--- {id} ---
{label}{tag}.
Condition: {assume}

{description}
"""

# A scenario with nothing to say beyond its clause (the self-elicited set)
# renders without the empty description's blank lines. Every LEAP scenario
# has a description, so the LEAP text is untouched.
SCENARIO_ITEM_BARE = """
--- {id} ---
{label}{tag}.
Condition: {assume}
"""

# A SELF-ELICITED set (data/eci_self_conditions.json): the model first
# forecasts a quantity -- the frontier ECI at a date, five percentiles --
# and the scenarios refer to its own answers. Same section name, so the
# head of PROMPT_JOINT still points at it; the definitions carry the history
# the model forecasts from; the two steps are numbered so the tool's
# eci_forecast field is not a surprise.
SCENARIOS_BLOCK_ELICIT = """
===== CONDITIONS =====

{definitions}

Step 1 -- {elicit}

Step 2 -- each question x horizon cell takes {k} probabilities, keyed by the
condition ids below.

{instruction}
Horizon: {horizon}

--- {uncond_key} ---
Unconditional: {unconditional}
{policy_blocks}
=====
"""

# A GROUPED set (data/combined_conditions.json, code/make_combined_conditions.py;
# Nick, 2026-08-28: one instrument carrying the policy levers AND the
# capability conditionals, never their product). The set has `groups`, each
# with its own instruction, definitions and horizon -- LEAP's text for the
# policies, the self-elicited set's for capability, both verbatim -- plus one
# `assumption` sentence of ours saying what that group holds the OTHER
# group's quantity at: policy scenarios sit on the model's own median
# capability trajectory (its eci_p50), capability scenarios under whatever
# policy it expects unconditionally. The `conditions` list stays flat and
# tags each item with its group, so the tool, the cleaner, the stamps and
# summarize() see one list of ids exactly as they do for any other set.
# Each item renders through CONDITION_ITEM / CONDITION_ITEM_BARE, so a LEAP
# policy's text inside this block is byte-identical to its text in the
# policy instrument (tests/test_conditional.py::TestCombinedSet).
PROMPT_JOINT_GROUPED = """Today is {today}.

Below are {n} forecasting questions, grouped by cause of catastrophe. Forecast
all of them together, in one pass -- and forecast every question x horizon cell
under each of the {k} conditions listed in the CONDITIONS section that follows
the questions: once unconditionally, and once under each condition in each of
its {ngroups} groups ({kinds}). Every condition is taken on its own; no
condition from one group is combined with a condition from another.

{blocks}
{scenarios}
Horizons: {horizons}. Each question names the ones it is asked over -- answer
those and no others.

Research before answering, in rounds: search for the recent developments, base
rates and expert estimates that bear on each cause of catastrophe, read the
pages that matter most, and search again on what you learn. The conditions need
no searching of their own -- they are assumptions, applied to the same evidence.
Deliver the probabilities with submit_cells, in as many calls as you like: any
subset of the {cells} question x horizon cells per call, each cell with a
probability in [0,1] under each of the {k} conditions
({total} probabilities, keyed by condition id); a later call for a cell
replaces the earlier one. Then call submit_forecast ONCE,
with{extra} a 3-6 sentence rationale covering the whole set, the key sources
you relied on (only pages you read), and any cells not yet delivered. After it is accepted you will be asked one more thing, per question: a short
rationale for its numbers naming the mechanism at that severity and the anchor
you used, the sources that mattered most to it, and the assumption you are least
sure of -- research with those questions in mind."""

VARIANT_BLOCK = """===== APPROACH =====

{text}

"""


def apply_variant(prompt, variant):
    """The standard instrument: the instruction as its own block before the research paragraph."""
    text = VARIANTS[variant]
    if not text:
        return prompt
    at = prompt.index("Research before answering, in rounds")
    return prompt[:at] + VARIANT_BLOCK.format(text=text) + prompt[at:]


# THE MINIMAL INSTRUMENT (combined-v10): the joint prompt -- every question,
# the LEAP policy and capability scenarios, the ECI step, the delivery
# mechanics -- with the guidance cut: no system prompt (one space: pi puts its
# own coding-assistant prompt in place of an empty one), no "forecasting
# questions, grouped by cause", no research paragraph, no rationale length,
# no debrief; tool descriptions that say only what a tool does; no research
# floor or coverage rule. A variant's instruction goes in as a plain
# paragraph before the delivery paragraph. The turn limit is a runaway guard
# far above any call seen (64 turns); it also keeps agent-box's nudge on, so a
# reply cut at the output limit with no submission (Opus 5.5, 2026-10-19)
# does not end the call.
#
# Since 2026-11-11 this is the Baseline condition every dashboard shares
# (fri_forecaster.baseline, packages/forecaster): the system prompt, the
# turn limit and the web_search description are read from there.
MINIMAL_SYSTEM = _baseline.SYSTEM
MINIMAL_MAX_TURNS = _baseline.MAX_TURNS
MINIMAL_JOINT_HEAD = ("forecasting questions, grouped by cause of catastrophe. Forecast\n"
                      "all of them together, in one pass -- and forecast every")
MINIMAL_JOINT_RESEARCH = re.compile(r"Research before answering, in rounds:.*?applied to the same evidence\.\n", re.S)
MINIMAL_JOINT_RATIONALE = ("a 3-6 sentence rationale covering the whole set, the key sources\n"
                           "you relied on (only pages you read), and any cells not yet delivered.")
DEBRIEF_SENTENCE = re.compile(r" ?After it is accepted you will be asked one more thing.*?"
                              r"research with those questions in mind\.", re.S)
MINIMAL_TOOLS = {"web_search": _baseline.WEB_SEARCH}


def minimal_joint_prompt(prompt, variant=DEFAULT_VARIANT):
    """The joint prompt cut to the questions, scenarios and delivery mechanics."""
    assert prompt.count(MINIMAL_JOINT_HEAD) == 1, "the joint prompt's head changed; update MINIMAL_JOINT_HEAD"
    out = prompt.replace(MINIMAL_JOINT_HEAD, "questions. Answer\nall of them -- and answer every")
    out, n = MINIMAL_JOINT_RESEARCH.subn("", out)
    assert n == 1, "the joint prompt's research paragraph changed; update MINIMAL_JOINT_RESEARCH"
    assert out.count(MINIMAL_JOINT_RATIONALE) == 1, "the joint prompt's rationale line changed"
    out = out.replace(MINIMAL_JOINT_RATIONALE, "a short rationale, the sources you used, and any cells not yet delivered.")
    out, n = DEBRIEF_SENTENCE.subn("", out)
    assert n == 1, "the debrief sentence changed; update DEBRIEF_SENTENCE"
    if VARIANTS[variant]:
        at = out.index("Deliver the probabilities with submit_cells")
        out = out[:at] + VARIANTS[variant] + "\n\n" + out[at:]
    return out


REVISION_SENTENCE = ("For the judgments you reconsidered most, say which evidence mattered and why "
                     "you moved away from the supplied forecast or kept it.")


# THE SIDE-ONLY RUN: every question x horizon cell has an accepted outcome
# and a quantity the set asks beside the grid is still open (run()). With no
# cell there is nothing to condition, so no condition is asked: the
# definitions the quantity is stated in, its own text, and the submission.
# The call runs as the Baseline loop does (run_one_joint): no question group
# to hold research to and no question to debrief.
PROMPT_SIDE = """Today is {today}.

No question x horizon cell is asked in this run. Give only the {what}
described below.

{body}

Research as you see fit. Then call submit_forecast ONCE,
with{extra} a short rationale and the key sources you relied on (only pages
you read)."""
SIDE_DELIVERY = "Research as you see fit. Then call submit_forecast ONCE"
# Conditions that hand the model an earlier grid or news about it have nothing to say here.
SIDE_UNSUPPORTED = ("prior_baseline", "news_cache", "recent_news")


def side_prompt(policies, today):
    """The prompt of a side-only run: the set's open quantities and nothing else."""
    es = set_elicits(policies)
    groups = {g["key"]: g for g in set_groups(policies)}
    parts = [_definitions(policies)]
    for e in es:
        g = groups.get(e.get("group"))
        parts.append(e["text"] if not g else
                     f"===== {g['heading']} =====\n\n"
                     + (f"{g['definitions']}\n\n" if g.get("definitions") else "")
                     + f"Your forecast -- {e['text']}")
    return PROMPT_SIDE.format(today=today.isoformat(), body="\n\n".join(parts), extra=submit_extra(policies),
                              what="forecast" if len(es) == 1 else f"{len(es)} forecasts")


# A SCOPE (2026-12, the split schedule; redlines/experiments.py): a part of
# the survey's questions, asked with no scenario and no quantity beside the
# grid. The question blocks are build_prompt's, as in every joint prompt; the
# rest is the minimal instrument's wording with the conditions taken out, so
# a scope is the minimal instrument's alone (experiments._check_scope). A
# variant's instruction goes in before the delivery paragraph, where the
# minimal instrument puts it.
PROMPT_SCOPE = """Today is {today}.

{head}

{blocks}
Horizons: {horizons}. Each question names the ones it is asked over -- answer
those and no others.

Deliver the probabilities with submit_cells, in as many calls as you like: any
subset of the {cells} question x horizon cells per call, each cell with one
probability in [0,1], keyed "{uncond_key}"; a later call for a cell
replaces the earlier one. Then call submit_forecast ONCE,
with a short rationale, the sources you used, and any cells not yet delivered."""
SCOPE_DELIVERY = "each cell with one\nprobability in [0,1], keyed"
SCOPE_UNSUPPORTED = ("prior_baseline", "news_cache", "recent_news")


def scope_set(policies):
    """The scenario set as a scope asks it: no scenario, nothing beside the grid."""
    return dict(policies, conditions=[], elicits=[], elicit=None, scope_only=True)


def scope_batch(by_group, ids):
    """The batch narrowed to the questions a scope asks, groups kept."""
    ids = set(ids)
    return {g: [q for q in qs if q["id"] in ids] for g, qs in by_group.items()}


def scope_prompt(blocks, n, cells, horizons_line, today):
    head = ("Below is 1 question. Answer it at every horizon it is asked over." if n == 1 else
            f"Below are {n} questions. Answer\nall of them: every question x horizon cell, once.")
    return PROMPT_SCOPE.format(today=today.isoformat(), head=head, blocks=blocks, horizons=horizons_line,
                               cells=cells, uncond_key=UNCONDITIONAL_KEY)


def condition_prompt(prompt, condition):
    """The joint prompt as a condition asks it: its instrument, its variant."""
    if SCOPE_DELIVERY in prompt:
        if condition["instrument"] != "minimal" or any(condition.get(k) for k in SCOPE_UNSUPPORTED):
            raise ValueError(f"condition {condition['id']} asks the whole survey; it has no scoped form")
        text, at = VARIANTS[condition["variant"]], prompt.index("Deliver the probabilities with submit_cells")
        return prompt[:at] + (text + "\n\n" if text else "") + prompt[at:]
    if SIDE_DELIVERY in prompt:
        if any(condition.get(k) for k in SIDE_UNSUPPORTED):
            raise ValueError(f"condition {condition['id']} needs question cells; it has no side-only form")
        text, at = VARIANTS[condition["variant"]], prompt.index(SIDE_DELIVERY)
        return prompt[:at] + (text + "\n\n" if text else "") + prompt[at:]
    if condition.get("prior_baseline"):
        from redlines.prior_shadow import SENTENCE, SELF_SENTENCE
        addition = SELF_SENTENCE if condition.get("prior_self") else SENTENCE
        if condition.get("recent_news"):
            from redlines.news_shadow import NEWS_SENTENCE
            addition += "\n\n" + NEWS_SENTENCE
        if condition.get("rationale_revision"):
            addition += "\n\n" + REVISION_SENTENCE
        return minimal_joint_prompt(prompt, condition["variant"]) + "\n\n" + addition + "\n"
    if condition.get("news_cache"):
        from redlines.news_shadow import NEWS_SENTENCE
        out = minimal_joint_prompt(prompt, condition["variant"])
        recent = VARIANTS["recent"]
        return out.replace(recent, recent + "\n\n" + NEWS_SENTENCE + "\n\n" + VARIANTS["ai-banned"], 1)
    if condition["instrument"] == "minimal":
        return minimal_joint_prompt(prompt, condition["variant"])
    return apply_variant(prompt, condition["variant"])


GROUP_BLOCK = """
===== {heading} =====

{instruction}

{assumption}

{definitions}{elicit}Horizon: {horizon}
{items}"""


def load_policies(path=POLICIES):
    return json.load(open(path))


# A SCENARIO SET is a JSON file in data/leap_policies.json's shape: a
# `conditioning` block (instruction, unconditional_forecast, horizon, and
# either LEAP's frontier_model or a ready `definitions` paragraph), the
# `conditions` (id, label, assume, description, optional leap_id), a `source`,
# and optionally `kind` (the noun the prompt uses: "policy"), `slug` and
# `protocol`. The LEAP set is the published one; data/eci_conditions.json
# (code/make_eci_conditions.py) is the capability set. Rendering is shared and
# the LEAP text is pinned byte-for-byte by tests/test_conditional.py.
def set_kind(policies):
    return policies.get("kind", "policy")


def set_slug(policies):
    return policies.get("slug", "leap")


def set_protocol(policies):
    return policies.get("protocol", PROTOCOL_JOINT)


def _definitions(policies):
    c = policies["conditioning"]
    return c.get("definitions") or f"Definitions. Frontier model: {c['frontier_model']}"


def set_elicits(policies):
    """Every quantity a set asks the model to forecast before the grid, in
    prompt order: [{key, fields, text, minimum, maximum, ...}] -- the tool
    gets one object per entry with one number per field, and the cleaner
    requires all of them. A set carries one as `elicit` (the ECI sets) or
    several as `elicits` (the axes sets, code/make_axis_conditions.py, one
    per group: `group` names the section its text renders in). Optional per
    entry: `monotone` (the fields that must be non-decreasing; default all
    of them), `bounds` ({field: [min, max]}, over the entry's minimum and
    maximum), `target_months` (a rolling date, see resolve_set)."""
    if policies.get("elicits"):
        return list(policies["elicits"])
    e = policies.get("elicit")
    return [e] if e else []


def set_elicit(policies):
    """The set's one elicited quantity, or None -- the first when it has
    several. The ECI sets have exactly one; the axes sets' readers use
    set_elicits."""
    es = set_elicits(policies)
    return es[0] if es else None


def _monotone(elicit):
    return list(elicit.get("monotone") or elicit["fields"])


def set_horizons(policies, horizons):
    """The horizons a set is asked over: the batch's, narrowed to the set's
    own `horizons` list when it carries one (the axes sets: 2030, 2050 and
    2100 only -- a level fixed at end of 2030 says nothing a six-month cell
    should be read under, and the probabilities have to fit one submission)."""
    want = policies.get("horizons")
    if not want:
        return list(horizons)
    missing = [h for h in want if h not in horizons]
    if missing:
        sys.exit(f"scenario set {set_slug(policies)!r} asks horizons {missing} "
                 f"the batch does not have ({list(horizons)})")
    return [h for h in horizons if h in want]


def set_groups(policies):
    """A grouped set's groups (key, kind, heading, instruction, assumption,
    definitions, horizon, source), in prompt order; [] for a plain set."""
    return list(policies.get("groups") or [])


def submit_extra(policies):
    es = set_elicits(policies)
    if not es:
        return ""
    parts = [f"{e['key']} ({len(e['fields'])} numbers)" for e in es]
    listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f" your {listed} and"


def add_months(d, n):
    """d + n calendar months, day clamped to the month's length -- the
    arithmetic redlines.questions.resolves_on uses for the rolling horizons,
    so a set targeting "six months from today" lands on the 6mo horizon's
    own resolution date."""
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or not y % 400) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, last))


TARGET_PLACEHOLDER = "{target_date}"


def resolve_set(policies, today):
    """A set whose elicited quantity is dated relative to the run
    (elicit.target_months) -> a copy with the date filled into every text
    (TARGET_PLACEHOLDER -> "February 28, 2027") and elicit.target_date set
    (ISO). Any other set is returned as is, untouched."""
    rolling = [e for e in set_elicits(policies) if e.get("target_months")]
    if not rolling:
        return policies
    months = {e["target_months"] for e in rolling}
    if len(months) != 1:
        sys.exit(f"scenario set {set_slug(policies)!r}: one rolling date per set, "
                 f"got {sorted(months)} months")
    import copy
    target = add_months(today, months.pop())
    text = f"{target.strftime('%B')} {target.day}, {target.year}"
    out = copy.deepcopy(policies)
    for e in (out.get("elicits") or ([out["elicit"]] if out.get("elicit") else [])):
        if e.get("target_months"):
            e["target_date"] = target.isoformat()
        e["text"] = e["text"].replace(TARGET_PLACEHOLDER, text)
    for k, v in out["conditioning"].items():
        if isinstance(v, str):
            out["conditioning"][k] = v.replace(TARGET_PLACEHOLDER, text)
    for c in out["conditions"]:
        for k in ("label", "assume", "description"):
            if isinstance(c.get(k), str):
                c[k] = c[k].replace(TARGET_PLACEHOLDER, text)
    for g in out.get("groups") or []:
        for k, v in list(g.items()):
            if isinstance(v, str):
                g[k] = v.replace(TARGET_PLACEHOLDER, text)
    return out


def _scenario_items(scenarios):
    """The per-scenario items, one rendering for every set."""
    return "".join((SCENARIO_ITEM if x.get("description") else SCENARIO_ITEM_BARE)
                   .format(id=x["id"], label=x["label"],
                           tag=f" ({x['leap_id']})" if x.get("leap_id") else "",
                           assume=x["assume"], description=x.get("description", ""))
                   for x in scenarios)


def scenarios_block_grouped(scenarios, policies):
    """The CONDITIONS section (the scenarios) of a grouped set: the shared definitions and
    Step 1 (if the set elicits), the key list, the unconditional line, then
    one block per group in the set's order -- each group's own instruction,
    our assumption sentence, its definitions and horizon, and its items."""
    c = policies["conditioning"]
    es = set_elicits(policies)
    # A set-level elicit (the combined set's ECI forecast) is Step 1 in the
    # head; a per-group elicit (the axes sets) renders inside its section,
    # after that section's definitions, which is what the forecast is of.
    shared = [e for e in es if not e.get("group")]
    per_group = {e["group"]: e for e in es if e.get("group")}
    by_group = {}
    for x in scenarios:
        by_group.setdefault(x["group"], []).append(x)
    groups = [g for g in set_groups(policies) if g["key"] in by_group]
    k = len(scenarios) + 1
    counts = ", then ".join(f"the {len(by_group[g['key']])} {g['kind']} conditions "
                            f"({g['heading']})" for g in groups)
    keyed = (f"each question x horizon cell takes {k} probabilities, keyed by the "
             f"condition ids below: {UNCONDITIONAL_KEY}, then {counts}. {c['instruction']}")
    head = f"\n===== CONDITIONS =====\n\n{_definitions(policies)}\n\n"
    if shared:
        head += "Step 1 -- " + "\n\n".join(e["text"] for e in shared) + f"\n\nStep 2 -- {keyed}\n\n"
    elif per_group:
        keys = ", ".join(e["key"] for e in es)
        head += (f"Step 1 -- each section below first asks for your own forecast of the "
                 f"quantity its conditions are levels of; give them as {keys}.\n\n"
                 f"Step 2 -- {keyed}\n\n")
    else:
        head += f"{keyed[0].upper()}{keyed[1:]}\n\n"
    head += f"--- {UNCONDITIONAL_KEY} ---\nUnconditional: {c['unconditional_forecast']}\n"
    body = "".join(GROUP_BLOCK.format(heading=g["heading"], instruction=g["instruction"],
                                      assumption=g["assumption"],
                                      definitions=f"{g['definitions']}\n" if g.get("definitions") else "",
                                      elicit=(f"Your forecast -- {per_group[g['key']]['text']}\n\n"
                                              if g["key"] in per_group else ""),
                                      horizon=g["horizon"], items=_scenario_items(by_group[g["key"]]))
                   for g in groups)
    return f"{head}{body}\n=====\n"


def scenarios_block(scenarios, policies):
    if set_groups(policies):
        return scenarios_block_grouped(scenarios, policies)
    c = policies["conditioning"]
    items = _scenario_items(scenarios)
    e = set_elicit(policies)
    if e:
        return SCENARIOS_BLOCK_ELICIT.format(k=len(scenarios) + 1, instruction=c["instruction"],
                                              definitions=_definitions(policies), horizon=c["horizon"],
                                              elicit=e["text"], uncond_key=UNCONDITIONAL_KEY,
                                              unconditional=c["unconditional_forecast"],
                                              policy_blocks=items)
    return SCENARIOS_BLOCK.format(k=len(scenarios) + 1, instruction=c["instruction"],
                                   definitions=_definitions(policies), horizon=c["horizon"],
                                   uncond_key=UNCONDITIONAL_KEY,
                                   unconditional=c["unconditional_forecast"],
                                   policy_blocks=items)


def load_batch(ladder_path, cross_path, exclude):
    """-> (groups, {group_key: [question, ...]}, horizons, skipped)

    Every question in one call. The ladder's four causes -- each leg's rungs
    in severity order, the deaths ladder then the damages ladder -- plus the
    cross-cutting questions as their own group: they belong to no cause by
    design, since a catastrophe at 10% of population is not a rung of any
    incident type.

    No category-to-cause map any more: each ladder question names its own cause
    and each cross-cutting one names none, so the old config.BATCH_CAUSE (and
    the silent-drop bug it caused, which once lost three questions) has nothing
    left to do.
    """
    spec = json.load(open(ladder_path))
    cross = json.load(open(cross_path))["questions"]
    rung_order = [r["short"] for r in spec["rungs"]]
    # An archived spec from before 2026-10-19 has no legs: one question per rung.
    leg_order = [l["key"] for l in spec.get("legs", [])]
    horizons = sorted([h for h in spec["horizons"] if h],
                      key=lambda h: horizon_sort_key(h, spec))

    groups = [{"key": c["key"], "label": c["label"]} for c in spec["causes"]]
    by_group = {}
    for c in spec["causes"]:
        rungs = [q for q in spec["questions"] if q["cause"] == c["key"]]
        by_group[c["key"]] = sorted(rungs, key=lambda q: (leg_order.index(q["leg"]) if leg_order else 0,
                                                          rung_order.index(q["rung"])))

    skipped = []
    groups.append({"key": "crosscutting", "label": "Cross-cutting"})
    by_group["crosscutting"] = []
    for q in cross:
        if q["id"] in exclude:
            skipped.append((q["id"], "excluded by config.UNBATCHED"))
            continue
        by_group["crosscutting"].append(q)
    return groups, by_group, horizons, skipped, spec


def open_elicits(policies, today, resolved):
    """The set without the quantities whose dated target has an accepted
    outcome, and without the conditions stated in terms of one of them: a
    condition on the model's own answer (`field`), a level of the quantity
    (the condition sits in the quantity's own `group`), or a condition whose
    text, or whose group's assumption or instruction, names the quantity (the
    combined set's policy conditions are held at the model's own eci_forecast
    median). A condition is asked with the quantity it needs, or not at all;
    the callers take their scenario list from the returned set."""
    from dashboard.resolutions import Target
    policies = resolve_set(policies, today)
    asked = set_elicits(policies)
    closed = [e for e in asked if Target(e["key"], e.get("target_date") or "", 1) in resolved]
    groups = {g["key"]: g for g in set_groups(policies)}

    def needs(c, e):
        if c.get("field") and (c.get("elicit") or asked[0]["key"]) == e["key"]:
            return True
        if e.get("group") and c.get("group") == e["group"]:
            return True
        g = groups.get(c.get("group")) or {}
        texts = [c.get(k) for k in ("label", "assume", "description")] + [g.get("assumption"), g.get("instruction")]
        return any(isinstance(t, str) and e["key"] in t for t in texts)

    return dict(policies, elicits=[e for e in asked if e not in closed], elicit=None,
                conditions=[c for c in policies["conditions"] if not any(needs(c, e) for e in closed)])


def open_batch(by_group, horizons, spec, today, resolved):
    """Rolling targets use their concrete end date, not a reusable horizon label."""
    from dashboard.resolutions import Target
    selected = {}
    for group, questions in by_group.items():
        selected[group] = []
        for q in questions:
            remaining = [h for h in q["horizons"] if h in horizons and
                         Target(q["id"], resolves_on(h, today, spec), 1) not in resolved]
            if remaining:
                selected[group].append(dict(q, horizons=remaining))
    return selected


def build_prompt(groups, by_group, horizons, spec, today=None):
    """The whole set in one prompt, with each question's own resolution criteria.

    The criteria are new here. Bridget's definitions carry the measurement
    window, the but-for standard, what counts as excess mortality, the QALY
    conversion and what counts as economic damages — none of which the
    question text states, and all of which change the answer. Before the swap
    the runner sent bare question text because the retired set had no criteria
    to send.

    Shared blocks (severity, dates, the perfect-knowledge clause) are printed
    ONCE at the end rather than repeated under all 68 ladder questions, which
    would be about 200k characters of duplication and would bury the questions.
    For the same reason a group whose questions all share one criteria text
    (each incident cause: its definition is the same for every rung on both
    legs) prints it once under the group heading (2026-10-19, when the legs
    split took the per-question form past the 128 KiB a pi argument may hold);
    the cross-cutting questions keep their own criteria under each question.
    """
    today = today or date.today()
    blocks, n, cells, shared = "", 0, 0, None
    for g in groups:
        qs = by_group[g["key"]]
        if not qs:
            continue
        blocks += f"===== {g['label'].upper()} =====\n\n"
        criteria = {q.get("criteria") or "" for q in qs}
        group_criteria = next(iter(criteria)) if len(qs) > 1 and len(criteria) == 1 else ""
        if group_criteria:
            blocks += f"Resolution criteria for every question in this group:\n{group_criteria}\n\n"
        for q in qs:
            # Per-question horizons, because they genuinely differ. The
            # cross-cutting questions are not asked over a rolling window:
            # P(10% of humanity dies within six months) is noise, and Jason's
            # near-term signal lives on the incident ladder. Stating the whole
            # union grid here and filtering afterwards would still spend the
            # model's effort on the cells we then throw away.
            mine = [h for h in horizons if h in q["horizons"]]
            # The ladder's own label, verbatim: this line is part of the pinned
            # prompt text (severity_label() is the PAGE's wording).
            blocks += f"--- {q['id']} (severity: {q['severity']['label']}) ---\n"
            blocks += f"{q['text']}\n"
            blocks += f"Horizons for this question: {', '.join(mine)}\n"
            if q.get("criteria") and not group_criteria:
                blocks += f"\nResolution criteria:\n{q['criteria']}\n"
            blocks += "\n"
            shared = shared or q.get("details")
            n += 1
            cells += len(mine)
    if isinstance(shared, dict):
        blocks += "===== APPLIES TO EVERY INCIDENT QUESTION ABOVE =====\n\n"
        for k, v in shared.items():
            if v:
                blocks += f"{k.replace('_', ' ').title()}:\n{v}\n\n"
        if spec.get("instrument_version"):
            incident = next(q for qs in by_group.values() for q in qs
                            if q.get("category") == "incident")
            windows = counting_windows(incident, horizons, today, spec)
            blocks += "Incident onset intervals (inclusive UTC calendar dates):\n"
            for h, window in windows.items():
                blocks += f"  {h}: {window['start']} through {window['end']}\n"
            blocks += ("These are onset intervals only. Count each eligible incident's "
                       "first three years of harm, including harm after its onset deadline. "
                       "The separate catastrophe and disempowerment questions retain "
                       "their own criteria.\n\n")

    # Rolling horizons must be dated in the prompt. "6mo" alone leaves the model
    # to guess the window, and two runs a month apart would be answering
    # different questions under the same label without either saying so.
    hz = ", ".join(f"{h} ({horizon_label(h, spec, today, calendar_year_end=False)})" for h in horizons)
    return PROMPT.format(today=today.isoformat(), n=n, blocks=blocks,
                         horizons=hz, cells=cells), n, cells


def debrief_note(rows):
    """For the log: how the debrief went, from the first row."""
    st = (rows[0].get("debrief_status") if rows else None) or {}
    if not st or st.get("attempts") is None:
        return "no debrief"
    if st.get("complete"):
        return f"debrief ok ({st['attempts']} attempt(s))"
    if st.get("error"):
        return f"debrief FAILED ({st['error'][:80]})"
    return f"debrief INCOMPLETE ({len(st.get('problems') or [])} problem(s) after {st['attempts']} attempt(s))"


def clean_elicit(raw, elicit):
    """-> {field: float} with every field present and non-decreasing, else None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, dict):
        return None
    out = {}
    for f in elicit["fields"]:
        v = raw.get(f)
        if isinstance(v, str):
            try:
                v = float(v)
            except ValueError:
                return None
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return None
        out[f] = float(v)
    vals = [out[f] for f in _monotone(elicit)]
    if any(b < a for a, b in zip(vals, vals[1:])):
        return None
    bounds = elicit.get("bounds") or {}
    for f in elicit["fields"]:
        lo, hi = bounds.get(f, (elicit.get("minimum"), elicit.get("maximum")))
        if (lo is not None and out[f] < lo) or (hi is not None and out[f] > hi):
            return None
    return out


def build_prompt_joint(groups, by_group, horizons, spec, scenarios, policies, today=None):
    """The whole set, and the whole scenario set, in one prompt.

    The question blocks are exactly build_prompt's (same criteria, same shared
    blocks, same horizon line); the CONDITIONS section (the scenarios) follows them.
    -> (prompt, n_questions, n_cells) where n_cells counts question x horizon,
    not x scenario.
    """
    today = today or date.today()
    policies = resolve_set(policies, today)
    if not any(by_group.get(g["key"]) for g in groups):
        return side_prompt(policies, today), 0, 0
    # The scenarios come from the resolved set too (a rolling set's texts
    # carry the date); the caller's list only says which ones, in what order.
    by_id = {c["id"]: c for c in policies["conditions"]}
    scenarios = [by_id[c["id"]] for c in scenarios]
    base, n, cells = build_prompt(groups, by_group, horizons, spec, today)
    head = f"Today is {today.isoformat()}.\n\nBelow are {n} forecasting questions, grouped by cause of catastrophe. Forecast\nall of them together, in one pass.\n\n"
    tail_at = base.index("\nHorizons: ")
    assert base.startswith(head), "build_prompt's head changed; update build_prompt_joint"
    blocks = base[len(head):tail_at]
    if policies.get("scope_only"):
        asked = [h for h in horizons if any(h in q["horizons"] for qs in by_group.values() for q in qs)]
        hz = ", ".join(f"{h} ({horizon_label(h, spec, today, calendar_year_end=False)})" for h in asked)
        return scope_prompt(blocks, n, cells, hz, today), n, cells
    hz = ", ".join(f"{h} ({horizon_label(h, spec, today, calendar_year_end=False)})" for h in horizons)
    k = len(scenarios) + 1
    groups = set_groups(policies)
    if groups:
        present = [g for g in groups if any(c.get("group") == g["key"] for c in scenarios)]
        kinds = " and ".join(f"{g['kind']} conditions" for g in present)
        return PROMPT_JOINT_GROUPED.format(
            today=today.isoformat(), n=n, k=k, blocks=blocks, ngroups=len(present),
            kinds=kinds, extra=submit_extra(policies),
            scenarios=scenarios_block(scenarios, policies),
            horizons=hz, cells=cells, total=cells * k), n, cells
    return PROMPT_JOINT.format(today=today.isoformat(), n=n, k=k, blocks=blocks,
                               kind=set_kind(policies), extra=submit_extra(policies),
                               scenarios=scenarios_block(scenarios, policies),
                               horizons=hz, cells=cells, total=cells * k), n, cells


def _as_list(raw):
    """A grid delivered as a JSON string (some models stringify the array)
    parsed to a list; anything that is not a list becomes []."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    return raw if isinstance(raw, list) else []


def clean_forecasts_joint(raw, allowed, horizons, scenario_ids):
    """-> {scenario key: {question_id: [{horizon, probability}, ...]}}, or None.

    A grid handed back as a JSON string is parsed (Fable 5 has done it); a
    partial grid is kept, since every downstream audit tolerates gaps; a cell
    whose probabilities object lacks a scenario keeps the scenarios it has. Keys are UNCONDITIONAL_KEY and
    the scenario ids.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, list):
        return None
    keys = [UNCONDITIONAL_KEY] + list(scenario_ids)
    out = {k: {} for k in keys}
    for f in raw:
        if not isinstance(f, dict):
            continue
        q, h, ps = f.get("question_id"), f.get("horizon"), f.get("probabilities")
        if isinstance(ps, str):
            try:
                ps = json.loads(ps)
            except json.JSONDecodeError:
                continue
        if q not in allowed or h not in allowed[q] or not isinstance(ps, dict):
            continue
        for k in keys:
            p = ps.get(k)
            if isinstance(p, (int, float)) and not isinstance(p, bool):
                out[k].setdefault(q, {})[h] = p
    out = {k: {q: [{"horizon": h, "probability": p} for h, p in sorted(v.items())]
               for q, v in grid.items()}
           for k, grid in out.items() if grid}
    return out or None


def coverage_line(rows):
    """'coverage ai:1 bio:1 ...' from a call's recorded evidence, for the log."""
    cov = research_coverage([e for r in rows for e in (r.get("evidence") or [])])
    return "coverage " + " ".join(f"{k}:{n}" for k, n in cov.items()) if cov else "coverage none"


def run_one_joint(label, model_id, groups, by_group, horizons, run_id, retries, spec,
                  scenarios, policies, condition, experiment, arm=None, panel=None, today=None):
    """One strictly-blind Forecast-in-Environment workspace call: the full
    instrument, as `condition` (redlines.experiments) asks it.
    -> rows, one per (question, scenario)."""
    today = today or datetime.now(timezone.utc).date()
    variant = condition["variant"]
    # A side-only call (no open cell, PROMPT_SIDE) asks the set's open
    # quantities under no condition.
    side = not any(by_group.get(g["key"]) for g in groups)
    policies = resolve_set(policies, today)
    if side and not set_elicits(policies):
        raise ValueError("no open question cell and no open elicited quantity: there is nothing to ask")
    workspace_mode.check_condition_supported(condition, side_only=side)
    scenarios = [] if side else [c for c in policies["conditions"] if c["id"] in {x["id"] for x in scenarios}]
    prompt, n, want_cells = build_prompt_joint(groups, by_group, horizons, spec,
                                               scenarios, policies, today)
    prompt = condition_prompt(prompt, condition)
    # A condition's URL guard goes to THIS call's tool processes through the
    # loop's `env` (redlines/pi_loop.py -> agent-box harness.run), never into
    # os.environ, which every worker shares. A guard set in the process
    # environment (an unpublished run; main() gates it) reaches every call
    # through agent-box and redlines.tools alike. Either way a guarded row
    # says so (`url_block_patterns`).
    own_guard = condition["url_block_patterns"]
    guard = own_guard or os.environ.get(BLOCK_ENV) or None
    # The search backend goes the same way. A row that is not on Tavily says so (`search`).
    search = condition.get("search") or DEFAULT_SEARCH
    extra = {**({"url_block_patterns": guard} if guard else {}),
             **({"search": search} if search != "tavily" else {}),
             # Not in the published number: redlines.runlog.pooled_rows.
             **({"pooled": False} if not condition["pooled"] else {}),
             # The part of the survey this call asked, when not all of it
             # (redlines.experiments.asking; redlines.runlog.is_partial).
             **({"scope": condition["asks"]} if condition.get("asks", experiments.FULL) != experiments.FULL else {})}
    call_env = {**({BLOCK_ENV: own_guard} if own_guard else {}),
                SEARCH_ENV: search}
    block = scenarios_block(scenarios, policies)
    sha = hashlib.sha256(block.encode()).hexdigest()
    scenario_ids = [c["id"] for c in scenarios]
    stamps = {UNCONDITIONAL_KEY: None}
    # A grouped set stamps each scenario with its group and the group's own
    # source (LEAP's wave for a policy, the ECI set's for a capability level).
    cgroups = {g["key"]: g for g in set_groups(policies)}
    for c in scenarios:
        g = cgroups.get(c.get("group")) if cgroups else None
        stamps[c["id"]] = {"id": c["id"], "leap_id": c.get("leap_id"), "label": c["label"],
                           "source": ((g or {}).get("source") or {}).get("wave") or policies["source"]["wave"],
                           "sha256": sha, "set": set_slug(policies),
                           **({"group": c["group"]} if cgroups else {})}
    qids = [q["id"] for g in groups for q in by_group[g["key"]]]
    allowed = {q["id"]: {h for h in horizons if h in q["horizons"]}
               for g in groups for q in by_group[g["key"]]}
    want = want_cells * (len(scenarios) + 1)
    elicits = set_elicits(policies)
    ws_files, ws_survey_spec = workspace_mode.build_workspace_files(
        today=today,
        inline_prompt=prompt,
        groups=groups,
        by_group=by_group,
        horizons=horizons,
        spec=spec,
        scenarios=scenarios,
        policies=policies,
        condition=condition,
        elicits=elicits,
        side_only=side,
    )
    ws_files_sha = workspace_mode.readonly_files_sha256(ws_files)
    recorded_prompt = workspace_mode.build_workspace_prompt(
        today,
        variant=variant,
        elicit_keys=[e["key"] for e in elicits],
        side_only=side,
    )
    extra["execution_mode"] = "workspace"
    extra["survey_sha256"] = ws_files_sha[workspace_mode.SURVEY_MD_FILE]
    grids, answer, evidence, attempts, elicited = None, {}, [], 0, None
    submit_summary = None
    usage = {}   # the whole call's tokens and price, retries included
    delivery = {"mode": "workspace", "forecast_file": workspace_mode.FORECAST_FILE, "cells_in_workspace": 0}
    from dashboard import resolutions
    targets = {resolutions.Target(qid, resolves_on(h, today, spec), 1)
               for qid, dates in allowed.items() for h in dates}
    targets.update(resolutions.Target(e["key"], e.get("target_date") or "", 1) for e in elicits)
    while attempts <= retries:
        if targets & resolutions.resolved_targets():
            raise ValueError("A target in the prepared AIRO prompt has resolved. Rebuild the run from the current ledger.")
        attempts += 1
        try:
            submit_summary, evidence, ws_dir = call_workspace(
                model_id,
                recorded_prompt,
                files=ws_files,
                readonly=workspace_mode.BASE_READONLY,
                submit_forecast=workspace_mode.workspace_submission_tool(),
                max_iters=(condition["max_turns"] if condition.get("max_turns") is not None
                           else workspace_mode.DEFAULT_MAX_TURNS),
                usage=usage,
                **({"env": call_env} if call_env else {}),
            )
            ws_data = workspace_mode.load_workspace_forecast(ws_dir, ws_survey_spec)
            ws_rationale = (ws_data.get("rationale") or "").strip()
            sub_rationale = (submit_summary.get("rationale") or "").strip() if isinstance(submit_summary, dict) else ""
            ws_sources = ws_data.get("key_sources")
            sub_sources = submit_summary.get("key_sources") if isinstance(submit_summary, dict) else None
            answer = {
                "rationale": ws_rationale or sub_rationale,
                "key_sources": ws_sources if (isinstance(ws_sources, list) and ws_sources) else (sub_sources or []),
            }
            if not side:
                answer["forecasts"] = ws_data.get("forecasts")
            for e in elicits:
                answer[e["key"]] = ws_data.get(e["key"])
            delivery = {
                "mode": "workspace",
                "forecast_file": workspace_mode.FORECAST_FILE,
                "cells_in_workspace": len(answer.get("forecasts") or []),
            }
        except Exception as exc:
            # A provider error or a call that never submitted: worth the same
            # retry budget as a short grid, and just as visible in the log.
            if attempts > retries:
                raise
            print(f"  retry {label:16} attempt {attempts}: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        grids = clean_forecasts_joint(answer.get("forecasts"), allowed, horizons, scenario_ids)
        got = sum(len(v) for g in (grids or {}).values() for v in g.values())
        elicited = ({e["key"]: clean_elicit(answer.get(e["key"]), e) for e in elicits}
                    if elicits else None)
        if (side or grids and got >= 0.9 * want) and (not elicits or all(elicited.values())):
            break
        print(f"  retry {label:16} attempt {attempts}: {got}/{want} cells x (unconditional + scenarios)"
              + "".join(f", {k} {'ok' if v else 'missing/unordered'}"
                        for k, v in (elicited or {}).items()))
    # No forecasts after every attempt is a failed call, not rows of nulls
    # (2026-10-14: a 0/574 call was logged as done).
    if not grids and not (side and elicited and all(elicited.values())):
        raise RuntimeError(f"no forecasts after {attempts} attempt(s)")
    # Stamp each scenario with the level it names in this call: a fixed
    # level carries its own `value` (the axes sets); a scenario on the
    # model's own number (`field`) takes what it gave for that field of its
    # elicit -- the set's one, or the one the scenario's `elicit` names.
    for c in scenarios:
        if c.get("value") is not None:
            stamps[c["id"]]["value"] = c["value"]
        elif c.get("field"):
            key = c.get("elicit") or (elicits[0]["key"] if elicits else None)
            stamps[c["id"]]["value"] = ((elicited or {}).get(key) or {}).get(c["field"])
    hits = sum(len((e.get("result") or {}).get("results") or [])
               for e in evidence if e.get("tool") == "web_search")
    # Cited but not read (the source-quality pass, 2026-09-02 evening): the
    # key sources the model lists that no read_page call in this call fetched.
    read = {(e.get("args") or {}).get("url") for e in evidence if e.get("tool") == "read_page"}
    unread = [u for u in (answer.get("key_sources") or []) if isinstance(u, str) and u not in read]
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    call_id = (f"{run_id}:{set_slug(policies)}:{arm}:{label}"
               + (f":{condition['id']}" if condition["id"] != DEFAULT_VARIANT else ""))
    rows, first = [], True
    for key in [UNCONDITIONAL_KEY] + scenario_ids:
        grid = (grids or {}).get(key) or {}
        for g in groups:
            for q in by_group[g["key"]]:
                rows.append({
                    "run_id": run_id, "elicited_at": stamp,
                    "question_id": q["id"], "model": model_id, "label": label,
                    "forecasts": grid.get(q["id"]),
                    "rationale": answer.get("rationale"),
                    "key_sources": answer.get("key_sources"),
                    "grounded": hits > 0, "search_hits": hits,
                    "evidence": evidence if first else [],
                    # What the call cost, on the same row as its evidence
                    # (pi's, redlines.pi_loop): turns, tokens, cost_usd.
                    "usage": usage if first else None,
                    # Workspace delivery metadata and which cited sources were never read.
                    "delivery": dict(delivery) if first else None,
                    "unread_sources": unread if first else None,
                    "debrief": None,
                    "debrief_status": {"complete": None, "attempts": None, "problems": None, "error": None} if first else None,
                    "resolves_on": {h: resolves_on(h, today, spec) for h in horizons},
                    "run_date": today.isoformat(),
                    "instrument_version": spec.get("instrument_version"),
                    **({"resolution_snapshot": spec["resolution_snapshot"]} if "resolution_snapshot" in spec else {}),
                    "counting_window": counting_windows(q, horizons, today, spec),
                    "prompt_sha256": hashlib.sha256(recorded_prompt.encode()).hexdigest(),
                    "prompt": recorded_prompt if first else None,
                    "system_prompt": MINIMAL_SYSTEM if first else None,
                    "survey_md": ws_files[workspace_mode.SURVEY_MD_FILE] if first else None,
                    "workspace_files_sha256": ws_files_sha if first else None,
                    "submit_summary": submit_summary if first else None,
                    "protocol": set_protocol(policies),
                    "scenario_set": set_slug(policies),
                    "call_id": call_id, "attempts": attempts,
                    "batch_size": len(qids),
                    "cause": q.get("cause"), "group": g["key"],
                    "asked_horizons": q.get("horizons"),
                    "raw_forecasts": (None if grids else answer.get("forecasts")) if first else None,
                    "scenario": stamps[key],
                    # The elicited quantity (a self-conditioned set), on every
                    # row of the call; None for other sets.
                    "elicited": ({**elicited,
                                  # The rolling date when the set has one, else
                                  # the first quantity's; every quantity's under
                                  # `targets`.
                                  "target_date": next((e.get("target_date") for e in elicits
                                                       if e.get("target_months")),
                                                      elicits[0].get("target_date")),
                                  "targets": {e["key"]: e.get("target_date") for e in elicits}}
                                 if elicits else None),
                    # The experiment and the condition this call ran under
                    # (redlines.experiments), and a hash of the condition's
                    # settings: two rows with the same id and different
                    # settings are different conditions.
                    "experiment": experiment, "condition": condition["id"],
                    "condition_sha256": condition["sha256"], "arm": arm,
                    # Which prompt variant asked (VARIANTS); "none" adds nothing.
                    "variant": variant,
                    # Which scenarios this call was asked, so a partial
                    # submission is visibly partial.
                    "joint_scenarios": [UNCONDITIONAL_KEY] + scenario_ids,
                    # Which model set this call belongs to -- for the ECI
                    # panel, which snapshot chose it (redlines.registry).
                    "panel": panel,
                    **extra,
                })
                first = False
    if side:
        # One row per call, with no question: the quantities, and what the
        # call ran under. execute_calls keeps it out of the unconditional
        # series, and run() out of the instrument log.
        rows.append({
            "run_id": run_id, "elicited_at": stamp, "side_only": True,
            "question_id": None, "model": model_id, "label": label, "forecasts": None,
            "rationale": answer.get("rationale"), "key_sources": answer.get("key_sources"),
            "grounded": hits > 0, "search_hits": hits, "evidence": evidence, "usage": usage,
            "unread_sources": unread, "run_date": today.isoformat(),
            "instrument_version": spec.get("instrument_version"),
            **({"resolution_snapshot": spec["resolution_snapshot"]} if "resolution_snapshot" in spec else {}),
            "prompt_sha256": hashlib.sha256(recorded_prompt.encode()).hexdigest(), "prompt": recorded_prompt,
            "system_prompt": MINIMAL_SYSTEM,
            "survey_md": ws_files[workspace_mode.SURVEY_MD_FILE],
            "workspace_files_sha256": ws_files_sha,
            "submit_summary": submit_summary,
            "protocol": set_protocol(policies),
            "scenario_set": set_slug(policies), "call_id": call_id, "attempts": attempts,
            "batch_size": 0, "scenario": None,
            "elicited": {**elicited,
                         "target_date": next((e.get("target_date") for e in elicits if e.get("target_months")),
                                             elicits[0].get("target_date")),
                         "targets": {e["key"]: e.get("target_date") for e in elicits}},
            "experiment": experiment, "condition": condition["id"],
            "condition_sha256": condition["sha256"], "arm": arm, "variant": variant,
            "joint_scenarios": [], "panel": panel, **extra,
        })
    return rows


def usage_line(rows):
    """A call's cost for the log, from the usage on its first row."""
    u = (rows[0].get("usage") if rows else None) or {}
    if not u:
        return "usage unknown"
    s = (f"{u.get('turns', 0)} turns, {u.get('input_tokens', 0) / 1000:.0f}k in / "
         f"{u.get('output_tokens', 0) / 1000:.1f}k out")
    if u.get("reasoning_tokens"):
        s += f" ({u['reasoning_tokens'] / 1000:.1f}k reasoning)"
    cost, unpriced = u.get("cost_usd"), u.get("unpriced_turns")
    s += f", ${cost:.2f}" if cost is not None else ", unpriced"
    if unpriced and cost is not None:
        s += f" (+{unpriced} unpriced turn(s))"
    return s


def tally_spend(spent, rows):
    return spent + (((rows[0].get("usage") if rows else None) or {}).get("cost_usd") or 0.0)


def select_models(model_set, args):
    """The models to call, and the provenance stamp their rows carry.

    The default set is Rule B (redlines.registry.live_panel): top k by ECI,
    at most one model per developer lab, with H=5 ECI weights. When 1+ top-k
    labs lack a direct API key, alerts on missing keys and runs on the
    remaining keyed labs from the top-k roster (never backfilling a 5th lab)
    with renormalized H=5 weights.
    """
    if model_set == PANEL_SET:
        live_members, prov = live_panel(alert_deployment="airo")
        models = [(m["label"], m["litellm_id"]) for m, _, _ in live_members]
    else:
        models = MODEL_SETS[model_set]()
        prov = panel_provenance(model_set)
    if prov.get("members"):
        if prov.get("weighting"):
            print(f"    panel {prov['set']} ({prov.get('rule')}, H={prov['weighting']['half_life']:g}): "
                  f"top {prov['k']} by ECI, snapshot {prov['snapshot']} ({prov['age_days']} days old): "
                  + ", ".join(f"{m['label']} {m['eci']:g} (w={m['weight']:.3f})" for m in prov["members"]))
        else:
            print(f"    panel {prov['set']}: top {prov['k']} by ECI, snapshot {prov['snapshot']} "
                  f"({prov['age_days']} days old): "
                  + ", ".join(f"{m['label']} {m['eci']:g}" for m in prov["members"]))
    else:
        print(f"    model set {prov['set']}: " + ", ".join(l for l, _ in models))
    if args.models:
        want = {m.strip().lower() for m in args.models.split(",")}
        have = [l for l, _ in models]
        models = [(l, m) for l, m in models if l.lower() in want]
        if not models:
            sys.exit(f"--models {args.models!r} matched none of {have}")
    if args.smoke:
        models = models[:1]
    if model_set == PANEL_SET:
        stamp = {
            "set": prov["set"],
            "rule": prov["rule"],
            "k": prov["k"],
            "snapshot": prov["snapshot"],
            "weighting": prov["weighting"],
            "members": [
                {"label": m["label"], "lab": m["lab"], "eci": m["eci"], "rank": m["rank"], "weight": m["weight"]}
                for m in prov["members"]
            ],
        }
        if prov.get("missing_keys"):
            stamp["missing_keys"] = [
                {"model": mk["model"], "lab": mk["lab"], "eci": mk["eci"], "env_vars": list(mk["env_vars"])}
                for mk in prov["missing_keys"]
            ]
    else:
        stamp = {k: v for k, v in prov.items() if k in ("set", "k", "snapshot")}
    return models, stamp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--experiment", default=experiments.PUBLISHED,
                    help="the experiment to run: experiments/<name>.toml, or a path to one "
                         "(default: airo, the published series; redlines/experiments.py)")
    ap.add_argument("--condition", action="append", default=[],
                    help="run only this condition of the experiment (repeatable; default: all)")
    ap.add_argument("--seed-prior-baseline", action="store_true",
                    help="explicitly bootstrap prior-recent shadow from published Baseline")
    ap.add_argument("--prior-publication", default=os.environ.get("AIRO_PRIOR_PUBLICATION"),
                    help="published site directory to freeze for prior-baseline shadow")
    ap.add_argument("--news-snapshot", help="private frozen news JSON for news-cache conditions")
    ap.add_argument("--scope", help="what every condition of this run asks, whatever the schedule says: "
                                    "'full' (the whole survey) or one of the experiment's scopes "
                                    "(default: each condition's scope for today, redlines.experiments.scope_on)")
    ap.add_argument("--smoke", action="store_true",
                    help="one model only; rows go to results/experiments/")
    ap.add_argument("--models", help="comma-separated label filter")
    ap.add_argument("--retries", type=int, default=2,
                    help="re-ask when the grid comes back empty or <90%% complete")
    ap.add_argument("--out", default=None,
                    help="the unconditional slice's file (default: results/runs/<stamp>.jsonl "
                         "for the published series)")
    ap.add_argument("--conditional-out", default=None,
                    help="where the whole instrument (every scenario) is appended (default: "
                         "the scenario set's own log, results/conditional_runs_<slug>.jsonl)")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--allow-ungrounded", action="store_true",
                    help="allow runs without the selected search API keys")
    ap.add_argument("--dry-run", action="store_true",
                    help="print each condition's prompt and exit; no model is called")
    ap.add_argument("--date", type=date.fromisoformat,
                    help="with --dry-run: the prompts as of this UTC date (default: today)")
    ap.add_argument("--finish-refused", metavar="RUN_ID",
                    help="settle a saved published run in which a provider refused one model: drop that model, "
                         "reweight the rest and exit. No model is called")
    # Deprecated no-op kept for compatibility; blind workspace mode is always active.
    ap.add_argument("--workspace", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.finish_refused:
        return finish_refused(args.finish_refused, experiments.load(args.experiment))
    if args.date and not args.dry_run:
        sys.exit("--date is for --dry-run: a run is made on the day it is made")
    try:
        exp = experiments.load(args.experiment)
    except (OSError, ValueError) as e:
        sys.exit(f"experiment {args.experiment!r}: {e}")
    unknown = [c for c in args.condition if c not in exp["conditions"]]
    if unknown:
        sys.exit(f"unknown --condition {unknown}; {exp['name']} has {', '.join(exp['conditions'])}")
    conditions = [exp["conditions"][c] for c in (args.condition or exp["conditions"])]
    if args.scope and args.scope != experiments.FULL and args.scope not in exp["scopes"]:
        sys.exit(f"unknown --scope {args.scope!r}; {exp['name']} has "
                 f"{', '.join([experiments.FULL, *exp['scopes']])}")
    # One run writes one scenario set's rows to one place: conditions that ask
    # different sets, or publish differently, run as separate invocations.
    if len({c["scenarios"] for c in conditions}) > 1 or len({c["publish"] for c in conditions}) > 1:
        sys.exit("refusing: these conditions ask different scenario sets or publish differently; "
                 "run each group with its own --condition list")
    publish = conditions[0]["publish"] and not args.smoke
    # A URL guard in the PROCESS environment reaches every call (agent-box
    # hands its environment to the tool processes; redlines.tools reads it
    # in-process), so it belongs to an unpublished run, never the series: a
    # condition's own guard travels per call (url_block_patterns). A bad
    # pattern fails now rather than on the first paid tool call.
    if os.environ.get(BLOCK_ENV):
        if publish and not args.dry_run:
            sys.exit(f"{BLOCK_ENV} is set: a URL-guarded run must not publish, so its rows never "
                     "join the series and say so. A condition's own guard travels per call "
                     "(url_block_patterns).")
        try:
            check_patterns(os.environ[BLOCK_ENV])
        except re.error as e:
            sys.exit(f"{BLOCK_ENV}: bad pattern: {e}")
    override = search_name()
    if override != DEFAULT_SEARCH:
        if publish and not args.dry_run:
            sys.exit(f"{SEARCH_ENV} is set: a run with a search override must not publish.")
        conditions = [
            dict(c, search=override, sha256=experiments.condition_sha256(dict(c, search=override)))
            if c["search"] == DEFAULT_SEARCH else c
            for c in conditions
        ]
    path = os.path.join(ROOT, conditions[0]["scenarios"])
    # The combined instrument asks models to forecast and condition on frontier
    # ECI. Refuse to run it against a stale frontier history or a scenario
    # set not generated from the newest Epoch snapshot
    # (code/check_eci_snapshot.py; code/cron_run.sh fetches and regenerates
    # before every run). A dry run calls no model and prints the prompt as it
    # stands, so it is not gated.
    if not args.dry_run and os.path.abspath(path) == os.path.abspath(COMBINED):
        subprocess.run([sys.executable, os.path.join(ROOT, "code", "check_eci_snapshot.py")],
                       check=True)
    return run(args, exp, conditions, path, publish)


def run(args, exp, conditions, path, publish):
    """Each condition's calls: the whole instrument per call, one call per
    model per repeat. Unconditional slice -> out; every row -> cond_out."""
    today = getattr(args, "date", None) or datetime.now(timezone.utc).date()
    policies = load_policies(path)
    scenarios = list(policies["conditions"])
    published_set = os.path.abspath(path) in {os.path.abspath(p) for p in PUBLISHED_SETS}
    slug, proto = set_slug(policies), set_protocol(policies)
    if args.out and os.path.abspath(args.out) == os.path.abspath(RUNLOG):
        sys.exit("refusing: never append to the shared tracked log; the series "
                 "is one dated file per run under results/runs/ (see cron_run.sh)")
    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%MZ")
    if not publish:
        # An unpublished condition, or a smoke, is not the series: its rows go
        # to results/experiments/, so a hand run never appends to results/runs/
        # or the instrument logs the dashboard reads (and never trips the launch
        # validator's one-call-per-cell check on the next real run's date).
        tag = f"smoke-{exp['name']}" if args.smoke else exp["name"]
        exp_dir = os.path.join(ROOT, "results", "experiments")
        out = args.out or os.path.join(exp_dir, f"{tag}-{run_id}.jsonl")
        cond_out = args.conditional_out or os.path.join(exp_dir, f"{tag}-{run_id}-instrument.jsonl")
        for p in (out, cond_out):
            ap_ = os.path.abspath(p)
            if ap_.startswith(os.path.abspath(RUNS_DIR) + os.sep) or \
                    os.path.basename(ap_).startswith("conditional_runs"):
                sys.exit(f"refusing: an unpublished run must not write to {p}; "
                         "that is a published log (default: results/experiments/)")
    elif published_set:
        out = args.out or os.path.join(RUNS_DIR, f"{run_id}.jsonl")
        # The LEAP set's instrument log is the original one; every other
        # published set keeps a log named by its slug (the tabs know both).
        cond_out = args.conditional_out or (
            CONDITIONAL_LOG if os.path.abspath(path) == os.path.abspath(POLICIES)
            else os.path.join(ROOT, "results", f"conditional_runs_{slug}.jsonl"))
    else:
        # Another scenario set is another instrument: its unconditional slice
        # is not the published series and its rows are not the policy panel's.
        # Both land beside the policy files, named by the set, unless told
        # otherwise -- and never in the series' places.
        out = args.out or os.path.join(ROOT, "results", f"{slug}_runs", f"{run_id}.jsonl")
        cond_out = args.conditional_out or os.path.join(ROOT, "results",
                                                        f"conditional_runs_{slug}.jsonl")
        for p in (out, cond_out):
            ap_ = os.path.abspath(p)
            if ap_ == os.path.abspath(CONDITIONAL_LOG) or ap_.startswith(os.path.abspath(RUNS_DIR) + os.sep):
                sys.exit(f"refusing: scenario set {slug!r} ({proto}) must not write to "
                         f"{p}; that is the published series/panel log")
    if os.path.abspath(cond_out) == os.path.abspath(out):
        sys.exit("--conditional-out must differ from --out")
    groups, by_group, horizons, skipped, spec = load_batch(LADDER, CROSS, UNBATCHED)
    horizons = set_horizons(policies, horizons)
    from dashboard import resolutions
    seq, resolved = resolutions.forecast_snapshot()
    if resolved:
        by_group = open_batch(by_group, horizons, spec, today, resolved)
        policies = open_elicits(policies, today, resolved)
        scenarios = list(policies["conditions"])
        spec["resolution_snapshot"] = seq
        if not any(by_group.values()):
            # Nothing is open only when the quantities asked beside the grid are closed too.
            if not set_elicits(policies):
                return resolutions.no_open_targets()
            # SIDE-ONLY (PROMPT_SIDE): no cell, so no condition; the rows are
            # not grid rows and go to a log of their own, never into the
            # series or the instrument log the panels read.
            policies, scenarios = dict(policies, conditions=[]), []
            conditions = [c for c in conditions if not any(c.get(k) for k in SIDE_UNSUPPORTED)]
            if not conditions:
                return resolutions.no_open_targets()
            out = os.devnull
            if os.path.basename(cond_out).startswith("conditional_runs"):
                cond_out = os.path.join(os.path.dirname(cond_out), f"side_runs_{slug}", f"{run_id}.jsonl")
    # WHAT EACH CONDITION ASKS TODAY (redlines.experiments.scope_on): the whole
    # survey, or a scope -- some of its questions, with no scenario. `parts`
    # holds what a scope's calls are handed in place of the whole survey's
    # batch, scenarios and set.
    side_only = not any(by_group.values())
    conditions = [experiments.asking(exp, c, getattr(args, "scope", None) or experiments.scope_on(exp, c, today))
                  for c in conditions]
    parts = {}
    for c in conditions:
        scope = c["asks"]
        if scope == experiments.FULL or scope in parts:
            continue
        ids = experiments.scope_questions(exp, scope, [q["id"] for qs in by_group.values() for q in qs])
        parts[scope] = (scope_batch(by_group, ids), [], scope_set(policies))
    # A scope with no open question has nothing to ask (a side-only run asks
    # only the whole survey's open quantities).
    empty = {s for s, (batch, _, _) in parts.items() if not any(batch.values())}
    for c in conditions:
        if c["asks"] in empty:
            print(f"    SKIP condition {c['id']}: scope {c['asks']} has no open question")
    conditions = [c for c in conditions if c["asks"] not in empty]
    if not conditions:
        return resolutions.no_open_targets()
    if side_only and not any(c["asks"] == experiments.FULL for c in conditions):
        return resolutions.no_open_targets()

    def part(c):
        return parts.get(c["asks"], (by_group, scenarios, policies))

    try:
        for c in conditions:
            workspace_mode.check_condition_supported(c, side_only=side_only)
    except ValueError as e:
        sys.exit(str(e))
    prompt, n, cells = build_prompt_joint(groups, by_group, horizons, spec, scenarios,
                                          policies, today)
    for el in set_elicits(resolve_set(policies, today)):
        print(f"    elicits {el['key']} {el['fields']} for {el.get('target_date')}"
              + (f" (run date + {el['target_months']} months)" if el.get("target_months") else ""))
    if args.dry_run:
        for c in conditions:
            batch, asked, its_set = part(c)
            resolved_set = resolve_set(its_set, today)
            c_elicits = set_elicits(resolved_set)
            c_side = not any(batch.get(g["key"]) for g in groups)
            c_scenarios = [] if c_side else [x for x in resolved_set["conditions"] if x["id"] in {y["id"] for y in asked}]
            p, qn, qcells = build_prompt_joint(groups, batch, horizons, spec, asked, its_set, today)
            p = condition_prompt(p, c)
            ws_files, _ = workspace_mode.build_workspace_files(
                today=today,
                inline_prompt=p,
                groups=groups,
                by_group=batch,
                horizons=horizons,
                spec=spec,
                scenarios=c_scenarios,
                policies=resolved_set,
                condition=c,
                elicits=c_elicits,
                side_only=c_side,
            )
            ws_p = workspace_mode.build_workspace_prompt(
                today,
                variant=c["variant"],
                elicit_keys=[e["key"] for e in c_elicits],
                side_only=c_side,
            )
            file_summary = ", ".join(f"{k}={len(v.encode('utf-8'))}B" for k, v in ws_files.items())
            print(f"##### {exp['name']} / {c['id']} [{slug}: {proto}; {condition_line(c)}; workspace/blind]: "
                  f"{qn} questions, {qcells} cells x (unconditional + {len(asked)} "
                  f"scenarios) = {qcells * (len(asked) + 1)} probabilities, "
                  f"prompt {len(ws_p)} chars, files: {file_summary} #####")
            print(ws_p)
            print(f"##### URL GUARD ({BLOCK_ENV}): "
                  f"{c['url_block_patterns'] or os.environ.get(BLOCK_ENV) or 'off'} #####")
        return
    for c in conditions:
        if c.get("news_cache") or c.get("recent_news"):
            from redlines.news_shadow import pin
            if not args.news_snapshot:
                raise ValueError("news-cache condition requires --news-snapshot")
            c["_news_snapshot"] = pin(args.news_snapshot, c["url_block_patterns"] or "")
    for c in conditions:
        if c.get("prior_baseline"):
            from redlines.prior_shadow import freeze, load_self
            if not args.prior_publication:
                raise ValueError("prior-baseline shadow requires --prior-publication")
            if os.environ.get(BLOCK_ENV):
                raise ValueError("prior-baseline shadow must run without a URL guard")
            c["_prior_snapshot"] = (load_self("results", args.prior_publication, args.seed_prior_baseline)
                                    if c.get("prior_self") else freeze(args.prior_publication, "results"))
    load_keys()
    # The key(s) of each search backend in use. Keenable needs none.
    keys = {k for c in conditions for k in required_search_keys(c["search"])}
    unset = sorted(k for k in keys if k and not os.environ.get(k))
    if unset and not args.allow_ungrounded:
        # Without search credentials every model can still answer
        # -- from parametric memory, with no current evidence -- and the run
        # looks identical from the outside. These forecasts are published under
        # a provenance line that names web search, so an ungrounded run has to
        # be an explicit choice.
        sys.exit(f"refusing to run: missing search credentials ({', '.join(unset)}).\n"
                 "  override: --allow-ungrounded")
    panels = {ms: select_models(ms, args) for ms in dict.fromkeys(c["model_set"] for c in conditions)}
    calls = [(c, f"joint#{i + 1}", label, model)
             for c in conditions for i in range(c["repeats"])
             for label, model in panels[c["model_set"]][0]]
    print(f"run {run_id} experiment {exp['name']}, protocol {proto} [set {slug}, mode workspace]: {len(calls)} calls; "
          f"the whole survey is {n} questions x {len(horizons)} horizons = {cells} cells x (unconditional + "
          f"{len(scenarios)} scenarios) = {cells * (len(scenarios) + 1)} probabilities")
    for scope, (batch, _, _) in parts.items():
        print(f"    scope {scope}: {sum(len(qs) for qs in batch.values())} question(s), unconditional only")
    for c in conditions:
        print(f"    {c['id']:12} {condition_line(c)}")
    models = {m for ms in panels.values() for m in ms[0]}
    print("    reasoning " + ", ".join(f"{l}={reasoning_for(m) or 'default'}" for l, m in sorted(models)))
    print(f"    {UNCONDITIONAL_KEY} + scenarios: {', '.join(c['id'] for c in scenarios)}")
    for g in set_groups(policies):
        print(f"      {g['key']:11} {sum(c.get('group') == g['key'] for c in scenarios)} scenarios -- {g['heading']}")
    print(f"    unconditional slice -> {out}\n    whole instrument     -> {cond_out}")
    for qid, why in skipped:
        print(f"    SKIP {qid}: {why}")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    # An instrument log named conditional_runs* is a folder of one file per
    # run (redlines.logs); any other --conditional-out is a plain file.
    if os.path.basename(cond_out).startswith("conditional_runs"):
        cond_out = str(run_file(cond_out, run_id))
    os.makedirs(os.path.dirname(os.path.abspath(cond_out)), exist_ok=True)
    execute_calls(args, exp, conditions, panels, calls, out, cond_out, groups, by_group, horizons,
                  run_id, spec, scenarios, policies, today, publish, parts=parts)
    if (os.environ.get("AIRO_PAIRED_RATIONALE") == "1" and exp["name"] == "prior-recent-shadow"
            and not publish and not args.models and not args.smoke and len(conditions) == 1):
        # The control has completed and advanced its own pointer. Reuse the original
        # in-memory inputs, panel, and question dates even if midnight has passed.
        treatment = dict(conditions[0], id="prior-recent-rationale", rationale_revision=True)
        treatment["sha256"] = hashlib.sha256((conditions[0]["sha256"] + REVISION_SENTENCE).encode()).hexdigest()
        paired_calls = [(treatment, arm, label, model) for _, arm, label, model in calls]
        prefix = os.path.join(exp_dir, f"{treatment['id']}-{run_id}")
        execute_calls(args, {"name": treatment["id"]}, [treatment], panels, paired_calls,
                      prefix + ".jsonl", prefix + "-instrument.jsonl", groups, by_group, horizons,
                      run_id, spec, scenarios, policies, today, False)


def execute_calls(args, exp, conditions, panels, calls, out, cond_out, groups, by_group, horizons,
                  run_id, spec, scenarios, policies, today, publish, parts=None):
    """`parts`: {scope: (by_group, scenarios, policies)} for the calls that ask
    a scope in place of the whole survey (run())."""
    lock = threading.Lock()

    def part(c):
        return (parts or {}).get(c.get("asks"), (by_group, scenarios, policies))

    done = failed_aside = 0
    failures = []   # the pooled calls that ended without a forecast: (condition, label, exception)
    spent = 0.0
    with open(out, "a") as f, open(cond_out, "a") as fc, \
            cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(run_one_joint, label, model, groups, part(c)[0], horizons, run_id,
                          args.retries, spec, part(c)[1], part(c)[2], c, exp["name"], arm,
                          panels[c["model_set"]][1], today): (c, arm, label)
                for c, arm, label, model in calls}
        for fut in cf.as_completed(futs):
            c, arm, label = futs[fut]
            tag = f"{arm + ':' + label + ('' if c['id'] == DEFAULT_VARIANT else ':' + c['id']):32}"
            try:
                rows = fut.result()
            except Exception as e:
                # A call outside the pooled conditions (the sixth) is not in
                # the published number, so its failure does not fail the day.
                if c["pooled"]:
                    failures.append((c, label, e))
                else:
                    failed_aside += 1
                print(f"  FAIL  {tag}: {type(e).__name__}: {str(e)[:120]}"
                      + ("" if c["pooled"] else "  (not pooled: the day publishes without it)"))
                continue
            with lock:
                for r in rows:
                    fc.write(json.dumps(r) + "\n")
                    if r["scenario"] is None and not r.get("side_only"):
                        f.write(json.dumps(r) + "\n")
                f.flush(); fc.flush()
            done += 1
            got = sum(1 for r in rows if r["forecasts"])
            ev = sum(len(r["evidence"]) for r in rows)
            spent = tally_spend(spent, rows)
            print(f"  done  {tag} {got}/{len(rows)} question x scenario rows answered, {usage_line(rows)}, "
                  f"{ev} evidence, {coverage_line(rows)}, {rows[0]['attempts']} attempt(s), "
                  f"{debrief_note(rows)}")
    failed = len(failures)
    if failures and publish:
        failed = 0 if settle_refused(run_id, panels, calls, failures, (out, cond_out)) else failed
    print(f"{done} ok, {failed} failed, ${spent:.2f} priced spend -> {out} (unconditional) + {cond_out} (instrument)"
          + (f"; {failed_aside} call(s) outside the pooled conditions failed (not in the published number)"
             if failed_aside else ""))
    if not failed and not failed_aside and not args.smoke and not args.models:
        for c in conditions:
            if c.get("prior_self") and not c.get("rationale_revision"):
                from redlines.prior_shadow import save_self
                save_self(out, run_id, c, panels[c["model_set"]][0], "results")
    if failed or (not publish and failed_aside):
        # A standalone unpublished shadow must report failure to its scheduler;
        # unpooled failures inside a published group still do not fail the day.
        # An incomplete panel cannot be published (code/validate_launch_run.py
        # needs every call of the date but those settle_refused settled), so the
        # run is a failure, not a partial success, and cron_run.sh does not
        # publish it.
        sys.exit(1)


def settle_refused(run_id, panels, calls, failures, paths):
    """A published run with failed pooled calls: when they are all one model's
    and its provider refused them, keep that model on its finished prompts or
    drop it from the whole run, as fri_forecaster.refusals.settle rules, and
    restamp the run's rows. True when that completes the run; False leaves it
    failed, every row as it was."""
    sets = {c["model_set"] for c, *_ in calls if c["pooled"]}
    try:
        if len(sets) != 1:
            raise ValueError(f"the pooled conditions asked {len(sets)} model sets")
        stamp = panels[sets.pop()][1]
        bad = {label for _, label, _ in failures}
        asked, finished = saved_cells(paths[1], run_id, [c["id"] for c, *_ in calls if c["pooled"]])
        settled = refusals.settle(stamp, [(label, e) for _, label, e in failures],
                                  {label for c, _, label, _ in calls if c["pooled"] and label not in bad},
                                  asked=asked, finished=finished)
    except Exception as e:
        print(f"  the run stays failed: {type(e).__name__}: {str(e)[:600]}")
        return False
    # AIRO's stamp keeps labels only; the page names the model in full.
    record = refusals.outcome(settled)
    record["name"] = next(m["epoch_name"] for m in MODELS if m["label"] == record["label"])
    restamp(paths, run_id, settled)
    return True


def saved_cells(path, run_id, conditions):
    """What each pooled condition of a run asked, and what each model finished,
    from the run's rows: ({condition: cells}, {label: {condition: cells}}). A
    cell is one probability, (question, scenario, horizon), or one quantity
    asked beside the grid. A finished call has a row for every question it was
    asked, answered or not, so the other models' rows say what a refused call
    was asked; and conditions ask different parts of the survey (scopes), so
    cells are compared, never counted."""
    asked, finished = {c: set() for c in conditions}, {}
    with open(path) as f:
        for line in f:
            r = json.loads(line)
            if r.get("run_id") != run_id or r["condition"] not in asked:
                continue
            got = finished.setdefault(r["label"], {}).setdefault(r["condition"], set())
            at = (r["question_id"], (r.get("scenario") or {}).get("id"))
            asked[r["condition"]] |= {(*at, h) for h in r.get("asked_horizons") or () if h in r["resolves_on"]}
            got |= {(*at, x["horizon"]) for x in r.get("forecasts") or ()
                    if isinstance(x.get("probability"), (int, float)) and not isinstance(x.get("probability"), bool)
                    and math.isfinite(x["probability"]) and 0 <= x["probability"] <= 1}
            elicited = r.get("elicited") or {}
            asked[r["condition"]] |= {("elicited", key) for key in elicited.get("targets") or ()}
            got |= {("elicited", key) for key in elicited.get("targets") or () if elicited.get(key)}
    return asked, finished


def restamp(paths, run_id, panel):
    """Record `panel` on every row of the run, a dropped model's saved rows
    included: those stay in the raw log, and nothing pools them
    (redlines.runlog.pooled_rows). Each file is replaced whole or not at all."""
    for path in paths:
        if not os.path.isfile(path):   # os.devnull, on a side-only day
            continue
        tmp = f"{path}.tmp"
        with open(path) as src, open(tmp, "w") as dst:
            for line in src:
                row = json.loads(line)
                dst.write((json.dumps(dict(row, panel=panel)) if row.get("run_id") == run_id else line.rstrip("\n")) + "\n")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)


def finish_refused(run_id, exp):
    """Settle a published run that failed because its provider refused one
    model, from what it saved: no model is asked. The missing pooled calls are
    found from the run's rows, and each is judged on its newest saved attempt
    (redlines/pi_loop.py keeps one folder per attempt), matched on the survey
    file it was handed."""
    slug = set_slug(load_policies(os.path.join(ROOT, next(iter(exp["conditions"].values()))["scenarios"])))
    paths = (os.path.join(RUNS_DIR, f"{run_id}.jsonl"),
             os.path.join(ROOT, "results", f"conditional_runs_{slug}", f"{run_id}.jsonl"))
    if not os.path.isfile(paths[1]):
        sys.exit(f"--finish-refused: no saved run {paths[1]}")
    saved, surveys, stamps = set(), {}, {}
    with open(paths[1]) as f:
        for line in f:
            r = json.loads(line)
            stamps[json.dumps(r["panel"], sort_keys=True)] = r["panel"]
            saved.add((r["condition"], r["label"]))
            surveys.setdefault(r["condition"], set()).add(r["survey_sha256"])
    # A saved attempt names its call only by the survey it was handed, so no two conditions may share one.
    if len(stamps) != 1 or any(len(s) != 1 for s in surveys.values()) or len(set.union(*surveys.values())) != len(surveys):
        sys.exit("--finish-refused: the run's rows disagree on their panel, or its surveys do not tell its conditions apart")
    stamp = next(iter(stamps.values()))
    if refusals.outcome(stamp):
        print(f"run {run_id} is already settled (no change): {refusals.notice(stamp)}")
        return 0
    pooled = [c for c in exp["conditions"].values() if c["pooled"] and c["publish"]]
    unasked = [c["id"] for c in pooled if c["id"] not in surveys]
    if unasked:
        sys.exit(f"--finish-refused: no model answered {', '.join(unasked)}")
    model_of = {m["label"]: m["litellm_id"] for m in MODELS}
    calls = [(c, None, m["label"], model_of[m["label"]]) for c in pooled for m in stamp["members"]]
    missing = [(c, label, model) for c, _, label, model in calls if (c["id"], label) not in saved]
    if not missing:
        print(f"run {run_id}: every pooled call is saved; nothing to finish")
        return 0
    started = datetime.strptime(run_id, "%Y-%m-%dT%H%MZ").replace(tzinfo=timezone.utc).timestamp()
    failures = [(c, label, saved_failure(model, next(iter(surveys[c["id"]])), started)) for c, label, model in missing]
    sets = {c["model_set"] for c in pooled}
    return 0 if settle_refused(run_id, {s: (None, stamp) for s in sets}, calls, failures, paths) else 1


def saved_failure(model, survey_sha, started):
    """The exception a call ended on, from the attempts it saved the day it ran."""
    found = []
    for folder in call_folders(model):
        ns = int(folder.name.rsplit("-", 1)[1])
        survey = folder / "workspace" / workspace_mode.SURVEY_MD_FILE
        if started <= ns / 1e9 < started + 86400 and survey.is_file() \
                and hashlib.sha256(survey.read_bytes()).hexdigest() == survey_sha:
            found.append((ns, folder))
    if not found:
        return FileNotFoundError(f"{model}: no saved attempt at the missing call")
    results = [refusals.saved_result(folder) for _, folder in sorted(found)]
    return refusals.call_failure(results[-1], model=model, reason="submit_forecast not called",
                                 usages=[r["usage"] for r in results])


def condition_line(c):
    """What a condition asks, in one line, for the run log."""
    return (f"variant {c['variant']}, {c['instrument']} instrument, {c['harness']} loop, "
            f"{c['model_set']}" + (f" x{c['repeats']}" if c["repeats"] > 1 else "")
            + ("" if c["pooled"] else ", not pooled") + (", URL guard" if c["url_block_patterns"] else "")
            + (f", scope {c['asks']}" if c.get("asks", experiments.FULL) != experiments.FULL else "")
            + (", no forced-turn cap" if c.get("max_turns") == 0 else ""))


if __name__ == "__main__":
    sys.exit(main())
