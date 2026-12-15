"""redlines.autoreg -- AIRO binding of `fri_forecaster.autoreg`.

The implementation lives in `fri_forecaster.autoreg` (shared across AIRO, RSI,
EEAI, ForecastBench, and `dashboard-probe`). This module keeps AIRO's defaults
(`data/auto_models.json` when `$FORECASTER_ECI_DIR` is unset, and AIRO's
hand-typed model colors when assigning CVD-safe spare colors) so existing AIRO
callers and tests keep working unchanged.
"""
import json
import os
from pathlib import Path
import sys

from . import eci as _eci  # also ensures packages/forecaster is on sys.path
from .config import REPO_ROOT
from fri_forecaster import autoreg as _shared

_DEFAULT_AUTO_MODELS = REPO_ROOT / "data" / "auto_models.json"
AUTO_MODELS = _DEFAULT_AUTO_MODELS

PROVIDERS = _shared.PROVIDERS
SPARE_COLORS = _shared.SPARE_COLORS
Skipped = _shared.Skipped
REASONS = _shared.REASONS
PROBE_TOOL = _shared.PROBE_TOOL
PROBE_PROMPT = _shared.PROBE_PROMPT
PROBE_TIMEOUT = _shared.PROBE_TIMEOUT

norm = _shared.norm
match_id = _shared.match_id
label_for = _shared.label_for
family_for = _shared.family_for
provider_for = _shared.provider_for
list_models = _shared.list_models
separation = _shared.separation
pick_color = _shared.pick_color
probe = _shared.probe


def default_auto_models():
    """Active auto_models.json path: monkeypatched AUTO_MODELS, else $FORECASTER_AUTO_MODELS / $FORECASTER_ECI_DIR, else data/auto_models.json."""
    if AUTO_MODELS != _DEFAULT_AUTO_MODELS:
        return AUTO_MODELS
    explicit = os.environ.get("FORECASTER_AUTO_MODELS")
    if explicit:
        return Path(explicit)
    eci_dir = _eci._snapshot_dir()
    if eci_dir != _eci._DEFAULT_SNAPSHOT_DIR:
        return Path(eci_dir) / "auto_models.json"
    return AUTO_MODELS


def load(path=None):
    return _shared.load(default_auto_models() if path is None else path)


def save(entries, path=None):
    return _shared.save(entries, default_auto_models() if path is None else path)


def resolve(k=None, snapshot=None, *, dry_run=False, lister=list_models, prober=probe,
            path=None, today=None, rule=None):
    from . import registry
    return _shared.resolve(
        k=k or registry.PANEL_K,
        snapshot=snapshot,
        snapshot_dir=_eci._snapshot_dir(),
        dry_run=dry_run,
        lister=lister,
        prober=prober,
        path=default_auto_models() if path is None else path,
        today=today,
        rule=rule or registry.PANEL_RULE,
        base_models=registry.MODELS,
        retired_color=registry.RETIRED_COLOR,
    )


def check(*, dry_run=False, k=None, today=None, fetch=None, held=None, lister=list_models, prober=probe,
          path=None, rule=None):
    from . import registry
    return _shared.check(
        dry_run=dry_run,
        k=k or registry.PANEL_K,
        snapshot_dir=_eci._snapshot_dir(),
        today=today,
        fetch=fetch,
        held=held,
        lister=lister,
        prober=prober,
        path=default_auto_models() if path is None else path,
        rule=rule or registry.PANEL_RULE,
        base_models=registry.MODELS,
    )


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    from .llm import load_keys
    load_keys()
    if "--check" in argv:
        report, skipped, problems = check(dry_run="--dry-run" in argv)
        for name, why in skipped:
            print(f"skipped {name}: {why}", file=sys.stderr)
        for problem in problems:
            print(f"the run would stop: {problem}", file=sys.stderr)
        print(json.dumps({"probe": report}))
        return 0 if report["ok"] else 1
    added, skipped = resolve(dry_run="--dry-run" in argv)
    for m in added:
        print(f"added {m['epoch_name']} as {m['litellm_id']} (family {m['family']}, color "
              f"{m['color']}){'' if '--dry-run' not in argv else '  [dry run: not probed, not written]'}")
    for name, why in skipped:
        print(f"skipped {name}: {why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
