"""The AIRO page is a tracked, prebuilt file that stdlib Python splices data into.

web/ is the page's source (React + TypeScript on packages/dashboard-ui).
`npm run build` writes web/demo/index.html, the manifest's only chunk, and
`redlines assemble` splices the thirteen blobs into it to make the tracked
index.html that production deploys. Building, deploying and republishing AIRO
never run Node. CI rebuilds web/demo/index.html and fails if the tracked bytes
differ; tests/test_assemble_golden.py holds index.html to the builders.
"""
import json
import re
from pathlib import Path

import pytest
from dashboard import page

AIRO = Path(__file__).resolve().parents[1]
REPO = AIRO.parents[1]
WEB = AIRO / "web" / "demo"
BLOBS = ["GRAPH4", "TIMELINE", "GRAPH1", "GRAPH2", "DATABANK", "GRAPH3", "CONDITIONAL",
         "CAPABILITY", "AXES", "OBSERVATIONAL", "CAUSAL", "METHOD", "RATIONALES"]
ANALYTICS = '<script async src="https://plausible.io/js/pa-3u4Edz2m1_b6GvluJUp0Y.js"></script>'


def empty(name):
    return f"<!--{name}_DATA--><!--/{name}_DATA-->"


def source():
    return (WEB / "index.html").read_text(encoding="utf-8")


def test_the_page_is_one_tracked_chunk_with_thirteen_marker_pairs():
    manifest = json.loads((WEB / "manifest.json").read_text(encoding="utf-8"))
    # packages/ops reads this directory (dashboard_projects.py: web='web/demo',
    # assembled='index.html'); the blob list is the data contract and does not move.
    assert manifest == {"target": "index.html", "blobs": BLOBS, "chunks": ["index.html"]}
    assert sorted(p.name for p in WEB.iterdir()) == ["index.html", "manifest.json"]
    html = source()
    assert re.findall(r"<!--/?[A-Z][A-Z0-9_]*_DATA-->", html) == [m for name in BLOBS for m in (f"<!--{name}_DATA-->", f"<!--/{name}_DATA-->")]
    for name in BLOBS:
        assert html.count(empty(name)) == 1
    # Every marker pair comes before the script that reads the blobs.
    assert html.index(empty(BLOBS[-1])) < html.index('<script type="module"')


def test_the_page_is_self_contained():
    """One file: no library, stylesheet, module or font is fetched from a CDN,
    and nothing is compiled in the browser. The one script loaded from
    elsewhere is the visitor analytics, which the page works without."""
    html = source()
    assert html.lower().startswith("<!doctype html>") and '<div id="root"></div>' in html
    assert re.findall(r"<script[^>]*\ssrc=[^>]*>\s*</script>", html) == [ANALYTICS]
    assert not re.search(r"<link[^>]*rel=[\"']?(stylesheet|modulepreload|preconnect)", html)
    for gone in ("unpkg.com", "babel", "tippy", "react.development", "text/babel"):
        assert gone not in html.lower(), gone
    # The analytics pair, then the one inline module; nothing in the module
    # could end its element early or open an HTML comment.
    assert html.count("</script>") == 3 and html.count('<script type="module"') == 1
    module = html[html.index('<script type="module"'):]
    script = module[:module.index("</script>")]
    assert "<!--" not in script and "</script" not in script
    # The fonts (DM Sans, Lora, DM Mono) are packed into the page: it fetches
    # no font file, and each family's license notice travels with it. The
    # notice names the host the files came from; nothing loads from it.
    assert "web/fonts" not in html and not re.search(r"url\([^)]*\.(woff2?|ttf|otf)", html)
    assert not re.search(r"(url\(|src=|href=)[\"']?(https?:)?//fonts\.(googleapis|gstatic)\.com", html)
    assert "SIL OPEN FONT LICENSE" in html
    for family in ("DM Mono", "DM Sans", "Lora"):
        assert f"The {family} Project Authors" in html


def test_the_page_source_has_no_markup_or_code_sinks():
    """The page builds its DOM through React from typed data: no source file
    (AIRO's or the shared package's) turns a string into markup or code."""
    sinks = re.compile(r"innerHTML|outerHTML|dangerouslySetInnerHTML|insertAdjacentHTML|document\.write|\beval\s*\(|new Function\b|createContextualFragment|srcdoc")
    files = [p for root in (AIRO / "web" / "src", REPO / "packages" / "dashboard-ui" / "src")
             for p in sorted(root.rglob("*")) if p.suffix in (".ts", ".tsx")]
    assert len(files) > 20
    found = [f"{p.relative_to(REPO)}:{n}" for p in files
             for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if sinks.search(line)]
    assert found == []


def test_a_link_from_data_is_followed_only_through_the_url_guard():
    """An href that is not a literal comes from a blob (a model's cited
    source, a reference URL), so it must be a name bound by safeUrl()."""
    found = []
    for p in sorted((AIRO / "web" / "src").rglob("*.tsx")):
        text = p.read_text(encoding="utf-8")
        for m in re.finditer(r"<a\b[^>]*?\shref=\{([^}]*)\}", text):
            name = m[1].strip()
            if not (re.fullmatch(r"\w+", name) and re.search(rf"\bconst {name} = safeUrl\(", text)):
                found.append(f"{p.name}:{text[:m.start()].count(chr(10)) + 1}: href={{{name}}}")
    assert found == [], "bind a data URL with `const href = safeUrl(url)` before it reaches an <a>"


def blobs(seed):
    """A value per blob that would break a careless splice."""
    return {name: {"name": name, "seed": seed, "text": f"{seed} </script><!-- {name} -->   &amp;"} for name in BLOBS}


def test_assemble_splices_data_without_node():
    data = blobs("a")
    html = page.render(WEB, data)
    assert list(page.blocks(html.encode())) == [f"{name}_DATA" for name in BLOBS]
    for name in BLOBS:
        assert page.payload(html.encode(), name) == data[name]
    # A string in the data cannot close the script element it is embedded in.
    assert "a </script>" not in html
    bare = html
    for name in BLOBS:
        bare = bare.replace(page.block(name, data[name]), empty(name))
    assert bare == source()


def test_the_tracked_page_is_this_frontend_around_its_data():
    """index.html is what production deploys (assembled='index.html'). Outside
    its data blocks it is web/demo/index.html, byte for byte."""
    tracked = (AIRO / "index.html").read_bytes()
    template = page.render(WEB, dict.fromkeys(BLOBS)).encode()
    assert list(page.blocks(tracked)) == list(page.blocks(template))
    assert page.swap_frontend(template, tracked) == tracked


def test_frontend_deploy_keeps_published_data_byte_for_byte():
    """mode=standard publishes the tracked page around the data already on the
    site: page.swap_frontend, as production.py's publish_frontend calls it."""
    template = (AIRO / "index.html").read_bytes()
    data = blobs("published")
    # What an earlier frontend published: a different page around the same blocks.
    older = ("<!DOCTYPE html><html><head><title>old</title>\n" + "\n".join(page.block(name, data[name]) for name in BLOBS)
             + '\n</head><body>old UI<script type="text/babel">render()</script></body></html>').encode()
    for published in (older, page.render(WEB, data).encode()):
        swapped = page.swap_frontend(template, published)
        assert page.blocks(swapped) == page.blocks(published)
        for name in BLOBS:
            assert page.payload(swapped, name) == data[name]
        assert b"old UI" not in swapped and b"text/babel" not in swapped
        # Outside the data blocks the result is the new template, byte for byte.
        restored = swapped
        for name in BLOBS:
            restored = restored.replace(page.blocks(published)[f"{name}_DATA"], page.blocks(template)[f"{name}_DATA"])
        assert restored == template
    # Swapping in the same frontend again changes nothing.
    current = page.render(WEB, data).encode()
    assert page.swap_frontend(page.render(WEB, dict.fromkeys(BLOBS)).encode(), current) == current


def test_a_frontend_cannot_be_deployed_around_different_blocks():
    template = (AIRO / "index.html").read_bytes()
    fewer = ("<html><head>" + "".join(page.block(name, {}) for name in BLOBS[:-1]) + "</head></html>").encode()
    with pytest.raises(RuntimeError, match="data blocks changed"):
        page.swap_frontend(template, fewer)
