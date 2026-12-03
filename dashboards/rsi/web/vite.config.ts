import { readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";
import { viteSingleFile } from "vite-plugin-singlefile";

const MARKERS = "<!--SURVEY_DATA--><!--/SURVEY_DATA-->";

/**
 * `npm run dev` has no Python build to splice data in, so put a fixture where
 * the kit would: FIXTURE=SURVEY.synthetic npm run dev (default SURVEY.history).
 */
function fixtureData(): Plugin {
  return {
    name: "rsi-fixture-data",
    apply: "serve",
    transformIndexHtml(html) {
      const name = process.env.FIXTURE ?? "SURVEY.history";
      const blob = readFileSync(new URL(`../../../packages/dashboard-ui/fixtures/${name}.json`, import.meta.url), "utf8");
      return html.replace(MARKERS, `<script>window.__SURVEY__ = ${blob.replaceAll("</", "<\\/")};</script>`);
    },
  };
}

/** The build must leave the kit's marker pair exactly as the source has it. */
function keepsMarkers(): Plugin {
  return {
    name: "rsi-keeps-markers",
    apply: "build",
    enforce: "post",
    transformIndexHtml(html) {
      if (html.split(MARKERS).length !== 2) throw new Error(`The built page must contain ${MARKERS} exactly once`);
      return html;
    },
  };
}

// One self-contained file: the Python kit reads it as the page's only chunk
// (../rsi_dashboard/web/manifest.json), so production never runs Node.
export default defineConfig({
  plugins: [react(), viteSingleFile(), fixtureData(), keepsMarkers()],
  build: {
    outDir: "../rsi_dashboard/web",
    emptyOutDir: false,
    target: "es2022",
    reportCompressedSize: false,
  },
  test: {
    environment: "jsdom",
    include: ["tests/**/*.test.{ts,tsx}"],
    setupFiles: ["../../../packages/dashboard-ui/tests/setup.ts"],
  },
});
