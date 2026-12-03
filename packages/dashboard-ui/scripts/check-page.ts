// Check a built or published page's data against the blob schemas:
//
//   node packages/dashboard-ui/scripts/check-page.ts path/to/index.html [NAME ...]
//
// With no names, checks every <!--NAME_DATA--> block the page carries. Use it
// on a page downloaded from production before porting a dashboard, to see
// whether its schema describes real published data.
import { readFileSync } from "node:fs";
import { BLOBS } from "../src/schemas/index.ts";

const [file, ...wanted] = process.argv.slice(2);
if (!file) {
  console.error("usage: check-page.ts index.html [NAME ...]");
  process.exit(2);
}
const html = readFileSync(file, "utf8");
const blocks = new Map<string, string>();
for (const match of html.matchAll(/<!--([A-Z][A-Z0-9_]*)_DATA-->\s*<script>\s*window\.__\1__\s*=\s*(.*?)\s*;\s*<\/script>\s*<!--\/\1_DATA-->/gs)) {
  blocks.set(match[1]!, match[2]!);
}
let failed = false;
for (const name of wanted.length ? wanted : blocks.keys()) {
  const text = blocks.get(name);
  const schema = BLOBS[name];
  try {
    if (text === undefined) throw new Error("no such data block in the page");
    if (!schema) throw new Error("no schema with this name");
    schema.parse(JSON.parse(text), name);
    console.log(`ok    ${name}`);
  } catch (error) {
    failed = true;
    console.log(`FAIL  ${name}: ${(error as Error).message}`);
  }
}
process.exit(failed ? 1 : 0);
