// Print every blob schema as JSON Schema into schemas/, where the Python
// contract test reads them. Run by `npm run build`; CI fails if the tracked
// files differ from what this writes.
import { mkdirSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { BLOBS } from "../src/schemas/index.ts";

const out = new URL("../schemas/", import.meta.url);
mkdirSync(out, { recursive: true });
for (const file of readdirSync(out)) if (file.endsWith(".schema.json")) rmSync(new URL(file, out));
for (const [name, schema] of Object.entries(BLOBS)) {
  const document = { $schema: "https://json-schema.org/draft/2020-12/schema", title: `window.__${name}__`, ...schema.json() };
  writeFileSync(new URL(`${name}.schema.json`, out), JSON.stringify(document, null, 1) + "\n");
}
console.log(`schemas/: ${Object.keys(BLOBS).length} blob schemas`);
