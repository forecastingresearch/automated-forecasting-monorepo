# dashboard-ui: what every dashboard page is made of

The shared frontend for FRI's dashboards: one theme, one set of components,
one chart frame, and one way for a page to read its data. React 18 and
TypeScript, built with Vite. RSI's page is built on it today
(`dashboards/rsi/web`); EEAI and AIRO are next (see [Porting a dashboard](#porting-a-dashboard)).

The Python kit (`packages/dashboard`) still assembles and publishes every
page. Nothing here changes that: this package only changes how the page's
HTML, CSS and JS are written.

## The rule that keeps production safe

**Production never runs Node for a dashboard.** A dashboard's Vite build
writes one self-contained HTML file into its Python package, and that file is
tracked in git:

```
dashboards/rsi/web/                      source: React + TypeScript
        │  npm run build
        ▼
dashboards/rsi/rsi_dashboard/web/
  index.html      the built page, tracked; holds <!--SURVEY_DATA--><!--/SURVEY_DATA-->
  manifest.json   {"chunks": ["index.html"], "blobs": ["SURVEY"]}
        │  dashboard.page.render / swap_frontend   (stdlib Python, on forecast-prod)
        ▼
site/index.html   the page with window.__SURVEY__ spliced in
```

So `dashboardctl deploy`, `republish` and the scheduled runs read a file from
the checkout, exactly as they read the old hand-written chunks. A frontend-only
deploy still keeps published data byte for byte (`swap_frontend`).

The cost is one habit: **after changing frontend source, run `npm run build`
and commit the built file with it.** CI rebuilds on every PR and fails if the
tracked bytes differ, so a stale page cannot merge.

## Working here

Node 22.18 or newer (CI uses 22.19). From the repository root:

```sh
npm ci                # once; installs the workspace (packages/dashboard-ui, dashboards/rsi/web)
npm run dev           # RSI on http://localhost:5173 with fixture data, live reload
npm run typecheck
npm run test          # unit tests (vitest, jsdom); a few seconds
npm run build         # writes the tracked page and schemas/*.schema.json
npm run check         # typecheck + test + build: what CI runs
```

`npm run dev` shows the page with `fixtures/SURVEY.history.json`. Pick another
state with `FIXTURE=SURVEY.empty npm run dev` or `FIXTURE=SURVEY.synthetic`.
To see the page as production assembles it, build and then run the Python
build: `python -m rsi_dashboard --synthetic --site /tmp/rsi` and open
`/tmp/rsi/index.html`.

`packages/forecaster` is not part of this workspace. It keeps its own
`package.json` and lockfile, and production installs it with
`npm ci --prefix packages/forecaster` as before.

## What is in the package

| Import | What it is |
|---|---|
| `loadBlob(name, schema)` | The only way a page reads its data. Returns a checked, typed value. |
| `s` | The schema combinators blob schemas are written with (`s.object`, `s.array`, `s.record`, `s.optional`, `s.nullable`, …). |
| `Card`, `Panel`, `Eyebrow`, `Stat`, `Toggle`, `Legend` | Layout pieces. |
| `Dialog`, `opensDialog` | The full-width detail dialog opened from a card or a table row, with tabs. |
| `ModelTable`, `Rationales` | Each model beside the ensemble; a model's reasoning per condition. |
| `Download`, `csvText`, `saveFile` | A link to a published file, or a CSV made in the browser. |
| `useHoverHint` | The one-line "click for details" hint that follows the pointer. |
| `ChartFrame`, `GridY`, `AxisX`, `Line`, `Band`, `Dot`, `EndLabels`, `HitTarget` | The SVG chart frame and its marks. |
| `linear`, `log`, `time`, `extent`, `ticks`, `spread` | Scales and helpers. A chart is its data mapped through two scales. |
| `useAnchoredTooltip` | A tooltip anchored to a chart mark: hover, focus, keyboard, Escape. |
| `@fri/dashboard-ui/theme.css` | Design tokens. `:root` is FRI's sans look (AIRO, EEAI); `<html data-theme="serif">` is RSI's. |
| `@fri/dashboard-ui/components.css` | Styles for the components above, written against the tokens. |
| `@fri/dashboard-ui/schemas` | The blob schemas: `survey` (RSI), `eeai`, `airo` (13 blobs). |

Components take colours and fonts from the tokens only. To restyle every
dashboard, edit `src/theme.css`; to restyle one, give it a theme block there.

## Data: one boundary, one contract

A page never touches `window.__NAME__`. It calls:

```ts
const blob = await loadBlob("SURVEY", survey.SURVEY, { onInvalid: "warn" });
```

- **Today** the default source reads the blob the Python kit embedded in the page.
- **Next**, `{ source: sidecar() }` fetches `data/SURVEY.json` published beside the page.
- **Later**, `{ source: http((name) => \`https://…/blobs/${name}\`) }` reads an API
  over the data warehouse. No view changes in either step.

`onInvalid: "warn"` is for a live page: published data outlives the frontend
that first drew it, so a field the schema does not expect is reported on the
console and the page still renders. Tests use the strict default.

The schema in `src/schemas/` is the contract between a Python builder and its
page, and both sides are checked against it:

| Check | Where | Runs in |
|---|---|---|
| The real Python builders' output matches the schemas | `tests/test_blob_contracts.py` | `pytest` (required CI checks) |
| The tracked fixtures and AIRO's tracked page match the schemas | `tests/blobs.test.ts` | `npm run test` |
| `schemas/*.schema.json` is what the TypeScript schemas print | `tests/blobs.test.ts`, CI rebuild | `npm run test`, CI |

The Python test reads the JSON Schema files in `schemas/`, which `npm run
build` prints from the TypeScript. So if a builder renames or retypes a field
the page reads, Python CI fails and names the field, with no Node involved.

When a builder changes on purpose:

1. Edit the schema in `src/schemas/`.
2. `npm run build` (reprints `schemas/`).
3. `python packages/dashboard-ui/tests/blob_fixtures.py` (refreshes `fixtures/`, which the TypeScript tests read).
4. Commit all three with the builder change.

Schemas are open: a key the schema does not name is allowed, so *adding* a
field to a blob needs no change here.

AIRO's tracked page predates a run under its current instrument, so lists that
only a live run fills are typed `array(unknown)`. Before porting AIRO, check
the schemas against a published page and tighten them:

```sh
node packages/dashboard-ui/scripts/check-page.ts path/to/downloaded/index.html
```

## Porting a dashboard

RSI is the worked example; copy its shape. For EEAI (do this first; it is
small and already plain functions of one blob):

1. Create `dashboards/eeai/web/` beside the Python package: copy RSI's
   `package.json`, `tsconfig.json`, `vite.config.ts` and `index.html`, set the
   marker to `<!--EEAI_DATA--><!--/EEAI_DATA-->` and `outDir` to
   `../eeai/web`, and add the directory to `workspaces` in the root `package.json`.
2. Port the views to React components on top of this package. Keep pure
   derivations (medians, formatting, CSV rows) in a `model.ts` with no DOM, as
   RSI does; they are the easy part to test.
3. Move anything two dashboards need into this package rather than copying it.
4. Replace the chunks in `eeai/web/manifest.json` with `["index.html"]` and
   delete the old chunk files. Keep `blobs` unchanged: the data contract does not move.
5. Add the built directory to the "built frontend files match the tracked
   bytes" step in `.github/workflows/test.yml`.
6. Before deleting the old page, compare old and new in a browser on the same
   data (RSI's port was checked pixel for pixel across page, dialog, tooltip
   and download states at desktop and phone widths), then record the markup
   as a snapshot test like `dashboards/rsi/web/tests/app.test.tsx`.

For AIRO, port one panel at a time behind the same thirteen blobs. Its page is
assembled by `redlines assemble` rather than the kit's `render`, so the first
step is making that command read a built `index.html` instead of 23 chunks;
the registry's `assembled='index.html'` contract then stays as it is.

Deploying is unchanged: merge, then `gh workflow run dashboard-deploy.yml -f
dashboard=<name>` (see the root `AGENTS.md`). Default mode publishes the new
frontend around the data already on the site.

## Files

```
src/
  data.ts            loadBlob and its sources
  schema.ts          the schema combinators
  schemas/           survey.ts, eeai.ts, airo.ts: one schema per blob
  theme.css          tokens          components.css   component styles
  components/        Card, Dialog, Download, HoverHint, Legend, ModelTable, Panel, Rationales, Toggle
  charts/            Chart.tsx (frame and marks), scale.ts, useAnchoredTooltip.ts
schemas/             generated JSON Schema, tracked; read by the Python contract test
fixtures/            builder output for fictional runs, tracked; read by the TypeScript tests
scripts/             write-schemas.ts (part of the build), check-page.ts
tests/               *.test.ts(x) for vitest; test_blob_contracts.py and blob_fixtures.py for pytest
```
