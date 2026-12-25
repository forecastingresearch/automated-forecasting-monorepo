# dashboards/rsi/rsi_dashboard/substitution.py
"""Who answered for each panel seat of an RSI run.

A seat belongs to a member of the frozen plan. When that member's provider
refused the call, the same lab's next model answered instead: one of the plan's
`panel.refusal_alternates`, fixed before any model was asked, and the receipt's
`substitution` says so. The runner, the weekly summary and the results reader
all ask here, so none of them can credit a forecast to a model that did not
make it.
"""
from fri_forecaster import panel


def alternates(plan, member):
    """The models that may answer for `member`, in order; none in a plan frozen
    before this rule."""
    return ((plan.get("panel") or {}).get("refusal_alternates") or {}).get(member["model"]) or []


def seated(plan, member, record):
    """The model that answered for `member`, from its receipt: `member` itself,
    or the alternate that stood in, whose label names both. Raises ValueError
    for a receipt that no refusal in this plan explains."""
    note = record.get("substitution")
    if note is None:
        if record["model"] != member["model"]:
            raise ValueError(f"receipt for {member['model']} was answered by {record['model']}")
        return member
    allowed = alternates(plan, member)
    models = [m["model"] for m in allowed]
    if record["model"] not in models:
        raise ValueError(f"{record['model']} may not answer for {member['model']}")
    at = models.index(record["model"])
    refused = [member["model"], *models[:at]]
    if ([r.get("model") for r in note.get("refusals") or []] != refused
            or note != panel.substitution(member, allowed[at], note["refusals"])):
        raise ValueError(f"substitution for {member['model']} disagrees with the run plan")
    return {**allowed[at], "label": panel.substitute_label(allowed[at], member)}
