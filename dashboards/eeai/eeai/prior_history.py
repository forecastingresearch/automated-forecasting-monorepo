"""Adapter from EEAI run files to canonical `fri_forecaster.prior_history` rounds."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Mapping, Sequence

from fri_forecaster import prior_history

from . import build as eeai_build, survey as S


def rounds_from_runs(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    survey: Mapping[str, Any] | None = None,
    *,
    max_rounds: int | None = None,
) -> list[dict[str, Any]]:
    """Convert EEAI `(run_id, rows)` pairs into canonical `fri_forecaster.prior_history` rounds.

    Preserves ensemble percentiles, Part 1 scenario probabilities, per-model forecasts,
    call-level rationales, per-question rationales, and key sources.
    """
    survey = survey or S.load()
    question_meta = [
        {
            "id": q["id"],
            "label": q.get("short") or q.get("title"),
            "question": q.get("stem"),
            "unit": q.get("unit"),
        }
        for q in survey.get("questions") or ()
    ]

    rounds: list[dict[str, Any]] = []
    for run_id, rows in runs:
        if not rows:
            continue
        run_date = rows[0]["run_date"]
        timestamps = [r.get("elicited_at") for r in rows if r.get("elicited_at")]
        round_ts = max(timestamps) if timestamps else None
        instrument = rows[0].get("instrument")
        condition = rows[0].get("condition")
        panel_meta = next((r.get("panel") for r in rows if r.get("panel")), None)

        by_q: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        by_model: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        calls: list[tuple[str, Mapping[str, Any]]] = []
        for r in rows:
            by_q[r["question_id"]].append(r)
            by_model[r["model"]].append(r)
            if r.get("call"):
                calls.append((r["label"], r["call"]))

        ens_answers: dict[str, Any] = {}
        for q in survey.get("questions") or ():
            q_rows = by_q.get(q["id"], [])
            if not q_rows:
                continue
            ens = eeai_build.ensemble(survey, q, q_rows, panel_meta=panel_meta)
            if ens:
                ens_answers[q["id"]] = ens

        ens_payload: dict[str, Any] = {"answers": ens_answers}
        part1 = eeai_build._part1(survey, calls, panel_meta=panel_meta) if calls else None
        if part1:
            ens_payload["extra"] = {"part1": part1}
        weighted = eeai_build._is_eci_weighted(panel_meta)
        if weighted and panel_meta:
            wmap = eeai_build._weights_by_label(panel_meta, [rows_m[0]["label"] for rows_m in by_model.values()])
            ens_payload["weights"] = {
                m: round(float(wmap[m_rows[0]["label"]]), 6)
                for m, m_rows in by_model.items()
                if m_rows[0]["label"] in wmap
            }

        model_records: list[dict[str, Any]] = []
        for m in sorted(by_model):
            m_rows = by_model[m]
            first = m_rows[0]
            call = next((r["call"] for r in m_rows if r.get("call")), None) or {}
            answers = {r["question_id"]: r["forecasts"] for r in m_rows if r.get("forecasts")}
            q_rats = {
                r["question_id"]: r["rationale"]
                for r in m_rows
                if isinstance(r.get("rationale"), str) and r["rationale"].strip()
            }
            m_extra = {"part1": call["part1"]} if call.get("part1") else None
            model_records.append(
                prior_history.make_model_record(
                    model=m,
                    model_key=first.get("key"),
                    label=first.get("label"),
                    timestamp=first.get("elicited_at"),
                    answers=answers,
                    rationale=call.get("rationale") if isinstance(call.get("rationale"), str) else None,
                    rationales=q_rats or None,
                    key_sources=call.get("key_sources") if isinstance(call.get("key_sources"), list) else None,
                    extra=m_extra,
                )
            )

        rounds.append(
            prior_history.make_round(
                run_id=run_id,
                date=run_date,
                timestamp=round_ts,
                instrument=instrument,
                aggregation="eci_weighted_mean" if weighted else "median",
                conditions=[condition] if condition else None,
                questions=question_meta,
                ensemble=ens_payload,
                models=model_records,
            )
        )

    if max_rounds is not None and len(rounds) > max_rounds:
        rounds = rounds[-max_rounds:]
    return rounds


def load_workspace_history(
    runs_dir=None,
    *,
    survey: Mapping[str, Any] | None = None,
    max_rounds: int | None = None,
) -> list[dict[str, Any]]:
    """Load EEAI run files from `runs_dir` and convert them into canonical prior-history rounds."""
    survey = survey or S.load()
    runs = eeai_build.load_runs(runs_dir, instrument=S.instruments(survey))
    return rounds_from_runs(runs, survey, max_rounds=max_rounds)


def workspace_history_config(
    runs_dir=None,
    *,
    scope: str = "ensemble",
    survey: Mapping[str, Any] | None = None,
    max_rounds: int | None = None,
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    append_prompt: bool = True,
) -> dict[str, Any]:
    """Build a ready-to-pass `prior_history` config dict for `fri_forecaster.workspace.run`."""
    rounds = (
        []
        if scope == "none"
        else load_workspace_history(runs_dir, survey=survey, max_rounds=max_rounds)
    )
    return prior_history.make_config(
        rounds,
        scope=scope,
        history_dir=history_dir,
        max_rounds=max_rounds,
        append_prompt=append_prompt,
    )
