"""The composed instrument's workspace: its files, validate.py, and the run that uses it."""
from __future__ import annotations

import ast
import csv
from datetime import date
import json
from pathlib import Path

import pytest

from eeai import config
from eeai.instruments.composed import forecasts, spec as M
from eeai.instruments.composed import synthetic as syn
from eeai.instruments.composed import validate as V
from eeai.instruments.composed import workspace as WA
from fri_forecaster import workspace


def _distinct_rationale(idx: int, rid: str) -> str:
    """Generate a genuinely distinct, non-boilerplate rationale for testing (>120 chars)."""
    vocab_a = [
        "capital deepening", "regulatory bottlenecks", "supply chain reorganization",
        "demographic aging", "energy transition investment", "clinical staffing constraints",
        "software deployment cycles", "union bargaining power", "municipal budget caps",
        "interest rate sensitivity", "export demand elasticity", "freight network modernization",
        "inventory digitization", "licensing reform", "enterprise SaaS adoption",
        "construction permitting lag", "grid modernization spending", "agricultural precision tech",
        "warehouse robotics rollout", "semiconductor fabrication scaling", "compliance overhead",
        "telehealth reimbursement",
    ]
    vocab_b = [
        "BEA value-added trends", "BLS OES wage dispersion", "Census capital expenditure surveys",
        "Federal Reserve Beige Book reports", "CBO labor force projections", "ISM manufacturing surveys",
        "MIT task-exposure studies", "NBER automation working papers", "OECD productivity benchmarks",
        "Stanford AI Index metrics", "McKinsey sector adoption trackers", "IMF global trade outlooks",
        "EIA industrial power forecasts", "HUD housing start series", "CMS healthcare spending tables",
        "NCES enrollment projections", "USDA farm productivity data", "DOT freight tonnage indices",
        "SEC corporate capex filings", "JOLTS vacancy dynamics", "CPS monthly tenure series",
        "BEA-BLS integrated accounts",
    ]
    vocab_c = [
        "margins compress slowly over the decade",
        "output expands ahead of headcount growth",
        "entry-level hiring slows while senior roles persist",
        "physical site constraints cap near-term substitution",
        "workflow redesign lags model capability by several years",
        "price deflation offsets part of real quantity gains",
        "public procurement cycles smooth annual volatility",
        "small-business diffusion trails large-enterprise leaders",
        "liability standards keep human sign-off mandatory",
        "customer preference for in-person service preserves jobs",
        "specialized equipment depreciation stretches adjustment windows",
        "inter-industry input linkages transmit upstream efficiency gains",
        "regional wage differentials shift employment composition",
        "retraining pipelines absorb displaced mid-tier clerical workers",
        "compute and energy costs constrain rapid full automation",
        "higher-margin advisory segments capture surplus value",
        "cyclical sensitivity amplifies tail uncertainty in outer years",
        "international competition limits domestic markup expansion",
        "legacy IT integration creates phased productivity realization",
        "quality improvements show up gradually in measured real output",
        "shifts toward contract work alter average annual hours",
        "skill complementarity lifts upper-tail occupation earnings",
    ]
    a = vocab_a[idx % len(vocab_a)]
    b = vocab_b[(idx * 7 + 3) % len(vocab_b)]
    c = vocab_c[(idx * 11 + 5) % len(vocab_c)]
    d = vocab_a[(idx * 13 + 2 + idx // len(vocab_c)) % len(vocab_a)]         # (so the combinations do not repeat)
    e = vocab_c[(idx * 5 + 1) % len(vocab_c)]
    return (
        f"Assessment #{idx + 1} ({rid}): {a.capitalize()} interacts with {d}, informed by {b}. "
        f"In this trajectory, {c}; meanwhile, {e} as firms adjust investment and staffing plans."
    )


def _populate_valid_workspace(ws_dir: Path, spec: dict, record: dict, today: date) -> None:
    """Populate a seeded EEAI workspace with a complete, valid synthetic forecast."""
    WA.seed_eeai_workspace(ws_dir, spec, record, today)
    cells, final = syn.answer(spec, record, "anthropic/claude-sonnet-5-5", list(M.by_id(spec)), today)
    out_dir = ws_dir / "output"
    out_dir.mkdir(exist_ok=True)

    # Write forecasts.csv
    with (out_dir / "forecasts.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(V.EXPECTED_CSV_COLUMNS)
        for cid, cell in sorted(cells.items()):
            for y, by_s in sorted((cell.get("forecasts") or {}).items()):
                for s, qs in sorted(by_s.items()):
                    w.writerow([cid, y, s, qs["q05"], qs["q25"], qs["q50"], qs["q75"], qs["q95"]])

    # Write genuinely distinct rationales.json
    rids = V._expected_rationale_ids(spec)
    rationales = {rid: _distinct_rationale(idx, rid) for idx, rid in enumerate(rids)}
    (out_dir / "rationales.json").write_text(json.dumps(rationales, indent=2), encoding="utf-8")

    # Write scenario_probabilities.json
    probs = final["scenario_probabilities"]
    (out_dir / "scenario_probabilities.json").write_text(json.dumps(probs, indent=2), encoding="utf-8")


# ── validate_workspace.py tests ──────────────────────────────────────────────

class TestValidateWorkspace:
    def test_validate_script_has_no_identities_or_simulate_dependency(self):
        src = Path(WA.VALIDATE_SCRIPT_PATH).read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module)
                for alias in node.names:
                    imported.add(alias.name)
        assert not (imported & {"identities", "simulate", "metalog", "numpy"})
        # Confirm no bottom-up Fisher / GDP / LFPR identity computation exists in validator code.
        code_no_doc = "\n".join(line for line in src.splitlines() if not line.strip().startswith("#"))
        assert "laspeyres" not in code_no_doc.lower()
        assert "paasche" not in code_no_doc.lower()
        assert "baseline_totals" not in code_no_doc

    def test_valid_complete_workspace_passes_locally_and_in_sandbox(self, tmp_path):
        spec = M.load()
        record = syn.placeholder_record(spec)
        ws = tmp_path / "ws"
        _populate_valid_workspace(ws, spec, record, date(2026, 12, 10))

        report = V.validate_workspace(ws)
        assert report["ok"] is True, report["problems"][:10]
        assert report["stats"]["sets_valid"] == 21231
        assert report["stats"]["rationales_present"] == 211
        assert report["stats"]["probabilities_ok"] is True

        # Also execute validate.py inside the networkless sandbox!
        if workspace.detect_sandbox_backend() is None:
            pytest.skip("no Python sandbox (bwrap or unshare -Urn) on this host")
        res = workspace.run_sandboxed_python(
            ws,
            script="validate.py",
            readonly=WA.WORKSPACE_READONLY,
        )
        assert res["ok"] is True, res
        assert "VALIDATION PASSED" in res["stdout"]

    def test_catches_missing_bounds_monotonicity_simplex_automation_and_wage_order(self, tmp_path):
        spec = M.load()
        record = syn.placeholder_record(spec)
        ws = tmp_path / "ws"
        _populate_valid_workspace(ws, spec, record, date(2026, 12, 10))

        # Corrupt several specific rows in forecasts.csv
        fpath = ws / "output" / "forecasts.csv"
        rows = list(csv.reader(fpath.open(encoding="utf-8")))
        header, body = rows[0], rows[1:]
        new_body = []
        for r in body:
            cid, y, s = r[0], r[1], r[2]
            if (cid, y, s) == ("Q.agriculture", "2026", "slow"):
                continue  # missing row
            if (cid, y, s) == ("Q.mining", "2026", "slow"):
                r = [cid, y, s, "1.1", "1.1", "1.2", "1.3", "1.4"]  # non-strict monotonicity
            if (cid, y, s) == ("lambda.mining", "2026", "slow"):
                r = [cid, y, s, "0.0", "0.2", "0.5", "0.7", "0.9"]  # logit bound violation (0.0)
            if cid.startswith("sigma.retail.") and y == "2026" and s == "slow":
                r = [cid, y, s, "0.06", "0.07", "0.08", "0.09", "0.10"]  # 22 * 0.08 = 1.76 simplex violation
            if cid in ("sA.computer", "sM.computer") and y == "2030" and s == "rapid":
                r = [cid, y, s, "0.55", "0.60", "0.65", "0.70", "0.75"]  # sA+sM = 1.30 > 1.05
            if cid == "p10" and y == "2026" and s == "slow":
                r = [cid, y, s, "2000", "2500", "3000", "3500", "4000"]  # p10 > p50
            new_body.append(r)

        with fpath.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(new_body)

        report = V.validate_workspace(ws)
        assert report["ok"] is False
        joined = "\n".join(report["problems"])
        assert "missing quantile set" in joined
        assert "not strictly increasing" in joined
        assert "outside bounds" in joined
        assert "occupation mix simplex check failed" in joined
        assert "automation share sum check failed" in joined
        assert "earnings percentile ordering check failed" in joined

    def test_links_out_of_the_workspace_are_not_read(self, tmp_path):
        spec = M.load()
        record = syn.placeholder_record(spec)
        secret = "FAKE_KEY=sk-made-up-0000"
        outside = tmp_path / "host"
        outside.mkdir()
        (outside / "keys.env").write_text(secret, encoding="utf-8")
        (outside / "why.json").write_text(json.dumps({"x": secret * 10}), encoding="utf-8")

        # each output file a link
        ws = tmp_path / "ws"
        _populate_valid_workspace(ws, spec, record, date(2026, 12, 10))
        for name, target in (("scenario_probabilities.json", "keys.env"), ("rationales.json", "why.json"),
                             ("forecasts.csv", "keys.env")):
            (ws / "output" / name).unlink()
            (ws / "output" / name).symlink_to(outside / target)
        report = V.validate_workspace(ws)
        assert not report["ok"]
        assert sum("must be a regular file, not a link" in p for p in report["problems"]) == 3
        loaded = WA.load_workspace_outputs(ws, spec)
        assert loaded["rationales"] == {} and loaded["forecasts"] == {}
        assert secret not in json.dumps(loaded)
        assert secret not in json.dumps(WA.validate_submission({"scenario_probabilities": {}}, workspace_dir=str(ws)))

        # output/ itself a link to a folder of valid files outside
        ws2 = tmp_path / "ws2"
        _populate_valid_workspace(ws2, spec, record, date(2026, 12, 10))
        (ws2 / "output").rename(outside / "output")
        (ws2 / "output").symlink_to(outside / "output")
        report = V.validate_workspace(ws2)
        assert sum("must be a regular file, not a link" in p for p in report["problems"]) == 3
        assert WA.load_workspace_outputs(ws2, spec)["forecasts"] == {}

    def test_catches_boilerplate_for_loop_and_stub_rationales(self, tmp_path):
        spec = M.load()
        record = syn.placeholder_record(spec)
        ws = tmp_path / "ws"
        _populate_valid_workspace(ws, spec, record, date(2026, 12, 10))

        # Replace output rationales with lazy for-loop f-string templates!
        rpath = ws / "output" / "rationales.json"
        rationales = json.loads(rpath.read_text(encoding="utf-8"))
        for idx, ind in enumerate(spec["industries"]):
            rid = f"why.slow.output.{ind['id']}"
            rationales[rid] = (
                f"In the slow scenario, {ind['name']} sees modest AI-driven productivity growth of "
                f"{1.2 + idx * 0.05:.2f}% annually through 2050 with steady output expansion and moderate "
                f"price inflation aligned with historical BEA trends."
            )
        rationales["why.base"] = "Too short."
        rationales["why.rapid.capital"] = "See {industry} TODO for capital assumptions across years " + "x" * 100
        rpath.write_text(json.dumps(rationales, indent=2), encoding="utf-8")

        report = V.validate_workspace(ws)
        assert report["ok"] is False
        joined = "\n".join(report["problems"])
        assert "templated/for-loop" in joined or "boilerplate" in joined
        assert "too short" in joined
        assert "placeholder/stub" in joined


# ── EEAI workspace adapter end-to-end ────────────────────────────────────────

class TestWorkspaceAdapterEndToEnd:
    def test_ask_workspace_produces_canonical_rows_and_runs_independent_identities(self, tmp_path):
        spec = M.load()
        record = syn.placeholder_record(spec)
        today = date(2026, 12, 10)
        ws_dir = tmp_path / "eeai-ws"

        def fake_harness_run(**kwargs):
            # Verify workspace mode never turns on flat_context or submit_cells, and passes submit_validator.
            assert kwargs.get("flat_context") is None
            assert kwargs.get("cells_tool") is False
            assert kwargs.get("submit_validator") is not None
            tool_names = {t["name"] for t in kwargs.get("extra_tools") or []}
            assert {"read", "write", "edit", "ls", "grep", "run_python"} <= tool_names

            # Populate valid deliverables inside the seeded workspace
            _populate_valid_workspace(ws_dir, spec, record, today)
            probs = json.loads((ws_dir / "output" / "scenario_probabilities.json").read_text())
            # Also confirm host submit_validator passes
            assert WA.validate_submission({"scenario_probabilities": probs}, workspace_dir=str(ws_dir)) == []

            return {
                "rc": 0,
                "seconds": 42.0,
                "evidence": [{"tool": "web_search", "args": {"query": "US GDP 2025"}, "result": {"results": [{"url": "https://bea.gov"}]}}],
                "usage": {
                    "turns": 8,
                    "input_tokens": 50000,
                    "output_tokens": 12000,
                    "cached_tokens": 30000,
                    "cost_usd": 0.45,
                    "refusals": 0,
                    "refused": False,
                    "compactions": 0,
                    "compaction_failures": 0,
                    "seconds": 42,
                },
                "cells": {},
                "answer": {
                    "scenario_probabilities": probs,
                    "rationale": "Built parametric Python sector/occupation model grounded in 2025 BEA/CPS baselines.",
                    "key_sources": ["https://bea.gov"],
                },
                "delivery": {"cells_calls": 0, "cells_in_pieces": 0, "cells_in_final": 0},
                "forced": False,
                "fatal": None,
                "workdir": str(tmp_path / "attempt-1"),
            }

        member = {
            "key": "claude-sonnet-5-5",
            "label": "Claude Sonnet 5.5",
            "model": "anthropic/claude-sonnet-5-5",
            "reasoning": "max",
        }
        rows = WA.ask_workspace(
            member,
            spec,
            record,
            today,
            "2026-12-10T1700Z",
            panel={"set": "off-panel", "off_panel": True, "k": 1},
            harness_run=fake_harness_run,
            env={"FORECASTER_SEARCH": "exa"},
            synthetic=True,
            workspace_dir=ws_dir,
        )

        assert len(rows) == len(M.by_id(spec)) == 1471
        call = rows[0]["call"]
        assert call["split"] == "workspace"
        assert call["values"] == 21231
        assert call["values_asked"] == 21231
        assert len(call["rationales"]) == 211
        assert call["validation"]["ok"] is True
        assert call["grounded"] is True
        assert all(not r["problems"] for r in rows)

        # Write canonical JSONL and run EEAI's independent simulate + identities cross-check!
        np = pytest.importorskip("numpy")
        assert np is not None
        from eeai.instruments.composed import simulate

        run_file = tmp_path / "2026-12-10T1700Z.jsonl"
        run_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        sim = simulate.run(run_file, worlds=200, seed=123, record=record)
        assert sim["systems"] == ["Claude Sonnet 5.5"]
        assert not sim["skipped"]
        diag = sim["diagnostics"]["Claude Sonnet 5.5"]
        assert diag["problems"] == 0
        for scen in M.scenario_ids(spec):
            assert set(diag["cross_checks"][scen]) == {"gdp_growth", "unemployment_rate", "lfpr", "lp_growth", "tfp_growth"}


def test_an_incomplete_model_is_finished_in_its_own_workspace(tmp_path, monkeypatch):
    """A model that leaves out its probabilities is incomplete. Asked again with
    resume, it gets the continuation prompt and finds its files where it left them."""
    monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
    spec, today = M.load(), date(2026, 12, 10)
    record = syn.placeholder_record(spec)
    member = {"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"}
    seen = []

    def harness(finish):
        def run(*, submit_validator, **kwargs):
            ws = Path(submit_validator["kwargs"]["workspace_dir"])
            seen.append({"ws": ws, "had_output": (ws / "output" / "forecasts.csv").is_file(),
                         "continuation": "continuation attempt" in json.dumps(kwargs)})
            _populate_valid_workspace(ws, spec, record, today)
            probs = json.loads((ws / "output" / "scenario_probabilities.json").read_text())
            if not finish:
                (ws / "output" / "scenario_probabilities.json").unlink()
            return {"rc": 0, "evidence": [], "cells": {}, "usage": {"cost_usd": 0.1},
                    "answer": {"rationale": "r", **({"scenario_probabilities": probs} if finish else {})}}
        return run

    ask = lambda finish, resume: WA.ask_workspace(member, spec, record, today, "the-run", harness_run=harness(finish),
                                                 retries=0, resume=resume)
    first = ask(False, False)[0]["call"]
    assert "no scenario probabilities" in first["incomplete"]
    assert seen[0]["ws"] == (tmp_path / "pi" / "the-run" / "m-a" / "workspace").resolve()
    with pytest.raises(RuntimeError, match="already holds output"):
        ask(True, False)                                            # not without --resume
    second = ask(True, True)[0]["call"]
    assert second["incomplete"] == []
    assert seen[-1] == {"ws": seen[0]["ws"], "had_output": True, "continuation": True}


def test_a_refused_model_with_no_forecasts_names_the_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
    spec = M.load()
    member = {"key": "m-a", "label": "Model A", "model": "anthropic/m-a", "reasoning": "max"}

    def refused(**kwargs):
        return {"rc": 0, "evidence": [], "cells": {}, "answer": {}, "fatal": "3 replies in a row failed",
                "usage": {"refusals": 3, "refused": True, "refusal_details": [{"stop_details_category": "bio"}] * 3}}

    with pytest.raises(RuntimeError) as exc:
        WA.ask_workspace(member, spec, syn.placeholder_record(spec), date(2026, 12, 10), "the-run",
                         harness_run=refused, retries=0)
    assert str(exc.value).startswith("provider refused 3 replies from anthropic/m-a (category: bio); "
                                     "no forecasts produced in workspace after 1 attempt(s)")


def test_a_fourth_scenario_needs_only_the_definition_changed(tmp_path, monkeypatch):
    """From the files the model gets, through validate.py and the simulation, to the page's forecast."""
    spec = M.load()
    spec["scenarios"]["items"].append({**spec["scenarios"]["items"][0], "id": "stalled", "label": "Stalled Progress"})
    definition = tmp_path / "components.json"
    definition.write_text(json.dumps(spec), encoding="utf-8")
    monkeypatch.setattr(config, "COMPONENTS", definition)
    monkeypatch.setenv("EEAI_PI_DIR", str(tmp_path / "pi"))
    record, today, ws = syn.placeholder_record(spec), date(2026, 12, 10), tmp_path / "ws"
    n_sets, n_why = 760 * 4 * 9 + 711, 1 + 4 * 70
    assert f"{n_sets:,} quantile sets across scenarios slow, moderate, rapid, stalled, {n_why} group rationales" \
        in WA.build_minimal_prompt(spec, today)

    def answers(**kw):
        _populate_valid_workspace(ws, spec, record, today)
        return {"rc": 0, "evidence": [], "usage": {}, "cells": {}, "workdir": kw["workdir"], "answer": {"rationale": "r"}}
    member = {"key": "m-a", "label": "Model A", "model": "anthropic/m-a"}
    rows = WA.ask_workspace(member, spec, record, today, "the-run", harness_run=answers, workspace_dir=ws, synthetic=True)
    readme = (ws / "README.md").read_text(encoding="utf-8")
    for text in ("### `stalled` — Stalled Progress", f"all **{n_why}** rationale IDs", "and scenario (88 IDs)", "`why.<scenario>.checks` (16 IDs)",
                 "across 9 years × 4 scenarios", '{"slow": ..., "moderate": ..., "rapid": ..., "stalled": ...}'):
        assert text in readme
    call = rows[0]["call"]
    assert call["validation"]["ok"], call["validation"]["problems_sample"]
    assert call["values"] == call["values_asked"] == n_sets
    assert sum(call["scenario_probabilities"].values()) == pytest.approx(100)

    pytest.importorskip("numpy")
    from eeai.instruments.composed import simulate
    run_file = tmp_path / "run.jsonl"
    run_file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    summary = simulate.run(run_file, worlds=100, record=record)
    gdp = forecasts.gdp(("the-run", summary), rows)
    assert set(gdp["ensemble"]["2030"]) == {"unconditional", "slow", "moderate", "rapid", "stalled"}
