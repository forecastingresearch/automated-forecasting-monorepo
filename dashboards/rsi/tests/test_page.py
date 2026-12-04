"""The RSI page is a tracked, prebuilt file that the stdlib kit splices data into.

dashboards/rsi/web/ is the page's source (React + TypeScript). `npm run build`
writes rsi_dashboard/web/index.html, and that file is all production reads:
building, deploying and republishing RSI never run Node. CI rebuilds it and
fails if the tracked bytes differ.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from dashboard import page, site

from rsi_dashboard.instrument import SOURCE, parse, synthetic

WEB = Path(__file__).resolve().parents[1] / "rsi_dashboard" / "web"
EMPTY = "<!--SURVEY_DATA--><!--/SURVEY_DATA-->"


def blob(runs=(), **extra):
    sections = parse(SOURCE.read_text(encoding="utf-8"))
    return {"instructions": "Answer.", "sections": sections, "conditions": {"full-web": "Full web access"},
            "runs": list(runs), "synthetic": False, **extra}


def arm(day, probability):
    sections = parse(SOURCE.read_text(encoding="utf-8"))
    response = synthetic(sections)
    response["answers"]["Q3.2"]["probability"] = probability
    return {"id": day, "web_access": "full-web", "date": day, "answers": response["answers"],
            "models": [{"id": "example/model", "label": "Example </script> model", **response}]}


def test_the_page_is_one_tracked_chunk_with_the_survey_marker_pair():
    manifest = page.manifest(WEB)
    assert manifest == {"chunks": ["index.html"], "blobs": ["SURVEY"]}
    # Everything the manifest names ships with the package (pyproject package-data: web/*.html, web/manifest.json).
    assert sorted(p.name for p in WEB.iterdir()) == ["index.html", "manifest.json"]
    source = (WEB / "index.html").read_text(encoding="utf-8")
    assert source.count(EMPTY) == 1
    assert re.findall(r"<!--/?[A-Z][A-Z0-9_]*_DATA-->", source) == ["<!--SURVEY_DATA-->", "<!--/SURVEY_DATA-->"]
    # The marker pair comes before the script that reads it.
    assert source.index(EMPTY) < source.index("<script")


def test_the_page_is_self_contained():
    """One file: no script, stylesheet or module fetched from anywhere, so it
    works behind the password gate and from a file:// preview."""
    source = (WEB / "index.html").read_text(encoding="utf-8")
    assert source.lower().startswith("<!doctype html>") and '<div id="root"></div>' in source
    assert not re.search(r"<script[^>]*\ssrc=", source)
    assert not re.search(r"<link[^>]*rel=[\"']?(stylesheet|modulepreload)", source)
    # One inline script element, and nothing in it that could end it early or
    # open an HTML comment (which would change how the rest is parsed).
    assert source.count("</script>") == 1 and source.count('<script type="module"') == 1
    script = source[source.index('<script type="module"'):source.index("</script>")]
    assert "<!--" not in script
    assert "unpkg.com" not in source and "babel" not in source.lower()
    # The fonts' license notice travels with the fonts.
    assert "SIL OPEN FONT LICENSE" in source and "DM Mono Project Authors" in source


def test_render_splices_data_without_node():
    data = blob([arm("2026-11-20", 40)])
    html = page.render(WEB, {"SURVEY": data})
    assert page.payload(html.encode(), "SURVEY") == data
    assert list(page.blocks(html.encode())) == ["SURVEY_DATA"]
    # A string in the data cannot close the script element it is embedded in.
    assert "Example </script> model" not in html and "Example <\\/script> model" in html
    assert html.replace(page.block("SURVEY", data), EMPTY) == (WEB / "index.html").read_text(encoding="utf-8")


def test_frontend_deploy_keeps_published_data_byte_for_byte():
    """`dashboardctl rsi deploy` (mode=standard) publishes this template around
    the data already on the site: page.swap_frontend, as production.py calls it."""
    data = blob([arm("2026-11-13", 30), arm("2026-11-20", 40)])
    template = page.render(WEB, dict.fromkeys(page.manifest(WEB)["blobs"])).encode()
    assert page.payload(template, "SURVEY") is None
    # What an earlier frontend published: a different page around the same block.
    for published in (
        ("<!DOCTYPE html><html><head><title>old</title>\n" + page.block("SURVEY", data) + "\n</head><body>old UI<script>render()</script></body></html>").encode(),
        page.render(WEB, {"SURVEY": data}).encode(),
    ):
        swapped = page.swap_frontend(template, published)
        assert page.blocks(swapped) == page.blocks(published)
        assert page.payload(swapped, "SURVEY") == data
        assert b"old UI" not in swapped
        # Outside the data block the result is the new template, byte for byte.
        assert swapped.replace(page.blocks(published)["SURVEY_DATA"], page.blocks(template)["SURVEY_DATA"]) == template
    # Swapping in the same frontend again changes nothing.
    current = page.render(WEB, {"SURVEY": data}).encode()
    assert page.swap_frontend(template, current) == current


def test_a_frontend_cannot_be_deployed_around_different_blocks():
    template = page.render(WEB, {"SURVEY": None}).encode()
    other = ("<html><head>" + page.block("EEAI", {}) + "</head></html>").encode()
    with pytest.raises(RuntimeError, match="data blocks changed"):
        page.swap_frontend(template, other)


@pytest.mark.parametrize("argv,synthetic_flag", [([], False), (["--synthetic"], True)])
def test_the_build_writes_a_complete_site(tmp_path, argv, synthetic_flag):
    """`python -m rsi_dashboard`, as the registry's build command runs it."""
    out = tmp_path / "site"
    subprocess.run([sys.executable, "-m", "rsi_dashboard", "--site", str(out), *argv], check=True, capture_output=True)
    site.verify(out)
    assert [p.name for p in out.iterdir()] == ["index.html"]
    data = page.payload((out / "index.html").read_bytes(), "SURVEY")
    assert data["synthetic"] is synthetic_flag and len(data["runs"]) == int(synthetic_flag)
    assert json.dumps(data["sections"]) == json.dumps(parse(SOURCE.read_text(encoding="utf-8")))
    assert set(site.snapshot(out)["blocks"]) == {"SURVEY_DATA"}
