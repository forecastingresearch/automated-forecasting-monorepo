"""fri_forecaster.panel_refresh -- shared Rule B ECI snapshot refresh and change notice.

Used symmetrically by AIRO, RSI, EEAI, and ForecastBench so every job reads
and refreshes the same Rule B panel through one mechanism:

  1. Acquire the shared panel lock (`$FORECASTER_PANEL_LOCK` / `$AIRO_PANEL_LOCK`).
  2. Record the current panel roster and H=5 ECI weights before fetching.
  3. Fetch today's Epoch ECI snapshot (`fri_forecaster.eci.fetch`); stop and
     send a notice on failure.
  4. Auto-register and probe any newly ranked un-registered model
     (`fri_forecaster.autoreg.resolve`).
  5. Verify the panel can be seated (`fri_forecaster.panel.unseated`); alert on
     any missing direct lab keys and fail hard if a keyed top-k model cannot run.
  6. If the ensemble membership changed (a model entered or left the panel,
     ignoring rank-only or weight-only changes among the same models), emit ONE
     shared `ensemble changed` notice under deployment `panel` with `Was:` /
     `Now:` weighted summaries. Whichever job fetches the change first emits
     it; subsequent jobs see the updated snapshot and emit nothing.

    python3 -m fri_forecaster.panel_refresh [--dir DIR] [--lock PATH] [--deployment panel]
"""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import sys

from . import alert, autoreg, eci, keys, panel

DEFAULT_DEPLOYMENT = "panel"


@contextmanager
def _panel_lock(lock_path=None):
    raw = lock_path or os.environ.get("FORECASTER_PANEL_LOCK") or os.environ.get("AIRO_PANEL_LOCK")
    if not raw:
        yield
        return
    path = Path(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _snapshot_panel(k, snapshot_dir, auto_path, *, rule, half_life, held=None, env=None):
    """Return `(labels, summary)` for the newest snapshot in `snapshot_dir`, or `(None, None)`."""
    try:
        members, _ = panel.panel(
            k,
            snapshot_dir=snapshot_dir,
            auto=auto_path,
            warn=False,
            require_today=False,
            rule=rule,
            half_life=half_life,
            require_keys=True,
            held=held,
            env=env,
        )
    except FileNotFoundError:
        return None, None
    except panel.PanelError:
        try:
            members, _ = panel.panel(
                k,
                snapshot_dir=snapshot_dir,
                auto=auto_path,
                warn=False,
                require_today=False,
                rule=rule,
                half_life=half_life,
                require_keys=False,
                held=held,
                env=env,
            )
        except (FileNotFoundError, panel.PanelError):
            return None, None
    labels = [m["label"] for m in members]
    summary = ", ".join(f"{m['label']} ({m['weight'] * 100:.1f}%)" for m in members)
    return labels, summary


def refresh(*, snapshot_dir=None, lock_path=None, k=panel.PANEL_K, rule=panel.DEFAULT_RULE,
            half_life=panel.ECI_WEIGHT_HALF_LIFE, alert_deployment=DEFAULT_DEPLOYMENT,
            auto_path=None, fetch_fn=None, autoreg_fn=None, notify_fn=None,
            held=None, env=None):
    """Refresh the shared ECI snapshot, auto-register new models, and emit a change notice.

    Returns 0 when the panel is seated and ready, or 1 when fetching failed or
    a keyed top-k model cannot be run.
    """
    if env is None and held is None:
        keys.load_keys()

    send_alert = notify_fn or alert.send

    with _panel_lock(lock_path):
        prev_labels, prev_summary = _snapshot_panel(
            k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=held, env=env,
        )

        try:
            if fetch_fn is not None:
                fetch_fn(snapshot_dir=snapshot_dir)
            else:
                eci.fetch(snapshot_dir=snapshot_dir)
        except Exception as exc:
            print(f"ECI fetch failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            send_alert(
                alert_deployment,
                "ECI fetch failed",
                "The forecast job has stopped. Check https://epoch.ai/data/eci_scores.csv",
                severity="notice",
            )
            return 1

        try:
            if autoreg_fn is not None:
                added, skipped = autoreg_fn(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
            else:
                added, skipped = autoreg.resolve(k=k, snapshot_dir=snapshot_dir, path=auto_path, rule=rule)
        except Exception as exc:
            print(f"WARN: fri_forecaster.autoreg failed ({type(exc).__name__}: {exc})", file=sys.stderr)
            added, skipped = [], []

        for m in added:
            route = m.get("model") or m.get("litellm_id")
            print(f"added {m['epoch_name']} as {route} (family {m.get('family')}, color {m.get('color')})")
        for name, why in skipped:
            print(f"skipped {name}: {why}", file=sys.stderr)

        _, path = eci.latest(snapshot_dir)
        ranked = eci.ranked(path, snapshot_dir)
        table = panel.models(auto_path, snapshot_dir)
        effective_held = held
        if effective_held is None and env is not None:
            effective_held = lambda provider: bool(env.get(keys.KEY_FOR.get(provider, "")))
        problems, omitted = panel.unseated(ranked, table, k, path.name, held=effective_held, rule=rule)
        for note in omitted:
            print(f"NOTE: {note}", file=sys.stderr)
        if omitted:
            check = panel.validate_ensemble_keys(
                ranked, table, k, path.name, rule=rule, half_life=half_life, held=held, env=env,
            )
            if check["missing_keys"]:
                body = panel.format_missing_keys(check["missing_keys"], path.name)
                send_alert(alert_deployment, "missing API key for ensemble", body, severity="page")

        if problems:
            print("FATAL: the ensemble cannot be seated, and no other model stands in: "
                  + "\n".join(problems))
            return 1

        curr_labels, curr_summary = _snapshot_panel(
            k, snapshot_dir, auto_path, rule=rule, half_life=half_life, held=held, env=env,
        )
        panel_text = ", ".join(curr_labels or ())
        print(f"panel: {panel_text}")

        if prev_labels and curr_labels and set(curr_labels) != set(prev_labels):
            was_text = prev_summary or ", ".join(prev_labels)
            now_text = curr_summary or panel_text
            send_alert(
                alert_deployment,
                "ensemble changed",
                f"Was: {was_text}\nNow: {now_text}",
                severity="notice",
            )

        return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="python -m fri_forecaster.panel_refresh",
        description="Refresh the shared Epoch ECI snapshot, auto-register new Rule B models, and emit change notices.",
    )
    ap.add_argument("--dir", dest="snapshot_dir", help="ECI snapshot directory (default: $FORECASTER_ECI_DIR)")
    ap.add_argument("--lock", dest="lock_path", help="Panel lock path (default: $FORECASTER_PANEL_LOCK)")
    ap.add_argument("--deployment", default=DEFAULT_DEPLOYMENT,
                    help=f"Alert deployment tag (default: {DEFAULT_DEPLOYMENT!r})")
    ap.add_argument("--rule", choices=(panel.RULE_LAB, panel.RULE_FAMILY), default=panel.DEFAULT_RULE,
                    help="Panel selection rule (default: one_per_lab / Rule B)")
    ap.add_argument("--half-life", type=float, default=panel.ECI_WEIGHT_HALF_LIFE,
                    help="ECI-gap weight half-life H (default: 5.0)")
    ap.add_argument("k", nargs="?", type=int, default=panel.PANEL_K, help="Panel size (default: 4)")
    args = ap.parse_args(argv)
    return refresh(
        snapshot_dir=args.snapshot_dir,
        lock_path=args.lock_path,
        k=args.k,
        rule=args.rule,
        half_life=args.half_life,
        alert_deployment=args.deployment,
    )


if __name__ == "__main__":
    sys.exit(main())
