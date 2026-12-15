#!/usr/bin/env bash
# THE PANEL, REFRESHED (2026-10-21): fetch Epoch's index, give a registry row
# to any model it now ranks into the panel without one, rebuild the capability
# scenarios from the new snapshot, and page what changed. Every job on the box
# that reads the panel runs this first -- code/cron_run.sh before each AIRO run,
# and the ForecastBench rounds (round.env's panel_members hook, see
# submissions/forecastbench/examples/round.env.example) -- so the panel is never
# older than the job reading it, and whichever job fetches a change first is
# the one that pages it. Until 2026-10-21 this was inline in cron_run.sh, and a
# round that fetched on its own left the next AIRO run nothing to page.
#
# A failed refresh stops the job before any model calls.
set -euo pipefail

if [ -n "${AIRO_PANEL_LOCK:-}" ]; then
    mkdir -p "$(dirname "$AIRO_PANEL_LOCK")"
    exec {panel_lock}>"$AIRO_PANEL_LOCK"
    flock "$panel_lock"
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -z "${REDLINES_PY:-}" ] && [ -x "$REPO/../../.venv/bin/python" ]; then
    REDLINES_PY="$REPO/../../.venv/bin/python"
fi
PY="${REDLINES_PY:-$HOME/Projects/xrisk-canaries/.venv/bin/python}"
. "$REPO/code/notify.sh"
cd "$REPO"

panel_labels() {
    "$PY" -c 'from redlines import registry
try:
    members, _ = registry.live_panel(warn=False)
    print(", ".join(m["label"] for m, _, _ in members))
except Exception:
    print(", ".join(m["label"] for m, _ in registry.panel()))'
}
panel_summary() {
    "$PY" -c 'from redlines import registry
from fri_forecaster import panel as fpanel
try:
    members, _ = registry.live_panel(warn=False)
    items = [(m["label"], w) for m, _, w in members]
except Exception:
    chosen = registry.panel()
    ws = fpanel.eci_weights([r["eci"] for _, r in chosen], half_life=registry.ECI_WEIGHT_HALF_LIFE)
    items = [(m["label"], w) for (m, _), w in zip(chosen, ws)]
print(", ".join(f"{label} ({w * 100:.1f}%)" for label, w in items))'
}
PREV_PANEL="$(panel_labels 2>/dev/null || true)"
PREV_PANEL_SUMMARY="$(panel_summary 2>/dev/null || true)"
if ! "$PY" -m redlines.eci --fetch; then
    notify "ECI fetch failed" "The forecast job has stopped. Check https://epoch.ai/data/eci_scores.csv"
    exit 1
fi
# NEW MODELS (2026-10-07): give a row to each model the index now ranks into
# the panel without one (redlines.autoreg), before the panel is read. A model
# that still has no row afterwards fails the run below: nothing stands in.
if ! ADDED="$("$PY" -m redlines.autoreg)"; then
    echo "WARN: redlines.autoreg failed"
    ADDED=""
fi
[ -z "$ADDED" ] || echo "$ADDED"
"$PY" code/check_eci_snapshot.py --rebuild
PANEL="$(panel_labels)"
PANEL_SUMMARY="$(panel_summary 2>/dev/null || true)"
# A top model that cannot be run, though its lab's key is held (stdout); one
# whose lab's key is not held is left out of the ensemble (a NOTE, stderr) and
# pages a soft missing-key alert under Rule B.
UNRUNNABLE="$("$PY" -c 'import sys
from redlines import eci, registry
from fri_forecaster import panel as fpanel
problems, omitted = registry.unseated()
print("\n".join(problems))
for o in omitted:
    print("NOTE:", o, file=sys.stderr)
if omitted:
    _, path = eci.latest()
    check = fpanel.validate_ensemble_keys(eci.ranked(path), registry._panel_rows(), registry.PANEL_K, path.name, rule=registry.PANEL_RULE)
    if check["missing_keys"]:
        fpanel.notify_missing_keys("airo", check["missing_keys"], path.name)')"
echo "panel: $PANEL"
if [ -n "$PREV_PANEL" ] && [ "$PANEL" != "$PREV_PANEL" ]; then
    notify "ensemble changed" "Was: ${PREV_PANEL_SUMMARY:-$PREV_PANEL}
Now: ${PANEL_SUMMARY:-$PANEL}"
fi
# NO FALLBACK (2026-11-13): the run asks the index's top models or it does not
# run. The caller fails its run on this exit and pages that.
if [ -n "$UNRUNNABLE" ]; then
    echo "FATAL: the ensemble cannot be seated, and no other model stands in: $UNRUNNABLE"
    exit 1
fi
