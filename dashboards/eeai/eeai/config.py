"""Paths. Everything EEAI owns is in this directory: the code, data/ (the
questions and the record), web/ (the page's source), tests/, and two folders
that are not tracked -- results/ (the run files) and site/ (the built page).
EEAI_RESULTS moves the results (a production box keeps them outside the
release); EEAI_ECI_DIR names another directory of Epoch snapshots and automatic
model rows. Outside this directory EEAI uses only the harness
(packages/forecaster), the dashboard kit (packages/dashboard) and AIRO's Epoch snapshots (dashboards/airo/data)."""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
try:
    import dashboard  # noqa: F401
    import fri_forecaster  # noqa: F401
except ImportError:
    # One repository: the harness and the dashboard kit are under packages/, so
    # a bare checkout works without installing them (pip install -e packages/...).
    sys.path[:0] = [str(REPO_ROOT / "packages" / "forecaster"), str(REPO_ROOT / "packages" / "dashboard")]

DATA = HERE / "data"
QUESTIONS = DATA / "questions.json"
HISTORY = DATA / "history.csv"
# The Epoch snapshots (and a box's automatic model rows) the panel is chosen
# from: AIRO's data/ (dashboards/airo), which its scheduled jobs keep current.
ECI_DIR = Path(os.environ.get("EEAI_ECI_DIR") or REPO_ROOT / "dashboards" / "airo" / "data")
RESULTS = Path(os.environ.get("EEAI_RESULTS") or HERE / "results")
RUNS = RESULTS / "runs"
PAGE_DIR = HERE / "web"
# The built site: index.html, the download, and the files the page links to.
SITE = HERE / "site"

# What the models may not search or read: FRI's own pages (the human panel's
# answers to this survey are published there), FRI's Substack, and FRI's code
# on GitHub (this repository holds the economy model and its checks). Regexes
# for fri_forecaster.tools' URL guard, matched anywhere in a URL, so an
# archived copy is blocked too. A snippet on someone else's page can still
# quote them.
BLOCKED_URLS = (r"forecastingresearch\.org", r"forecastingresearch\.substack\.com",
                r"github\.com/forecastingresearch", r"raw\.githubusercontent\.com/forecastingresearch")

EXPERIMENT = "eeai"
CONDITION = "baseline"

# The economy model (eeai/model): its own definition and record, run files and
# simulation summaries, beside the survey's. The page's detailed forecasts are
# built from the summaries.
MODEL_DATA = DATA / "model"
MODEL_COMPONENTS = MODEL_DATA / "components.json"
MODEL_BASELINES = MODEL_DATA / "baselines.csv"
MODEL_SOURCE = MODEL_DATA / "source"
MODEL_RESULTS = RESULTS / "model"
MODEL_RUNS = MODEL_RESULTS / "runs"
MODEL_SIMS = MODEL_RESULTS / "sims"
MODEL_EXPERIMENT = "eeai-model"
# One call per model writes all 21,231 quantile sets to files in a workspace
# (model/workspace_adapter.py), so it gets more turns than the Baseline
# condition's 100. Two Sonnet 5.5 runs (2026-12) took 126 and 151 turns; the
# second reached the old limit of 150 and had to be told to submit.
# The call has no time limit; only each run_python execution has one
# (workspace_adapter.WORKSPACE_PYTHON_TIMEOUT). Nothing else about the
# condition changes.
MODEL_MAX_TURNS = 200
