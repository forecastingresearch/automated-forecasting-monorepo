"""Manifest-driven page assembly for dashboard pages under web/<name>/.

Assembles an on-disk dashboard page (index.html) from ordered chunks plus a
manifest, so the page is a build ARTIFACT instead of a hand-edited source. See
web/demo/manifest.json for the layout this module reads:

    {"target": "index.html",
     "blobs": ["GRAPH4", "TIMELINE", "GRAPH1", ...],
     "chunks": ["index.html"]}

Since December 2026 the one chunk is the built frontend, web/demo/index.html
(`npm run build` compiles it from web/src/, and it is tracked), so nothing
here runs Node.

The assembly itself is the dashboard kit's (packages/dashboard, dashboard.page),
shared with the other dashboards; this module binds it to AIRO's paths.

Two functions matter to callers:

    assemble(page_dir) -> str
        Concatenates page_dir's chunks (manifest order) into the page
        SKELETON: the full page text with every window.__NAME__ data blob's
        marker block collapsed to the empty pair it normally surrounds,
        "<!--NAME_DATA--><!--/NAME_DATA-->" -- each such pair lives inside
        whichever chunk spans that point in the page, verbatim.

    hydrate_page(page_dir, blobs) -> str
        assemble()s the skeleton, then splices each blob into its marker
        pair using the exact block format redlines.hydrate.inject() writes
        to disk (start marker, newline, the window.__NAME__ <script> tag,
        newline, end marker) -- so the result is byte-identical to what
        inject() would produce against the real page, without touching
        disk. `blobs` needs one entry per name in the manifest's "blobs".

write_skeleton(page_dir) writes assemble()'s output (no blobs spliced in)
straight to the manifest's target page. It exists for future CLI wiring and
is not called anywhere yet -- callers invoke it explicitly.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import REPO_ROOT   # also puts packages/dashboard on the path
from dashboard import page as _kit


def _resolve(page_dir) -> Path:
    p = Path(page_dir)
    return p if p.is_absolute() else REPO_ROOT / p


def _manifest(page_dir) -> dict:
    d = _resolve(page_dir)
    return json.loads((d / "manifest.json").read_text(encoding="utf-8"))


def assemble(page_dir) -> str:
    """Concatenate page_dir's chunks (manifest order) into the skeleton."""
    return _kit.skeleton(_resolve(page_dir))


def hydrate_page(page_dir, blobs: dict) -> str:
    """assemble() page_dir's skeleton, then inject every manifest blob.

    Returns the final page text; writes nothing. Raises ValueError if a
    manifest blob name's marker pair isn't found in the assembled skeleton
    (e.g. a chunking bug dropped or duplicated it).
    """
    return _kit.render(_resolve(page_dir), blobs)


def write_skeleton(page_dir, out_path=None) -> Path:
    """Write assemble(page_dir)'s output to the manifest's target page, with
    no blobs spliced in. Only writes when a caller explicitly asks."""
    manifest = _manifest(page_dir)
    target = Path(out_path) if out_path is not None else REPO_ROOT / manifest["target"]
    target.write_text(assemble(page_dir), encoding="utf-8")
    return target
