// FRI Forecaster: the pi extension. Generic over what is being forecast.
//
// Factored out of code/pi_harness/redlines_tools.ts (2026-10-05). The
// driver (harness.py) writes $FORECASTER_OUT/spec.json:
//
//   tool_cli        absolute path of tool_cli.py (the research tools)
//   research_tools  which of web_search / read_page to offer ([] = no research)
//   min_research    research calls that must return before submitting
//   tools           {name: {description, parameters?}} for every tool offered;
//                   `parameters`, a JSON schema, replaces the built-in one
//   cell_schema     JSON schema of ONE forecast cell
//   key_fields      fields of a cell that identify it, e.g. ["question_id","horizon"]
//   allowed_keys    every wanted key, fields joined by "|"
//   final_extra     {name: JSON schema} extra properties of submit_forecast
//
// Optional, each off by default (what the ForecastBench driver runs). AIRO's
// loop (redlines.llm.call_tools) sets them all:
//
//   floor_counts       "successful" (default): only research calls without an
//                      error count toward min_research; "returned": every call
//   coverage           question-group keys: submission waits for a web_search
//                      with `cause` = each key and `recent_days` set
//   withhold_final     the submit tools are not declared until the floor and
//                      coverage are met (default: declared, and refused)
//   warn_missing_keys  false: accept the final answer as sent (default true:
//                      one warning for unknown or missing keys)
//   max_turns          the turn limit: from the last turn, only
//                      submit_forecast is offered and the model is asked for it
//                      in words, for up to two more turns; then no tools. Also
//                      turns a reply in prose into a nudge to research or submit
//   flat_context       true or {carry?: [cell fields], compact_at?: tokens}: for a
//                      call that delivers more than a context holds (EEAI's
//                      economy model, 2026-12-03). Once a turn is over, the
//                      arguments of its submit_cells calls become {forecasts:
//                      []} in the conversation (each result says so, and what
//                      was received; the cells are on disk); and compaction is ours, without a model
//                      call: the prompt again (prompt.txt) and a ledger of what
//                      is received and missing, plus the `carry` fields of the
//                      received cells (a rationale, say). It runs when the
//                      provider's own token counts near the window (or pass
//                      `compact_at`), and whenever pi compacts on its own
//                      account, so pi's summary call, which can fail, is never
//                      made
//   debrief            {tool: {name, description, parameters}, prompt, retries,
//                      validator?: {file, function, kwargs}}: after the final
//                      answer, one more user turn offering only the debrief
//                      tool; deliveries merge, the validator's problems go back
//                      for up to `retries` more tries; written to debrief.json
//
// Whatever the options, when pi's own compaction fails the conversation is
// compacted to that ledger instead (at the next turn's end, or once at the
// settle if the context was already full), and model.json records the model as
// pi resolved it. A call that still cannot go on stops at once and says why in
// fatal.json ({error, ...}; harness.run returns it as "fatal"): the context is
// full and compaction did not mend it, or DEAD_LIMIT replies in a row failed
// (each after pi's own retries of it) or were cut off, while the answer is still
// owed. A reply that ends in a provider error is not counted as a turn.
//
// Imports match the pi the harness is pinned to (harness.py
// PINNED_PI_VERSION; package.json: @earendil-works/pi-coding-agent 0.99.2).
//
// Tools: the research tools shell out to the Python implementations
// (tools.py, via tool_cli.py) so every harness shares one search
// stack; submit_cells appends pieces to pieces.jsonl; submit_forecast writes
// final.json. The driver merges them.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { execFileSync } from "node:child_process";
import { appendFileSync, readFileSync, writeFileSync } from "node:fs";

const OUT = process.env.FORECASTER_OUT;
if (!OUT) throw new Error("FORECASTER_OUT is not set (the driver sets it)");
const PY = process.env.FORECASTER_PY || "python3";
const spec = JSON.parse(readFileSync(`${OUT}/spec.json`, "utf8"));
const keyFields: string[] = spec.key_fields;
const allowed = new Set<string>(spec.allowed_keys);
const minResearch: number = spec.min_research;
const countsAll = spec.floor_counts === "returned";
const coverage: string[] = spec.coverage || [];
const withholdFinal = !!spec.withhold_final;
const warnMissing = spec.warn_missing_keys !== false;
const maxTurns: number = spec.max_turns || 0;
const debrief = spec.debrief || null;
const flat: { carry?: string[]; compact_at?: number } | null =
  spec.flat_context ? (typeof spec.flat_context === "object" ? spec.flat_context : {}) : null;
// Replies in a row that may fail (a provider error pi's own retries did not
// outlast) or be cut off at the output limit before the call is given up: each is answered with a nudge, and without
// a bound a full context is nudged to the turn limit (441 times, 2026-12-03).
const DEAD_LIMIT = 3;
// Room kept under the context window, beyond one whole reply, for the tool
// results of the turn that triggers our compaction.
const RESULT_ROOM = 50000;
// What providers say when the prompt no longer fits (pi-ai utils/overflow.js has
// the full list; pi's own verdict reaches us through session_compact_failed).
const OVERFLOW = /prompt is too long|input is too long|context[ _]length|context window|maximum context|exceeds? the (model'?s? )?(context|maximum)/i;
let research = 0;        // research calls that returned without an error
let researchFailed = 0;  // ...and those that did: they count toward the floor only under floor_counts "returned"
const covered = new Set<string>();
const received = new Map<string, any>();
const cap = (s: string, n = 8000) => (s.length > n ? s.slice(0, n) : s);
const keyOf = (f: any) => keyFields.map((k) => String(f?.[k])).join("|");
const counted = () => (countsAll ? research + researchFailed : research);
const uncovered = () => coverage.filter((k) => !covered.has(k));
let forcing = false;     // past the turn limit: submit_forecast is offered regardless
const unlocked = () => forcing || (counted() >= minResearch && uncovered().length === 0);

function runPy(args: string[], input?: string) {
  return JSON.parse(execFileSync(PY, [spec.tool_cli, ...args],
    { input, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, env: process.env }));
}
const py = (tool: string, args: any) => runPy([tool, JSON.stringify(args)]);
// A debrief can outgrow one argv string (128 KB on Linux): it goes on stdin.
const validated = (value: any): string[] =>
  (runPy(["validate"], JSON.stringify({ ...debrief.validator, value })).problems || []).map(String);

// A refused call: the model reads `body` as the tool's result.
function refuse(body: any) {
  return { content: [{ type: "text" as const, text: JSON.stringify(body) }], details: {}, isError: true };
}

function notYet(name: string) {
  const parts: string[] = [];
  if (counted() < minResearch) {
    parts.push(countsAll
      ? `${minResearch - counted()} more research call(s) must return first (${counted()} of ${minResearch} so far)`
      : `${minResearch - research} more successful research call(s) must return first (${research} of ${minResearch} so far; ${researchFailed} failed)`);
  }
  const missingCover = uncovered();
  if (missingCover.length) {
    parts.push(`a web_search with recent_days set and cause=<group> is still needed for: ${missingCover.join(", ")}`);
  }
  return refuse({ error: `${name} is not offered yet: ${parts.join("; ")}` });
}

function missing() {
  return [...allowed].filter((k) => !received.has(k));
}

function say(text: string) {
  return { type: "custom_message" as const, customType: "forecaster", content: text, display: true };
}

// flat_context: said in the result of every submit_cells call, whose arguments
// become {forecasts: []} once its turn is over. The note is in the result, not
// in the arguments: those stay within the tool's schema, which a provider may
// hold the conversation's earlier calls to (Gemini).
const EMPTIED = "The harness now empties this call's `forecasts` in the conversation to save room; what was accepted is saved on disk and need not be sent again.";

// flat_context: the whole of a compaction. pi puts it where the conversation
// was, so it carries the prompt (the first user message goes with the rest).
function ledger() {
  let prompt = "";
  try { prompt = readFileSync(`${OUT}/prompt.txt`, "utf8").trim(); } catch { /* a caller without prompt.txt */ }
  const miss = missing();
  const lines = [
    ...(prompt ? ["The task, as first given:", "", prompt, ""] : []),
    "===== PROGRESS (written by the harness, not by you) =====", "",
    "The conversation up to here was removed to make room." + (spec.tools.submit_cells
      ? " What you delivered with submit_cells is saved on disk: it is not shown again and need not be sent again." : ""),
    `Received so far: ${received.size} of ${allowed.size}.`,
    miss.length
      ? `Still missing (${miss.length}): ${miss.slice(0, 400).join(", ")}${miss.length > 400 ? `, and ${miss.length - 400} more (submit_cells lists them as you go)` : ""}.`
      : "Nothing is missing.",
    ...(research + researchFailed
      ? [`Research so far: ${research + researchFailed} tool call(s). Their results are no longer shown; search again for anything you need.`]
      : []),
  ];
  for (const field of flat?.carry || []) {
    const kept = [...received].filter(([, f]) => typeof f?.[field] === "string" && f[field].trim());
    if (!kept.length) continue;
    lines.push("", `Your ${field} for what you delivered:`);
    let room = 60000;
    for (const [k, f] of kept) {
      const line = `${k}: ${cap(String(f[field]).trim(), 2000)}`;
      if ((room -= line.length) < 0) { lines.push("(the rest left out for length)"); break; }
      lines.push(line);
    }
  }
  lines.push("", finalDone ? "The final answer has been submitted."
    : miss.length && spec.tools.submit_cells ? "Go on delivering what is missing with submit_cells, in small pieces, then call submit_forecast once."
    : "Now call submit_forecast with your final answer.");
  return lines.join("\n");
}

let finalDone = false;   // one final answer per call
let finalWarned = false; // one chance to fix unknown/missing keys, then accepted as is
const cells = Type.Array(Type.Unsafe<any>(spec.cell_schema));
const paramsOf = (name: string, builtin: any) =>
  spec.tools[name]?.parameters ? Type.Unsafe<any>(spec.tools[name].parameters) : builtin;

export default function (pi: ExtensionAPI) {
  const research_tools: string[] = spec.research_tools;
  const submitTools = [...(spec.tools.submit_cells ? ["submit_cells"] : []), "submit_forecast"];
  const offer = () => pi.setActiveTools(unlocked() || !withholdFinal ? [...research_tools, ...submitTools] : research_tools);

  function researched(params: any, r: any, isSearch: boolean) {
    const ok = r && !r.error;
    if (ok) research += 1; else researchFailed += 1;
    if (isSearch && params?.cause != null && params?.recent_days && (ok || countsAll)) covered.add(String(params.cause));
    if (withholdFinal) offer();
  }

  if (research_tools.includes("web_search")) pi.registerTool({
    name: "web_search", label: "web_search",
    description: spec.tools.web_search.description,
    parameters: paramsOf("web_search", Type.Object({
      query: Type.String(),
      max_results: Type.Optional(Type.Integer({ minimum: 1, maximum: 10 })),
      recent_days: Type.Optional(Type.Integer({ minimum: 1 })),
    })),
    async execute(_id, params) {
      const r = py("web_search", params);
      researched(params, r, true);
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) }], details: r };
    },
  });
  if (research_tools.includes("read_page")) pi.registerTool({
    name: "read_page", label: "read_page",
    description: spec.tools.read_page.description,
    parameters: paramsOf("read_page", Type.Object({ url: Type.String(), offset: Type.Optional(Type.Integer({ minimum: 0 })) })),
    async execute(_id, params) {
      const r = py("read_page", params);
      researched(params, r, false);
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) }], details: r };
    },
  });
  if (spec.tools.submit_cells) pi.registerTool({
    name: "submit_cells", label: "submit_cells",
    description: spec.tools.submit_cells.description,
    parameters: paramsOf("submit_cells", Type.Object({ forecasts: cells })),
    async execute(_id, params: any) {
      if (!unlocked()) return notYet("submit_cells");
      let n = 0;
      for (const f of params.forecasts || []) {
        if (f && typeof f === "object" && allowed.has(keyOf(f))) {
          received.set(keyOf(f), f);
          n += 1;
        }
      }
      appendFileSync(`${OUT}/pieces.jsonl`, JSON.stringify({ t: Date.now(), accepted: n, forecasts: params.forecasts }) + "\n");
      const miss = missing();
      const r = { accepted: n, received: received.size, of: allowed.size, missing: miss.length, missing_first: miss.slice(0, 20) };
      return { content: [{ type: "text", text: JSON.stringify(r) + (flat ? ` ${EMPTIED}` : "") }], details: r };
    },
  });
  const finalProps: Record<string, any> = {
    forecasts: Type.Optional(cells),
    rationale: Type.String(),
    key_sources: Type.Optional(Type.Array(Type.String())),
  };
  for (const [k, s] of Object.entries(spec.final_extra || {})) finalProps[k] = Type.Unsafe<any>(s);
  pi.registerTool({
    name: "submit_forecast", label: "submit_forecast",
    description: spec.tools.submit_forecast.description,
    parameters: paramsOf("submit_forecast", Type.Object(finalProps)),
    async execute(_id, params: any) {
      if (!unlocked()) return notYet("submit_forecast");
      if (finalDone) return refuse({ error: "submit_forecast was already called; stop here." });
      const unknown = (params.forecasts || []).filter((f: any) => !allowed.has(keyOf(f))).map(keyOf);
      const have = new Set([...received.keys(), ...(params.forecasts || []).map(keyOf).filter((k: string) => allowed.has(k))]);
      const stillMissing = [...allowed].filter((k) => !have.has(k));
      if (warnMissing && (unknown.length || stillMissing.length) && !finalWarned) {
        finalWarned = true;
        return refuse({ error: "not submitted: fix and call submit_forecast again", unknown_keys: unknown, missing_keys: stillMissing });
      }
      finalDone = true;
      writeFileSync(`${OUT}/final.json`, JSON.stringify({ t: Date.now(), research, research_failed: researchFailed, forced: forcing, answer: params }, null, 1));
      const r = { ok: true, received: received.size, of: allowed.size, in_final: (params.forecasts || []).length };
      return { content: [{ type: "text", text: JSON.stringify(r) + (debrief ? "" : " Done: stop here.") }], details: r };
    },
  });

  // The debrief: deliveries merge; the merged whole is validated.
  const d = { result: null as any, complete: false, attempts: 0, problems: [] as string[], error: null as string | null };
  let phase: "forecast" | "debrief" | "done" = "forecast";
  let debriefCalled = false;
  const saveDebrief = () => writeFileSync(`${OUT}/debrief.json`, JSON.stringify(d, null, 1));
  const parsed = (args: any) => {
    if (!args || typeof args !== "object" || Array.isArray(args)) return args;
    const out: Record<string, any> = {};
    for (const [k, v] of Object.entries(args)) {
      let x: any = v;
      if (typeof v === "string" && v.trim().startsWith("{")) { try { x = JSON.parse(v); } catch { /* not JSON: kept */ } }
      out[k] = x;
    }
    return out;
  };
  if (debrief) pi.registerTool({
    name: debrief.tool.name, label: debrief.tool.name,
    description: debrief.tool.description,
    parameters: Type.Unsafe<any>(debrief.tool.parameters),
    async execute(_id, params: any) {
      if (phase !== "debrief") return refuse({ error: `${debrief.tool.name} is offered after submit_forecast` });
      debriefCalled = true;
      const args = parsed(params);
      d.result = d.result && typeof d.result === "object" && args && typeof args === "object" ? { ...d.result, ...args } : args;
      try {
        d.problems = debrief.validator ? validated(d.result) : [];
      } catch (e: any) {
        d.problems = [];
        d.error = `validator failed: ${String(e?.message || e).slice(0, 300)}`;
      }
      d.complete = d.problems.length === 0;
      saveDebrief();
      const r = { accepted: d.complete, problems: d.problems };
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) + (d.complete ? " Done: stop here." : "") }], details: r };
    },
  });

  let turns = 0;
  const limit = maxTurns ? maxTurns + 2 : 0;
  const askFinal = "Now call submit_forecast with your final answer. Include any remaining forecast cells and required summary fields; previously accepted cells are retained.";
  // The run of replies that failed or were cut off, and how the last reply ended.
  let dead = 0;
  let last: { stop?: string; error?: string } = {};
  let overflow: string | null = null;   // pi could not mend a full context
  let fatal: string | null = null;      // the call cannot go on: fatal.json says why

  function fail(error: string) {
    if (fatal) return;
    fatal = error;
    writeFileSync(`${OUT}/fatal.json`, JSON.stringify({ t: Date.now(), error, turns, received: received.size, of: allowed.size,
      last_stop: last.stop || null, last_error: last.error ? cap(last.error, 600) : null }, null, 1));
    pi.setActiveTools([]);
  }

  pi.on("session_start", async () => {
    if (debrief) pi.setActiveTools(pi.getActiveTools().filter((t) => t !== debrief.tool.name));
    if (withholdFinal) offer();
  });

  // A refused answer call carries the whole call back ("Received arguments:"
  // and the arguments, re-indented): for cells that doubles a payload the model
  // has to send again anyway. The reasons stay; the echo goes. Under
  // flat_context a submit_cells call that was not run (refused, or cut off) is
  // emptied like the others, and its result says so.
  pi.on("message_end", async (event: any) => {
    const m = event.message;
    if (m?.role !== "toolResult" || !m.isError || !submitTools.includes(m.toolName)) return;
    const text = (m.content || []).map((c: any) => (c.type === "text" ? c.text : "")).join("");
    const at = text.indexOf("\n\nReceived arguments:\n");
    const echoed = text.startsWith("Validation failed") && at >= 0;
    const emptied = !!flat && m.toolName === "submit_cells" && !text.includes(EMPTIED);
    if (!echoed && !emptied) return;
    const said = echoed
      ? `${cap(text.slice(0, at), 4000)}\n\nNothing in this call was saved. Call ${m.toolName} again with this fixed` +
        (m.toolName === "submit_cells" ? ", in smaller pieces if it was too large." : ".")
      : text;
    return { message: { ...m, content: [{ type: "text" as const, text: said + (emptied ? ` ${EMPTIED}` : "") }] } };
  });

  // flat_context, at the end of a turn: its submit_cells calls are emptied (each
  // result has said so: EMPTIED), and if the conversation is near the window, it is compacted to the
  // ledger. The provider's token counts are the measure: once a context is
  // edited pi estimates its size from characters, which reads a table of
  // numbers at a third of its tokens and reasoning at less.
  function flatten(event: any, ctx: any) {
    const m = event.message;
    if (!flat || m?.role !== "assistant" || m.stopReason === "error" || m.stopReason === "aborted") return [];
    const out: any[] = [];
    const content = Array.isArray(m.content) ? m.content : [];
    if (event.messageEntryId && content.some((b: any) => b.type === "toolCall" && b.name === "submit_cells")) {
      out.push({ type: "context_edit", targetId: event.messageEntryId, replacement: { content: content.map((b: any) =>
        b.type === "toolCall" && b.name === "submit_cells" ? { ...b, arguments: { forecasts: [] } } : b) } });
    }
    const u = m.usage || {};
    const used = u.totalTokens || (u.input || 0) + (u.output || 0) + (u.cacheRead || 0) + (u.cacheWrite || 0);
    const results = (event.toolResults || []).reduce((n: number, r: any) =>
      n + (r.content || []).reduce((k: number, c: any) => k + (c.type === "text" ? c.text.length : 0), 0), 0);
    const window = ctx?.model?.contextWindow || 0;
    const at = flat.compact_at || (window > 0 ? Math.max(window / 2, window - (ctx.model.maxTokens || 0) - RESULT_ROOM) : 0);
    // Only between a tool call and the model's next reply: the kept turn must
    // end in a tool result for the run to go on from it.
    if (at && event.messageEntryId && (event.toolResults || []).length && used + Math.ceil(results / 3) > at) {
      out.push({ type: "compaction", summary: ledger(), firstKeptEntryId: event.messageEntryId,
        details: { by: "fri-forecaster", tokens: used, received: received.size, of: allowed.size } });
    }
    return out;
  }

  // Whenever pi compacts on its own account (its threshold, or a reply the
  // context cut short), the summary is the ledger too: always under
  // flat_context, and for any call once pi's own summary has failed in it. pi's
  // summary call sends the whole conversation to the model with a 13k output
  // cap that reasoning shares; on 2026-12-03 it failed both times it was tried.
  let ownFailed = false;    // pi's own compaction has failed in this call
  let rescueDue = false;    // ...on its threshold: the next turn's end compacts to the ledger
  let rescues = 0;          // ...on a full context: ledger compactions made at the settle, this run of failures
  pi.on("session_before_compact", async (event: any) => {
    if (!flat && !ownFailed) return;
    return { compaction: { summary: ledger(), firstKeptEntryId: event.preparation.firstKeptEntryId,
      tokensBefore: event.preparation.tokensBefore, details: { by: "fri-forecaster", reason: event.reason } } };
  });

  // pi could not compact. Its own summary failing is mended with the ledger, for
  // any caller: at the next turn's end when it was the threshold, at the settle
  // when the context was already full (once; after that nothing a nudge can mend).
  pi.on("session_compact_failed", async (event: any) => {
    if (event.aborted) return;
    if (!event.fromExtension) {
      ownFailed = true;
      if (event.reason !== "overflow") rescueDue = true;
    }
    if (event.reason === "overflow") overflow = event.errorMessage || "context overflow recovery failed";
  });

  // The model as pi resolved it, once, for the driver (model.json): a model
  // pi does not know takes the limits of its provider's default model, and one
  // that a models.json defines without limits takes 128,000 and 16,384.
  let modelSaved = false;
  function saveModel(ctx: any) {
    if (modelSaved || !ctx?.model) return;
    modelSaved = true;
    const m = ctx.model;
    writeFileSync(`${OUT}/model.json`, JSON.stringify({ provider: m.provider, id: m.id, api: m.api,
      context_window: m.contextWindow ?? null, max_tokens: m.maxTokens ?? null, reasoning: !!m.reasoning }, null, 1));
  }

  pi.on("turn_end", async (event: any, ctx: any) => {
    const m = event?.message || {};
    last = { stop: m.stopReason, error: m.errorMessage };
    const errored = m.stopReason === "error" || m.stopReason === "aborted";
    // A reply the provider refused is not a turn the model took: it is bounded
    // by DEAD_LIMIT, not by max_turns.
    if (!errored) turns += 1;
    // A failed reply is not struck here: pi shows every failed attempt to
    // turn_end and only then makes its own retries (three, 2s, 4s and 8s
    // apart), so a strike a failure would end a call on a 429 or 529 that pi
    // was about to ride out. agent_before_settle strikes it, once pi has given up.
    if (m.stopReason === "length") dead += 1;
    else if (!errored) { dead = 0; overflow = null; rescues = 0; }
    saveModel(ctx);
    const pre = fatal ? [] : flatten(event, ctx);
    if (!fatal && rescueDue && !errored && event.messageEntryId && (event.toolResults || []).length) {
      rescueDue = false;
      if (!pre.some((e: any) => e.type === "compaction")) {
        pre.push({ type: "compaction", summary: ledger(), firstKeptEntryId: event.messageEntryId,
          details: { by: "fri-forecaster", reason: "pi's compaction failed", received: received.size, of: allowed.size } });
      }
    }
    const reply = (r?: { entries?: any[]; continue?: boolean }) =>
      pre.length || r ? { entries: [...pre, ...(r?.entries || [])], ...(r?.continue ? { continue: true } : {}) } : undefined;
    if (fatal) return;
    if (phase === "forecast" && finalDone) {
      if (!debrief) { phase = "done"; return reply(); }
      phase = "debrief";
      pi.setActiveTools([debrief.tool.name]);
      saveDebrief();
      return reply({ entries: [say(debrief.prompt)], continue: true });
    }
    if (phase === "debrief") {
      d.attempts += 1;
      const called = debriefCalled;
      debriefCalled = false;
      if (!called) d.problems = [`${debrief.tool.name} was not called`];
      saveDebrief();
      if (d.complete || d.attempts >= 1 + (debrief.retries ?? 1)) {
        phase = "done";
        pi.setActiveTools([]);
        return reply();
      }
      // Not called (prose, or a refusal, which cannot continue from here): the
      // run is settling, and agent_before_settle asks again.
      if (!called) return reply();
      return reply({ entries: [say(`Call ${debrief.tool.name} again with what is still missing or wrong (entries you already sent are kept), fixing: ${d.problems.join("; ").slice(0, 4000)}`)], continue: true });
    }
    if (phase === "forecast" && !finalDone && dead >= DEAD_LIMIT) {
      // Cut off again and again with tool calls in the reply, pi goes on by
      // itself and agent_before_settle is never asked: stop the run here.
      fail(`${dead} replies in a row failed or were cut off at the output limit` + (last.error ? `; the last error: ${cap(last.error, 300)}` : ""));
      ctx?.abort?.();
      return reply();
    }
    if (phase === "forecast" && maxTurns) {
      if (turns >= limit) { pi.setActiveTools([]); return reply(); }
      if (turns >= maxTurns - 1) {
        forcing = true;
        pi.setActiveTools(["submit_forecast"]);
        return reply({ entries: [say(askFinal)], continue: true });
      }
    }
    return reply();
  });

  // A reply in prose (no tool call, or a provider refusal) ends pi's run; in the
  // debrief, and under max_turns, nudge instead. Not when a nudge cannot help:
  // the context is full and pi could not make room, or the last DEAD_LIMIT
  // replies all failed. Then the call stops and fatal.json says why.
  pi.on("agent_before_settle", async () => {
    if (fatal || phase === "done") return;
    // pi's own retries are spent by now: a run that ended in an error is a strike.
    if (last.stop === "error" || last.stop === "aborted") dead += 1;
    // Only while the answer is still owed: after it, the debrief has its own
    // bound (its attempts), and a call that delivered is not a failed one.
    if (phase === "forecast" && !finalDone) {
      const full = overflow || (last.stop === "error" && OVERFLOW.test(last.error || ""));
      if (full && rescues < 1) {
        // One try of our own before giving up: everything goes but the ledger.
        rescues += 1;
        overflow = null;
        rescueDue = false;
        return { entries: [{ type: "compaction" as const, summary: ledger(), firstKeptEntryId: null,
          details: { by: "fri-forecaster", reason: "the context is full", received: received.size, of: allowed.size } }], continue: true };
      }
      if (full) {
        fail(`the context is full and could not be compacted: ${overflow || cap(last.error || "", 300)}`);
        return;
      }
      if (dead >= DEAD_LIMIT) {
        fail(`${dead} replies in a row failed or were cut off at the output limit` + (last.error ? `; the last error: ${cap(last.error, 300)}` : ""));
        return;
      }
    }
    if (phase === "debrief") return { entries: [say(`Now call ${debrief.tool.name} with the debrief.`)], continue: true };
    if (phase !== "forecast" || finalDone || !maxTurns || turns >= limit || forcing) return;
    const missingCover = uncovered();
    const miss = missing().length;
    // Cut off at the output limit: asked for the final answer now, a model
    // gives up what it has not delivered (2026-12-03: 609 components, after
    // one reply of 128k tokens of reasoning and no call).
    const cut = last.stop === "length" && unlocked()
      ? "Your last reply was cut off at the output limit, so nothing in it was received. " +
        (spec.tools.submit_cells && miss
          ? `Go on in smaller pieces: call submit_cells with fewer cells per call (${miss} still missing), and submit_forecast once they are delivered.`
          : "Call submit_forecast with your final answer, kept short.")
      : null;
    return { entries: [say(cut || (unlocked()
      ? "Now call submit_forecast with your final answer."
      : `Keep researching with the tools: submit_forecast is offered after ${minResearch} tool calls have returned (${counted()} so far)` +
        (missingCover.length ? ` and after a web_search with recent_days on each of: ${missingCover.join(", ")}` : "") + "."))], continue: true };
  });
}
