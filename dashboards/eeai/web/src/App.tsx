import { Dialog } from "@fri/dashboard-ui";
import type { eeai } from "@fri/dashboard-ui/schemas";
import { AboutPage, closeQuestion, DataPage, type DownloadAction, openQuestion, type RunFacts, Shell, useRoute } from "@fri/dashboard-ui/shell";
import { useCallback, useMemo, useRef } from "react";
import { Forecasts, type OpenQuestion } from "./Forecasts.tsx";
import { buildModel, settings } from "./model.ts";
import { questionDialog } from "./questionDialog.tsx";
import { SITE, siteFor } from "./site.ts";

const VIEWS = SITE.views.map((view) => view.id);

export function App({ blob, now }: { blob: eeai.Eeai; now?: number }) {
  const model = useMemo(() => buildModel(blob), [blob]);
  const site = useMemo(() => siteFor(model), [model]);
  const route = useRoute(VIEWS);
  const shown = settings(route.params, model.terms);
  const opener = useRef<HTMLElement | null>(null);
  const open: OpenQuestion = useCallback((id, element) => {
    opener.current = element;
    openQuestion(id);
  }, []);
  const question = route.params.get("question");
  const content = question ? questionDialog(model, shown, question, openQuestion) : null;

  const facts: RunFacts = {
    lastRun: blob.latest?.date ?? null,
    models: (blob.latest?.models ?? []).map((label) => ({ label })),
    example: blob.synthetic,
  };
  // From the site's root: a relative link would break at /forecasts/<view>.
  const download: DownloadAction = { href: blob.download ? "/" + blob.download : undefined, disabled: !blob.download };

  return (
    <>
      <Shell site={site} facts={facts} route={route} download={download} now={now}>
        {route.page === "data" ? (
          <DataPage site={site} facts={facts} download={download} />
        ) : route.page === "about" ? (
          <AboutPage site={site} facts={facts} />
        ) : (
          <Forecasts model={model} settings={shown} open={open} />
        )}
      </Shell>
      <Dialog
        content={content && { ...content, opener: opener.current }}
        onClose={() => {
          opener.current = null;
          closeQuestion();
        }}
      />
    </>
  );
}
