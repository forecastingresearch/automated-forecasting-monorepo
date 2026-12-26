// @fri/dashboard-ui: what every dashboard page is made of.
//
//   data          loadBlob(name, schema): the only way a page reads its data
//   s             the schema combinators blob schemas are written with
//   components    Card, Panel, Toggle, Legend, Dialog, ModelTable, Rationales, Download, PointTooltip
//   charts        ChartFrame and its marks, scales, the anchored tooltip
//
// Styles: import "@fri/dashboard-ui/theme.css" and ".../components.css" once.
export * as s from "./schema.ts";
export { type Infer, type Schema, SchemaError } from "./schema.ts";
export { type BlobSource, BlobMissingError, embedded, http, loadBlob, type LoadOptions, sidecar } from "./data.ts";
export { type Cell, csvText, type FileContent, saveFile } from "./csv.ts";
export { cx } from "./cx.ts";
export { useContainerWidth, useNarrow } from "./responsive.ts";
export { safeUrl } from "./url.ts";

export { Card } from "./components/Card.tsx";
export { Dialog, type DialogContent, type DialogView, opensDialog } from "./components/Dialog.tsx";
export { Download } from "./components/Download.tsx";
export { type HoverHint, useHoverHint } from "./components/HoverHint.tsx";
export { Legend, type LegendItem } from "./components/Legend.tsx";
export { type ModelRow, ModelTable } from "./components/ModelTable.tsx";
export { formatRefusalSentence, mergeRefusalWarnings, type RefusalWarning, RefusalWarnings } from "./components/RefusalWarnings.tsx";
export { Eyebrow, Panel, Stat } from "./components/Panel.tsx";
export { type RationaleColumn, Rationales } from "./components/Rationales.tsx";
export { Toggle, type ToggleOption } from "./components/Toggle.tsx";
export { type HoverTooltip, PointTooltip, type PointTooltipProps, useHoverTooltip } from "./components/Tooltip.tsx";

export { AxisX, Band, ChartFrame, Dot, EndLabels, GridY, HitTarget, Line, type Point } from "./charts/Chart.tsx";
export { extent, linear, log, type Scale, spread, thinTicks, ticks, time } from "./charts/scale.ts";
export { type AnchoredTooltip, useAnchoredTooltip } from "./charts/useAnchoredTooltip.ts";
