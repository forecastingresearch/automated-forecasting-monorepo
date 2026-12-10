import "@fri/dashboard-ui/theme.css";
import "@fri/dashboard-ui/components.css";
import "@fri/dashboard-ui/shell.css";
import "@fri/dashboard-ui/fonts/dm-mono.css";
import "@fri/dashboard-ui/fonts/dm-sans.css";
import "@fri/dashboard-ui/fonts/lora.css";
import "./page.css";
import { BlobMissingError, loadBlob } from "@fri/dashboard-ui";
import { eeai } from "@fri/dashboard-ui/schemas";
import { navigate } from "@fri/dashboard-ui/shell";
import { createRoot } from "react-dom/client";
import { App } from "./App.tsx";
import { buildModel, legacyAddress } from "./model.ts";

const root = createRoot(document.getElementById("root")!);

// "warn": published data outlives this frontend (a frontend-only deploy keeps
// it byte for byte), so a field this schema does not expect is reported on the
// console and the page still draws what it can.
loadBlob("EEAI", eeai.EEAI, { onInvalid: "warn" }).then(
  (blob) => {
    // An old link kept its settings in the hash: go to the address that now holds them.
    const address = legacyAddress(location.hash, buildModel(blob).terms);
    if (address) navigate(address, { replace: true });
    root.render(<App blob={blob} />);
  },
  (error: unknown) => {
    root.render(<main>{error instanceof BlobMissingError ? "This page has no forecast data yet." : "The forecast data could not be read."}</main>);
    if (!(error instanceof BlobMissingError)) throw error;
  },
);
