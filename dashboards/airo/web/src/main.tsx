import "@fri/dashboard-ui/theme.css";
import "@fri/dashboard-ui/components.css";
import "@fri/dashboard-ui/fonts/dm-mono.css";
import "./page.css";
import { BlobMissingError, loadBlob, type Schema } from "@fri/dashboard-ui";
import { airo } from "@fri/dashboard-ui/schemas";
import { createRoot } from "react-dom/client";
import { App } from "./App.tsx";
import { airoData, type Blobs } from "./data.ts";

// "warn": published data outlives this frontend (a frontend-only deploy keeps
// it byte for byte), so a field a schema does not expect is reported on the
// console and the page still draws what it can. A blob the page does not
// carry is null, and its panel says so or stays away.
async function read<T>(name: string, schema: Schema<T>): Promise<T | null> {
  try {
    return await loadBlob(name, schema, { onInvalid: "warn" });
  } catch (error) {
    if (error instanceof BlobMissingError) return null;
    throw error;
  }
}

async function readAll(): Promise<Blobs> {
  const names = Object.keys(airo.AIRO) as (keyof Blobs)[];
  const values = await Promise.all(names.map((name) => read(name, airo.AIRO[name] as Schema<unknown>)));
  return Object.fromEntries(names.map((name, index) => [name, values[index]])) as Blobs;
}

const root = createRoot(document.getElementById("root")!);
readAll().then((blobs) => root.render(<App data={airoData(blobs)} />));
