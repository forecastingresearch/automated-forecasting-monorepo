// The Data and About pages every dashboard has. A dashboard adds its own
// sections to About as children.
import type { ReactNode } from "react";
import { Download } from "../components/Download.tsx";
import { useCopy } from "./copy.ts";
import { type DownloadAction, saveName } from "./Shell.tsx";
import { dashboard, formatDate, type RunFacts, type Site } from "./site.ts";

/** The prompt a reader pastes into an AI assistant to study the download. */
export function promptText(site: Site): string {
  const { origin, acronym, public: open } = dashboard(site.id);
  const one = site.files.length === 1;
  // An assistant cannot fetch from a site that needs a login.
  const fetch =
    site.download.href && open
      ? `Download ${origin}/${site.download.href}${one ? "." : " and unzip it."}`
      : `I attached ${site.download.name}, downloaded from ${origin}/data.`;
  const read = one
    ? `It has ${site.files[0]!.has}`
    : "Read README.md first. Then read these files:\n" + site.files.filter((f) => f.name !== "README.md").map((f) => `- ${f.name}: ${f.has}`).join("\n");
  return [
    fetch,
    read,
    "",
    "Report three things.",
    `1. Background: what ${acronym} is, how the models are chosen, how the forecasts are collected and combined, and the known limits.`,
    "2. Summary statistics: runs and date range, models, questions, forecasts per model, the latest forecasts for each question and target date, and the change since the first run.",
    `3. Structure: what each file holds${one ? "." : " and how the files join."}`,
    "",
    "Cite the file and column for every figure. Do not infer values that are not in the files.",
    ...(open ? [`More context: ${origin}/about`] : []),
  ].join("\n");
}

/** A plain-text summary of the dashboard for language models, in the llms.txt format. */
export function llmsText(site: Site, facts: RunFacts): string {
  const { origin, acronym, title } = dashboard(site.id);
  const lines = [
    `# ${acronym}: ${title}`,
    "",
    `> ${site.description}`,
    `> ${site.cadence}.` +
      (facts.lastRun ? ` Last run: ${formatDate(facts.lastRun)}.` : " No run yet.") +
      (facts.models.length ? ` Models in the latest run: ${facts.models.map((m) => m.label).join(", ")}.` : ""),
    "",
    "## Pages",
    `- [Forecasts](${origin}/forecasts)${site.views.length > 1 ? ": " + site.views.map((v) => v.label).join(", ") + "." : ""}`,
    `- [Data](${origin}/data): the download, the file list${site.licence ? " and the licence" : ""}.`,
    `- [About](${origin}/about): what ${acronym} is, the models, the method.`,
    "",
    "## Data",
    site.download.href ? `- [${site.download.name}](${origin}/${site.download.href})${site.licence ? `. Licence: [${site.licence.label}](${site.licence.href}).` : ""}` : `- ${site.download.name}, made by the Data page from the data in the page.`,
    ...site.files.map((f) => `  - ${f.name}: ${f.has}`),
    ...(site.join ? [`- Join: ${site.join}`] : []),
    "",
    "## Method",
    ...site.about.map((p) => "- " + p),
    ...site.method.map((p) => "- " + p),
    "",
    "## Reading the figures",
    "- A headline figure is the ensemble forecast: the models' forecasts combined by the rule the Method section gives.",
    "- Each figure names the date it is about and, where there is one, its interval.",
  ];
  if (site.contact) lines.push("", "## Contact", `- ${site.contact}`);
  return lines.join("\n");
}

function TextBlock({ title, definition, text, copyLabel }: { title: string; definition: ReactNode; text: string; copyLabel: string }) {
  const [copied, copy] = useCopy();
  return (
    <section className="chart-card">
      <div className="card-head">
        <div>
          <h2>{title}</h2>
          <p className="definition">{definition}</p>
        </div>
        <div className="actions">
          <button type="button" className="tool primary" onClick={() => copy(text)}>
            {copied ? "Copied" : copyLabel}
          </button>
        </div>
      </div>
      <pre className="text" tabIndex={0}>
        {text}
      </pre>
    </section>
  );
}

/** The download, what it holds, a prompt to study it, and the llms.txt summary. */
export function DataPage({ site, facts, download }: { site: Site; facts: RunFacts; download: DownloadAction }) {
  const one = site.files.length === 1;
  return (
    <>
      <div className="two">
        <section className="chart-card">
          <div className="card-head">
            <div>
              <h2>Download</h2>
              <p className="definition">{one ? "One CSV file with every forecast on this dashboard." : "One zip file with the files listed below."}</p>
            </div>
            <div className="actions">
              <Download className="tool primary" href={download.href} saveAs={saveName(site, download)} file={download.file} disabled={download.disabled}>
                Download {download.name ?? site.download.name}
              </Download>
            </div>
          </div>
          <dl className="facts">
            <dt>Last run</dt>
            <dd>{facts.lastRun ? formatDate(facts.lastRun) : "No run yet"}</dd>
            <dt>Cadence</dt>
            <dd>{site.cadence}</dd>
            {site.licence && (
              <>
                <dt>Licence</dt>
                <dd>
                  <a href={site.licence.href}>{site.licence.label}</a>
                </dd>
              </>
            )}
            <dt>Release</dt>
            <dd>
              <a href="/release.json">release.json</a>: the code and data this page was published from.
            </dd>
          </dl>
        </section>
        <TextBlock
          title="Prompt"
          definition={`Paste it into an AI assistant. It reads the ${one ? "file" : "files"}, then reports background, summary statistics and structure.`}
          text={promptText(site)}
          copyLabel="Copy prompt"
        />
      </div>
      <section className="chart-card">
        <h2>Files</h2>
        <ul className="files">
          {site.files.map((f) => (
            <li key={f.name}>
              <code>{f.name}</code>
              <span>has {f.has}</span>
            </li>
          ))}
        </ul>
        {site.join && (
          <>
            <h3>How the files join</h3>
            <p className="definition">{site.join}</p>
          </>
        )}
      </section>
      <TextBlock title="llms.txt" definition="A plain-text summary of this dashboard for language models." text={llmsText(site, facts)} copyLabel="Copy llms.txt" />
    </>
  );
}

/** What the dashboard is, the models in its latest run, its method; then the dashboard's own sections. */
export function AboutPage({ site, facts, children }: { site: Site; facts: RunFacts; children?: ReactNode }) {
  const { acronym } = dashboard(site.id);
  const detail = facts.models.some((m) => m.detail);
  return (
    <>
      <div className="two">
        <section className="chart-card">
          <h2>What {acronym} is</h2>
          <div className="prose">
            {site.about.map((p) => (
              <p key={p}>{p}</p>
            ))}
          </div>
        </section>
        <section className="chart-card">
          <h2>Models</h2>
          <p className="definition">The models in the latest run{facts.lastRun ? `, ${formatDate(facts.lastRun)}` : ""}.</p>
          {facts.models.length ? (
            <div className="table-wrap">
              <table className="table">
                <tbody>
                  {facts.models.map((m) => (
                    <tr key={m.label}>
                      <td>{m.label}</td>
                      {detail && <td className="n">{m.detail}</td>}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="definition">No run yet.</p>
          )}
        </section>
      </div>
      <section className="chart-card">
        <h2>Method</h2>
        <div className="prose">
          <ul>
            {site.method.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        </div>
      </section>
      {children}
    </>
  );
}
