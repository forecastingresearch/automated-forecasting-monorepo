#!/usr/bin/env bash
# Temporary cutover shim: delegates directly to the shared Rule B panel refresh
# CLI (`fri_forecaster.panel_refresh`) plus AIRO's scenario rebuild, with zero
# duplicated Rule B, autoreg, or alert logic. Kept so older RSI/EEAI releases
# and any external ForecastBench `round.env` hook calling `code/refresh_panel.sh`
# cannot break during cutover. New callers should run
# `python -m fri_forecaster.panel_refresh` directly.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -z "${REDLINES_PY:-}" ] && [ -x "$REPO/../../.venv/bin/python" ]; then
    REDLINES_PY="$REPO/../../.venv/bin/python"
fi
PY="${REDLINES_PY:-$HOME/Projects/xrisk-canaries/.venv/bin/python}"
export FORECASTER_ECI_DIR="${FORECASTER_ECI_DIR:-$REPO/data}"
cd "$REPO"

"$PY" -m fri_forecaster.panel_refresh "$@"
"$PY" code/check_eci_snapshot.py --rebuild
