# agent-box

Since 2026-10-19 this package lives in the AIRO repository ([forecastingresearch/airo](https://github.com/forecastingresearch/airo)) under `packages/forecaster`, with its history; it was split out of AIRO on 2026-10-11 as agent-box and rejoined. Install it from that checkout (`pip install -e packages/forecaster`) or from git (`pip install 'fri-forecaster @ git+https://github.com/forecastingresearch/airo#subdirectory=packages/forecaster'`).

Agentic forecasting jobs for FRI. Today this is the FRI Forecaster package
(`fri_forecaster`); the job queue it is growing into is specced in issue #1.

[pi](https://github.com/earendil-works/pi) drives the model; this package supplies the
research tools (`web_search` / `read_page`, on Tavily, Exa or Keenable), the submit tools, a research floor,
and the bookkeeping (evidence, usage, merged answer). Factored out of AIRO on 2026-10-05;
AIRO and the ForecastBench driver are its users.

How it fits with FRI's other code: **fri-utils is model identity** (immutable
`model_run_key`, the warehouse's `dim_model_run`); **this is the loop**. Single-call
baselines stay on fri-utils; agentic configurations run here.

## How it works

One forecasting call is a folder. The caller writes the inbox, pi works the question
with the tools it is given, and the answers land in the same folder, which is the outbox.

```
 caller: harness.run(model, system, prompt, output schema, tools)
   │
   ▼
 ┌─ inbox: <workdir>/attempt-N/ ──────────────────────────────────┐
 │ system.txt     the system prompt                               │
 │ prompt.txt     the question                                    │
 │ spec.json      the tools offered, the research floor, the      │
 │                shape of one answer, the answers wanted         │
 └───────────────────────────────┬────────────────────────────────┘
                                 │
                                 ▼
 ┌─ pi 1.10.0: the agent loop (model calls, retries, context) ───┐
 │ no built-in tools; its only tools come from pi_tools.ts:       │
 │   web_search, read_page ──> tool_cli.py ──> a search backend   │
 │   submit_forecast (and optionally submit_cells), locked        │
 │   until the research floor is met                              │
 └───────────────────────────────┬────────────────────────────────┘
                                 │
                                 ▼
 ┌─ outbox: the same folder ──────────────────────────────────────┐
 │ final.json     the answer (submit_forecast)                    │
 │ pieces.jsonl   answers sent along the way (submit_cells)       │
 │ events.jsonl   pi's event stream: every tool call, tokens, $   │
 │ fatal.json     only when the call was stopped: why             │
 └───────────────────────────────┬────────────────────────────────┘
                                 │
                                 ▼
 result: cells, answer, evidence (the research calls), usage
```

Every attempt gets a fresh `attempt-N` folder, so a retry never reads an older answer.

The loop has options, all off by default (the ForecastBench driver's loop); AIRO's
runner turns them on to match its own instrument. `harness.run(..., **options)`:

| option | what it does |
|---|---|
| `floor_counts="returned"` | failed research calls count toward the research floor too |
| `coverage=[keys]` | submission waits for a recent-window `web_search` tagged with each key |
| `withhold_final=True` | the submit tools are not offered at all until the floor and coverage are met |
| `warn_missing_keys=False` | the final answer is accepted as sent, with no warning about missing cells |
| `max_turns=N` | turn limit (`0` or omitted = unlimited); when `N > 0`, from turn N only `submit_forecast` is offered and asked for, for up to two more turns; a reply in prose or output-limit cutoff gets a nudge under `max_turns` or `withhold_final` (bounded to `DEAD_LIMIT` consecutive prose-only nudges when `max_turns=0`) |
| `debrief={...}` | after the answer, one more turn for a structured debrief, validated, with retries, saved to `debrief.json` |
| `flat_context=True` or `{carry, carry_chars, compact_at, keep_last, readback}` | for a call that delivers more than a context holds: keeps the latest `keep_last` (default `1`) accepted `submit_cells` delivery whole and cuts older calls down to each cell's key fields, `carry` fields, required fields, and an explicit `_omitted_by_harness` marker; returns per-cell delivery receipts (`new`/`updated`/`unchanged`), detects pure resends and stalled overwrites toward the 3-strike ledger reset, and offers a `get_cells` readback tool (unless `readback=False`) with 1-turn-delayed result pruning. Compaction is the harness's own, with no model call: the prompt again, a ledger of what is received and missing, and the `carry` fields of the received cells. More under [Long deliveries](#long-deliveries-flat_context) |
| `tool_parameters={...}` | replace a tool's parameter schema, e.g. to require a `cause` on `web_search`, or to bound a `submit_cells` call with `maxItems` (a refused call is answered with the reasons, without pi's echo of its arguments) |
| `extra_tools=[...]` | declarative dashboard-defined tools executed asynchronously via `tool_cli.py call` (with `module` or `file` handler, optional `prune_result` under `flat_context`, and `timeout_seconds`). Active during normal forecast turns only; never count toward `min_research`/`coverage` or pollute `evidence`. More under [Custom tools](#custom-tools-extra_tools) |

Whatever the options, a context pi cannot compact is compacted by the harness:
pi's own summary call is tried first, and when it fails (it shares a 13k
output cap with the model's reasoning) the conversation is replaced by the
ledger above, at the next turn's end, or once at the settle if the context was
already full. Only then is a call that cannot go on stopped, at once rather
than nudged to the turn limit: the context is still full, or three replies in
a row failed or were cut off at the output limit. A failed reply counts only
once pi's own retries of it (three, for a 429, a 529 and the like) are spent,
and only while the answer is still owed. The result's `fatal` (and
`usage["fatal"]`, and `fatal.json`) says why; the cells delivered before it
are kept. A reply that ends in a provider error does not count toward
`max_turns`.

### Long deliveries (`flat_context`)

`flat_context` is for one call that delivers more cells than a context holds
(EEAI's economy model: 1,682). What it does, beyond the table's row:

- **Delivered calls keep an intact example and mark pruned cells.** By default
  (`keep_last=1`), the most recent accepted `submit_cells` delivery stays whole
  in the conversation until a newer delivery arrives so an intact example stays
  in context. Older accepted calls (or every call when `keep_last=0`, which
  edits each reply once and never again for strict prefix caching) are cut down
  to each cell's key fields, `carry` fields, anything else the cell schema
  lists as `required`, and (when fields were omitted and the schema does not
  set `additionalProperties: false`) an explicit `_omitted_by_harness` marker
  recording that the full values are saved on disk; unaccepted cells are
  dropped. Give the cells a schema that requires only their key fields (EEAI's
  does), or the required values stay in the conversation too. Any echoed
  `_omitted_by_harness` key is stripped on ingest and never counts as a value.
  A call pi did not run (past the schema's `maxItems`, or cut off) is emptied
  immediately to `{forecasts: []}`, and its result says so. Delivered calls are
  never emptied: a model that reads its own deliveries as `{forecasts: []}`
  starts sending that (2026-12-04, 54 of 70 calls). A call whose cells all have
  keys that were not asked for is an error, cut down immediately with a
  not-saved marker.
- **Per-cell delivery receipts.** Every `submit_cells` result under
  `flat_context` reports `new`, `updated`, and `unchanged` counts plus per-cell
  `receipts` (`{key, status, stored}` with a generic summary of each stored
  field, e.g. leaf sets and numbers or character count).
- **Empty calls, pure resends, and stalled overwrites trigger resets.** A call
  with no cells, or only cells with key/marker fields, is refused and stays as
  sent. A pure identical resend (all accepted cells already saved identically
  on disk) is refused without duplicating `pieces.jsonl`, pruned immediately,
  and counts toward the same 3-in-a-row strike counter (`STRIKE_LIMIT = 3`).
  Overwrites with changed values (`new == 0, updated > 0`) are always saved on
  disk so intentional revisions work, but while cells are still missing they do
  not reset the strike counter and trigger a stall reset if the same key set is
  overwritten repeatedly (3 in a row) or 4 consecutive `submit_cells` calls add
  no new cells. A cell without values in a call that has others, or in the
  final answer, is left out (`not_accepted_without_values`) and never replaces
  a cell already received. A carried field counts as a value: a cell may be its
  rationale alone. Hitting the strike/stall limit replaces the conversation
  with the ledger and the call goes on; hitting it again with no new cell
  received since stops the call (`fatal`).
- **On-demand readback (`get_cells`).** Offered automatically under
  `flat_context` when `submit_cells` is active (disable with `readback: false`;
  never offered when `flat_context` is off). Returns full saved cells by key
  along with `missing` and `unknown` lists (capped at 16 keys and 64 KiB per
  call). Its `toolResult` stays intact for the model's next turn and is pruned
  one turn later to a short note so readbacks do not accumulate in context.
- **A reply the provider refused resets the conversation.** Anthropic's
  `stop_reason: "refusal"` (which pi reports as an error carrying the refusal's
  explanation), OpenAI's `content_filter`, Gemini's `SAFETY`: the conversation
  is replaced by the ledger and the call goes on, the fresh context Anthropic
  recommends over a retry. A refusal with no cell received since the last such
  reset, or past the turn limit, is a failed reply like any other (nudged under
  `max_turns`), and three in a row stop the call. Either kind of reset is made
  at most three times in a call.
- **A reply in prose is asked for the missing cells** (under `max_turns`): "N
  of M cells are still missing. Go on delivering them with submit_cells", and
  for `submit_forecast` only when nothing is missing.
- **`carry_chars`** is the ledger's room for each carried field, in characters
  (default 60,000; a cell's text is cut at 2,000 first). Past it every cell
  still gets its line: the longest texts are shortened to one common length and
  the short ones stay whole. Size it to the delivery, e.g. `{"carry":
  ["rationale"], "carry_chars": 240000}` for 211 rationales of about 1,100
  characters.

`usage["refusals"]` counts the replies a provider refused and `usage["refused"]`
says whether the call's last reply was one, for any caller (`harness.is_refusal`);
`usage["api_error"]` still carries the message. Under `flat_context` the
result's `delivery` also has `empty_calls`, `empty_call_resets`, `resend_calls`,
`stall_resets`, `refusals` (the
refused replies that ended a run of pi's, each answered by a reset or a nudge)
and `refusal_resets` once any of them is counted (`flat.json`), and `fatal.json`
has `refusals` and `last_refused`.

### When a provider refuses a panel member (`fri_forecaster.refusals`)

One rule for AIRO, RSI and EEAI (`settle()`). It applies when a required call is
still without a valid forecast after the dashboard's own retries, and its last
attempt ended on a reply the provider refused.

- **Keep.** If the model's finished calls together hold a forecast for every
  question, horizon and scenario the run asked, its number is the mean of those
  calls, at its normal ECI weight. Nobody is reweighted. Only AIRO asks a model
  in several calls (its five prompts), so only AIRO can keep one this way. Its
  prompts ask different parts of the survey, so the cells are compared, not the
  calls counted.
- **Drop.** If any cell has no finished forecast from it, the lab leaves the whole
  run: every question and condition is pooled over the same three labs, at their
  ECI weights renormalized to sum to 1. No other model takes the seat.

Either way the next run asks the full panel.

- Any other failure (a timeout, an API error, an invalid answer, a missing key)
  fails the run as before. So do two refused labs, a refusal on a panel that is
  already short, and a refusal beside another model's failure.
- A model that was refused and then submitted is kept.
- For a kept model the panel provenance gains `partial`: the model, its lab, the
  refusal count and category, and which calls were averaged and which refused.
- For a dropped one it gains `dropped`: the model, its lab, the refusal count
  and category, and every weight before and after. Its saved answers stay in the
  raw record and enter nothing else.
- The page shows one standardized warning toast per refusing model (`warnings()`), with a `Learn more` modal listing the recorded filters/reasons.

The forecasting service (`fri-forecastd`) does not use this: its jobs still
succeed or fail model by model.

### Custom tools (`extra_tools`)

Dashboards can declare additional Python tools on `harness.run(..., extra_tools=...)`
or `baseline.run(..., extra_tools=...)` without running a sidecar server:

```python
extra_tools = [{
    "name": "check_composed_forecast",
    "description": "Compose delivered components and inspect implied aggregates.",
    "parameters": {
        "type": "object",
        "properties": {"horizon": {"type": "string"}},
        "required": ["horizon"],
    },
    "handler": {
        "module": "my_dashboard.tools",   # imported via importlib.import_module (relative imports work)
        # or "file": "/abs/path/to/tools.py"  # loaded via spec_from_file_location
        "function": "check_composed",
        "kwargs": {"spec_path": "..."},  # optional JSON-serializable static config
    },
    "prune_result": True,    # optional (default False): 1-turn-delayed pruning under flat_context
    "timeout_seconds": 60,   # optional positive number (default 60)
}]
```

- **Startup validation.** `harness.validate_extra_tools` fails fast with `ValueError`
  on invalid schemas (`parameters` must be a JSON-serializable object schema with
  `type: "object"`), duplicate or reserved tool names (`web_search`, `read_page`,
  `submit_cells`, `submit_forecast`, `get_cells`, active `research_tools`, or the
  `debrief` tool), malformed `handler` configs (must specify exactly one of `module`
  or `file`, a valid identifier `function`, and JSON-serializable `kwargs` without
  reserved `params`/`workdir` keys), or invalid `prune_result`/`timeout_seconds`.
  Omitting `extra_tools` (or passing `[]`) leaves `spec.json` and tool registration
  unchanged.
- **Handler signature and `load_cells(workdir)`.** `pi_tools.ts` invokes each tool
  asynchronously via `tool_cli.py call` (`execFile` with `timeout` and `AbortSignal`),
  passing `{handler, params, workdir}` on stdin. The canonical handler signature is:
  ```python
  from fri_forecaster.tool_cli import load_cells

  def check_composed(params, *, workdir, spec_path):
      cells = load_cells(workdir)  # {key: cell} from pieces.jsonl + final.json
      ...
      return {"composed": ...}     # any strict JSON-serializable value (no NaN/Infinity)
  ```
  `tool_cli.py` inspects the callable's signature, so handlers that do not need the
  attempt directory may omit `workdir` (e.g. `def calc(params): ...`), and keyword-only
  `def fn(*, params, workdir, **kwargs):` is also supported. Any `print()` to stdout
  during import or execution is redirected to stderr so stdout stays clean JSON.
  `fri_forecaster.tool_cli.load_cells(workdir)` wraps `harness.collect` with
  `spec.json`'s `key_fields` and `allowed_keys`, so handlers can read freshly submitted
  cells on demand without piping large payloads over stdin.
- **Errors, timeouts, and loop rules.** Python exceptions, non-zero exits, timeouts
  (`timeout_seconds`, default `60`), aborts, and invalid JSON are caught and returned
  to the model as `{"error": "..."}` with `isError: true`, so a buggy tool never crashes
  a run. Custom tools are active during normal forecast turns only (dropped once forcing
  starts at `max_turns - 1` and during `debrief`), never count toward `min_research` or
  `coverage`, and never pollute `res["evidence"]` (which remains `RESEARCH_TOOLS`-only).
  When `prune_result: true` is set under `flat_context`, the tool's `toolResult` stays
  intact for the model's next turn and is pruned one turn later to a short placeholder
  (reusing the same 1-turn-delayed pruning mechanism as `get_cells`).

`usage["model_limits"]` is the model as pi resolved it (context window, output
limit, reasoning). pi 1.10.0 knows the panel's models including Fable 5.2,
GPT-6.3 Astra, Gemini 4 Neon and Muse Wonder; a newer id named without a
`models.json` entry runs with
the limits of its provider's default model (1M context and 128k output for
Anthropic, 272k and 128k for OpenAI, 1M and 65k for Google). An entry in a
box's `models.json` replaces all of that: without `contextWindow`, `maxTokens`
and `reasoning` it runs at 128,000, 16,384 and no reasoning, and
`usage["limits_fallback"]` and a line on stderr say so.

pi runs isolated: no built-in tools, no discovered extensions or skills, no
AGENTS.md/CLAUDE.md, so the inbox is the whole prompt.

Today each caller loops over calls itself: the ForecastBench driver makes one call per
question per model ([submissions/forecastbench/ROUND.md](../../submissions/forecastbench/ROUND.md)). Issue #1
puts a shared queue in front, **planned, not built yet**:

```
 requesters ──> inbox/<job>.json ──> workers ──> outbox/<job>/result.json ──> requesters
                                     each runs one call as above
```

## What goes in and out

A ForecastBench-style question with two resolution dates. Values are illustrative.

**In.** `prompt.txt`:

```
Today is 2026-10-11.

Question (yfinance): Will SPY's market close price be higher on the resolution date than on 2026-10-11?

Resolution criteria: Resolves to the market close price on the resolution date, from Yahoo Finance.
URL: https://finance.yahoo.com/quote/SPY
Value on 2026-10-09: 671.2 (SPY's market close on 2026-10-09.)

Give one forecast for EACH of these resolution dates (the probability the question resolves Yes when evaluated on that date): 2026-10-18, 2026-11-10
```

The harness hands pi the prompt on stdin, never as an argument (Linux allows one at most
128 KiB, and AIRO's joint prompt is past that); pi reads it as its first message, trimmed
of surrounding whitespace. `system.txt` begins *"You are a careful, calibrated forecaster…"*. `spec.json` says which
tools pi gets, how much research comes first, and what an answer looks like:

```json
{
 "research_tools": ["web_search", "read_page"],
 "min_research": 2,
 "tools": {
  "web_search": {"description": "Search the web. Returns titles, URLs, snippets and dates. …"},
  "read_page": {"description": "Read the text of one web page …"},
  "submit_forecast": {"description": "Submit your final forecasts: one {resolution_date, probability} per resolution date …"}
 },
 "cell_schema": {"type": "object", "required": ["resolution_date", "probability"],
                 "properties": {"resolution_date": {"type": "string"},
                                "probability": {"type": "number", "minimum": 0, "maximum": 1}}},
 "key_fields": ["resolution_date"],
 "allowed_keys": ["2026-10-18", "2026-11-10"]
}
```

**Out.** `final.json`, written when the model calls `submit_forecast`:

```json
{
 "t": 1791729120000,
 "research": 3,
 "research_failed": 0,
 "answer": {
  "forecasts": [
   {"resolution_date": "2026-10-18", "probability": 0.56},
   {"resolution_date": "2026-11-10", "probability": 0.6}
  ],
  "rationale": "SPY closes higher over a week a little over half the time, and over a month about 60%; nothing scheduled before 2026-11-10 looks large enough to move that.",
  "key_sources": ["https://finance.yahoo.com/quote/SPY"]
 }
}
```

The result `harness.run` returns, folded from the outbox:

```json
{
 "cells": {
  "2026-10-18": {"resolution_date": "2026-10-18", "probability": 0.56},
  "2026-11-10": {"resolution_date": "2026-11-10", "probability": 0.6}
 },
 "answer": {"forecasts": ["…as in final.json…"], "rationale": "…", "key_sources": ["…"]},
 "evidence": [
  {"tool": "web_search", "args": {"query": "SPY weekly returns base rate"}, "result": {"results": ["…"]}, "error": null},
  {"tool": "read_page", "args": {"url": "https://finance.yahoo.com/quote/SPY"}, "result": {"text": "…"}, "error": null},
  {"tool": "web_search", "args": {"query": "market calendar October November 2026", "recent_days": 30}, "result": {"results": ["…"]}, "error": null}
 ],
 "usage": {"turns": 6, "input_tokens": 48210, "output_tokens": 2950, "cached_tokens": 31800,
           "cost_usd": 0.31, "research_ok": 3, "research_failed": 0, "harness": "pi", "seconds": 74},
 "delivery": {"cells_calls": 0, "cells_in_pieces": 0, "cells_in_final": 2},
 "rc": 0
}
```

Only the answers asked for (`allowed_keys`) are kept; anything else the model sends is
dropped.

## The panel and the Baseline condition

What FRI's dashboards share when they ask a standing panel of models (AIRO, EEAI):

- `fri_forecaster.eci` fetches and ranks Epoch's Capabilities Index.
- `fri_forecaster.panel` picks the panel from it: the top 4 models we can run, one
  seat per model family. The table of runnable models is in that file; a box may add
  rows on its own in `auto_models.json` beside the snapshots (AIRO's `redlines.autoreg`).
  `python -m fri_forecaster.panel --dir DIR [K]` prints it.
- `fri_forecaster.baseline` is how the panel is asked: no system prompt, web search
  offered and never required, reasoning at the top level, no debrief.
  `baseline.run(model, prompt, ...)` makes one such call with the caller's own answer
  schema. AIRO's published `none` condition reads its constants from here.
- `fri_forecaster.variants` holds the other conditions: the same call with one
  instruction added to the prompt (`independent`, `recent`, `critical`, `two-step`, and
  `ai-banned`). AIRO's experiments and the ForecastBench driver's `airo-*` members read
  the text from here.

## Requirements

- Python ≥ 3.11, stdlib only.
- Node and pi **1.10.0**, pinned in `package.json`: `npm ci` in the checkout puts it where
  the harness looks (`harness.REPO_PI`). Override with `FORECASTER_PI` (a `pi` executable
  or its `cli.js`). pi owns model auth.
- `EXA_API_KEY` for research with the default backend, and the providers' API keys, from the environment or an
  env file (`keys.py`).
- Optional: `FORECASTER_SEARCH`, the search backend of the research tools. `exa` is the
  default and uses Exa's `deep` search and Contents endpoint for page text; `exa-lite` uses
  Exa's `lite` search (cached contents, no `outputSchema` summary) with the same `EXA_API_KEY`
  and Contents endpoint. `perplexity-fast` uses Perplexity's Search API (`search_type="fast"`,
  requiring `PERPLEXITY_API_KEY`) and delegates `read_page` to Exa Contents (requiring
  `EXA_API_KEY`). `tavily` requires `TAVILY_API_KEY` and `keenable` uses Keenable
  (`keenable_tools.py`; `KEENABLE_API_KEY` is optional and removes the limit of 1,000
  requests an hour), with the same tools and result shapes. Keenable and Perplexity write no
  summary of a search (`answer`), and Keenable's publish dates are less exact, so `recent_days`
  is too. Pass it per run with `harness.run(env=...)`.
- Optional: `EXA_BASE_URL`, where the Exa requests go instead of `https://api.exa.ai`: a proxy
  that adds the real key on the way out, so the machine never holds it (for example
  `https://proxy.example.com`). `EXA_API_KEY` must still be set, to any placeholder.
  It is read from the environment, not the env file.
- Optional: `FORECASTER_BLOCK_URL_PATTERNS`, regular expressions separated by commas or
  newlines, matched case-insensitively against URLs. When set, `web_search` drops matching
  results and `read_page` refuses matching URLs; unset or empty, nothing changes. Pass it
  per run with `harness.run(env=...)`.

```sh
git clone https://github.com/forecastingresearch/agent-box && cd agent-box
npm ci && python -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## Tavily response cache

Searches and full-page extracts are cached on disk for **one hour** by default,
shared by all local workers and tool subprocesses (including separate conditions
and models). Identical concurrent requests make only one upstream call. This is
implemented in the Tavily tools, not the agent-box service; AIRO's mirrored tools
use the same cache format and directory.

- `FORECASTER_TAVILY_CACHE_DIR`: defaults to
  `${XDG_CACHE_HOME:-~/.cache}/fri-forecaster/tavily`. Use a local filesystem.
- `FORECASTER_TAVILY_CACHE_TTL`: lifetime in seconds; default `3600`, `0` disables.
  To isolate a forecasting run, set a fresh directory for that run and remove it
  afterwards. Otherwise nearby runs may reuse evidence for up to one hour.
- Keys include the endpoint, complete request settings (including news dates),
  and a hash of the API credential; credentials themselves are never stored.
  Queries are matched exactly, not semantically. Full-page extraction is shared
  across offsets; condition/group tags do not partition identical research.
- URL guards and group tags are applied anew on every call, including cache hits.
  Tool results and evidence recording retain their existing shape.
- Network failures, API error responses, and empty/failed extracts are not cached.
  Cache storage failures fall back to live requests. No stale-on-error fallback.
- The private cache contains source text. Expired rows are pruned on successful
  writes; remove the directory when no workers are running to purge everything.
  This stdlib implementation uses Linux/POSIX advisory file locks.

An opt-in live probe from the AIRO checkout checks eight concurrent workers
across both tool copies, pagination, and per-caller tags, with an isolated cache:

```sh
python3 code/probe_tavily_cache.py --live --env-file /path/to/provider.env
```

It makes no model calls and caps HTTP attempts at four (normally one search and
one extraction). It prints request counts and checksums, not credentials or page
contents, and removes its temporary cache afterwards. This verifies deliberate
identical requests, not the hit rate of a natural forecasting run.

## Use

```python
from fri_forecaster import harness
res = harness.run(model="openai-codex/gpt-6-astra", system=SYS, prompt=P, workdir=W,
                  cell_schema={...}, key_fields=["resolution_date"], allowed_keys=[...],
                  tool_descriptions={...}, min_research=2)
res["cells"], res["answer"], res["evidence"], res["usage"]
```

ForecastBench, from picking models by ECI to the forecast sets you upload:
[submissions/forecastbench/ROUND.md](../../submissions/forecastbench/ROUND.md).

## Dependency security

`brace-expansion` is overridden to `^5.0.12` to fix the filename-pattern
availability advisories in pi → minimatch → brace-expansion. The lockfile also
omits pi's `hasShrinkwrap` flag: otherwise npm replays pi's published
shrinkwrap and installs 5.0.9 even with the override and patched lock entry.
When refreshing dependencies, verify a clean `npm ci` followed by
`npm ls brace-expansion` still installs 5.0.12 or later.

## Test

```sh
python -m pytest -q        # no network, no spend
```

The harness and driver tests use a fake pi. `tests/test_pi_tools.py` runs the real pi
(`npm ci` first; skipped without it) against a scripted model on a local server, so
`pi_tools.ts` is tested as pi loads it: the research floor, pieces, the final answer.
CI runs both on every push and pull request.
