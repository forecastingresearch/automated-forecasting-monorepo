#!/usr/bin/env python3
"""Standalone validator for a ForecastBench in-environment workspace.

Copied read-only into each workspace as `validate.py` (and invoked directly by
the host/service `submit_forecast` gate inside a networkless Python sandbox).
Uses Python standard library ONLY — zero external or repo imports.

Checks:
  1. Required files exist and parse cleanly:
     - questions.json (read-only question specification)
     - output/forecasts.csv (source,id,resolution_date,probability)
     - output/rationales.json ({"source::id": {"rationale": "...", "key_sources": [...]}})
  2. Exact completeness: 100% of expected (source, id, resolution_date) cells
     and 100% of expected source::id rationale keys present, with zero
     duplicates and zero unknown keys.
  3. Numeric validity: every probability is a finite float in [0.0, 1.0].
  4. Anti-boilerplate checks on rationales.json: minimum non-empty length,
     no unresolved placeholders/stubs, no exact duplicates, no mass templated
     for-loop skeletons, and no near-duplicate pairwise 4-gram Jaccard clones.

Strict invariant: validates format, completeness, numeric bounds, and rationale
anti-boilerplate ONLY — never scores or injects probability heuristics.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

EXPECTED_CSV_COLUMNS = ["source", "id", "resolution_date", "probability"]
MIN_RATIONALE_CHARS = 60
MAX_IDENTICAL_SKELETONS = 3
MAX_PAIRWISE_BOILERPLATE_JACCARD = 0.85
MAX_SOURCE_MEAN_BOILERPLATE_JACCARD = 0.65
MIN_SHINGLE_TOKENS = 6

_PLACEHOLDER_RE = re.compile(
    r"\{(question|source|id|date|resolution_date|forecast_due_date|probability)\}"
    r"|\b(TODO|TBD|FIXME|PLACEHOLDER)\b"
    r"|lorem\s+ipsum",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_NUM_RE = re.compile(r"\b\d+(?:[.,]\d+)?%?\b")
_TOKEN_RE = re.compile(r"<(?:qtext|url|date|id|src|num)>|[a-z]+")


def _wanted_dates(q: dict[str, Any]) -> list[str]:
    wd = q.get("wanted_dates")
    if isinstance(wd, list) and wd:
        return [str(d) for d in wd]
    rd = q.get("resolution_dates")
    if rd in (None, "", "N/A", []):
        return ["final"]
    if isinstance(rd, list):
        return [str(d) for d in rd]
    return ["final"]


def _rationale_key(source: str, qid: Any) -> str:
    return f"{source}::{qid}"


def _build_global_mask_regex(questions: list[dict[str, Any]]) -> re.Pattern[str] | None:
    terms: set[str] = set()
    for q in questions:
        src = str(q.get("source") or "").strip()
        qid = str(q.get("id") or "").strip()
        if len(src) >= 3:
            terms.add(src)
        if len(qid) >= 3:
            terms.add(qid)
        if src and qid:
            terms.add(f"{src}::{qid}")
    if not terms:
        return None
    ordered = sorted(terms, key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(t) for t in ordered) + r")\b", re.IGNORECASE)


def _skeleton_tokens(
    text: str,
    *,
    question_text: str,
    question_id: str = "",
    global_rx: re.Pattern[str] | None,
) -> list[str]:
    masked = text
    q_clean = question_text.strip()
    if len(q_clean) >= 12:
        masked = re.sub(re.escape(q_clean), " <QTEXT> ", masked, flags=re.IGNORECASE)
    masked = _URL_RE.sub(" <URL> ", masked)
    masked = _ISO_DATE_RE.sub(" <DATE> ", masked)
    qid_clean = question_id.strip()
    if len(qid_clean) >= 2:
        masked = re.sub(r"\b" + re.escape(qid_clean) + r"\b", " <ID> ", masked, flags=re.IGNORECASE)
    if global_rx is not None:
        masked = global_rx.sub(" <ID> ", masked)
    masked = _NUM_RE.sub(" <NUM> ", masked)
    return _TOKEN_RE.findall(masked.lower())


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
    questions_by_key: dict[str, dict[str, Any]],
) -> list[str]:
    problems: list[str] = []
    questions = list(questions_by_key.values())
    global_rx = _build_global_mask_regex(questions)

    seen_exact: dict[str, str] = {}
    skeleton_groups: dict[str, list[str]] = {}
    shingles_by_key: dict[str, set[tuple[str, ...]]] = {}
    token_count_by_key: dict[str, int] = {}

    for key in sorted(rationales):
        text = rationales[key].strip()
        if len(text) < MIN_RATIONALE_CHARS:
            problems.append(
                f"rationale {key}: too short ({len(text)} chars < {MIN_RATIONALE_CHARS}); "
                "provide a concise substantive rationale explaining the forecast"
            )
        m = _PLACEHOLDER_RE.search(text)
        if m:
            problems.append(f"rationale {key}: contains unresolved placeholder/stub token {m.group(0)!r}")

        norm_exact = re.sub(r"\s+", " ", text).lower()
        if norm_exact in seen_exact:
            problems.append(f"rationale {key}: exact duplicate of {seen_exact[norm_exact]}")
        else:
            seen_exact[norm_exact] = key

        q_obj = questions_by_key.get(key) or {}
        toks = _skeleton_tokens(
            text,
            question_text=str(q_obj.get("question") or ""),
            question_id=str(q_obj.get("id") or ""),
            global_rx=global_rx,
        )
        token_count_by_key[key] = len(toks)
        skel = " ".join(toks)
        skeleton_groups.setdefault(skel, []).append(key)
        shingles_by_key[key] = _shingles(toks, n=4)

    # 1. Identical entity/number/date-masked skeletons (classic for-loop f-string template).
    for skel, keys in skeleton_groups.items():
        if skel and len(keys) > MAX_IDENTICAL_SKELETONS:
            problems.append(
                f"rationales look templated/for-loop generated: {len(keys)} rationales share the exact same "
                f"masked sentence template (e.g. {', '.join(keys[:5])})"
            )

    # 2. Exact pairwise 4-gram Jaccard check using an inverted shingle index (fast even at N=495).
    posting: dict[tuple[str, ...], list[str]] = {}
    eligible_keys = [k for k in sorted(rationales) if token_count_by_key.get(k, 0) >= MIN_SHINGLE_TOKENS]
    for key in eligible_keys:
        for sh in shingles_by_key[key]:
            posting.setdefault(sh, []).append(key)

    checked_pairs: set[tuple[str, str]] = set()
    high_jaccard_pairs: list[tuple[float, str, str]] = []
    for keys_with_sh in posting.values():
        if len(keys_with_sh) < 2:
            continue
        # If a single 4-gram appears in very many rationales, cap inner scan after detecting clone clusters.
        limit_keys = keys_with_sh[:120]
        for i in range(len(limit_keys)):
            ka = limit_keys[i]
            sa = shingles_by_key[ka]
            for j in range(i + 1, len(limit_keys)):
                kb = limit_keys[j]
                pair = (ka, kb) if ka < kb else (kb, ka)
                if pair in checked_pairs:
                    continue
                checked_pairs.add(pair)
                sim = _jaccard(sa, shingles_by_key[kb])
                if sim >= MAX_PAIRWISE_BOILERPLATE_JACCARD:
                    high_jaccard_pairs.append((sim, pair[0], pair[1]))

    if high_jaccard_pairs:
        high_jaccard_pairs.sort(key=lambda x: (-x[0], x[1], x[2]))
        sample = ", ".join(f"{a}~{b} ({sim:.2f})" for sim, a, b in high_jaccard_pairs[:5])
        problems.append(
            f"rationales have {len(high_jaccard_pairs)} near-duplicate boilerplate pair(s) "
            f"(4-gram Jaccard >= {MAX_PAIRWISE_BOILERPLATE_JACCARD}): {sample}"
        )

    # 3. Within-source group mean Jaccard check (catches mildly paraphrased per-source templates).
    by_source: dict[str, list[str]] = {}
    for key in eligible_keys:
        src = str((questions_by_key.get(key) or {}).get("source") or key.split("::", 1)[0])
        by_source.setdefault(src, []).append(key)

    for src, skeys in sorted(by_source.items()):
        if len(skeys) < 4:
            continue
        # Cap to first 40 sorted keys per source so runtime stays O(1) even on large chunks.
        subset = skeys[:40]
        total_sim = 0.0
        n_pairs = 0
        for i in range(len(subset)):
            sa = shingles_by_key[subset[i]]
            for j in range(i + 1, len(subset)):
                total_sim += _jaccard(sa, shingles_by_key[subset[j]])
                n_pairs += 1
        if n_pairs > 0:
            mean_sim = total_sim / n_pairs
            if mean_sim > MAX_SOURCE_MEAN_BOILERPLATE_JACCARD:
                problems.append(
                    f"source {src!r} rationales look templated: mean pairwise 4-gram Jaccard = {mean_sim:.2f} "
                    f"(> {MAX_SOURCE_MEAN_BOILERPLATE_JACCARD})"
                )

    return problems


def validate_workspace(workspace_dir: str | Path = ".") -> dict[str, Any]:
    """Validate a ForecastBench workspace directory and return a structured report."""
    root = Path(workspace_dir)
    q_path = root / "questions.json"
    csv_path = root / "output" / "forecasts.csv"
    rat_path = root / "output" / "rationales.json"

    problems: list[str] = []
    stats: dict[str, Any] = {
        "questions_expected": 0,
        "cells_expected": 0,
        "cells_valid": 0,
        "rationales_expected": 0,
        "rationales_present": 0,
    }

    if not q_path.is_file():
        return {"ok": False, "stats": stats, "problems": ["missing questions.json"]}

    try:
        q_payload = json.loads(q_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "stats": stats, "problems": [f"questions.json: invalid JSON ({exc})"]}

    questions = q_payload.get("questions") if isinstance(q_payload, dict) else None
    if not isinstance(questions, list) or not questions:
        return {"ok": False, "stats": stats, "problems": ["questions.json: 'questions' must be a non-empty list"]}

    expected_cells: set[tuple[str, str, str]] = set()
    questions_by_key: dict[str, dict[str, Any]] = {}
    for idx, q in enumerate(questions):
        if not isinstance(q, dict) or "source" not in q or "id" not in q:
            problems.append(f"questions.json: questions[{idx}] missing 'source' or 'id'")
            continue
        src = str(q["source"])
        qid = str(q["id"])
        qkey = _rationale_key(src, qid)
        questions_by_key[qkey] = q
        for d in _wanted_dates(q):
            expected_cells.add((src, qid, str(d)))

    stats["questions_expected"] = len(questions_by_key)
    stats["cells_expected"] = len(expected_cells)
    stats["rationales_expected"] = len(questions_by_key)

    # ── 1. Validate output/forecasts.csv ─────────────────────────────────────
    seen_cells: set[tuple[str, str, str]] = set()
    valid_cells = 0
    dup_cells: list[str] = []
    unknown_cells: list[str] = []
    row_errors: list[str] = []

    if not csv_path.is_file():
        problems.append("missing output/forecasts.csv")
    else:
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if header != EXPECTED_CSV_COLUMNS:
                    problems.append(
                        f"output/forecasts.csv: expected header {EXPECTED_CSV_COLUMNS}, got {header}"
                    )
                else:
                    for lineno, row in enumerate(reader, start=2):
                        if not row or all(not cell.strip() for cell in row):
                            continue
                        if len(row) != 4:
                            row_errors.append(f"line {lineno}: expected 4 columns, got {len(row)}")
                            continue
                        src, qid, rdate, raw_p = (c.strip() for c in row)
                        cell_key = (src, qid, rdate)
                        label = f"{src}/{qid}/{rdate}"
                        if cell_key not in expected_cells:
                            unknown_cells.append(label)
                            continue
                        if cell_key in seen_cells:
                            dup_cells.append(label)
                            continue
                        seen_cells.add(cell_key)
                        try:
                            p = float(raw_p)
                        except ValueError:
                            row_errors.append(f"{label}: probability={raw_p!r} is not a number")
                            continue
                        if not math.isfinite(p) or not (0.0 <= p <= 1.0):
                            row_errors.append(f"{label}: probability={raw_p!r} must be finite and in [0.0, 1.0]")
                            continue
                        valid_cells += 1
        except Exception as exc:
            problems.append(f"output/forecasts.csv: failed to read ({exc})")

    stats["cells_valid"] = valid_cells
    if dup_cells:
        problems.append(f"output/forecasts.csv: {len(dup_cells)} duplicate cell(s), e.g. {', '.join(dup_cells[:6])}")
    if unknown_cells:
        problems.append(f"output/forecasts.csv: {len(unknown_cells)} unknown cell(s), e.g. {', '.join(unknown_cells[:6])}")
    if row_errors:
        problems.append(f"output/forecasts.csv: {len(row_errors)} invalid row(s), e.g. {'; '.join(row_errors[:8])}")

    missing_cells = sorted(expected_cells - seen_cells)
    if missing_cells:
        sample = [f"{s}/{i}/{d}" for s, i, d in missing_cells[:8]]
        problems.append(f"output/forecasts.csv: {len(missing_cells)} missing cell(s), e.g. {', '.join(sample)}")

    # ── 2. Validate output/rationales.json + anti-boilerplate ────────────────
    if not rat_path.is_file():
        problems.append("missing output/rationales.json")
    else:
        try:
            raw_rat = json.loads(rat_path.read_text(encoding="utf-8"))
        except Exception as exc:
            problems.append(f"output/rationales.json: invalid JSON ({exc})")
            raw_rat = None

        if raw_rat is not None and not isinstance(raw_rat, dict):
            problems.append(
                "output/rationales.json: must be a JSON object mapping 'source::id' -> "
                "{'rationale': '...', 'key_sources': [...]}"
            )
        elif isinstance(raw_rat, dict):
            expected_keys = set(questions_by_key)
            valid_rationales: dict[str, str] = {}
            unknown_keys: list[str] = []
            bad_entries: list[str] = []

            for k, v in raw_rat.items():
                ks = str(k)
                if ks not in expected_keys:
                    unknown_keys.append(ks)
                    continue
                if not isinstance(v, dict):
                    bad_entries.append(f"{ks}: expected object with 'rationale' (and optional 'key_sources')")
                    continue
                text = v.get("rationale")
                if not isinstance(text, str) or not text.strip():
                    bad_entries.append(f"{ks}: 'rationale' must be a non-empty string")
                    continue
                ks_list = v.get("key_sources")
                if ks_list is not None:
                    if not isinstance(ks_list, list) or not all(isinstance(u, str) for u in ks_list):
                        bad_entries.append(f"{ks}: 'key_sources' must be a list of strings")
                        continue
                valid_rationales[ks] = text.strip()

            stats["rationales_present"] = len(valid_rationales)
            if unknown_keys:
                problems.append(
                    f"output/rationales.json: {len(unknown_keys)} unknown key(s), e.g. {', '.join(sorted(unknown_keys)[:6])}"
                )
            if bad_entries:
                problems.append(
                    f"output/rationales.json: {len(bad_entries)} malformed entry/entries, e.g. {'; '.join(bad_entries[:6])}"
                )
            missing_keys = sorted(expected_keys - set(valid_rationales))
            if missing_keys:
                problems.append(
                    f"output/rationales.json: {len(missing_keys)} missing key(s), e.g. {', '.join(missing_keys[:8])}"
                )
            if valid_rationales:
                problems.extend(_check_rationales_anti_boilerplate(valid_rationales, questions_by_key))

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
                f"VALIDATION PASSED: {s['cells_valid']}/{s['cells_expected']} forecast cells, "
                f"{s['rationales_present']}/{s['rationales_expected']} rationales OK."
            )
        else:
            print(
                f"VALIDATION FAILED ({len(report['problems'])} issue(s); "
                f"{s['cells_valid']}/{s['cells_expected']} valid cells, "
                f"{s['rationales_present']}/{s['rationales_expected']} rationales):"
            )
            for idx, p in enumerate(report["problems"][:50], start=1):
                print(f"  {idx}. {p}")
            if len(report["problems"]) > 50:
                print(f"  ... and {len(report['problems']) - 50} more issue(s)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
