"""When a provider's safety system stops one panel member: average what it finished, or drop its lab.

The rule, the same for every dashboard, is settle()'s and is written nowhere
else. It applies to a panel member whose provider refuses a call, so that a
required call is still without a valid forecast after the dashboard's own
retries.

- KEEP. If the member's finished calls together hold a forecast for EVERY cell
  (question, horizon, scenario) the run asked, it stays: its number is the mean
  of its finished calls, at its normal ECI weight. Nobody is reweighted.
- DROP. If any cell has no finished forecast from it, its lab leaves the WHOLE
  run: every question and condition is pooled over the same remaining labs, at
  their ECI weights renormalized to sum to 1. No other model takes the seat.

Either way the next run asks the full panel again. Anything else that goes
wrong (a timeout, an API error, an invalid answer, a missing key) fails the run
as before, and so does a second refused lab, or a refusal on a panel that is
already short.

A dashboard wires it in three places:

    raise call_failure(result, ...)      where a call without a forecast fails
    settle(provenance, failed, answered) once every call has ended; a dashboard
                                         that asks a model in several calls also
                                         says what each asked and finished
    warnings(provenances, ...)           structured refusal warnings for the page

The forecasting service (fri_forecaster.service) does not use this module: a
job there fails or completes model by model, as it always has.
"""
import copy
import json
import os
import re

from . import harness, panel

REASON = "provider_refusal"
_MAX_REASON_LEN = 240
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class ProviderRefusal(RuntimeError):
    """A call that ended without a forecast because the provider refused the reply."""

    def __init__(self, message, *, model=None, refusals=1, category="unknown", details=None):
        super().__init__(message)
        self.model, self.refusals, self.category = model, refusals, category
        self.details = list(details) if details else []


def ended_refused(result):
    """Did this call (harness.run's result) end on a reply the provider refused, with nothing submitted?

    Judged on the call's LAST reply: a model refused along the way that went on
    to answer, or to fail in some other way, was not stopped by the refusal."""
    result = result if isinstance(result, dict) else {}
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    return usage.get("refused") is True and result.get("rc") not in ("timeout", "unknown") and not result.get("answer")


def call_failure(result, *, model=None, reason=None, usages=None, prefix="", suffix="", error=RuntimeError):
    """The exception for a call that left no valid forecast: ProviderRefusal when
    its last attempt (`result`) ended refused, else `error`. `usages`: the usage
    of every attempt at the call, for the refusal count (default: the last's)."""
    message = prefix + harness.format_call_failure(result, model=model, reason=reason) + suffix
    if not ended_refused(result):
        return error(message)
    usages = [u for u in (usages if usages is not None else [result["usage"]]) if isinstance(u, dict)]
    records = [harness.refusal_record(u) for u in usages]
    categories = dict.fromkeys(c for _, details in records for c in harness.refusal_categories(details))
    explanations = list(dict.fromkeys(
        e for _, details in records for e in harness.refusal_explanations(details)))
    return ProviderRefusal(message, model=model, refusals=max(1, sum(max(n, len(d)) for n, d in records)),
                           category=", ".join(categories) or "unknown", details=explanations or None)


def _member(provenance, label, verb):
    """The one member called `label` of a full, ECI-weighted panel nothing was
    settled on yet. Raises panel.PanelError for any other panel."""
    members = provenance.get("members") or []
    before = outcome(provenance)
    if before:
        raise panel.PanelError(f"cannot {verb} {label}: {before['label']} was already "
                               f"{'dropped from' if provenance.get('dropped') else 'refused in'} this run")
    out = [m for m in members if m.get("label") == label]
    if (provenance.get("rule") != panel.RULE_LAB or len(out) != 1 or len(members) < 3
            or len(members) != provenance.get("k") or any(m.get("eci") is None for m in members)):
        raise panel.PanelError(f"cannot {verb} {label}: only a full, ECI-weighted panel may lose a call or a lab "
                               "to a provider refusal")
    return out[0]


def _record(member, model, refusals, category, details=None):
    rec = {"label": member["label"], "name": member.get("epoch_name") or member["label"],
           "model": member.get("model") or model, "lab": member.get("lab"), "eci": member["eci"],
           "reason": REASON, "refusals": refusals, "category": category}
    if details is not None:
        if not isinstance(details, (list, tuple)) or not details or any(not isinstance(d, str) or not d.strip() for d in details):
            raise panel.PanelError("refusal details must be a non-empty list of strings")
        rec["details"] = list(details)
    return rec


def _weights(provenance, members):
    half_life = (provenance.get("weighting") or {}).get("half_life", panel.ECI_WEIGHT_HALF_LIFE)
    return [round(w, 6) for w in panel.eci_weights([m["eci"] for m in members], half_life=half_life)]


def drop(provenance, label, *, model=None, refusals=1, category="unknown",
         refused_calls=None, asked_calls=None, details=None):
    """The run's panel provenance without `label`: its members reweighted, and
    `dropped` saying who left, why, and every weight before and after.
    Raises panel.PanelError when the panel cannot lose a member."""
    provenance = provenance or {}
    gone = _member(provenance, label, "drop")
    members = provenance["members"]
    left = [m for m in members if m is not gone]
    new = copy.deepcopy({k: v for k, v in provenance.items() if k != "members"})
    new["members"] = [{**copy.deepcopy(m), "weight": w} for m, w in zip(left, _weights(provenance, left))]
    record = {
        **_record(gone, model, refusals, category, details=details),
        "original_weights": {m["label"]: w for m, w in zip(members, _weights(provenance, members))},
        "final_weights": {m["label"]: m["weight"] for m in new["members"]},
    }
    if refused_calls is not None or asked_calls is not None:
        refused_list = list(refused_calls or ())
        asked_list = list(asked_calls or ())
        if (not refused_list or not asked_list
                or len(set(refused_list)) != len(refused_list)
                or len(set(asked_list)) != len(asked_list)
                or not (set(refused_list) <= set(asked_list))):
            raise panel.PanelError(
                f"cannot drop {label}: refused_calls must be a non-empty subset of asked_calls, each named once")
        record["refused_calls"] = refused_list
        record["asked_calls"] = asked_list
    new["dropped"] = record
    return new


def keep(provenance, label, *, refused_calls, averaged_calls, model=None, refusals=1, category="unknown", details=None):
    """The run's panel provenance with every member and weight as it was, and
    `partial` saying whose number averages which of its calls, and which its
    provider refused. Raises panel.PanelError when that is not what happened."""
    provenance = provenance or {}
    member = _member(provenance, label, "keep")
    refused_calls, averaged_calls = list(refused_calls), list(averaged_calls)
    calls = refused_calls + averaged_calls
    if not refused_calls or not averaged_calls or len(set(calls)) != len(calls):
        raise panel.PanelError(f"cannot keep {label}: it needs a refused call and a finished one, each named once")
    new = copy.deepcopy(provenance)
    new["partial"] = {**_record(member, model, refusals, category, details=details),
                      "refused_calls": refused_calls, "averaged_calls": averaged_calls}
    return new


def _complete_calls(label, asked, finished):
    """The calls in `asked` that `label` finished in full (no partial/truncated call)."""
    done = (finished or {}).get(label) or {}
    return [c for c, cells in (asked or {}).items() if cells and cells <= set(done.get(c) or ())]


def _finished_everything(label, asked, finished):
    """Do `label`'s finished calls hold a forecast for every cell the run asked?"""
    cells = set().union(*(asked or {}).values())
    complete = _complete_calls(label, asked, finished)
    return bool(cells) and cells <= set().union(*(asked[c] for c in complete))


def settle(provenance, failed, answered, *, asked=None, finished=None):
    """What a finished run's panel is: THE RULE at the top of this file.

    `failed`: [(label, exception)], one per required call without a valid
    forecast; `answered`: the labels whose every required call has one.
    A dashboard that asks each member in several calls also passes `asked`,
    {call: the cells it asks}, and `finished`, {label: {call: the cells it has a
    valid forecast for}}; without them a member is one call, and a refused
    member has nothing to keep.

    -> `provenance` itself when nothing failed, else the panel with the one
    refused member kept (keep()) or without it (drop()). Raises for every other
    failure: the first that is not a refusal, else panel.PanelError."""
    if not failed:
        return provenance
    for _, exc in failed:
        if not isinstance(exc, ProviderRefusal):
            raise exc
    labels = list(dict.fromkeys(label for label, _ in failed))
    if len(labels) > 1:
        # Not settled by the rule: dropping two labs is refused, and what to do
        # when one or both could be kept is a person's choice.
        could = [x for x in labels if _finished_everything(x, asked, finished)]
        raise panel.PanelError(f"providers refused {len(labels)} panel members ({', '.join(labels)}); only one refused lab may be "
                               "settled in a run"
                               + (f" ({', '.join(could)} did finish a forecast for everything asked)" if could else "")
                               + ": " + "; ".join(str(exc) for _, exc in failed)) from failed[0][1]
    label, refused = labels[0], [exc for _, exc in failed]
    categories = dict.fromkeys(c for exc in refused for c in exc.category.split(", "))
    details = list(dict.fromkeys(d for exc in refused for d in (getattr(exc, "details", None) or ())))
    why = {"model": refused[0].model, "refusals": sum(exc.refusals for exc in refused),
           "category": ", ".join(categories), **({"details": details} if details else {})}
    if _finished_everything(label, asked, finished):
        complete = _complete_calls(label, asked, finished)
        done_set = set(complete)
        refused_calls = [c for c in asked if c not in done_set]
        new = keep(provenance, label, refused_calls=refused_calls,
                   averaged_calls=complete, **why)
        if len(refused_calls) != len(refused):
            raise panel.PanelError(
                f"cannot keep {label}: {len(refused_calls)} call(s) unfinished ({', '.join(refused_calls)}) "
                f"but {len(refused)} refused")
    else:
        call_info = {}
        if asked:
            complete = _complete_calls(label, asked, finished)
            unfinished = [c for c in asked if c not in set(complete)]
            if unfinished and len(unfinished) == len(refused):
                call_info = {"refused_calls": unfinished, "asked_calls": list(asked)}
        new = drop(provenance, label, **call_info, **why)
    missing = [m["label"] for m in new["members"] if m["label"] != label and m["label"] not in set(answered)]
    if missing:
        raise panel.PanelError(f"{label} was refused by its provider and {', '.join(missing)} did not answer in full: "
                               f"{refused[0]}") from refused[0]
    if new.get("partial"):
        said = (f"KEPT {label} on its finished calls ({', '.join(new['partial']['averaged_calls'])}), "
                f"without {', '.join(new['partial']['refused_calls'])}")
    else:
        said = f"DROPPED {label} from this run"
    print(f"{said}: {refused[0]}. Weights: " + ", ".join(f"{m['label']} {m['weight']:.4f}" for m in new["members"]), flush=True)
    return new


def verify(provenance):
    """Raise ValueError unless a recorded drop or partial member is what drop()
    or keep() would have written from the original panel. A panel with neither
    passes. Whether the run's rows bear a partial record out is the
    dashboard's to check (AIRO: code/validate_launch_run.py)."""
    record = outcome(provenance)
    if record is None:
        return
    label = record.get("label")
    try:
        original = {k: v for k, v in provenance.items() if k not in ("dropped", "partial")}
        why = {"model": record["model"], "refusals": record["refusals"], "category": record["category"],
               **({"details": record["details"]} if "details" in record else {})}
        if provenance.get("dropped"):
            original["members"] = provenance["members"] + [{"label": label, "eci": record["eci"], "model": record["model"],
                                                            "lab": record["lab"], "epoch_name": record["name"]}]
            call_info = {}
            if "refused_calls" in record or "asked_calls" in record:
                call_info = {"refused_calls": record.get("refused_calls"), "asked_calls": record.get("asked_calls")}
            again = drop(original, label, **call_info, **why)
        else:
            original["members"] = [{**m, "epoch_name": m.get("epoch_name") or record["name"],
                                    "model": m.get("model") or record["model"]} if m["label"] == label else m
                                   for m in provenance["members"]]
            again = keep(original, label, refused_calls=record["refused_calls"], averaged_calls=record["averaged_calls"], **why)
            again["members"] = [{**m, "weight": w} for m, w in zip(provenance["members"], _weights(original, original["members"]))]
        ok = outcome(again) == record and again["members"] == provenance["members"] \
            and isinstance(record["refusals"], int) and not isinstance(record["refusals"], bool) and record["refusals"] >= 1 \
            and not (provenance.get("dropped") and provenance.get("partial"))
    except (KeyError, TypeError, AttributeError, panel.PanelError) as exc:
        raise ValueError(f"invalid record of a refused panel member: {exc}") from exc
    if not ok:
        raise ValueError(f"the recorded panel and weights do not follow from {label}'s refusal")


def outcome(provenance):
    """The record of the member this run's rule was applied to: `dropped` or `partial`, else None."""
    provenance = provenance if isinstance(provenance, dict) else {}
    return provenance.get("dropped") or provenance.get("partial")


def refused_calls(provenance):
    """The calls a kept member's provider refused: they have no answer from it."""
    return list(((provenance or {}).get("partial") or {}).get("refused_calls") or ())


def is_dropped(provenance, label):
    """Was `label` dropped from the run this panel provenance belongs to? Its
    saved answers stay in the raw record and enter nothing else."""
    dropped = provenance.get("dropped") if isinstance(provenance, dict) else None
    return bool(dropped) and dropped.get("label") == label


def remaining(provenance, members):
    """`members` (or rows: anything with a `label`) less the dropped lab's."""
    return [m for m in members if not is_dropped(provenance, m.get("label"))]


def _clean_text(value):
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_RE.sub(" ", value).strip()
    if len(cleaned) > _MAX_REASON_LEN:
        cleaned = cleaned[:_MAX_REASON_LEN].rstrip()
    return cleaned


def _reasons(record):
    """Deduplicated safe plain-text filter/reason strings recorded on `record`."""
    out = []
    raw_cat = record.get("category")
    if isinstance(raw_cat, str):
        for part in raw_cat.split(","):
            text = _clean_text(part)
            if text and text.lower() != "unknown":
                out.append(text)
    raw_details = record.get("details")
    if isinstance(raw_details, (list, tuple)):
        for part in raw_details:
            text = _clean_text(part)
            if text and text.lower() != "unknown":
                out.append(text)
    return list(dict.fromkeys(out))


def _record_warning(record, *, is_dropped_record, calls=None, total_prompts=None):
    """Build one structured RefusalWarning dict from a dropped or partial record, or None."""
    if not isinstance(record, dict):
        return None
    model = _clean_text(record.get("name") or record.get("label") or record.get("model") or "")
    if not model:
        return None
    call_set = set(calls) if calls is not None else None
    shown_calls = []
    if not is_dropped_record:
        all_refused = [str(c) for c in (record.get("refused_calls") or ()) if c]
        all_averaged = [str(c) for c in (record.get("averaged_calls") or ()) if c]
        all_asked = all_averaged + all_refused
        if call_set is not None:
            scoped_refused = [c for c in all_refused if c in call_set]
            if not scoped_refused:
                return None
            scoped_asked = [c for c in all_asked if c in call_set]
            refused_n = len(scoped_refused)
            total_n = max(refused_n, len(scoped_asked))
            shown_calls = scoped_refused
        else:
            refused_n = len(all_refused)
            total_n = max(refused_n, len(all_asked))
            shown_calls = all_refused
        if refused_n <= 0 or total_n <= 0:
            return None
    else:
        rec_refused = [str(c) for c in (record.get("refused_calls") or ()) if c]
        rec_asked = [str(c) for c in (record.get("asked_calls") or ()) if c]
        if rec_refused and rec_asked:
            if call_set is not None:
                scoped_refused = [c for c in rec_refused if c in call_set]
                scoped_asked = [c for c in rec_asked if c in call_set]
                if scoped_refused and scoped_asked:
                    refused_n = len(scoped_refused)
                    total_n = max(refused_n, len(scoped_asked))
                    shown_calls = scoped_refused
                else:
                    refused_n = len(rec_refused)
                    total_n = max(refused_n, len(rec_asked))
                    shown_calls = rec_refused
            else:
                refused_n = len(rec_refused)
                total_n = max(refused_n, len(rec_asked))
                shown_calls = rec_refused
        else:
            if total_prompts is not None:
                total_n = max(1, int(total_prompts))
            elif call_set:
                total_n = max(1, len(call_set))
            else:
                total_n = 1
            refused_n = total_n
    item = {
        "model": model,
        "refused_prompts": int(refused_n),
        "total_prompts": int(total_n),
        "reasons": _reasons(record),
    }
    provider = _clean_text(record.get("lab") or "")
    if provider:
        item["provider"] = provider
    if shown_calls and total_n > 1:
        item["refused_calls"] = shown_calls
    count = record.get("refusals")
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        item["refusal_count"] = count
    return item


def warning(provenance, *, calls=None, total_prompts=None):
    """One structured refusal warning for a settled provenance dict, or None."""
    provenance = provenance if isinstance(provenance, dict) else {}
    record = outcome(provenance)
    if not record:
        return None
    return _record_warning(
        record,
        is_dropped_record=bool(provenance.get("dropped")),
        calls=calls,
        total_prompts=total_prompts,
    )


def merge_warnings(items):
    """Combine refusal warnings so each refusing model appears at most once."""
    by_model = {}
    order = []
    for raw in items or ():
        if not isinstance(raw, dict):
            continue
        model = _clean_text(raw.get("model") or "")
        if not model:
            continue
        refused_n = int(raw.get("refused_prompts") or 0)
        total_n = int(raw.get("total_prompts") or 0)
        if refused_n <= 0 or total_n <= 0:
            continue
        reasons = [t for r in (raw.get("reasons") or ()) if (t := _clean_text(r)) and t.lower() != "unknown"]
        refused_call_list = [str(c) for c in (raw.get("refused_calls") or ()) if c]
        provider = _clean_text(raw.get("provider") or "")
        count = raw.get("refusal_count")
        count = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else None
        if model not in by_model:
            order.append(model)
            entry = {
                "model": model,
                "refused_prompts": refused_n,
                "total_prompts": total_n,
                "reasons": list(dict.fromkeys(reasons)),
            }
            if provider:
                entry["provider"] = provider
            if refused_call_list:
                entry["refused_calls"] = list(dict.fromkeys(refused_call_list))
            if count is not None:
                entry["refusal_count"] = count
            by_model[model] = entry
        else:
            entry = by_model[model]
            entry["refused_prompts"] += refused_n
            entry["total_prompts"] += total_n
            entry["reasons"] = list(dict.fromkeys([*entry["reasons"], *reasons]))
            if provider and not entry.get("provider"):
                entry["provider"] = provider
            if refused_call_list:
                entry["refused_calls"] = list(dict.fromkeys([*(entry.get("refused_calls") or ()), *refused_call_list]))
            if count is not None:
                entry["refusal_count"] = (entry.get("refusal_count") or 0) + count
    return [by_model[m] for m in order]


def warnings(provenances, *, calls=None, total_prompts=None):
    """Structured refusal warnings across one or more settled panel provenances,
    at most one per refusing model. Callers with repeated rows from a single run
    should deduplicate identical panels first."""
    collected = []
    for provenance in provenances or ():
        if not isinstance(provenance, dict):
            continue
        if isinstance(provenance.get("refused"), list):
            for entry in provenance["refused"]:
                if isinstance(entry, dict):
                    item = _record_warning(
                        entry,
                        is_dropped_record=bool(entry.get("dropped", True)),
                        calls=calls,
                        total_prompts=total_prompts,
                    )
                    if item:
                        collected.append(item)
            continue
        item = warning(provenance, calls=calls, total_prompts=total_prompts)
        if item:
            collected.append(item)
    return merge_warnings(collected)


def format_warning(item):
    """The standard one-line toast message (without the Learn more control)."""
    if not item:
        return None
    return (f"One model ({item['model']}) refused {item['refused_prompts']} of its "
            f"{item['total_prompts']} prompts in the most recent run.")


def saved_result(workdir):
    """A finished call's result read back from its newest workdir/attempt-N, for
    settling a run after the fact without asking the model again. `rc` is not
    on disk: None, or "unknown" for a call that left neither an answer nor the
    reason it stopped (it may have timed out). Raises FileNotFoundError when
    there is no attempt."""
    attempts = [d for d in (os.listdir(workdir) if os.path.isdir(workdir) else []) if re.fullmatch(r"attempt-\d+", d)]
    if not attempts:
        raise FileNotFoundError(f"no saved attempt in {workdir}")
    path = os.path.join(workdir, max(attempts, key=lambda d: int(d.split("-")[1])))
    trace = os.path.join(path, "events.jsonl")
    with open(trace, encoding="utf-8") as f:
        evidence, usage = harness.parse_events(f)

    def read(name):
        try:
            with open(os.path.join(path, name), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
    answer, fatal = read("final.json").get("answer") or {}, read("fatal.json").get("error")
    return {"rc": None if answer or fatal else "unknown", "evidence": evidence, "usage": usage, "answer": answer,
            "fatal": fatal, "trace": trace, "workdir": path}
