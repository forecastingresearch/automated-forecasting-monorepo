import "@fri/dashboard-ui/theme.css";
import "@fri/dashboard-ui/components.css";
import "@fri/dashboard-ui/shell.css";
import "@fri/dashboard-ui/fonts/dm-mono.css";
import "@fri/dashboard-ui/fonts/dm-sans.css";
import "@fri/dashboard-ui/fonts/lora.css";
import "./page.css";
import { BlobMissingError, loadBlob } from "@fri/dashboard-ui";
import { survey } from "@fri/dashboard-ui/schemas";
import { createRoot } from "react-dom/client";
import { App } from "./App.tsx";

const root = createRoot(document.getElementById("root")!);

// "warn": published data outlives this frontend (a frontend-only deploy keeps
// it byte for byte), so a field this schema does not expect is reported on the
// console and the page still draws what it can.
loadBlob("SURVEY", survey.SURVEY, { onInvalid: "warn" }).then(
  (blob) => root.render(<App survey={blob} />),
  (error: unknown) => {
    root.render(<main>{error instanceof BlobMissingError ? "This page has no survey data yet." : "The survey data could not be read."}</main>);
    if (!(error instanceof BlobMissingError)) throw error;
  },
);
