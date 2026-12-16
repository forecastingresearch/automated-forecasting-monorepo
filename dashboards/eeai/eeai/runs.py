"""Where runs are stored, how they are read, and when one is complete.

A run is one question set asked of the panel once. Each run has a folder,
named for the time it started and its instrument:

    results/runs/2026-12-14T0905Z-composed/
      answers.jsonl      one row per LLM and question
      simulation.json    composed runs only: what the page draws (instruments/composed/simulate.py)
      answers.replaced.jsonl   composed runs only: the rows of an LLM that run --resume asked again

Runs made before December 2026 are single files, results/runs/<run id>.jsonl.
They are read the same way. The rows say which instrument a run belongs to, so
the folder name is never parsed for it.
"""
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import config
from fri_forecaster import panel as forecaster_panel

ANSWERS = "answers.jsonl"
REPLACED = "answers.replaced.jsonl"
SIMULATION = "simulation.json"
STAMP = "%Y-%m-%dT%H%MZ"


def answers_path(root, run_id):
    """The run's file of answers: in its folder, or the single file of an older run."""
    root = Path(root)
    old = root / f"{run_id}.jsonl"
    return old if old.is_file() else root / run_id / ANSWERS


def simulation_path(root, run_id):
    return Path(root) / run_id / SIMULATION


def fingerprint(path):
    """The SHA-256 of a file of answers. It changes whenever the file changes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def find(root=None):
    """[(run id, its file of answers)], oldest first."""
    root = Path(root or config.RUNS)
    ids = {p.stem for p in root.glob("*.jsonl")} | {p.parent.name for p in root.glob(f"*/{ANSWERS}")}
    return [(run_id, answers_path(root, run_id)) for run_id in sorted(ids)]


def read(path):
    """A run's rows. split("\\n"), not splitlines(): fetched pages carry U+2028 and the like inside strings."""
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").split("\n") if line.strip()]


def load(root=None, labels=None):
    """[(run id, rows)], oldest first. labels: keep only the rows of these instrument versions (a name or a list)."""
    labels = [labels] if isinstance(labels, str) else labels
    out = []
    for run_id, path in find(root):
        rows = [r for r in read(path) if labels is None or r.get("instrument") in labels]
        if rows:
            out.append((run_id, rows))
    return out


def start(root, instrument, today, synthetic=False):
    """A new run's id and its file of answers. A made-up run takes its id from its date."""
    stamp = f"{today.isoformat()}T0000Z" if synthetic else datetime.now(timezone.utc).strftime(STAMP)
    run_id = f"{stamp}-{instrument}"
    path = answers_path(root, run_id)
    if path.exists():
        sys.exit(f"{path} already exists: pass --resume {run_id} to add the models it lacks")
    return run_id, path


def reopen(root, run_id, labels):
    """An earlier run's file of answers and its rows, for --resume. labels: the instrument versions that can resume it."""
    path = answers_path(root, run_id)
    if not path.is_file():
        sys.exit(f"--resume {run_id}: no {path}")
    rows = read(path)
    if rows and rows[0].get("instrument") not in labels:
        sys.exit(f"--resume {run_id}: it was asked {rows[0].get('instrument')}, not {labels[0]}. Pass the matching --instrument")
    return path, rows


def append(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def replace(path, key, rows):
    """Put `rows` in place of one LLM's rows (`key`), when run --resume asked it again.
    The old rows move to answers.replaced.jsonl in the run's folder, so nothing is lost."""
    path = Path(path)
    if path.name != ANSWERS:
        sys.exit(f"{path}: only a run in its own folder can have answers replaced")
    old = read(path)
    append(path.with_name(REPLACED), [r for r in old if r["key"] == key])
    tmp = path.with_name(ANSWERS + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in old if r["key"] != key), encoding="utf-8")
    append(tmp, rows)
    tmp.replace(path)


# ── complete runs ────────────────────────────────────────────────────────────

def is_eci_weighted(panel_meta):
    if not isinstance(panel_meta, dict):
        return False
    return (panel_meta.get("rule") == forecaster_panel.RULE_LAB
            or panel_meta.get("set") == forecaster_panel.PANEL_SET_RULE_B
            or bool(panel_meta.get("weighting")))


def _panel_size_complete(panel_meta):
    """True when the panel has all k members, or (for Rule B) all keyed labs
    from the ideal top-k roster with unkeyed seats explicitly recorded."""
    members = panel_meta.get("members") or []
    k = panel_meta.get("k")
    if not members:
        return False
    if len(members) == k:
        return True
    if is_eci_weighted(panel_meta):
        missing = panel_meta.get("missing_keys") or []
        return bool(missing) and len(members) + len(missing) == k
    return False


def asked(rows):
    """The ids of the questions a run asked. The call records its question set; older runs and the
    composed instrument do not, and there every LLM's rows name every question."""
    call = next((r["call"] for r in rows if r.get("call")), {})
    recorded = call.get("original_question_set") or call.get("question_set")
    return {q["id"] for q in recorded["questions"]} if recorded else {r["question_id"] for r in rows}


def check_publishable(run_id, rows):
    """Raise ValueError unless the run is real and every LLM on its panel answered every question it asked."""
    if any(r.get("synthetic") for r in rows):
        raise ValueError(f"EEAI publication requires a complete real panel for {run_id}: its answers are synthetic")
    panel = rows[0].get("panel") or {}
    if panel.get("off_panel"):
        raise ValueError(f"EEAI publication requires a complete real panel for {run_id}: it is a test of one model "
                         "outside the panel")
    expected = {(m["label"], q) for m in panel.get("members") or [] for q in asked(rows)}
    actual = {(r["label"], r["question_id"]) for r in rows}
    if (actual != expected or len(rows) != len(expected) or not _panel_size_complete(panel)
            or any(r["run_id"] != run_id for r in rows)):
        raise ValueError(f"EEAI publication requires a complete real panel for {run_id}")
