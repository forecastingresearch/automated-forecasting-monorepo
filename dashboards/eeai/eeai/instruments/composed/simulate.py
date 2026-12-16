"""A run's answers -> simulated worlds -> summaries the page draws (simulation.json in the run's folder).

    python3 -m eeai simulate RUN_ID [--runs DIR] [--worlds N] [--seed S]

Needs numpy (pip install -e 'dashboards/eeai[composed]'). For each model in the
run and each scenario: fit every quantile set (metalog.Fit), draw `worlds`
independent worlds, apply the identities (identities.compute). The
unconditional forecast mixes a model's scenario worlds by its own scenario
probabilities. Each outcome is summarized, per year, as its percentiles across
worlds (PCTS: the 5th, 10th, 25th, 50th, 75th, 90th and 95th; the summary lists
them as `percentiles`): the median and the 50%, 80% and 90% intervals. The 80%
one is the survey's, so the page can set the two side by side.

The ensemble's percentile is the weighted mean of the models' own percentiles,
and so are its scenario probabilities. The weights are the panel's ECI weights
(fri_forecaster.panel.member_weights; equal when the run records none),
over the models simulated. This is the rule of the direct instrument, AIRO and
RSI. The summary keeps the weights as `weights`.

Draws are independent across components and years, as the design note's v0
agrees: levels' intervals understate uncertainty, and a year-on-year growth
rate (the ratio of two unrelated draws) overstates it. No dependence is
assumed until the panel is asked for it; the page says so.
"""
import json
import math
import sys

from fri_forecaster import panel as forecaster_panel

from ... import config, runs as R
from . import clean
from . import spec as M

PCTS = (5, 10, 25, 50, 75, 90, 95)
TRANSFORM_CODE = {"none": 0, "log": 1, "logit": 2}
SHAPE = {"industry": ("I",), "occupation": ("O",), "cell": ("I", "O"), "scalar": ()}
# The identities' vector outcomes and what their last axis is.
PER_INDUSTRY = ("sector_growth", "sector_contribution", "sector_share")
PER_OCCUPATION = ("occupation_employment", "occupation_unemployment", "occupation_premium", "occupation_time",
                  "occupation_demand")


def load_run(path):
    """-> (rows, {model label: rows}), the models in panel order (rows land in the order calls finish)."""
    rows = R.read(path)
    by = {}
    for r in rows:
        by.setdefault(r["label"], []).append(r)
    panel = next((r.get("panel") for r in rows if r.get("panel")), None) or {}
    order = [m.get("label") for m in panel.get("members") or []]
    rank = {label: (order.index(label) if label in order else len(order), label) for label in by}
    return rows, dict(sorted(by.items(), key=lambda kv: rank[kv[0]]))


def _layout(spec, np):
    """Index arrays that turn a flat row of draws into the identities' arrays.
    -> (base items, base layout, future items, future layout); an item is (component, year, scenario-free)."""
    nI, nO = len(spec["industries"]), len(spec["occupations"])
    dims = {"I": nI, "O": nO}
    base_items, base_lay = [], {}
    for t in spec["baselines"]:
        shape = tuple(dims[d] for d in SHAPE[t["per"]])
        ids = [c["id"] for c in M._expand(spec, t)]
        start = len(base_items)
        base_items += ["base." + i for i in ids]
        base_lay[t["symbol"]] = np.arange(start, start + len(ids)).reshape(shape) if shape else np.array(start)
    fut_items, fut_lay = [], {}
    T = len(spec["years"])
    for t in spec["components"]:
        shape = tuple(dims[d] for d in SHAPE[t["per"]])
        ids = [c["id"] for c in M._expand(spec, t)]
        start = len(fut_items)
        fut_items += [(i, y) for y in spec["years"] for i in ids]
        fut_lay[t["symbol"]] = np.arange(start, start + T * len(ids)).reshape((T,) + shape)
    return base_items, base_lay, fut_items, fut_lay


def _quantiles(spec, rows_by_id, cid, year, scenario):
    cell = ((rows_by_id.get(cid) or {}).get("forecasts") or {}).get(year, {}).get(scenario)
    return [cell[k] for k in spec["quantiles"]] if cell else None


def summarize(np, arr, decimals=5):
    """(worlds, years[, k]) -> [[one value per PCTS] per year] (or per k, then per year); NaN -> None
    (a growth rate's 2025, which has no year before it)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)     # the all-NaN 2025 column of a growth rate
        q = np.nanpercentile(arr, PCTS, axis=0)
    q = np.moveaxis(q, 0, -1)                                     # (years[, k], 5)
    if q.ndim == 3:
        q = np.swapaxes(q, 0, 1)                                  # (k, years, 5)

    def clean(x):
        return None if not math.isfinite(x) else float(f"{x:.{decimals}g}")
    return [[clean(x) for x in row] for row in q] if q.ndim == 2 else [[[clean(x) for x in row] for row in k] for k in q]


def simulate_system(spec, rows, worlds, rng, np, chunk=2000):
    """One model's rows -> ({scenario: outcomes (worlds, ...) float32}, diagnostics). Raises ValueError if incomplete."""
    from . import identities, metalog
    by_id = {r["question_id"]: r for r in rows}
    every = M.by_id(spec)
    base_items, base_lay, fut_items, fut_lay = _layout(spec, np)
    qb = [_quantiles(spec, by_id, cid, spec["base_year"], M.BASE) for cid in base_items]
    missing = [cid for cid, q in zip(base_items, qb) if q is None]
    if missing:
        raise ValueError(f"{len(missing)} baselines missing, e.g. {missing[:3]}")
    tb = [TRANSFORM_CODE[every[cid]["transform"]] for cid in base_items]
    gaps = [int(y) - int(p) for p, y in zip([spec["base_year"]] + spec["years"][:-1], spec["years"])]
    out, diag = {}, {"fallback_rate": {}, "share_sum": {}, "automation_rescaled": {}}
    base_med = {s: np.asarray(qb)[:, 2][idx][None] for s, idx in base_lay.items()}
    diag["baseline_totals"] = {k: float(v[0]) for k, v in identities.baseline_totals(base_med).items()}
    for scen in M.scenario_ids(spec):
        qf = [_quantiles(spec, by_id, cid, y, scen) for cid, y in fut_items]
        missing = [f"{cid}/{y}" for (cid, y), q in zip(fut_items, qf) if q is None]
        if missing:
            raise ValueError(f"{scen}: {len(missing)} quantile sets missing, e.g. {missing[:3]}")
        tf = [TRANSFORM_CODE[every[cid]["transform"]] for cid, _ in fut_items]
        fit = metalog.Fit(np.asarray(qb + qf), np.asarray(tb + tf), spec["probs"])
        diag["fallback_rate"][scen] = round(fit.fallback_rate, 5)
        parts, sums, over = [], [], []
        nb = len(base_items)
        for start in range(0, worlds, chunk):
            w = min(chunk, worlds - start)
            d = fit.draw(rng, w)
            base = {s: d[:, idx] if idx.ndim else d[:, int(idx)] for s, idx in base_lay.items()}
            fut = {s: d[:, nb + idx] for s, idx in fut_lay.items()}
            res, counts = identities.compute(base, fut, gaps)
            parts.append({k: v.astype(np.float32) for k, v in res.items()})
            sums.append(counts["share_sum"].mean())
            over.append(counts["automation_rescaled"].mean())
        out[scen] = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
        diag["share_sum"][scen] = round(float(np.mean(sums)), 4)
        diag["automation_rescaled"][scen] = round(float(np.mean(over)), 5)
        # The direct forecasts against the computed ones: medians, per year.
        checks = {}
        for t in spec["components"]:
            if t.get("cross_check"):
                direct = [(_quantiles(spec, by_id, t["symbol"], y, scen) or [None] * 5)[2] for y in spec["years"]]
                computed = np.nanmedian(out[scen][t["cross_check"]][:, 1:], axis=0)
                checks[t["cross_check"]] = {"direct": direct, "computed": [round(float(x), 3) for x in computed]}
        diag.setdefault("cross_checks", {})[scen] = checks
    return out, diag


def run(path, worlds=10000, seed=20261118, record=None):
    """-> the summary blob for one run file."""
    import numpy as np
    spec = M.load()
    rows, by = load_run(path)
    rng = np.random.default_rng(seed)
    scen = M.scenario_ids(spec)
    record = record if record is not None else clean.load_baselines()
    if not record and any(r.get("synthetic") for r in rows):
        from . import synthetic
        record = synthetic.placeholder_record(spec)
    official = {k.removeprefix("official."): v["value"] for k, v in record.items() if k.startswith("official.")}
    blob = {"run_id": rows[0]["run_id"], "run_date": rows[0]["run_date"], "instrument": rows[0]["instrument"],
            "synthetic": any(r.get("synthetic") for r in rows),
            "off_panel": any((r.get("panel") or {}).get("off_panel") for r in rows), "seed": seed, "worlds": worlds,
            "years": [spec["base_year"]] + spec["years"], "percentiles": list(PCTS),
            "systems": [], "skipped": {}, "probabilities": {},
            "summaries": {}, "diagnostics": {}, "official": official,
            # A publication checks that the answers have not changed since (forecasts.check_publishable).
            "answers_sha256": R.fingerprint(path)}
    # Each model is summarized as soon as it is simulated, so memory holds one
    # model's worlds at a time. The ensemble is made from the summaries.
    for label, rs in by.items():
        call = next((r["call"] for r in rs if r.get("call")), {}) or {}
        probs = call.get("scenario_probabilities")
        if not probs:
            # Without them there is no unconditional forecast for this model.
            blob["skipped"][label] = "no scenario probabilities"
            continue
        try:
            out, diag = simulate_system(spec, rs, worlds, rng, np)
        except ValueError as exc:
            blob["skipped"][label] = str(exc)
            continue
        diag["problems"] = sum(1 for r in rs if r.get("problems"))
        diag["baseline_check"] = {k: {"computed": round(v, 3), "official": official.get(k),
                                      "diff": round(v - official[k], 3) if k in official else None}
                                  for k, v in diag.pop("baseline_totals").items()}
        blob["systems"].append(label)
        blob["probabilities"][label] = probs
        blob["diagnostics"][label] = diag
        summ = {s: {name: summarize(np, arr) for name, arr in out[s].items()} for s in scen}
        take = {s: int(round(worlds * probs[s] / 100)) for s in scen}
        unc = {name: np.concatenate([out[s][name][:take[s]] for s in scen]) for name in out[scen[0]]}
        summ[M.UNCONDITIONAL] = {name: summarize(np, arr) for name, arr in unc.items()}
        blob["summaries"][label] = summ
        del out, unc
    if blob["systems"]:
        systems = blob["systems"]
        panel_meta = next((r.get("panel") for r in rows if r.get("panel")), None)
        weights = forecaster_panel.member_weights([{"label": label} for label in systems], panel_meta)
        blob["weights"] = {label: round(w, 6) for label, w in zip(systems, weights)}
        models = [blob["summaries"][label] for label in systems]
        blob["summaries"]["ensemble"] = {
            c: {name: weighted_summary(np, [m[c][name] for m in models], weights) for name in models[0][c]}
            for c in [M.UNCONDITIONAL] + scen}
        blob["probabilities"]["ensemble"] = {
            s: round(forecaster_panel.weighted_mean([blob["probabilities"][label][s] for label in systems], weights), 2)
            for s in scen}
    return blob


def weighted_summary(np, summaries, weights):
    """The models' summaries of one outcome -> the panel's. Each value is the
    weighted mean of the models' values at that place: the same percentile,
    year (and industry or occupation). A model with no value there (None) gets
    no weight, as in fri_forecaster.panel.weighted_mean."""
    a = np.array(summaries, dtype=float)                        # None -> NaN
    w = np.asarray(weights, dtype=float).reshape((-1,) + (1,) * (a.ndim - 1))
    have = ~np.isnan(a)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = (np.where(have, a, 0.0) * w).sum(axis=0) / (w * have).sum(axis=0)

    def rows(x):
        return [rows(y) for y in x] if x.ndim > 1 else [None if not math.isfinite(v) else float(f"{v:.5g}") for v in x]
    return rows(mean)


def main(args):
    try:
        import numpy
    except ImportError:
        sys.exit("simulate needs numpy: pip install -e 'dashboards/eeai[composed]'")
    root = args.runs or config.RUNS
    path = R.simulation_path(root, args.run_id)
    answers = path.with_name(R.ANSWERS)
    if not answers.is_file():
        sys.exit(f"simulate: no {answers}")
    blob = run(answers, worlds=args.worlds, seed=args.seed)
    path.write_text(json.dumps(blob, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"{path}: {len(blob['systems'])} model(s), {blob['worlds']} worlds per scenario"
          + (f"; skipped {', '.join(blob['skipped'])}" if blob["skipped"] else "")
          + (" -- SYNTHETIC" if blob["synthetic"] else ""))
    return 0
