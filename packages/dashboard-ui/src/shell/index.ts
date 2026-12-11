// @fri/dashboard-ui/shell: the frame, cards and pages every dashboard shares.
// Styles: import "@fri/dashboard-ui/shell.css" after theme.css and components.css.
//
// Dialog, Download and Legend here are the shell's versions of the components
// with those names in "@fri/dashboard-ui". A page on the shell imports them
// from here. The root versions stay as they are for the pages not on the shell
// yet, until every dashboard is on it.
export { ChartCard, Empty, Featured, Figure, ForecastCard, type ForecastRow, Note, type Opener, When } from "./cards.tsx";
export { linkTo, useCopy } from "./copy.ts";
export { Dialog, type DialogContent, type DialogStep, type DialogView } from "./Dialog.tsx";
export { Download } from "./Download.tsx";
export { Legend, type LegendItem } from "./Legend.tsx";
export { Menu } from "./Menu.tsx";
export { AboutPage, DataPage, llmsText, promptText } from "./pages.tsx";
export { type QuestionItem, QuestionList, QuestionMenu } from "./QuestionList.tsx";
export { closeQuestion, navigate, openQuestion, type Page, param, parseRoute, pathOf, type Route, setParam, useRoute, withParam } from "./route.ts";
export { Segmented } from "./Segmented.tsx";
export { type DownloadAction, PageLink, Shell } from "./Shell.tsx";
export { SidePanel } from "./SidePanel.tsx";
export { changeSince, DASHBOARDS, type DashboardId, dashboard, daysSince, formatDate, type RunFacts, type RunModel, type Site } from "./site.ts";
export { Spark } from "./Spark.tsx";
