"""redlines.autoreg: a model the index ranks into the panel gets a row with no hand step."""
import csv
import json
from datetime import date

import pytest

from redlines import autoreg, eci, registry


@pytest.mark.parametrize("name, ids, want", [
    ("GPT-6.1 Sol", ["gpt-6-sol", "gpt-6.1-sol", "gpt-6.1-sol-2026-09-29", "gpt-6.1-sol-mini"], "gpt-6.1-sol"),
    ("Claude Opus 5.5", ["claude-opus-5", "claude-opus-5-5", "claude-opus-5-5-20260922"], "claude-opus-5-5"),
    ("Claude Opus 5.5", ["claude-opus-5-5-20260922"], "claude-opus-5-5-20260922"),
    ("Gemini 3.1 Pro", ["gemini-3.1-pro-preview", "gemini-3.1-pro-preview-tts"], "gemini-3.1-pro-preview"),
    ("Grok 4.20", ["grok-4.20-0309-reasoning"], None),               # a suffix that is not a date
    ("Model 1", ["model-1-2025", "model-1-2026"], None),             # two equally good
    ("GPT-6 Sol", ["gpt-6.1-sol"], None),
    ("Muse Wonder", ["muse-spark-1.3", "muse-wonder-1.0"], "muse-wonder-1.0"),
])
def test_match_id(name, ids, want):
    assert autoreg.match_id(name, ids) == want


def test_the_model_lists_can_go_through_a_proxy(monkeypatch):
    providers = dict(autoreg.PROVIDERS)
    for name in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert autoreg.models_url(providers["anthropic"]) == "https://api.anthropic.com/v1/models?limit=1000"
    assert autoreg.models_url(providers["openai"]) == "https://api.openai.com/v1/models"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://fri-llm.int.exe.xyz/")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://fri-llm.int.exe.xyz/v1")
    assert autoreg.models_url(providers["anthropic"]) == "https://fri-llm.int.exe.xyz/v1/models?limit=1000"
    assert autoreg.models_url(providers["openai"]) == "https://fri-llm.int.exe.xyz/v1/models"
    assert autoreg.models_url(providers["google"]).startswith("https://generativelanguage.googleapis.com/")


def test_a_listed_id_loses_its_prefix(monkeypatch):
    import io
    reply = {"data": [{"id": "anthropic/claude-fable-5-2"}, {"id": "claude-opus-5-5"}, {"name": "models/gemini-4-neon"}]}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "implicit")
    monkeypatch.setattr(autoreg.urllib.request, "urlopen",
                        lambda req, timeout: io.BytesIO(json.dumps(reply).encode()))
    ids = autoreg.list_models(dict(autoreg.PROVIDERS)["anthropic"])
    assert ids == ["claude-fable-5-2", "claude-opus-5-5", "gemini-4-neon"]
    assert autoreg.match_id("Claude Fable 5.2", ids) == "claude-fable-5-2"


def test_meta_direct_provider_is_configured():
    name, prov = autoreg.provider_for("Meta AI")
    assert name == "meta"
    assert prov["key"] == "META_API_KEY"
    assert prov["route"] == "meta/{id}"
    assert prov["url"] == "https://api.meta.ai/v1/models"


def test_family_matches_the_hand_rows():
    # The one-seat rule must hold across hand and automatic rows.
    by_epoch = {m["epoch_name"]: m["family"] for m in registry.MODELS if not m.get("auto")}
    for name in ["Claude Opus 5.5", "Claude Sonnet 5.5", "Claude Fable 5.1", "GPT-6 Astra",
                 "GPT-5.6 Sol", "GPT-5.5 Pro", "GPT-5.5", "Gemini 3.1 Pro", "Grok 4.20", "DeepSeek-V3"]:
        assert autoreg.family_for(name) == by_epoch[name], name
    assert autoreg.family_for("GPT-6.1 Sol") == "gpt-sol"


def test_label():
    assert autoreg.label_for("Claude Opus 5.5") == "Opus 5.5"
    assert autoreg.label_for("GPT-6.1 Sol") == "GPT-6.1 Sol"


def test_separation_is_the_validators_scale():
    # dataviz validate_palette.js on this pair: deutan 30.1, normal 32.2.
    assert 27 < autoreg.separation("#4f5bd5", "#5f8f1f") < 33
    assert autoreg.separation("#4f5bd5", "#4f5bd5") == 0


def test_pick_color_stands_apart_from_the_panel():
    panel = ["#4f5bd5", "#0e7c7b", "#d4892a", registry.RETIRED_COLOR]
    c = autoreg.pick_color(panel)
    assert c in autoreg.SPARE_COLORS
    worst = min(autoreg.separation(c, n) for n in panel)
    assert all(worst >= min(autoreg.separation(s, n) for n in panel) for s in autoreg.SPARE_COLORS)
    assert autoreg.pick_color(panel, taken=[c]) != c


def _snapshot(tmp_path, rows):
    path = tmp_path / "epoch_capabilities_index_2026-10-07.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Model", "Display name", "eci", "eci_ci_low", "eci_ci_high", "date",
                    "Organization", "Country (of organization)", "Model accessibility",
                    "Accessibility group", "model_versions"])
        for name, eci, org in rows:
            w.writerow([name, name, eci, eci - 3, eci + 4, "2026-09-29", org, "United States of America",
                        "API access", "Closed weights", ""])
    return date(2026, 10, 7), path


# Rule B index: 4 distinct developer labs (Anthropic, OpenAI, Google, xAI).
# Gemini 4 Neon is the new un-registered model taking Google's seat; GPT-6.1 Sol
# is a second OpenAI model below GPT-6 Astra and must be passed over under Rule B.
INDEX = [("Claude Opus 5.5", 167.33, "Anthropic"), ("GPT-6 Astra", 166.45, "OpenAI"),
         ("GPT-6.1 Sol", 166.09, "OpenAI"), ("Gemini 4 Neon", 165.50, "Google DeepMind"),
         ("Claude Sonnet 5.5", 165.03, "Anthropic"), ("Grok 4.20", 164.10, "xAI")]


def test_resolve_adds_the_new_model(tmp_path):
    snap = _snapshot(tmp_path, INDEX)
    out = tmp_path / "auto_models.json"
    probed = []
    added, skipped = autoreg.resolve(snapshot=snap, path=out,
                                     lister=lambda p: ["gemini-3.1-pro", "gemini-4-neon", "gemini-4-neon-mini"],
                                     prober=lambda i: probed.append(i) or {"ok": True, "effort": "high"})
    # Rule B passes over GPT-6.1 Sol (OpenAI already seated via GPT-6 Astra) and resolves Gemini 4 Neon.
    assert [m["epoch_name"] for m in added] == ["Gemini 4 Neon"]
    m = added[0]
    assert m["litellm_id"] == "gemini/gemini-4-neon" and probed == [m["litellm_id"]]
    assert (m["key"], m["family"], m["label"], m["architecture"]) == \
        ("gemini-4-neon", "gemini-neon", "Gemini 4 Neon", "undisclosed")
    assert m["color"] in autoreg.SPARE_COLORS
    assert json.loads(out.read_text()) == added
    # Recorded once: a second pass adds nothing and probes nothing.
    again, _ = autoreg.resolve(snapshot=snap, path=out, lister=lambda p: ["gemini-4-neon"],
                               prober=lambda i: pytest.fail("probed twice"))
    assert again == []


def test_a_failed_probe_takes_no_seat(tmp_path):
    snap = _snapshot(tmp_path, INDEX)
    out = tmp_path / "auto_models.json"
    added, skipped = autoreg.resolve(snapshot=snap, path=out, lister=lambda p: ["gemini-4-neon"],
                                     prober=lambda i: {"ok": False, "error": "BadRequestError"})
    assert added == [] and not out.exists()
    assert skipped and skipped[0][0] == "Gemini 4 Neon" and "probe" in skipped[0][1]


def test_the_probe_is_one_cell_through_pi(tmp_path, monkeypatch):
    """The probe runs the panel's own loop (redlines.pi_loop -> agent-box's
    harness.run), asks for one cell, and takes a seat only when it arrives."""
    from redlines import pi_loop
    monkeypatch.delenv("REDLINES_REASONING", raising=False)
    monkeypatch.setenv("REDLINES_PI_DIR", str(tmp_path))
    monkeypatch.setenv("REDLINES_PI_CWD", str(tmp_path / "w"))
    seen = {}

    def run(**kw):
        seen.update(kw)
        answer = {"forecasts": [{"question_id": "ping", "horizon": "0"}]} if kw["model"] != "openai/broken" else {}
        return {"rc": 0, "seconds": 3.0, "answer": answer, "forced": False, "workdir": str(tmp_path),
                "evidence": [], "usage": {"turns": 1, "cost_usd": 0.01}, "debrief": None, "trace": None}

    def call(*a, **kw):
        return pi_loop.call_tools(*a, run=run, **kw)
    assert autoreg.probe("openai/responses/gpt-6.1-sol", call=call) == {"ok": True, "effort": "xhigh"}
    assert seen["model"] == "openai/gpt-6.1-sol" and seen["allowed_keys"] == ["ping|0"]
    assert seen["max_turns"] == 2 and seen["timeout"] == autoreg.PROBE_TIMEOUT and seen["research_tools"] == ()
    out = autoreg.probe("openai/broken", call=call)
    assert out["ok"] is False and "submit_forecast not called" in out["error"]


def test_unmatched_and_unlistable_are_skipped(tmp_path):
    snap = _snapshot(tmp_path, INDEX[:2] + [("Mystery 1", 166.2, "Nobody Labs"), ("Gemini 4 Neon", 165.5, "Google DeepMind")])
    out = tmp_path / "auto_models.json"

    def boom(p):
        raise OSError("network down")
    added, skipped = autoreg.resolve(snapshot=snap, path=out, lister=boom,
                                     prober=lambda i: pytest.fail("nothing to probe"))
    assert added == []
    assert {name for name, _ in skipped} == {"Mystery 1", "Gemini 4 Neon"}


def test_registry_reads_the_record(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, INDEX)
    out = tmp_path / "auto_models.json"
    autoreg.resolve(snapshot=snap, path=out, lister=lambda p: ["gemini-4-neon"],
                    prober=lambda i: {"ok": True})
    real = registry.load_epoch_index

    def with_snapshot():
        idx = real()
        for name, rec in eci.load(snap[1]).items():
            idx.setdefault(name, rec)
        return idx
    monkeypatch.setattr(registry, "load_epoch_index", with_snapshot)
    auto = [m for m in registry._build_models(out) if m.get("auto")]
    assert [m["label"] for m in auto] == ["Gemini 4 Neon"]
    assert auto[0]["eci"] == 165 and auto[0]["roles"] == []
    # A hand row for the same model wins.
    out.write_text(json.dumps([dict(json.loads(out.read_text())[0], epoch_name="GPT-6 Astra")]))
    assert not [m for m in registry._build_models(out) if m.get("auto")]


# ── the check: today's index, probed, nothing recorded ──────────────────────
def _check(tmp_path, index, **kw):
    """check() against a fake index download; -> (report, skipped, the probes made)."""
    fetched, probed = [], []

    def fetch(today, snapshot_dir):
        assert snapshot_dir != eci.SNAPSHOT_DIR
        fetched.append(snapshot_dir)
        return _snapshot(snapshot_dir, index)[1]
    kw.setdefault("lister", lambda p: ["gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gemini-4-neon"])
    kw.setdefault("prober", lambda i: probed.append(i) or {"ok": True, "effort": "high"})
    kw.setdefault("held", lambda provider: True)
    report, skipped, _ = autoreg.check(today=date(2026, 10, 7), fetch=fetch, path=tmp_path / "auto_models.json", **kw)
    assert len(fetched) == 1 and not fetched[0].exists()      # the download is gone with its directory
    return report, skipped, probed


def _data_files():
    return sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in eci.SNAPSHOT_DIR.iterdir())


def test_check_probes_a_new_panel_model_and_records_nothing(tmp_path):
    before = _data_files()
    report, skipped, probed = _check(tmp_path, INDEX)
    assert report == {"ok": True, "dry_run": False, "snapshot": "2026-10-07",
                      "panel": ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 4 Neon", "Grok 4.20"],
                      "new": [{"model": "Gemini 4 Neon", "id": "gemini/gemini-4-neon"}],
                      "omitted": [], "errors": []}
    assert probed == ["gemini/gemini-4-neon"] and skipped == []
    # No row, no snapshot: the scheduled run still finds the model new and pages the change itself.
    assert not (tmp_path / "auto_models.json").exists() and _data_files() == before


def test_check_leaves_an_existing_record_byte_for_byte(tmp_path):
    record = tmp_path / "auto_models.json"
    record.write_text('[{"epoch_name": "Somebody Else 1", "key": "else-1", "family": "else", "color": "#c0399b"}]')
    before = (record.read_bytes(), record.stat().st_mtime_ns)
    report, _, probed = _check(tmp_path, INDEX)
    assert report["ok"] and probed and (record.read_bytes(), record.stat().st_mtime_ns) == before


def test_check_dry_run_matches_the_id_and_calls_no_model(tmp_path):
    report, _, probed = _check(tmp_path, INDEX, dry_run=True, prober=lambda i: pytest.fail("a dry run must not call a model"))
    assert report["ok"] and report["dry_run"] and probed == []
    assert report["new"] == [{"model": "Gemini 4 Neon", "id": "gemini/gemini-4-neon"}]


@pytest.mark.parametrize("kw, reason", [
    (dict(prober=lambda i: {"ok": False, "error": "BadRequestError: key sk-secret refused at /srv/private"}), "probe_failed"),
    (dict(lister=lambda p: ["gemini-4-neon-mini", "gemini-4-neon-nano"]), "no_match"),
    (dict(lister=lambda p: (_ for _ in ()).throw(OSError("https://internal.example refused sk-secret"))), "list_failed"),
])
def test_check_fails_with_a_reason_code_when_a_keyed_model_above_the_cut_gets_no_row(tmp_path, kw, reason):
    report, skipped, _ = _check(tmp_path, INDEX, **kw)
    assert report["ok"] is False and report["errors"] == [{"model": "Gemini 4 Neon", "reason": reason}]
    assert reason in autoreg.REASONS and skipped[0][1].code == reason
    # Only keyed runnable Rule B seats remain; never backfills a 5th lab.
    assert report["panel"] == ["Claude Opus 5.5", "GPT-6 Astra", "Grok 4.20"]
    assert "secret" not in json.dumps(report) and "/srv" not in json.dumps(report) and "internal" not in json.dumps(report)
    assert not (tmp_path / "auto_models.json").exists()


def test_check_passes_over_rowless_model_in_already_seated_lab(tmp_path):
    """Under Rule B (<=1/lab), a second un-registered model from an already-seated
    lab (Claude Opus 5.4 behind Claude Opus 5.5) is not in the ideal top-4 roster
    and neither gets probed nor blocks the run."""
    index = INDEX[:1] + [("Claude Opus 5.4", 166.9, "Anthropic")] + INDEX[1:]
    report, skipped, probed = _check(tmp_path, index, lister=lambda p: [
        "gpt-6-astra", "gemini-4-neon", "claude-opus-5-4"])
    assert "Claude Opus 5.4" not in [name for name, _ in skipped] and "anthropic/claude-opus-5-4" not in probed
    assert report["ok"] is True
    assert report["errors"] == []
    assert report["panel"] == ["Claude Opus 5.5", "GPT-6 Astra", "Gemini 4 Neon", "Grok 4.20"]


def test_check_verdict_is_the_runs_own_rule_whatever_it_says(tmp_path, monkeypatch):
    from fri_forecaster import panel
    monkeypatch.setattr(panel, "unseated", lambda *a, **kw: (["only 3 of the top 4 in s are models the registry can run; the panel is short"], []))
    report, _, _ = _check(tmp_path, INDEX)
    assert report["ok"] is False and report["errors"] == []
    monkeypatch.setattr(panel, "unseated", lambda *a, **kw: ([], []))
    report, _, _ = _check(tmp_path, INDEX, prober=lambda i: {"ok": False, "error": "x"})
    assert report["ok"] is True and report["errors"] == []


def test_check_omits_a_model_whose_labs_key_is_not_held_as_the_run_does(tmp_path):
    index = [
        ("Claude Opus 5.5", 167.33, "Anthropic"),
        ("GPT-6 Astra", 166.45, "OpenAI"),
        ("Mystery 1", 166.2, "Nobody Labs"),
        ("Gemini 4 Neon", 166.1, "Google DeepMind"),
        ("Grok 4.20", 164.1, "xAI"),
    ]

    def lister(provider):
        raise RuntimeError(f"{provider['key']} is not set")
    report, skipped, probed = _check(tmp_path, index, lister=lister, held=lambda provider: provider != "google")
    assert report["ok"] is True and report["errors"] == [] and probed == []
    assert report["omitted"] == ["Mystery 1", "Gemini 4 Neon"] and [why.code for _, why in skipped] == ["no_provider", "list_failed"]
    # Never backfills with 5th lab (Grok 4.20): only keyed top-4 seats run.
    assert report["panel"] == ["Claude Opus 5.5", "GPT-6 Astra"]


def test_check_prints_one_json_line_and_keeps_the_providers_words_on_stderr(monkeypatch, capsys):
    from redlines import llm
    monkeypatch.setattr(llm, "load_keys", lambda: [])
    why = autoreg.Skipped("probe_failed", "gemini/gemini-4-neon failed the probe: BadRequestError sk-secret")
    seen = []

    def check(dry_run=False):
        seen.append(dry_run)
        return ({"ok": False, "errors": [{"model": "Gemini 4 Neon", "reason": why.code}]}, [("Gemini 4 Neon", why)],
                ["Gemini 4 Neon is in the top 4 and cannot be run"])
    monkeypatch.setattr(autoreg, "check", check)
    assert autoreg.main(["--check"]) == 1 and autoreg.main(["--check", "--dry-run"]) == 1 and seen == [False, True]
    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert len(lines) == 2 and json.loads(lines[0]) == {"probe": {"ok": False, "errors": [{"model": "Gemini 4 Neon", "reason": "probe_failed"}]}}
    assert "sk-secret" in out.err and "sk-secret" not in out.out
    assert "the run would stop: Gemini 4 Neon is in the top 4" in out.err and "would stop" not in out.out
    monkeypatch.setattr(autoreg, "check", lambda dry_run=False: ({"ok": True}, [], []))
    assert autoreg.main(["--check"]) == 0


def test_the_reason_codes_are_the_ones_the_gate_and_the_workflow_accept():
    import importlib.util
    ops = autoreg.REPO_ROOT.parents[1] / "packages" / "ops"
    for name in ("deploy_gate", "gate_result"):
        spec = importlib.util.spec_from_file_location(name, ops / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.PROBE_REASONS == autoreg.REASONS
