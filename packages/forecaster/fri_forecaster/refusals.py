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
    notice(provenance)                   for the page

The forecasting service (fri_forecaster.service) does not use this module: a
job there fails or completes model by model, as it always has.
"""
import copy
import json
import os
import re

from . import harness, panel

REASON = "provider_refusal"
_COUNT = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}
_ORDINAL = {2: "second", 3: "third", 4: "fourth", 5: "fifth"}


class ProviderRefusal(RuntimeError):
    """A call that ended without a forecast because the provider refused the reply."""

    def __init__(self, message, *, model=None, refusals=1, category="unknown"):
        super().__init__(message)
        self.model, self.refusals, self.category = model, refusals, category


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
    return ProviderRefusal(message, model=model, refusals=max(1, sum(max(n, len(d)) for n, d in records)),
                           category=", ".join(categories) or "unknown")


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


def _record(member, model, refusals, category):
    return {"label": member["label"], "name": member.get("epoch_name") or member["label"],
            "model": member.get("model") or model, "lab": member.get("lab"), "eci": member["eci"],
            "reason": REASON, "refusals": refusals, "category": category}


def _weights(provenance, members):
    half_life = (provenance.get("weighting") or {}).get("half_life", panel.ECI_WEIGHT_HALF_LIFE)
    return [round(w, 6) for w in panel.eci_weights([m["eci"] for m in members], half_life=half_life)]


def drop(provenance, label, *, model=None, refusals=1, category="unknown"):
    """The run's panel provenance without `label`: its members reweighted, and
    `dropped` saying who left, why, and every weight before and after.
    Raises panel.PanelError when the panel cannot lose a member."""
    provenance = provenance or {}
    gone = _member(provenance, label, "drop")
    members = provenance["members"]
    left = [m for m in members if m is not gone]
    new = copy.deepcopy({k: v for k, v in provenance.items() if k != "members"})
    new["members"] = [{**copy.deepcopy(m), "weight": w} for m, w in zip(left, _weights(provenance, left))]
    new["dropped"] = {
        **_record(gone, model, refusals, category),
        "original_weights": {m["label"]: w for m, w in zip(members, _weights(provenance, members))},
        "final_weights": {m["label"]: m["weight"] for m in new["members"]},
    }
    return new


def keep(provenance, label, *, refused_calls, averaged_calls, model=None, refusals=1, category="unknown"):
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
    new["partial"] = {**_record(member, model, refusals, category),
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
    why = {"model": refused[0].model, "refusals": sum(exc.refusals for exc in refused), "category": ", ".join(categories)}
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
        new = drop(provenance, label, **why)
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
        why = {"model": record["model"], "refusals": record["refusals"], "category": record["category"]}
        if provenance.get("dropped"):
            original["members"] = provenance["members"] + [{"label": label, "eci": record["eci"], "model": record["model"],
                                                            "lab": record["lab"], "epoch_name": record["name"]}]
            again = drop(original, label, **why)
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


def notice(provenance):
    """The page's one-line warning about a refused member, or None."""
    record = outcome(provenance)
    if not record:
        return None
    lab = record.get("lab")
    whose = f"{lab}'s" if lab else "its provider's"
    if not provenance.get("dropped"):
        n, out = len(record["averaged_calls"]), len(record["refused_calls"])
        rest = f"the {_ORDINAL.get(n + 1, 'last')}" if out == 1 else f"the other {_COUNT.get(out, out)}"
        return (f"{record['name']}'s number averages {_COUNT.get(n, n)} of its {_COUNT.get(n + out, n + out)} prompts this time "
                f"because {whose} safety filter stopped {rest}.")
    n = len(provenance["members"])
    return (f"{record['name']} is missing from this update because {whose} safety filter stopped it. "
            f"The other {_COUNT.get(n, n)} models were reweighted.")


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
