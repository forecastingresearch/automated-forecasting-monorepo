"""Adapter from AIRO run logs to canonical `fri_forecaster.prior_history` rounds."""
from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any, Mapping, Sequence

from fri_forecaster import panel as forecaster_panel, prior_history

from .registry import is_rule_b_rows, row_weights
from .runlog import complete_panel_rows, load_runlog, rows_by_day


def _scenario_id(row: Mapping[str, Any]) -> str | None:
    scen = row.get("scenario")
    if isinstance(scen, Mapping):
        return scen.get("id")
    return None


def _aggregate_values(vals: list[float], weights: list[float] | None) -> float:
    if weights is not None:
        raw = forecaster_panel.weighted_mean(vals, weights=weights)
        if raw is not None:
            return round(float(raw), 6)
    return round(float(median(vals)), 6)


def rounds_from_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    condition: str = "none",
    scenario: str | None = None,
    max_rounds: int | None = None,
    require_complete_panel: bool = True,
) -> list[dict[str, Any]]:
    """Convert AIRO run-log rows into canonical `fri_forecaster.prior_history` rounds.

    Captures ensemble probabilities, per-model probabilities, call-level rationales,
    per-question debrief rationales (when present), key sources, and ECI forecasts.
    """
    filtered = [
        r
        for r in rows
        if r.get("condition", "none") == condition and _scenario_id(r) == scenario
    ]
    if not filtered:
        return []

    by_day = rows_by_day(filtered)
    rounds: list[dict[str, Any]] = []

    for day in sorted(by_day):
        day_rows = complete_panel_rows(by_day[day]) if require_complete_panel else list(by_day[day])
        if not day_rows:
            continue

        run_ids = sorted({str(r.get("run_id") or day) for r in day_rows})
        run_id = run_ids[0] if len(run_ids) == 1 else f"{day}__{len(run_ids)}runs"
        timestamps = [r.get("elicited_at") for r in day_rows if r.get("elicited_at")]
        round_ts = max(timestamps) if timestamps else None
        instrument = next((r.get("instrument_version") for r in day_rows if r.get("instrument_version")), None)

        by_model: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for r in day_rows:
            by_model[r["model"]].append(r)

        rule_b = is_rule_b_rows(day_rows)
        ordered_models = sorted(by_model)
        label_by_model = {m: by_model[m][0].get("label", m) for m in ordered_models}
        weights_by_label = row_weights(day_rows) or {}
        weights_by_model = (
            {m: float(weights_by_label[label_by_model[m]]) for m in ordered_models if label_by_model[m] in weights_by_label}
            if rule_b and weights_by_label
            else None
        )

        model_records: list[dict[str, Any]] = []
        per_q_horizon: dict[str, dict[str, list[tuple[str, float]]]] = defaultdict(lambda: defaultdict(list))
        eci_by_model: dict[str, dict[str, Any]] = {}

        for m in ordered_models:
            m_rows = by_model[m]
            answers: dict[str, dict[str, float]] = {}
            call_rationale = None
            debrief_rats: dict[str, str] = {}
            key_sources: list[str] = []
            m_ts = None
            m_extra: dict[str, Any] = {}

            for r in m_rows:
                qid = r["question_id"]
                hmap = {
                    f["horizon"]: float(f["probability"])
                    for f in r.get("forecasts") or ()
                    if isinstance(f.get("probability"), (int, float)) and not isinstance(f.get("probability"), bool)
                }
                if hmap:
                    answers[qid] = hmap
                    for h, p in hmap.items():
                        per_q_horizon[qid][h].append((m, p))
                if call_rationale is None and isinstance(r.get("rationale"), str) and r["rationale"].strip():
                    call_rationale = r["rationale"]
                if isinstance(r.get("debrief"), Mapping):
                    for d_qid, d_val in r["debrief"].items():
                        if isinstance(d_val, Mapping) and isinstance(d_val.get("rationale"), str) and d_val["rationale"].strip():
                            debrief_rats[str(d_qid)] = d_val["rationale"]
                        elif isinstance(d_val, str) and d_val.strip():
                            debrief_rats[str(d_qid)] = d_val
                for src in r.get("key_sources") or ():
                    if isinstance(src, str) and src.strip() and src not in key_sources:
                        key_sources.append(src)
                if r.get("elicited_at") and (m_ts is None or r["elicited_at"] > m_ts):
                    m_ts = r["elicited_at"]
                if isinstance(r.get("elicited"), Mapping) and "elicited" not in m_extra:
                    m_extra["elicited"] = dict(r["elicited"])
                    if isinstance(r["elicited"].get("eci_forecast"), Mapping):
                        eci_by_model[m] = dict(r["elicited"])

            model_records.append(
                prior_history.make_model_record(
                    model=m,
                    label=label_by_model[m],
                    timestamp=m_ts,
                    answers=answers,
                    rationale=call_rationale,
                    rationales=debrief_rats or None,
                    key_sources=key_sources or None,
                    extra=m_extra or None,
                )
            )

        ens_answers: dict[str, dict[str, float]] = {}
        for qid in sorted(per_q_horizon):
            ens_answers[qid] = {}
            for h in sorted(per_q_horizon[qid]):
                pairs = per_q_horizon[qid][h]
                vals = [p for _, p in pairs]
                ws = (
                    [weights_by_model[m] for m, _ in pairs]
                    if weights_by_model and all(m in weights_by_model for m, _ in pairs)
                    else None
                )
                ens_answers[qid][h] = _aggregate_values(vals, ws)

        ens_payload: dict[str, Any] = {"answers": ens_answers}
        if weights_by_model:
            ens_payload["weights"] = {m: round(w, 6) for m, w in weights_by_model.items()}
        if eci_by_model and len(eci_by_model) == len(ordered_models):
            targets = {e.get("target_date") for e in eci_by_model.values()}
            if len(targets) == 1:
                eci_agg: dict[str, Any] = {"target_date": next(iter(targets))}
                for qk in ("p10", "p25", "p50", "p75", "p90"):
                    qvals = [
                        (m, float(e["eci_forecast"][qk]))
                        for m, e in eci_by_model.items()
                        if isinstance(e.get("eci_forecast", {}).get(qk), (int, float))
                    ]
                    if len(qvals) == len(ordered_models):
                        ws = (
                            [weights_by_model[m] for m, _ in qvals]
                            if weights_by_model and all(m in weights_by_model for m, _ in qvals)
                            else None
                        )
                        eci_agg[qk] = _aggregate_values([v for _, v in qvals], ws)
                ens_payload["extra"] = {"eci_forecast": eci_agg}

        rounds.append(
            prior_history.make_round(
                run_id=run_id,
                date=day,
                timestamp=round_ts,
                instrument=instrument,
                aggregation="eci_weighted_mean" if rule_b else "median",
                conditions=[condition],
                ensemble=ens_payload,
                models=model_records,
            )
        )

    if max_rounds is not None and len(rounds) > max_rounds:
        rounds = rounds[-max_rounds:]
    return rounds


def load_workspace_history(
    runlog_path=None,
    *,
    condition: str = "none",
    scenario: str | None = None,
    max_rounds: int | None = None,
    require_complete_panel: bool = True,
) -> list[dict[str, Any]]:
    """Load AIRO run logs from disk and convert them into canonical prior-history rounds."""
    rows = load_runlog(runlog_path) if runlog_path is not None else load_runlog()
    return rounds_from_rows(
        rows,
        condition=condition,
        scenario=scenario,
        max_rounds=max_rounds,
        require_complete_panel=require_complete_panel,
    )


def workspace_history_config(
    runlog_path=None,
    *,
    scope: str = "ensemble",
    condition: str = "none",
    scenario: str | None = None,
    max_rounds: int | None = None,
    require_complete_panel: bool = True,
    history_dir: str = prior_history.DEFAULT_HISTORY_DIR,
    append_prompt: bool = True,
) -> dict[str, Any]:
    """Build a ready-to-pass `prior_history` config dict for `fri_forecaster.workspace.run`."""
    rounds = (
        []
        if scope == "none"
        else load_workspace_history(
            runlog_path,
            condition=condition,
            scenario=scenario,
            max_rounds=max_rounds,
            require_complete_panel=require_complete_panel,
        )
    )
    return prior_history.make_config(
        rounds,
        scope=scope,
        history_dir=history_dir,
        max_rounds=max_rounds,
        append_prompt=append_prompt,
    )
