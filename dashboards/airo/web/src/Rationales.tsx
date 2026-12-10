// Original model explanations (the RATIONALES blob); no generated ensemble or
// revision narrative.
import { safeUrl } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { type ReactNode, useState } from "react";
import { Toggle } from "./atoms.tsx";
import { useData } from "./data.ts";
import { horizonLabel } from "./format.ts";

type Call = airo.Rationales["calls"][string];
type CallEntry = [id: string, call: Call];
/** A cited source: a URL, or a URL with what it contributed. */
type Source = string | { url?: string | null; contribution?: string | null };

// Horizon keys are shared with the severity ladder, whose labels carry the
// dated window ("within 12 months (by 2027-09-16)"); fall back to the shared key formatter.
function useRationaleHorizonLabel(): (h: string) => string {
  const { G2 } = useData();
  return (h) => G2?.horizonLabels?.[h] || horizonLabel(h);
}
const rationalePct = (v: number | null | undefined) => (v == null ? "—" : Number(v.toPrecision(4)) + "%");

export function RationaleSources({ sources }: { sources: readonly Source[] }) {
  if (!sources.length) return <p>No sources recorded for this explanation.</p>;
  return (
    <ul style={{ paddingLeft: 20 }}>
      {sources.map((s, i) => {
        const url = typeof s === "string" ? s : s.url;
        // Only an absolute http(s) address becomes a link; anything else is shown as text.
        const safe = safeUrl(url);
        const contribution = typeof s === "string" ? undefined : s.contribution;
        return (
          <li key={i} style={{ marginBottom: 6, overflowWrap: "anywhere" }}>
            {safe ? (
              <a href={safe} target="_blank" rel="noopener noreferrer">
                {safe}
              </a>
            ) : (
              String(url || "Source not recorded")
            )}
            {contribution && <span> — {contribution}</span>}
          </li>
        );
      })}
    </ul>
  );
}

const rationaleConditionKey = (c: Call) => c.condition || c.promptVariant || "unrecorded";

/** True when only Baseline calls answered question `qid` on `date`, in a run that also asked other prompts. */
export function baselineOnly(R: airo.Rationales, qid: string | undefined, date: string | null | undefined): boolean {
  const ids = Object.values((qid && R.questions[qid]) || {}).flat();
  const asked = ids.flatMap((id) => (R.calls[id]?.date === date ? [R.calls[id]!] : []));
  return (
    asked.length > 0 && asked.every((c) => rationaleConditionKey(c) === "none") && Object.values(R.calls).some((c) => c.date === date && rationaleConditionKey(c) !== "none")
  );
}

interface ForecastRow {
  key: string;
  count: number;
  value: number | null;
}

// Calls are already filtered to the selected model, condition, and date.
// Average repeat calls for each question/horizon, then convert to percent.
function rationaleConditionForecasts(qid: string, horizons: string[], calls: CallEntry[]): ForecastRow[] {
  return horizons.map((key) => {
    const probabilities = calls.map(([, c]) => c.forecasts?.[qid]?.[key]).filter((p): p is number => typeof p === "number" && Number.isFinite(p));
    const count = probabilities.length;
    return { key, count, value: count ? (100 * probabilities.reduce((sum, p) => sum + p, 0)) / count : null };
  });
}

function RationaleToggle({ label, options, value, onChange }: { label: string; options: { key: string; label: ReactNode }[]; value: string; onChange: (key: string) => void }) {
  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-start", gap: 5, marginTop: 14, maxWidth: "100%" }}>
      <span style={{ fontSize: 12, color: "var(--ink-soft)" }}>{label}</span>
      <Toggle label={label} options={options} value={value} onChange={onChange} />
    </div>
  );
}

function RationaleForecastTable({ rows, model, conditionLabel }: { rows: ForecastRow[]; model: string | undefined; conditionLabel: string }) {
  const rationaleHorizonLabel = useRationaleHorizonLabel();
  if (!rows.length || !model) return null;
  const repeated = rows.some((row) => row.count > 1);
  return (
    <>
      <p style={{ fontWeight: 600, margin: "12px 0 6px" }}>Forecasts for the {conditionLabel} prompt</p>
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th scope="col">Model</th>
              {rows.map((row) => (
                <th scope="col" key={row.key} className="n" title={rationaleHorizonLabel(row.key)}>
                  {rationaleHorizonLabel(row.key).replace(/ \(by .*\)$/, "")}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>{model}</td>
              {rows.map((row) => (
                <td key={row.key} className="n" title={row.count > 1 ? `Mean of ${row.count} recorded calls` : undefined}>
                  {rationalePct(row.value)}
                </td>
              ))}
            </tr>
          </tbody>
        </table>
      </div>
      {repeated && <p style={{ fontSize: 12, color: "var(--ink-soft)" }}>Each cell averages the available repeat calls for that model and horizon within this prompt condition.</p>}
    </>
  );
}

function RationaleExplanation({ id, call: c, qid }: { id: string; call: Call; qid: string }) {
  const { RATIONALES } = useData();
  const explanation = c.debriefs?.[qid];
  const prompt = c.promptId != null ? RATIONALES.prompts?.[c.promptId] : undefined;
  return (
    <div style={{ marginTop: 16 }}>
      <h3 style={{ fontSize: 13, margin: "0 0 6px" }}>Model rationale</h3>
      <p style={{ fontSize: 12, color: "var(--ink-soft)" }}>
        {explanation
          ? "Model’s explanation for this question, recorded after its forecasts. Covers all horizons."
          : "Model’s original explanation for its full forecast batch; not specific to this question or horizon."}
      </p>
      <p style={{ whiteSpace: "pre-wrap" }}>{(explanation && explanation.rationale) || c.rationale || "No written rationale recorded."}</p>
      {explanation && explanation.weakest_link && (
        <p>
          <strong>Weakest assumption: </strong>
          {explanation.weakest_link}
        </p>
      )}
      <details>
        <summary style={{ cursor: "pointer" }}>Sources cited by this model</summary>
        <RationaleSources sources={(explanation && explanation.key_sources) || c.sources} />
      </details>
      <details style={{ marginTop: 8 }}>
        <summary style={{ cursor: "pointer" }}>Original batch explanation and provenance</summary>
        {explanation && <p style={{ whiteSpace: "pre-wrap" }}>{c.rationale}</p>}
        <p style={{ overflowWrap: "anywhere", color: "var(--ink-soft)" }}>
          Model: {c.modelId}
          <br />
          Elicited: {c.elicitedAt}
          <br />
          Run: {c.run}
          <br />
          Call: {id}
          <br />
          Instrument: {c.instrument}
          <br />
          Protocol: {c.protocol}
          <br />
          Prompt condition: {c.condition || "Not recorded"}
          <br />
          Scenario: unconditional
        </p>
        <a href="/redlines-data.zip" download="airo-data.zip">
          Download original forecasts, explanations and logs
        </a>
      </details>
      <details style={{ marginTop: 8 }}>
        <summary style={{ cursor: "pointer" }}>View full prompt</summary>
        {prompt ? (
          <>
            {prompt.system && prompt.system.trim() && (
              <>
                <p style={{ fontWeight: 600 }}>System prompt</p>
                <pre className="faq-pre">{prompt.system}</pre>
              </>
            )}
            <p style={{ fontWeight: 600 }}>User prompt</p>
            <pre className="faq-pre">{prompt.user}</pre>
          </>
        ) : (
          <p>Full prompt not recorded for this call.</p>
        )}
      </details>
    </div>
  );
}

export interface RationaleForecast {
  key: string;
  values?: Record<string, number | null | undefined>;
}

// `forecasts` supplies the chart's horizons and model roster, not its pooled
// probabilities. The forecast row uses only archived calls for the chosen
// prompt condition, question, and displayed date.
export function ForecastRationales({
  qid,
  context,
  forecasts = [],
  date,
  controls,
  bare,
}: {
  qid: string;
  context: ReactNode;
  forecasts?: RationaleForecast[];
  date?: string | null;
  controls?: ReactNode;
  /** Inside the question dialog: the content alone, not folded under a summary. */
  bare?: boolean;
}) {
  const { RATIONALES } = useData();
  const [selectedCondition, setSelectedCondition] = useState("");
  const [selectedModel, setSelectedModel] = useState("");
  const [selectedCall, setSelectedCall] = useState("");
  const entries = RATIONALES.questions[qid] || {};
  const models = Object.keys(entries).filter((m) => forecasts.some((f) => f.values?.[m] != null));
  const allCalls = models
    .flatMap((model) => (entries[model] || []).map((id) => [id, RATIONALES.calls[id]] as const))
    .filter((entry): entry is CallEntry => !!entry[1] && (!date || entry[1].date === date));
  const order = RATIONALES.conditionOrder || [];
  const rank = (condition: string) => (order.includes(condition) ? order.indexOf(condition) : order.length);
  const conditions = [...new Set(allCalls.map(([, c]) => rationaleConditionKey(c)))].sort((a, b) => rank(a) - rank(b));
  const condition = conditions.includes(selectedCondition) ? selectedCondition : conditions[0];
  const conditionCalls = allCalls.filter(([, c]) => rationaleConditionKey(c) === condition);
  const availableModels = models.filter((model) => conditionCalls.some(([, c]) => c.model === model));
  const model = availableModels.includes(selectedModel) ? selectedModel : availableModels[0];
  const calls = conditionCalls.filter(([, c]) => c.model === model);
  const current = calls.find(([id]) => id === selectedCall) || calls[0];
  const chosen = current && current[1];
  const label = (c: Call) => c.promptLabel || "Unrecorded";
  const rows = rationaleConditionForecasts(
    qid,
    forecasts.map((f) => f.key),
    calls,
  );
  const body = (
    <>
      {controls}
      <p style={{ margin: "10px 0", fontWeight: 600 }}>{context}</p>
      {!current || !chosen || condition === undefined || model === undefined ? (
        <p>No explanation recorded for this forecast.</p>
      ) : (
        <>
          <RationaleToggle
            label="Prompt condition"
            value={condition}
            onChange={setSelectedCondition}
            options={conditions.map((key) => ({ key, label: label(allCalls.find(([, c]) => rationaleConditionKey(c) === key)![1]) }))}
          />
          <p style={{ fontWeight: 600, marginBottom: 4 }}>{label(chosen)} prompt</p>
          <p style={{ fontWeight: 600, marginTop: 0 }}>
            {chosen.promptVariant === "none" ? "No additional instruction." : chosen.promptInstruction || "Added instruction text is not available for this call."}
          </p>
          <RationaleToggle label="Model" value={model} onChange={setSelectedModel} options={availableModels.map((name) => ({ key: name, label: name }))} />
          {calls.length > 1 && (
            <RationaleToggle label="Explanation from call" value={current[0]} onChange={setSelectedCall} options={calls.map(([id], index) => ({ key: id, label: `Call ${index + 1}` }))} />
          )}
          <RationaleForecastTable rows={rows} model={model} conditionLabel={label(chosen)} />
          {conditions.length > 1 && <p style={{ fontSize: 12, color: "var(--ink-soft)" }}>The main charts average across prompt conditions; this row shows the selected condition.</p>}
          <RationaleExplanation key={`${qid}:${current[0]}`} id={current[0]} call={chosen} qid={qid} />
        </>
      )}
    </>
  );
  if (bare) return <div style={{ fontSize: 13, lineHeight: 1.6 }}>{body}</div>;
  return (
    <details style={{ marginTop: 16, paddingTop: 14, borderTop: "1px solid var(--line-soft)", fontSize: 13, lineHeight: 1.6 }}>
      <summary style={{ cursor: "pointer", fontWeight: 600, color: "var(--ink)" }}>Model rationale for its forecasts</summary>
      {body}
    </details>
  );
}

export interface LadderCause {
  key: string;
  label: string;
  rungs: { qid: string; rung: string; label: string }[];
}

// `causes`: [{key, label, rungs}], each cause's rungs from BOTH ladders (the
// deaths questions, then the damages ones), keyed by question id.
export function LadderRationales({ causes, date, bare }: { causes: LadderCause[]; date?: string | null; bare?: boolean }) {
  const { G2 } = useData();
  const [causeKey, setCauseKey] = useState("ai");
  const [qid, setQid] = useState<string | null>(null);
  const cause = causes.find((c) => c.key === causeKey) || causes[0];
  if (!cause || !G2) return null;
  const rung = cause.rungs.find((r) => r.qid === qid) || cause.rungs.find((r) => r.rung === "1M") || cause.rungs[0];
  if (!rung) return null;
  // The same question on every horizon the ladder was elicited on, on
  // whichever ladder it sits.
  const forecasts = G2.horizons.map((h) => {
    let values: Record<string, number> | undefined;
    for (const side of Object.values(G2.byHorizon[h]?.legs || {})) {
      const r = (side.causes || []).find((x) => x.key === cause.key)?.rungs.find((x) => x.qid === rung.qid);
      if (r) {
        values = r.per_model;
        break;
      }
    }
    return { key: h, values: values || {} };
  });
  const controls = (
    <div className="rationale-controls">
      <label>
        {"Explain cause "}
        <select value={cause.key} onChange={(e) => setCauseKey(e.target.value)}>
          {causes.map((c) => (
            <option key={c.key} value={c.key}>
              {c.label}
            </option>
          ))}
        </select>
      </label>
      <label>
        {"Severity "}
        <select value={rung.qid} onChange={(e) => setQid(e.target.value)}>
          {cause.rungs.map((r) => (
            <option key={r.qid} value={r.qid}>
              {r.label}
            </option>
          ))}
        </select>
      </label>
    </div>
  );
  return <ForecastRationales qid={rung.qid} forecasts={forecasts} date={date} controls={controls} context={`${cause.label} · ${rung.label}`} bare={bare} />;
}
