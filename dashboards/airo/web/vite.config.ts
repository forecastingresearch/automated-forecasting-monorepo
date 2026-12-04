import { existsSync, readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";
import { viteSingleFile } from "vite-plugin-singlefile";

const here = (path: string) => new URL(path, import.meta.url);
const BLOBS: string[] = JSON.parse(readFileSync(here("demo/manifest.json"), "utf8")).blobs;
const markers = (name: string) => `<!--${name}_DATA--><!--/${name}_DATA-->`;

/** The blobs of the tracked page (../index.html), as `redlines assemble` spliced them in. */
function trackedBlobs(): Map<string, string> {
  const html = readFileSync(here("../index.html"), "utf8");
  const blobs = new Map<string, string>();
  for (const match of html.matchAll(/<!--([A-Z][A-Z0-9_]*)_DATA-->\s*<script>\s*window\.__\1__\s*=\s*(.*?)\s*;\s*<\/script>\s*<!--\/\1_DATA-->/gs)) {
    blobs.set(match[1]!, match[2]!);
  }
  return blobs;
}

/**
 * `npm run dev` has no Python build to splice data in, so put blobs where
 * `redlines assemble` would: the tracked page's, with the fixtures of a
 * complete run over them (packages/dashboard-ui/fixtures/NAME.current.json).
 * FIXTURE=tracked npm run dev shows the tracked page's data alone. Images are
 * served from ./img under the path the published site uses (web/img/).
 */
function fixtureData(): Plugin {
  return {
    name: "airo-fixture-data",
    apply: "serve",
    transformIndexHtml(html) {
      const state = process.env.FIXTURE ?? "current";
      const tracked = trackedBlobs();
      for (const name of BLOBS) {
        const fixture = here(`../../../packages/dashboard-ui/fixtures/${name}.${state}.json`);
        const blob = existsSync(fixture) ? readFileSync(fixture, "utf8") : tracked.get(name);
        if (blob === undefined) continue;
        html = html.replace(markers(name), `<script>window.__${name}__ = ${blob.trim().replaceAll("</", "<\\/")};</script>`);
      }
      return html;
    },
    configureServer(server) {
      server.middlewares.use((request, _response, next) => {
        if (request.url?.startsWith("/web/img/")) request.url = request.url.slice("/web".length);
        next();
      });
    },
  };
}

/** The build must leave every marker pair exactly as the source has it, in manifest order. */
function keepsMarkers(): Plugin {
  return {
    name: "airo-keeps-markers",
    apply: "build",
    enforce: "post",
    transformIndexHtml(html) {
      let from = 0;
      for (const name of BLOBS) {
        if (html.split(markers(name)).length !== 2) throw new Error(`The built page must contain ${markers(name)} exactly once`);
        const at = html.indexOf(markers(name));
        if (at < from) throw new Error(`${markers(name)} is out of the manifest's order`);
        from = at;
      }
      return html;
    },
  };
}

// One self-contained file: `redlines assemble` reads it as the page's only
// chunk (demo/manifest.json), so production never runs Node.
export default defineConfig({
  plugins: [react(), viteSingleFile(), fixtureData(), keepsMarkers()],
  build: {
    outDir: "demo",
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
