# dashboard-ui: what every dashboard page is made of

The shared frontend for FRI's dashboards: one theme, one set of components,
one chart frame, and one way for a page to read its data. React 18 and
TypeScript, built with Vite. RSI's page (`dashboards/rsi/web`) and AIRO's
(`dashboards/airo/web`) are built on it; EEAI is next (see
[Porting a dashboard](#porting-a-dashboard)).

`@fri/dashboard-ui/shell` is the dashboard shell: the frame, cards and pages
from the shell mock. RSI is on it. AIRO and EEAI move onto it one at a time
(see [The shell](#the-shell)).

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

AIRO has one more step, because production deploys its assembled page:

```
dashboards/airo/web/                     source: React + TypeScript
        │  npm run build
        ▼
dashboards/airo/web/demo/
  index.html      the built page, tracked; holds the thirteen <!--NAME_DATA--> marker pairs
  manifest.json   {"target": "index.html", "chunks": ["index.html"], "blobs": [...13]}
        │  python -m redlines assemble   (stdlib Python; also `redlines build`, in place)
        ▼
dashboards/airo/index.html   the page around the builders' blobs, tracked; what a deploy publishes
```

So `dashboardctl deploy`, `republish` and the scheduled runs read a file from
the checkout, exactly as they read the old hand-written chunks. A frontend-only
deploy still keeps published data byte for byte (`swap_frontend`).

The cost is one habit: **after changing frontend source, run `npm run build`
and commit the built file with it** (for AIRO, then `python -m redlines
assemble` from `dashboards/airo`, and commit `index.html` too). CI rebuilds on
every PR and fails if the tracked bytes differ, so a stale page cannot merge.
A change to this package changes every page built on it: rebuild, and expect
each dashboard's built file in the diff.

## Working here

Node 22.18 or newer (CI uses 22.19). From the repository root:

```sh
npm ci                # once; installs the workspace (packages/dashboard-ui, dashboards/rsi/web, dashboards/airo/web)
npm run dev           # RSI on http://localhost:5173 with fixture data, live reload
npm run dev:airo      # AIRO, the same way
npm run typecheck
npm run test          # unit tests (vitest, jsdom); a few seconds
npm run build         # writes the tracked pages and schemas/*.schema.json
npm run check         # typecheck + test + build: what CI runs
```

`npm run dev` shows the page with `fixtures/SURVEY.history.json`. Pick another
state with `FIXTURE=SURVEY.empty npm run dev` or `FIXTURE=SURVEY.synthetic`.
To see the page as production assembles it, build and then run the Python
build: `python -m rsi_dashboard --synthetic --site /tmp/rsi` and open
`/tmp/rsi/index.html`.

`npm run dev:airo` shows AIRO after a complete run: the tracked page's blobs
with `fixtures/NAME.current.json` over them. `FIXTURE=tracked npm run dev:airo`
shows the tracked page's data alone (no run under the current instrument, so
most panels say they are waiting). Deep links work as on the site:
`?tab=capability`, `?tab=conditional`, `?tab=faq&faq=elicit,prompt`. Season
Sans is licensed and not in the repository, so a clone draws the fallback
stack; put the font files in `dashboards/airo/web/fonts/` to see the real face.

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
| `PointTooltip`, `useHoverTooltip` | The floating tooltip surface (Popper places it, React renders it): open while mounted beside an element or an SVG point, or shown on hover and focus. |
| `ModelTable`, `Rationales` | Each model beside the ensemble; a model's reasoning per condition. |
| `Download`, `csvText`, `saveFile` | A link to a published file, or a CSV made in the browser. |
| `useHoverHint` | The one-line "click for details" hint that follows the pointer. |
| `ChartFrame`, `GridY`, `AxisX`, `Line`, `Band`, `Dot`, `EndLabels`, `HitTarget` | The SVG chart frame and its marks. |
| `linear`, `log`, `time`, `extent`, `ticks`, `spread` | Scales and helpers. A chart is its data mapped through two scales. |
| `thinTicks` | The axis ticks that have room, for a chart drawn at phone width. |
| `useAnchoredTooltip` | A tooltip anchored to a chart mark: hover, focus, keyboard, Escape. |
| `useContainerWidth`, `useNarrow` | A chart lays itself out in the width its column has; a layout follows the viewport. |
| `safeUrl` | The guard every link whose address comes from data goes through: http(s) or nothing. |
| `@fri/dashboard-ui/theme.css` | Design tokens. `:root` is FRI's sans look (AIRO, EEAI); `<html data-theme="serif">` is RSI's. |
| `@fri/dashboard-ui/components.css` | Styles for the components above, written against the tokens. |
| `@fri/dashboard-ui/fonts/dm-mono.css` | DM Mono 400 and 500 packed into the page (AIRO; RSI packs its own three families). A page that imports it carries the OFL notice in its `index.html`. |
| `@fri/dashboard-ui/schemas` | The blob schemas: `survey` (RSI), `eeai`, `airo` (13 blobs). |
| `@fri/dashboard-ui/shell` | The dashboard shell: `Shell` (top bar, picker, title band with the last run, view tabs, footer), `ChartCard`, `ForecastCard`, `Featured`, `Spark`, `DataPage`, `AboutPage`, and the page address (`useRoute`, `openQuestion`). A dashboard describes itself in one `Site` object. |
| `Segmented`, `QuestionList`, `QuestionMenu`, `SidePanel` (from `/shell`) | What a view is laid out with. `Segmented`: one choice as a row of pills (a horizon, a scale), in `.page-controls` or a card's controls. `QuestionList`: the questions a view shows one at a time, as the first child of `.with-list`, beside a `.stack` of cards; `QuestionMenu` is the same choice as a menu. `SidePanel`: the text behind a picked chart row, as the second child of `.with-list.open`. |
| `param`, `changeSince` (from `/shell`) | `param` reads a view setting from the address, or its fallback. `changeSince` writes the line under a change figure: "Change since 2 Sep 2026 · Methodology update: 21 Oct 2026". |
| `Dialog`, `Download`, `Legend` (from `/shell`) | The shell's versions of the components above. `Dialog` is the question dialog: value, chart, tabs, and Previous and Next through a set of questions, which keep the open tab by its name. `Download` takes `saveAs` (the name of the saved copy) and `className`. A `Legend` entry's `marker` is a dot (the default), a ring, a line, a dash, a band, or none. |
| `@fri/dashboard-ui/shell.css` | Styles for the shell, and the shell's look over `theme.css`. Import it after `theme.css` and `components.css`. |
| `@fri/dashboard-ui/fonts/dm-sans.css`, `lora.css` | DM Sans 300 to 700 and Lora 400 to 700, packed into the page, for the shell. A page that imports one carries its OFL notice in its `index.html`. |

Components take colours and fonts from the tokens only. To restyle every
dashboard, edit `src/theme.css`; to restyle one, give it a theme block there.

Two rules the pages are held to (AIRO's `tests/test_page.py` scans the source
for both):

- **Text from data is text.** No `innerHTML`, `dangerouslySetInnerHTML` or
  `eval` anywhere in a page or in this package. A tooltip's content is React
  nodes, never an HTML string.
- **A link from data goes through `safeUrl`.** Write
  `const href = safeUrl(source.url)` and render the `<a>` only when it is set.

## The shell

A dashboard on the shell imports `theme.css`, `components.css`, `shell.css`,
`fonts/dm-mono.css`, `fonts/dm-sans.css` and `fonts/lora.css`, then its own
`page.css`. Its `index.html` carries the three OFL notices. It takes `Dialog`,
`Download`, `Legend` and their types (`DialogContent`, `DialogView`,
`DialogStep`, `LegendItem`) from `@fri/dashboard-ui/shell`, and everything
else from `@fri/dashboard-ui`.

Until every dashboard is on the shell, nothing that a page not on the shell
uses changes: `theme.css`, `components.css` and the components in
`src/components/` stay as they are, so those pages build to the same bytes.
`shell.css` gives a shell page the shell's look over them, in the parts marked
"Until every dashboard is on the shell".

When the last dashboard is on the shell:

1. Move the `:root` block of `shell.css` into `theme.css`. Delete `[data-theme="serif"]`.
2. In `components.css`, change `.chart-legend span` to `.chart-legend > span` in the three legend rules. Then move the legend-marker and `.comparison th` rules from `shell.css` into it, and merge the ring rule into the hollow rule as `:is(.hollow, [data-marker="ring"])`.
3. Delete the `--- Dialog ---` block of `components.css`. Delete the parts of `shell.css` that cancel it, and the nested-span legend rule.
4. Move `shell/Dialog.tsx`, `Download.tsx` and `Legend.tsx` over the ones in `src/components/`. Keep `opensDialog` in `components/Dialog.tsx`.
5. Export the three from `@fri/dashboard-ui` only, and change the dashboards' imports to match.

The origin server and the R2 Worker serve `index.html` at the page addresses
(`/forecasts`, `/forecasts/<view>`, `/data`, `/about`), unless a file or a
directory with its own `index.html` has that name (`PAGE_ROUTE` in
`packages/ops/production.py` and `packages/ops/cloudflare/worker.js`). No
workflow deploys a Worker: before the first deploy of a dashboard on the shell,
run `npx wrangler deploy --env <name>` from `packages/ops/cloudflare`.

## Data: one boundary, one contract

A page never touches `window.__NAME__`. It calls:

```ts
const blob = await loadBlob("SURVEY", survey.SURVEY, { onInvalid: "warn" });
```

- **Today** the default source reads the blob the Python kit embedded in the page.
  A page with several blobs (AIRO has thirteen) loads each the same way and
  hands them to its panels through one context (`dashboards/airo/web/src/data.ts`).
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
| AIRO's tracked fixtures are what the builders make (byte for byte on Python 3.12+) | `tests/test_blob_contracts.py` | `pytest` |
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

AIRO's schemas (`src/schemas/airo/`, one file per blob) describe three states
of its data: the tracked page (no run under the current instrument yet), a
complete run (`fixtures/NAME.current.json`: the real builders over tracked
rows re-stamped as the current instrument, see `tests/blob_fixtures.py`), and
the page as published on 2026-11-30. A field is `unknown` only where none of
the three carries a value. To check any published page against the schemas:

```sh
node packages/dashboard-ui/scripts/check-page.ts path/to/downloaded/index.html
```

Do that before a frontend-only deploy if the builders have changed since the
page was last published: the page logs a mismatch and still draws
(`onInvalid: "warn"`), but it is cheaper to read it here first.

## Porting a dashboard

RSI is the small worked example and AIRO the large one (thirteen blobs, four
tabs, twelve charts); copy their shape. For EEAI:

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
   data (RSI's and AIRO's ports were checked pixel for pixel across page,
   dialog, tooltip and control states at desktop and phone widths), then
   record the markup as a snapshot test like
   `dashboards/rsi/web/tests/app.test.tsx`.

What AIRO's port taught, for the next one:

- **Keep the old page's text nodes.** `in a{" "}<a>` is two text nodes where
  `in a <a>` on one line is one, and Chromium positions the two runs
  separately: the words shift by a fraction of a pixel. Compare the DOM's text
  nodes as well as its pixels.
- **A `font` shorthand resets `line-height`.** A shared class that replaces
  inline `fontSize`/`fontWeight` must use the longhands, or the element stops
  inheriting the page's line height.
- **Pack the fonts the visitors get.** Google Fonts serves hinted files to
  Chrome on Windows and Linux and unhinted ones to macOS; `fonts/dm-mono.css`
  packs the hinted files so text renders as it did from the CDN on both.
- **A page with tabs or a `?query` deep link is many pages.** Compare each.

AIRO's page is assembled by `redlines assemble` rather than the kit's
`render`, and production deploys the assembled `index.html`
(`packages/ops/dashboard_projects.py`: `assembled='index.html'`). The port
changed neither: the manifest's chunk list became `["index.html"]`.

Deploying is unchanged: merge, then `gh workflow run dashboard-deploy.yml -f
dashboard=<name>` (see the root `AGENTS.md`). Default mode publishes the new
frontend around the data already on the site.

## Files

```
src/
  data.ts            loadBlob and its sources
  schema.ts          the schema combinators
  schemas/           survey.ts, eeai.ts, airo.ts (airo/: one file per blob)
  theme.css          tokens          components.css   component styles
  shell.css          shell styles, and the shell's look over theme.css
  fonts/             dm-mono.css, dm-sans.css, lora.css: the three families, packed
  shell/             Shell, cards, pages (Data, About), Spark, Menu, Segmented, QuestionList, SidePanel,
                     Dialog, Download, Legend (the shell's versions), route.ts (page addresses), site.ts (the Site type)
  components/        Card, Dialog, Download, HoverHint, Legend, ModelTable, Panel, Rationales, Toggle, Tooltip
  charts/            Chart.tsx (frame and marks), scale.ts, useAnchoredTooltip.ts
  responsive.ts      useContainerWidth, useNarrow          url.ts   safeUrl
schemas/             generated JSON Schema, tracked; read by the Python contract test
fixtures/            builder output for fictional runs, tracked; read by the TypeScript tests
scripts/             write-schemas.ts (part of the build), check-page.ts
tests/               *.test.ts(x) for vitest; test_blob_contracts.py and blob_fixtures.py for pytest
```
