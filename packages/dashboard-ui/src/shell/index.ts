// @fri/dashboard-ui/shell: the frame, cards and pages every dashboard shares.
// Styles: import "@fri/dashboard-ui/shell.css" after theme.css and components.css.
export { ChartCard, Empty, Featured, Figure, ForecastCard, type ForecastRow, Note, type Opener, When } from "./cards.tsx";
export { linkTo, useCopy } from "./copy.ts";
export { Menu } from "./Menu.tsx";
export { AboutPage, DataPage, llmsText, promptText } from "./pages.tsx";
export { type QuestionItem, QuestionList, QuestionMenu } from "./QuestionList.tsx";
export { closeQuestion, navigate, openQuestion, type Page, param, parseRoute, pathOf, type Route, setParam, useRoute, withParam } from "./route.ts";
export { Segmented } from "./Segmented.tsx";
export { type DownloadAction, PageLink, Shell } from "./Shell.tsx";
export { SidePanel } from "./SidePanel.tsx";
export { changeSince, DASHBOARDS, type DashboardId, dashboard, daysSince, formatDate, type RunFacts, type RunModel, type Site } from "./site.ts";
export { Spark } from "./Spark.tsx";
