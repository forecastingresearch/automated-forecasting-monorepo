"""When a provider's safety system stops one panel member: drop that lab, reweight the rest.

The rule (2026-12-25), the same for every dashboard. A panel member whose
provider refuses a call, so that a required call is still without a valid
forecast after the dashboard's own retries, leaves the WHOLE run: every
question and condition is pooled over the same remaining labs, at their ECI
weights renormalized to sum to 1. No other model takes the seat, and the next
run asks the full panel again. Anything else that goes wrong (a timeout, an API
error, an invalid answer, a missing key) fails the run as before, and so does a
second refused lab, or a refusal on a panel that is already short.

A dashboard wires it in three places:

    raise call_failure(result, ...)      where a call without a forecast fails
    settle(provenance, failed, answered) once every call has ended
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
_COUNT = {2: "two", 3: "three", 4: "four", 5: "five"}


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


def drop(provenance, label, *, model=None, refusals=1, category="unknown"):
    """The run's panel provenance without `label`: its members reweighted, and
    `dropped` saying who left, why, and every weight before and after.
    Raises panel.PanelError when the panel cannot lose a member."""
    provenance = provenance or {}
    members = provenance.get("members") or []
    out = [m for m in members if m.get("label") == label]
    left = [m for m in members if m.get("label") != label]
    if provenance.get("dropped"):
        raise panel.PanelError(f"cannot drop {label}: {provenance['dropped']['label']} was already dropped from this run")
    if (provenance.get("rule") != panel.RULE_LAB or len(out) != 1 or len(left) < 2
            or len(members) != provenance.get("k") or any(m.get("eci") is None for m in members)):
        raise panel.PanelError(f"cannot drop {label}: only a full, ECI-weighted panel may lose one lab to a provider refusal")
    half_life = (provenance.get("weighting") or {}).get("half_life", panel.ECI_WEIGHT_HALF_LIFE)
    before = panel.eci_weights([m["eci"] for m in members], half_life=half_life)
    after = panel.eci_weights([m["eci"] for m in left], half_life=half_life)
    new = copy.deepcopy({k: v for k, v in provenance.items() if k != "members"})
    new["members"] = [{**copy.deepcopy(m), "weight": round(w, 6)} for m, w in zip(left, after)]
    gone = out[0]
    new["dropped"] = {
        "label": label, "name": gone.get("epoch_name") or label, "model": gone.get("model") or model, "lab": gone.get("lab"),
        "eci": gone["eci"], "reason": REASON, "refusals": refusals, "category": category,
        "original_weights": {m["label"]: round(w, 6) for m, w in zip(members, before)},
        "final_weights": {m["label"]: m["weight"] for m in new["members"]},
    }
    return new


def settle(provenance, failed, answered):
    """What a finished run's panel is. `failed`: [(label, exception)], one per
    required call without a valid forecast; `answered`: the labels whose every
    required call has one. -> `provenance` itself when nothing failed, or the
    panel without the one refused lab. Raises for every other failure: the
    first that is not a refusal, else panel.PanelError."""
    if not failed:
        return provenance
    for _, exc in failed:
        if not isinstance(exc, ProviderRefusal):
            raise exc
    labels = list(dict.fromkeys(label for label, _ in failed))
    if len(labels) > 1:
        raise panel.PanelError(f"providers refused {len(labels)} panel members ({', '.join(labels)}); only one lab may be "
                               "dropped from a run: " + "; ".join(str(exc) for _, exc in failed)) from failed[0][1]
    refused = [exc for _, exc in failed]
    categories = dict.fromkeys(c for exc in refused for c in exc.category.split(", "))
    new = drop(provenance, labels[0], model=refused[0].model, refusals=sum(exc.refusals for exc in refused),
               category=", ".join(categories))
    missing = [m["label"] for m in new["members"] if m["label"] not in set(answered)]
    if missing:
        raise panel.PanelError(f"{labels[0]} was refused by its provider and {', '.join(missing)} did not answer in full: "
                               f"{refused[0]}") from refused[0]
    print(f"DROPPED {labels[0]} from this run: {refused[0]}. Weights: "
          + ", ".join(f"{m['label']} {m['weight']:.4f}" for m in new["members"]), flush=True)
    return new


def verify(provenance):
    """Raise ValueError unless a recorded drop is what drop() would have written
    from the original panel. A panel with no drop passes."""
    dropped = (provenance or {}).get("dropped")
    if dropped is None:
        return
    try:
        original = {k: v for k, v in provenance.items() if k != "dropped"}
        original["members"] = provenance["members"] + [{"label": dropped["label"], "eci": dropped["eci"], "model": dropped["model"],
                                                        "lab": dropped["lab"], "epoch_name": dropped["name"]}]
        again = drop(original, dropped["label"], refusals=dropped["refusals"], category=dropped["category"])
        ok = again["dropped"] == dropped and again["members"] == provenance["members"]
    except (KeyError, TypeError, AttributeError, panel.PanelError) as exc:
        raise ValueError(f"invalid record of a dropped panel member: {exc}") from exc
    if not ok:
        raise ValueError(f"the recorded weights do not follow from dropping {dropped['label']}")


def is_dropped(provenance, label):
    """Was `label` dropped from the run this panel provenance belongs to? Its
    saved answers stay in the raw record and enter nothing else."""
    dropped = provenance.get("dropped") if isinstance(provenance, dict) else None
    return bool(dropped) and dropped.get("label") == label


def remaining(provenance, members):
    """`members` (or rows: anything with a `label`) less the dropped lab's."""
    return [m for m in members if not is_dropped(provenance, m.get("label"))]


def notice(provenance):
    """The page's one-line warning about a dropped member, or None."""
    dropped = (provenance or {}).get("dropped")
    if not dropped:
        return None
    n = len(provenance["members"])
    lab = dropped.get("lab")
    whose = f"{lab}'s" if lab else "its provider's"
    return (f"{dropped['name']} is missing from this update because {whose} safety filter stopped it. "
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
