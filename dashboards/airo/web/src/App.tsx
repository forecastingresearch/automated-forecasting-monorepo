// AIRO on the dashboard shell: the Forecasts views (Overview, Capability,
// Policy levers), the Data page and the About page, at their own addresses,
// and the one question dialog.
import { Dialog } from "@fri/dashboard-ui";
import { AboutPage, closeQuestion, DataPage, type DownloadAction, openQuestion, type RunFacts, Shell, useRoute } from "@fri/dashboard-ui/shell";
import { useCallback, useMemo, useRef } from "react";
import type { OpenQuestion } from "./atoms.tsx";
import { CapabilityView } from "./Capability.tsx";
import { PolicyView } from "./Conditional.tsx";
import { type AiroData, DataProvider } from "./data.ts";
import { FaqPanel, PromptCard } from "./Faq.tsx";
import { CoherenceCard } from "./Graph2.tsx";
import { Overview } from "./Overview.tsx";
import { questionDialog } from "./questionDialog.tsx";
import { DEFAULT_HORIZON, SITE, siteFor } from "./site.ts";
import { tlRuleBStart } from "./timeline.ts";

const VIEWS = SITE.views.map((view) => view.id);
// The published file; the page saves it under the name the Data page shows.
const DOWNLOAD: DownloadAction = { name: SITE.download.name, href: "/redlines-data.zip" };

/**
 * Where a link from before the page addresses goes: ?tab=capability,
 * ?tab=conditional and ?tab=faq (or trust) named a tab, `h` the horizon and
 * `faq` the answers to open. Null for an address without `tab`.
 */
export function oldLink(href: string): string | null {
  const url = new URL(href, "http://page.invalid");
  const params = url.searchParams;
  const tab = params.get("tab");
  if (tab == null) return null;
  const horizon = params.get("h");
  const answer = (params.get("faq") || "").split(",").filter(Boolean)[0];
  for (const key of ["tab", "h", "faq", "cap", "models"]) params.delete(key);
  if (horizon) params.set("horizon", horizon);
  const about = tab === "faq" || tab === "trust";
  const path = about ? "/about" : tab === "capability" ? "/forecasts/capability" : tab === "conditional" ? "/forecasts/policy" : "/forecasts";
  const query = params.toString();
  return path + (query ? "?" + query : "") + (about && answer ? "#faq-" + answer : "");
}

/** The latest run's date and its models, each with its index score where the panel lists it. */
function runFacts({ TL, METHOD }: AiroData): RunFacts {
  const last = TL ? TL.snapshots.length - 1 : -1;
  const ran = (label: string) => TL!.questions.some((q) => q.series.some((s) => s.label === label && Object.values(s.ps).some((values) => values[last] != null)));
  return {
    lastRun: TL?.snapshots[last]?.date ?? null,
    models: (TL?.models ?? [])
      .filter((m) => last >= 0 && ran(m.label))
      .map((m) => {
        const eci = METHOD?.panel?.members?.find((member) => member.label === m.label)?.eci;
        return { label: m.label, detail: eci == null ? undefined : "ECI " + eci.toFixed(1) };
      }),
    example: false,
  };
}

export function App({ data, now }: { data: AiroData; now?: number }) {
  const route = useRoute(VIEWS);
  const opener = useRef<HTMLElement | null>(null);
  const open: OpenQuestion = useCallback((id, element) => {
    opener.current = element;
    openQuestion(id);
  }, []);
  const question = route.params.get("question");
  const horizon = route.params.get("horizon") ?? DEFAULT_HORIZON;
  const dialog = useMemo(() => {
    const content = question ? questionDialog(data, question, horizon, openQuestion) : null;
    return content && { ...content, opener: opener.current };
  }, [data, question, horizon]);
  const facts = useMemo(() => runFacts(data), [data]);
  const site = useMemo(() => siteFor(tlRuleBStart(data.TL?.snapshots ?? [])), [data]);

  return (
    <DataProvider value={data}>
      <Shell site={site} facts={facts} route={route} download={DOWNLOAD} now={now}>
        {route.page === "data" ? (
          <DataPage site={site} facts={facts} download={DOWNLOAD} />
        ) : route.page === "about" ? (
          <AboutPage site={site} facts={facts}>
            <FaqPanel />
            <CoherenceCard />
            <PromptCard />
          </AboutPage>
        ) : route.view === "capability" ? (
          <CapabilityView params={route.params} />
        ) : route.view === "policy" ? (
          <PolicyView params={route.params} />
        ) : (
          <Overview params={route.params} open={open} />
        )}
      </Shell>
      <Dialog
        content={dialog}
        onClose={() => {
          opener.current = null;
          closeQuestion();
        }}
      />
    </DataProvider>
  );
}
