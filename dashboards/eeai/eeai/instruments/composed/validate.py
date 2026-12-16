#!/usr/bin/env python3
"""Standalone validator for the EEAI economy model workspace.

Copied read-only into each run workspace as `validate.py` (and also invoked
directly by the host submission gate). Uses Python stdlib only.

Checks:
  1. Required output files exist and match the expected schema:
     - output/forecasts.csv (question_id,year,scenario,q05,q25,q50,q75,q95)
     - output/rationales.json ({rationale_id: rationale_text})
     - output/scenario_probabilities.json ({slow, moderate, rapid} summing to 100)
  2. Completeness: all 21,231 expected (question_id, year, scenario) quantile sets
     and all 211 expected rationale IDs are present, with no duplicates or unknown keys.
  3. Numeric validity, component bounds, and strict quantile monotonicity
     (q05 < q25 < q50 < q75 < q95).
  4. Local simplex / ordering consistency:
     - Occupation mix shares (`sigma`, `base.sigma0`) q50 sum within [0.85, 1.15] per industry.
     - Automation shares (`sA + sM`, `base.sA0 + base.sM0`) q50 sum <= 1.05 per occupation.
     - Earnings percentiles q50(p10) < q50(p50) < q50(p90) (and 2025 baselines).
  5. Basic anti-boilerplate rationale checks (minimum length, no placeholder leaks,
     no exact duplicates, no mass templated/for-loop rationales).

IMPORTANT: Deliberately omits `identities.py` / `simulate.py` and performs NO
bottom-up GDP, unemployment, LFPR, productivity, or TFP aggregation so EEAI's
direct macro cross-checks (`x_gdp`, `x_unemployment`, `x_lfpr`, `x_productivity`,
`x_tfp`) remain scientifically independent.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

EXPECTED_CSV_COLUMNS = ["question_id", "year", "scenario", "q05", "q25", "q50", "q75", "q95"]
MIN_RATIONALE_CHARS = 120
SIGMA_SUM_MIN = 0.85
SIGMA_SUM_MAX = 1.15
AUTOMATION_SUM_MAX = 1.05
MAX_PAIRWISE_BOILERPLATE_JACCARD = 0.85
MAX_GROUP_MEAN_BOILERPLATE_JACCARD = 0.65
MAX_IDENTICAL_SKELETONS = 3

_PLACEHOLDER_RE = re.compile(r"\{(industry|occupation|scenario|year)\}|\b(TODO|TBD|FIXME)\b")
_NUM_RE = re.compile(r"\b\d+(?:[.,]\d+)?%?\b")
_WORD_RE = re.compile(r"[a-z]+")


def _expand(spec: dict[str, Any], template: dict[str, Any]) -> list[dict[str, Any]]:
    ind, occ = spec["industries"], spec["occupations"]
    pairs = {
        "industry": [(i, None) for i in ind],
        "occupation": [(None, o) for o in occ],
        "cell": [(i, o) for i in ind for o in occ],
        "scalar": [(None, None)],
    }[template["per"]]
    out = []
    for i, o in pairs:
        cid = ".".join([template["symbol"]] + [p["id"] for p in (i, o) if p])
        out.append({
            **template,
            "id": cid,
            "industry": i["id"] if i else None,
            "occupation": o["id"] if o else None,
        })
    return out


def _all_components(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    comps = [c for t in spec["components"] for c in _expand(spec, t)]
    bases = [dict(c, id="base." + c["id"], block="base") for t in spec["baselines"] for c in _expand(spec, t)]
    return {c["id"]: c for c in comps + bases}


def _expected_rationale_ids(spec: dict[str, Any]) -> list[str]:
    out = ["why.base"]
    for s in [item["id"] for item in spec["scenarios"]["items"]]:
        for b in spec["blocks"]:
            rp = b["rationale_per"]
            if rp == "industry":
                out += [f"why.{s}.{b['id']}.{i['id']}" for i in spec["industries"]]
            elif rp == "occupation":
                out += [f"why.{s}.{b['id']}.{o['id']}" for o in spec["occupations"]]
            else:
                out.append(f"why.{s}.{b['id']}")
    return out


def _bounds_ok(component: dict[str, Any], v: float) -> bool:
    lo, hi = component["bounds"]
    t = component["transform"]
    if t == "logit":
        return 0.0 < v < 1.0
    if t == "log":
        return 0.0 < v <= hi
    return lo <= v <= hi


def _build_entity_tokens(spec: dict[str, Any]) -> set[str]:
    toks: set[str] = set()
    for s in spec["scenarios"]["items"]:
        toks.update(_WORD_RE.findall(s["id"].lower()))
        toks.update(_WORD_RE.findall(s["label"].lower()))
    for i in spec["industries"]:
        toks.update(_WORD_RE.findall(i["id"].lower().replace("_", " ")))
        toks.update(_WORD_RE.findall(i["name"].lower()))
    for o in spec["occupations"]:
        toks.update(_WORD_RE.findall(o["id"].lower().replace("_", " ")))
        toks.update(_WORD_RE.findall(o["name"].lower()))
    # Keep common English stop/function words out of the entity mask? No: masking only
    # entity-specific terms isn't needed if we mask exact phrases first!
    return toks


def _build_entity_regex(spec: dict[str, Any]) -> re.Pattern[str]:
    phrases: set[str] = set()
    for s in spec["scenarios"]["items"]:
        phrases.add(s["id"])
        phrases.add(s["label"])
    for i in spec["industries"]:
        phrases.add(i["id"])
        phrases.add(i["id"].replace("_", " "))
        phrases.add(i["name"])
    for o in spec["occupations"]:
        phrases.add(o["id"])
        phrases.add(o["id"].replace("_", " "))
        phrases.add(o["name"])
    ordered = sorted((p.strip() for p in phrases if len(p.strip()) >= 3), key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(p) for p in ordered) + r")\b", re.IGNORECASE)


def _skeleton_tokens(text: str, entity_rx: re.Pattern[str]) -> list[str]:
    masked = entity_rx.sub(" <ENT> ", text)
    masked = _NUM_RE.sub(" <NUM> ", masked)
    return re.findall(r"<ENT>|<NUM>|[a-z]+", masked.lower())


def _shingles(tokens: list[str], n: int = 4) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _check_rationales_anti_boilerplate(
    rationales: dict[str, str],
    spec: dict[str, Any],
) -> list[str]:
    problems: list[str] = []
    entity_rx = _build_entity_regex(spec)

    # 1. Length, placeholder leaks, and exact duplicates.
    seen_exact: dict[str, str] = {}
    skeleton_groups: dict[str, list[str]] = {}
    shingles_by_id: dict[str, set[tuple[str, ...]]] = {}

    for rid in sorted(rationales):
        text = rationales[rid].strip()
        if len(text) < MIN_RATIONALE_CHARS:
            problems.append(
                f"rationale {rid}: too short ({len(text)} chars < {MIN_RATIONALE_CHARS}); "
                "write a substantive rationale explaining the specific drivers and sources"
            )
        m = _PLACEHOLDER_RE.search(text)
        if m:
            problems.append(f"rationale {rid}: contains unresolved placeholder/stub token {m.group(0)!r}")

        norm_exact = re.sub(r"\s+", " ", text).lower()
        if norm_exact in seen_exact:
            problems.append(f"rationale {rid}: exact duplicate of {seen_exact[norm_exact]}")
        else:
            seen_exact[norm_exact] = rid

        toks = _skeleton_tokens(text, entity_rx)
        skel = " ".join(toks)
        skeleton_groups.setdefault(skel, []).append(rid)
        shingles_by_id[rid] = _shingles(toks, n=4)

    # 2. Identical entity/number-masked skeletons (classic for-loop f-string template).
    for skel, rids in skeleton_groups.items():
        if len(rids) > MAX_IDENTICAL_SKELETONS:
            problems.append(
                f"rationales look templated/for-loop generated: {len(rids)} rationales share the exact same "
                f"masked sentence template (e.g. {', '.join(rids[:5])})"
            )

    # 3. High pairwise 4-gram Jaccard similarity within sibling groups (same scenario+block,
    #    or same block+entity across scenarios).
    sibling_buckets: dict[str, list[str]] = {}
    for rid in sorted(rationales):
        parts = rid.split(".")
        if len(parts) == 4:
            # why.<scen>.<block>.<entity>
            _, scen, block, entity = parts
            sibling_buckets.setdefault(f"{scen}.{block}", []).append(rid)
            sibling_buckets.setdefault(f"across_scen.{block}.{entity}", []).append(rid)
        elif len(parts) == 3:
            # why.<scen>.<block>
            _, scen, block = parts
            sibling_buckets.setdefault(f"across_scen.{block}", []).append(rid)

    flagged_pairs: set[tuple[str, str]] = set()
    for bucket_name, rids in sorted(sibling_buckets.items()):
        if len(rids) < 2:
            continue
        sims: list[float] = []
        high_pairs: list[tuple[str, str, float]] = []
        for i in range(len(rids)):
            sa = shingles_by_id[rids[i]]
            for j in range(i + 1, len(rids)):
                sb = shingles_by_id[rids[j]]
                sim = _jaccard(sa, sb)
                sims.append(sim)
                if sim > MAX_PAIRWISE_BOILERPLATE_JACCARD:
                    pair = (rids[i], rids[j])
                    if pair not in flagged_pairs:
                        flagged_pairs.add(pair)
                        high_pairs.append((rids[i], rids[j], sim))
        mean_sim = sum(sims) / len(sims) if sims else 0.0
        if len(rids) >= 3 and mean_sim > MAX_GROUP_MEAN_BOILERPLATE_JACCARD:
            problems.append(
                f"rationales in group {bucket_name} are overly repetitive/boilerplate "
                f"(mean entity/number-masked 4-gram similarity {mean_sim:.2f} > {MAX_GROUP_MEAN_BOILERPLATE_JACCARD:.2f})"
            )
        elif high_pairs:
            for a, b, sim in high_pairs[:3]:
                problems.append(
                    f"rationales {a} and {b} are near-duplicates after masking names/numbers "
                    f"(4-gram similarity {sim:.2f} > {MAX_PAIRWISE_BOILERPLATE_JACCARD:.2f})"
                )

    return problems


def link_problem(ws: Path, path: Path) -> str | None:
    """Why `path` is not read, or None. An output file must be a file in the
    workspace itself: not a link, not in a linked folder. The host reads the
    same files, so a link could show it a file from outside the workspace."""
    rel = path.relative_to(ws).as_posix()
    if path.is_symlink() or path.parent.is_symlink():
        return f"{rel}: must be a regular file, not a link"
    try:
        path.resolve().relative_to(ws.resolve())
    except ValueError:
        return f"{rel}: must be inside the workspace"
    return None


def validate_workspace(workspace_dir: str | Path = ".") -> dict[str, Any]:
    """Validate all workspace deliverables against `spec/components.json`.

    Returns `{"ok": bool, "stats": {...}, "problems": [...]}`.
    """
    ws = Path(workspace_dir)
    spec_path = ws / "spec" / "components.json"
    out_dir = ws / "output"
    forecasts_path = out_dir / "forecasts.csv"
    rationales_path = out_dir / "rationales.json"
    probs_path = out_dir / "scenario_probabilities.json"

    problems: list[str] = []
    stats: dict[str, Any] = {
        "sets_expected": 0,
        "sets_valid": 0,
        "rationales_expected": 0,
        "rationales_present": 0,
        "probabilities_ok": False,
    }

    if not spec_path.is_file():
        return {"ok": False, "stats": stats, "problems": [f"missing spec file: {spec_path}"]}

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    every = _all_components(spec)
    scenarios = [s["id"] for s in spec["scenarios"]["items"]]
    years = list(spec["years"])
    base_year = str(spec["base_year"])
    quantiles = list(spec["quantiles"])
    industries = [i["id"] for i in spec["industries"]]
    occupations = [o["id"] for o in spec["occupations"]]

    expected_keys: set[tuple[str, str, str]] = set()
    for cid in every:
        if cid.startswith("base."):
            expected_keys.add((cid, base_year, "base"))
        else:
            for s in scenarios:
                for y in years:
                    expected_keys.add((cid, str(y), s))
    stats["sets_expected"] = len(expected_keys)

    expected_why = set(_expected_rationale_ids(spec))
    stats["rationales_expected"] = len(expected_why)

    # ── 1. scenario_probabilities.json ───────────────────────────────────────
    if bad := link_problem(ws, probs_path):
        problems.append(bad)
    elif not probs_path.is_file():
        problems.append("missing output/scenario_probabilities.json")
    else:
        try:
            probs = json.loads(probs_path.read_text(encoding="utf-8"))
        except Exception as exc:
            problems.append(f"output/scenario_probabilities.json: invalid JSON ({exc})")
            probs = None
        if not isinstance(probs, dict):
            if probs is not None:
                problems.append("output/scenario_probabilities.json: must be a JSON object")
        else:
            extra_s = sorted(set(probs) - set(scenarios))
            if extra_s:
                problems.append(f"output/scenario_probabilities.json: unknown scenario key(s) {extra_s}")
            vals: dict[str, float] = {}
            bad_p = False
            for s in scenarios:
                v = probs.get(s)
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not (0.0 <= float(v) <= 100.0):
                    problems.append(f"output/scenario_probabilities.json: {s} must be a number in [0, 100]")
                    bad_p = True
                else:
                    vals[s] = float(v)
            if not bad_p:
                total = sum(vals.values())
                if abs(total - 100.0) > 1.0:
                    problems.append(f"output/scenario_probabilities.json: probabilities sum to {total:g}, expected 100")
                else:
                    stats["probabilities_ok"] = True

    # ── 2. forecasts.csv ─────────────────────────────────────────────────────
    q50_map: dict[tuple[str, str, str], float] = {}
    seen_keys: set[tuple[str, str, str]] = set()
    dup_keys: list[str] = []
    unknown_keys: list[str] = []
    row_errors: list[str] = []

    if bad := link_problem(ws, forecasts_path):
        problems.append(bad)
    elif not forecasts_path.is_file():
        problems.append("missing output/forecasts.csv")
    else:
        try:
            with forecasts_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if header != EXPECTED_CSV_COLUMNS:
                    problems.append(
                        f"output/forecasts.csv: expected header {EXPECTED_CSV_COLUMNS}, got {header}"
                    )
                else:
                    for lineno, row in enumerate(reader, start=2):
                        if not row or all(not c.strip() for c in row):
                            continue
                        if len(row) != len(EXPECTED_CSV_COLUMNS):
                            row_errors.append(f"forecasts.csv:{lineno}: expected {len(EXPECTED_CSV_COLUMNS)} columns, got {len(row)}")
                            continue
                        cid, year, scen = row[0].strip(), row[1].strip(), row[2].strip()
                        key = (cid, year, scen)
                        if key not in expected_keys:
                            unknown_keys.append(f"{cid}/{year}/{scen}")
                            continue
                        if key in seen_keys:
                            dup_keys.append(f"{cid}/{year}/{scen}")
                            continue
                        seen_keys.add(key)

                        vals: list[float] = []
                        parse_ok = True
                        for qname, raw_v in zip(quantiles, row[3:]):
                            try:
                                fv = float(raw_v)
                            except ValueError:
                                row_errors.append(f"{cid}/{year}/{scen}: {qname}={raw_v!r} is not a number")
                                parse_ok = False
                                break
                            if not math.isfinite(fv):
                                row_errors.append(f"{cid}/{year}/{scen}: {qname} is not finite")
                                parse_ok = False
                                break
                            vals.append(fv)
                        if not parse_ok:
                            continue

                        comp = every[cid]
                        if not all(_bounds_ok(comp, v) for v in vals):
                            row_errors.append(
                                f"{cid}/{year}/{scen}: outside bounds {comp['bounds']} ({comp['transform']}): {vals}"
                            )
                            continue
                        if any(b <= a for a, b in zip(vals, vals[1:])):
                            row_errors.append(
                                f"{cid}/{year}/{scen}: quantiles not strictly increasing: {vals}"
                            )
                            continue
                        q50_map[key] = vals[2]
        except Exception as exc:
            problems.append(f"output/forecasts.csv: failed to read ({exc})")

    stats["sets_valid"] = len(q50_map)
    if dup_keys:
        problems.append(f"output/forecasts.csv: {len(dup_keys)} duplicate row(s), e.g. {', '.join(dup_keys[:5])}")
    if unknown_keys:
        problems.append(f"output/forecasts.csv: {len(unknown_keys)} unknown key(s), e.g. {', '.join(unknown_keys[:5])}")
    if row_errors:
        problems.append(f"output/forecasts.csv: {len(row_errors)} invalid row(s), e.g. {'; '.join(row_errors[:8])}")

    missing_keys = sorted(expected_keys - seen_keys)
    if missing_keys:
        sample = [f"{c}/{y}/{s}" for c, y, s in missing_keys[:8]]
        problems.append(f"output/forecasts.csv: {len(missing_keys)} missing quantile set(s), e.g. {', '.join(sample)}")

    # ── 3. Local simplex & ordering checks (NO macro identities!) ────────────
    if q50_map:
        sigma_bad: list[str] = []
        # 2025 base.sigma0
        for ind in industries:
            vals = [q50_map.get((f"base.sigma0.{ind}.{occ}", base_year, "base")) for occ in occupations]
            if all(v is not None for v in vals):
                total = sum(v for v in vals if v is not None)
                if not (SIGMA_SUM_MIN <= total <= SIGMA_SUM_MAX):
                    sigma_bad.append(f"base.sigma0.{ind}/2025/base sum(q50)={total:.4f}")
        # Future sigma
        for scen in scenarios:
            for y in years:
                for ind in industries:
                    vals = [q50_map.get((f"sigma.{ind}.{occ}", str(y), scen)) for occ in occupations]
                    if all(v is not None for v in vals):
                        total = sum(v for v in vals if v is not None)
                        if not (SIGMA_SUM_MIN <= total <= SIGMA_SUM_MAX):
                            sigma_bad.append(f"sigma.{ind}/{y}/{scen} sum(q50)={total:.4f}")
        if sigma_bad:
            problems.append(
                f"occupation mix simplex check failed on {len(sigma_bad)} industry-year-scenario slice(s) "
                f"(expected sum(q50) in [{SIGMA_SUM_MIN}, {SIGMA_SUM_MAX}]), e.g. {', '.join(sigma_bad[:6])}"
            )

        auto_bad: list[str] = []
        for occ in occupations:
            sa = q50_map.get((f"base.sA0.{occ}", base_year, "base"))
            sm = q50_map.get((f"base.sM0.{occ}", base_year, "base"))
            if sa is not None and sm is not None and (sa + sm) > AUTOMATION_SUM_MAX:
                auto_bad.append(f"base.{occ}/2025 sA0+sM0={sa + sm:.4f}")
        for scen in scenarios:
            for y in years:
                for occ in occupations:
                    sa = q50_map.get((f"sA.{occ}", str(y), scen))
                    sm = q50_map.get((f"sM.{occ}", str(y), scen))
                    if sa is not None and sm is not None and (sa + sm) > AUTOMATION_SUM_MAX:
                        auto_bad.append(f"{occ}/{y}/{scen} sA+sM={sa + sm:.4f}")
        if auto_bad:
            problems.append(
                f"automation share sum check failed on {len(auto_bad)} occupation-year-scenario slice(s) "
                f"(expected q50(sA)+q50(sM) <= {AUTOMATION_SUM_MAX}), e.g. {', '.join(auto_bad[:6])}"
            )

        wage_bad: list[str] = []
        p10_0 = q50_map.get(("base.p10_0", base_year, "base"))
        p50_0 = q50_map.get(("base.p50_0", base_year, "base"))
        p90_0 = q50_map.get(("base.p90_0", base_year, "base"))
        if p10_0 is not None and p50_0 is not None and p90_0 is not None and not (p10_0 < p50_0 < p90_0):
            wage_bad.append(f"2025/base p10_0={p10_0}, p50_0={p50_0}, p90_0={p90_0}")
        for scen in scenarios:
            for y in years:
                p10 = q50_map.get(("p10", str(y), scen))
                p50 = q50_map.get(("p50", str(y), scen))
                p90 = q50_map.get(("p90", str(y), scen))
                if p10 is not None and p50 is not None and p90 is not None and not (p10 < p50 < p90):
                    wage_bad.append(f"{y}/{scen} p10={p10}, p50={p50}, p90={p90}")
        if wage_bad:
            problems.append(
                f"earnings percentile ordering check failed (expected q50(p10) < q50(p50) < q50(p90)): "
                f"{', '.join(wage_bad[:5])}"
            )

    # ── 4. rationales.json + anti-boilerplate ────────────────────────────────
    if bad := link_problem(ws, rationales_path):
        problems.append(bad)
    elif not rationales_path.is_file():
        problems.append("missing output/rationales.json")
    else:
        try:
            raw_why = json.loads(rationales_path.read_text(encoding="utf-8"))
        except Exception as exc:
            problems.append(f"output/rationales.json: invalid JSON ({exc})")
            raw_why = None
        if not isinstance(raw_why, dict):
            if raw_why is not None:
                problems.append("output/rationales.json: must be a JSON object mapping rationale id -> text")
        else:
            valid_why: dict[str, str] = {}
            unknown_why: list[str] = []
            non_str_why: list[str] = []
            for k, v in raw_why.items():
                if k not in expected_why:
                    unknown_why.append(str(k))
                elif not isinstance(v, str) or not v.strip():
                    non_str_why.append(str(k))
                else:
                    valid_why[k] = v.strip()
            stats["rationales_present"] = len(valid_why)
            if unknown_why:
                problems.append(f"output/rationales.json: {len(unknown_why)} unknown id(s), e.g. {', '.join(sorted(unknown_why)[:6])}")
            if non_str_why:
                problems.append(f"output/rationales.json: {len(non_str_why)} empty/non-string rationale(s), e.g. {', '.join(sorted(non_str_why)[:6])}")
            missing_why = sorted(expected_why - set(valid_why))
            if missing_why:
                problems.append(f"output/rationales.json: {len(missing_why)} missing rationale(s), e.g. {', '.join(missing_why[:8])}")
            if valid_why:
                problems.extend(_check_rationales_anti_boilerplate(valid_why, spec))

    return {"ok": len(problems) == 0, "stats": stats, "problems": problems}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    ws = "."
    for a in args:
        if not a.startswith("-"):
            ws = a
            break
    report = validate_workspace(ws)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        s = report["stats"]
        if report["ok"]:
            print(
                f"VALIDATION PASSED: {s['sets_valid']}/{s['sets_expected']} quantile sets, "
                f"{s['rationales_present']}/{s['rationales_expected']} rationales, "
                "scenario_probabilities OK."
            )
        else:
            print(
                f"VALIDATION FAILED ({len(report['problems'])} issue(s); "
                f"{s['sets_valid']}/{s['sets_expected']} valid sets, "
                f"{s['rationales_present']}/{s['rationales_expected']} rationales):"
            )
            for idx, p in enumerate(report["problems"][:50], start=1):
                print(f"  {idx}. {p}")
            if len(report["problems"]) > 50:
                print(f"  ... and {len(report['problems']) - 50} more issue(s)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
