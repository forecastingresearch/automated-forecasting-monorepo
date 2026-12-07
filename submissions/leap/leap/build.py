"""Pool the members and write the submission file.

The system's forecast for a value is the equal-weight mean of the members'
values (a mean of percentiles keeps them in order, and a mean of shares that
each sum to 100 still sums to 100). Every member must have every entry: a
partial ensemble is a different system, so the build refuses one unless told
--allow-partial, and then says which values rest on fewer members.

With --ratings (the file `python -m leap rate` wrote for this run), every
entry also carries `resolution_confidence`, the lower median of the members'
ratings (leap.confidence), and a null `rationale`. Without it the file is
exactly what it was before ratings existed.

The file is named <model>.<question_set>.json and is checked with the
organisers' validator before the build reports success.
"""
import json
import statistics
import sys
from pathlib import Path

from fri_forecaster import panel as forecaster_panel

from . import instrument, run, validate_submission


def _rule_b_weights(rows, members):
    panel_meta = next((r.get("panel") for r in rows if isinstance(r.get("panel"), dict)), None)
    if not panel_meta or not (panel_meta.get("rule") == forecaster_panel.RULE_LAB
                              or panel_meta.get("set") == forecaster_panel.PANEL_SET_RULE_B
                              or panel_meta.get("weighting")):
        return None
    weights = forecaster_panel.member_weights([{"label": m} for m in members], panel_meta)
    return dict(zip(members, weights))


def pool(question_set, rows):
    """-> (forecasts, short): the submission's entries, and
    [(question id, entry, members that have it, members)] for each entry some
    member lacks."""
    members = list(dict.fromkeys(r["label"] for r in rows))
    wmap = _rule_b_weights(rows, members)
    by_question = {}
    for r in rows:
        by_question.setdefault(r["question_id"], {})[r["label"]] = r["values"]
    forecasts, short = [], []
    for q in question_set["questions"]:
        keys = instrument.value_keys(q)
        for e in instrument.entries(q):
            have = {m: vals[e["entry"]] for m, vals in by_question.get(q["id"], {}).items() if e["entry"] in vals}
            if len(have) < len(members):
                short.append((q["id"], e["entry"], sorted(have), members))
            entry = {"id": q["id"], "dimension": e["dimension"], "scenario": e["scenario"],
                     "resolution_date": e["resolution_date"]}
            for k in keys:
                if not have:
                    entry[k] = None
                elif wmap is not None:
                    entry[k] = round(forecaster_panel.weighted_mean(
                        [v[k] for v in have.values()], weights=[wmap[m] for m in have]), 6)
                else:
                    entry[k] = round(statistics.fmean(v[k] for v in have.values()), 6)
            forecasts.append(entry)
    return forecasts, short


def submission(question_set, rows, *, organization, model, model_organization, rating_rows=None):
    """`rating_rows`: a ratings file's rows, to put `resolution_confidence` on every entry."""
    forecasts, short = pool(question_set, rows)
    if rating_rows is not None:
        from . import confidence
        if short:
            sys.exit(f"not built: {len(short)} entries lack a member, and ratings are of a whole ensemble's predictions")
        forecasts = confidence.merge(forecasts, confidence.for_build(question_set, rows, rating_rows, forecasts))
    return {"organization": organization, "model": model, "model_organization": model_organization,
            "benchmark": question_set["benchmark"], "question_set": question_set["question_set"],
            "forecasts": forecasts}, short


def main(args):
    with open(args.questions, encoding="utf-8") as f:
        question_set = json.load(f)
    rows = [r for r in run.load_rows(args.run) if r["question_set"] == question_set["question_set"]]
    if not rows:
        sys.exit(f"{args.run}: no rows for question set {question_set['question_set']}")
    members = list(dict.fromkeys(r["label"] for r in rows))
    ratings = getattr(args, "ratings", None)
    built, short = submission(question_set, rows, organization=args.organization, model=args.model,
                              model_organization=args.model_organization,
                              rating_rows=run.load_rows(ratings) if ratings else None)
    for qid, entry, have, _ in short:
        print(f"SHORT   {qid} {entry}: {len(have)} of {len(members)} members ({', '.join(have) or 'none'})")
    if short and not args.allow_partial:
        sys.exit(f"not built: {len(short)} entries lack a member. Ask again (run --resume), or pass --allow-partial.")
    errors, warnings = validate_submission.validate(built, question_set)
    if ratings:
        from . import confidence
        errors = errors + confidence.check(built["forecasts"])
    for line in errors:
        print(f"ERROR   {line}")
    for line in warnings:
        print(f"WARNING {line}")
    if errors:
        sys.exit(f"not built: the validator found {len(errors)} errors")
    out = Path(args.out) / f"{args.model}.{question_set['question_set']}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(built, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    values = sum(len(instrument.value_keys(q)) * len(instrument.entries(q)) for q in question_set["questions"])
    print(f"{out}: {len(built['forecasts'])} entries, {values} values, mean of {len(members)} members "
          f"({', '.join(members)}){'; resolution_confidence on every entry' if ratings else ''}; "
          f"validator: {len(errors)} errors, {len(warnings)} warnings")
    return 0
