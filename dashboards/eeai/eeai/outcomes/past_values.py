"""The past values of each question's series, such as unemployment in each past year.

The page draws them as the line before the forecasts, and the prompts quote them.
history.csv holds the points the survey charted. refresh() reads newer values
from FRED and writes them, with the survey's points, to a dated file under
EEAI_RESULTS/baselines. The newest dated file is the one in use (current()).
"""
import csv
import fcntl
import io
import os
from datetime import date, datetime, timezone
from tempfile import NamedTemporaryFile

from .. import config
from ..instruments.direct import questions as direct
from . import resolve


def current(as_of=None):
    root = config.RESULTS / "baselines"
    cutoff = str(as_of or datetime.now(timezone.utc).date())
    files = sorted(p for p in root.glob("????-??-??.csv") if p.stem <= cutoff)
    return files[-1] if files else config.HISTORY


def history(path=None):
    """{series: [(date, value)]}, oldest first. path: default the file in use."""
    with open(path or current(), encoding="utf-8", newline="") as f:
        return read_history(f)


def read_history(f):
    out = {}
    for r in csv.DictReader(f):
        out.setdefault(r["series"], []).append((r["date"], float(r["value"])))
    return out


def snapshot():
    """Read the chosen inode once so the page and export share bytes and date."""
    source = current()
    if source == config.HISTORY:
        return {"source": "survey", "as_of": None}, source.read_bytes()
    return {"source": "fred", "as_of": date.fromisoformat(source.stem).isoformat()}, source.read_bytes()


def refresh(as_of=None, reader=resolve.fetch):
    day = as_of or datetime.now(timezone.utc).date()
    root = config.RESULTS / "baselines"
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = history(current(day))
        seed = history(config.HISTORY)
        report = {}
        for q in direct.load()["questions"]:
            rule = q["resolution"]
            if q["resolver"] != "fred":
                continue
            series = q["history"]
            # A series the survey charted continues from its last point; one FRI
            # added (no seed) is read whole, from the question's history_start.
            seeded = seed.get(series)
            first_year = int(seeded[-1][0][:4]) if seeded else q["history_start"]
            first_period = resolve.history_dates(rule["method"], first_year)[0]
            evidence = {key: reader(key, resolve.input_dates(rule, key, [first_period, day.isoformat()]),
                                    day.isoformat(), latest=True)
                        for key in resolve.source_ids(rule)}
            values = dict(prior.get(series, []))
            for year in range(first_year, day.year + 1):
                period = f"{year}-01-01"
                result = resolve.outcome_for(q, resolve.history_dates(rule["method"], year), evidence, day.isoformat())
                if result:
                    values[period] = result["value"]
                elif period in values:
                    raise ValueError(f"{series} lost coverage for {period}")
            prior[series] = sorted(values.items())
            if seeded:
                overlap = seeded[-1][0]
                report[series] = dict(overlap=overlap, survey=dict(seeded)[overlap], refreshed=values[overlap],
                                      through=prior[series][-1][0])
            else:
                report[series] = dict(added=True, start=prior[series][0][0] if prior[series] else None,
                                      through=prior[series][-1][0] if prior[series] else None)
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("series", "date", "value"))
        for series, points in prior.items():
            writer.writerows((series, date, value) for date, value in points)
        target = root / f"{day}.csv"
        with NamedTemporaryFile(dir=root, delete=False) as temporary:
            temporary.write(out.getvalue().encode())
        os.replace(temporary.name, target)
        return report
