// @fri/dashboard-ui/shell: the frame, cards and pages every dashboard shares.
// Styles: import "@fri/dashboard-ui/shell.css" after theme.css and components.css.
export { ChartCard, Empty, Featured, Figure, ForecastCard, type ForecastRow, Note, type Opener, When } from "./cards.tsx";
export { linkTo, useCopy } from "./copy.ts";
export { Menu } from "./Menu.tsx";
export { AboutPage, DataPage, llmsText, promptText } from "./pages.tsx";
export { closeQuestion, navigate, openQuestion, type Page, parseRoute, pathOf, type Route, setParam, useRoute, withParam } from "./route.ts";
export { type DownloadAction, PageLink, Shell } from "./Shell.tsx";
export { DASHBOARDS, type DashboardId, dashboard, daysSince, formatDate, type RunFacts, type RunModel, type Site } from "./site.ts";
export { Spark } from "./Spark.tsx";
