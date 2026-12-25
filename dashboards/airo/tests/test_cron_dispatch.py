"""code/cron_run.sh runs what is due, group by group, and publishes only when
every group that publishes completed (redlines/experiments.py `due`).

The script runs from a copy under a temp root, with a stub interpreter that
records each call and answers `-m redlines.experiments due` from a file, and
a stub publish_dashboard.sh. No model, network or served file is touched."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

STUB_PY = r'''#!/usr/bin/env bash
echo "$*" >> "$CALLS"
if [ -n "${ECI_DIRS:-}" ]; then
    echo "$* => ${FORECASTER_ECI_DIR:-<unset>}" >> "$ECI_DIRS"
fi
if [ "$1 $2" = "-m redlines.experiments" ]; then
    cat "$DUE_FILE"
    exit "${DUE_RC:-0}"
fi
if [ "$1 $2" = "-m fri_forecaster.panel_refresh" ]; then
    if [ -n "${UNRUNNABLE:-}" ]; then
        echo "FATAL: the ensemble cannot be seated, and no other model stands in: $UNRUNNABLE"
        exit 1
    fi
    echo "panel: A, B"
    exit 0
fi
if [ "$1" = "-c" ]; then
    echo "A, B"
    exit 0
fi
if [ "$1" = "code/prepare_recent_news.py" ]; then
    if [[ "$*" == *"--condition recent-shadow-noairo"* ]]; then
        [ "${NEWS_FAIL:-0}" = 0 ] || exit 1
        echo "/private/snapshot.json"
    fi
fi
if [ "$1" = "code/run_unified.py" ]; then
    [ -z "${ASIDE_FAILS:-}" ] || echo "23 ok, 0 failed; 1 call(s) outside the pooled conditions failed (not in the published number)"
    [ -z "${SWAPPED:-}" ] || echo "  SEATED Model B for Model A (its provider refused it): Model B (w=0.400), Model C (w=0.600)"
    for e in ${FAIL:-}; do [ "$3" = "$e" ] && exit 1; done
fi
exit 0
'''


class TestCronDispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root, self.home = t / "repo", t / "home"
        (self.root / "code").mkdir(parents=True)
        for f in ("cron_run.sh", "refresh_panel.sh", "notify.sh"):
            shutil.copy(ROOT / "code" / f, self.root / "code" / f)
        publish = self.root / "code" / "publish_dashboard.sh"
        publish.write_text('#!/usr/bin/env bash\necho publish >> "$CALLS"\n')
        publish.chmod(0o755)
        py = t / "py"
        py.write_text(STUB_PY)
        py.chmod(0o755)
        (self.home / ".config" / "fri-forecaster").mkdir(parents=True)
        (self.home / ".config" / "fri-forecaster" / "env").write_text("TAVILY_API_KEY=x\n")
        self.calls, self.due, self.eci_dirs = t / "calls", t / "due", t / "eci_dirs"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "REDLINES_PY": str(py),
                    "CALLS": str(self.calls), "DUE_FILE": str(self.due), "ECI_DIRS": str(self.eci_dirs)}

    def tearDown(self):
        self.tmp.cleanup()

    def run_cron(self, due, *args, **env):
        self.due.write_text(due)
        r = subprocess.run(["bash", str(self.root / "code" / "cron_run.sh"), *args],
                           env={**self.env, **env}, capture_output=True, text=True)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        logs = sorted((self.home / "logs").glob("forecast-*.log")) if (self.home / "logs").exists() else []
        return r.returncode, calls, logs[-1].read_text() if logs else None

    def runs(self, calls):
        return [c.split()[2] for c in calls if c.startswith("code/run_unified.py")]

    def alerts(self, calls):
        """(severity, title) of each alert sent, in order."""
        sent = []
        titles = ("run FAILED", "publish FAILED", "condition failed", "ECI fetch failed", "news fetch failed", "ensemble changed",
                  "model substituted")
        for c in calls:
            if c.startswith("-m fri_forecaster.alert send"):
                rest = c.split("--title ")[1]
                sent.append((c.split("--severity ")[1].split()[0], next(t for t in titles if rest.startswith(t))))
        return sent

    def test_nothing_due_is_a_quiet_day(self):
        rc, calls, log = self.run_cron("")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["-m redlines.experiments due"])
        self.assertIsNone(log)                                   # not even a log file

    def test_a_due_group_runs_its_conditions_and_publishes(self):
        rc, calls, log = self.run_cron("airo publish none independent ai-banned\n")
        self.assertEqual(rc, 0, log)
        self.assertIn("code/prepare_recent_news.py --experiment airo --condition none "
                      "--condition independent --condition ai-banned", calls)
        self.assertIn("code/run_unified.py --experiment airo --condition none --condition independent "
                      "--condition ai-banned --workers 10", calls)
        self.assertEqual(calls[-1], "publish")
        self.assertIn("-m fri_forecaster.panel_refresh", calls)
        self.assertIn("code/check_eci_snapshot.py --rebuild", calls)   # the ECI preparation still runs
        self.assertEqual(self.alerts(calls), [])                       # a good day says nothing

    def test_skips_duplicate_panel_refresh_when_scheduler_already_ran_it(self):
        rc, calls, log = self.run_cron("airo publish none\n", FRI_PANEL_REFRESHED="1")
        self.assertEqual(rc, 0, log)
        self.assertNotIn("-m fri_forecaster.panel_refresh", calls)
        self.assertIn("code/check_eci_snapshot.py --rebuild", calls)
        self.assertEqual(calls[-1], "publish")

    def test_standalone_cron_defaults_forecaster_eci_dir_to_repo_data(self):
        rc, calls, log = self.run_cron("airo publish none\n")
        self.assertEqual(rc, 0, log)
        eci_lines = self.eci_dirs.read_text().splitlines()
        expected = str(self.root / "data")
        self.assertIn(f"-m fri_forecaster.panel_refresh => {expected}", eci_lines)
        self.assertIn(f"code/check_eci_snapshot.py --rebuild => {expected}", eci_lines)

    def test_cron_preserves_explicit_forecaster_eci_dir(self):
        shared = str(self.root / "shared-eci")
        rc, calls, log = self.run_cron("airo publish none\n", FORECASTER_ECI_DIR=shared)
        self.assertEqual(rc, 0, log)
        eci_lines = self.eci_dirs.read_text().splitlines()
        self.assertIn(f"-m fri_forecaster.panel_refresh => {shared}", eci_lines)
        self.assertIn(f"code/check_eci_snapshot.py --rebuild => {shared}", eci_lines)

    def test_refresh_panel_cutover_shim_delegates_to_shared_cli(self):
        r = subprocess.run(
            ["bash", str(self.root / "code" / "refresh_panel.sh")],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls, ["-m fri_forecaster.panel_refresh", "code/check_eci_snapshot.py --rebuild"])
        eci_lines = self.eci_dirs.read_text().splitlines()
        expected = str(self.root / "data")
        self.assertEqual(eci_lines, [
            f"-m fri_forecaster.panel_refresh => {expected}",
            f"code/check_eci_snapshot.py --rebuild => {expected}",
        ])

    def test_cron_passes_clean_argv_to_prepare_recent_news_and_run_unified(self):
        """Regression guard: cron_run.sh passes clean argv without legacy mode flags."""
        rc, calls, log = self.run_cron("airo publish none independent recent critical two-step\n")
        self.assertEqual(rc, 0, log)
        prep_calls = [c for c in calls if c.startswith("code/prepare_recent_news.py")]
        run_calls = [c for c in calls if c.startswith("code/run_unified.py")]
        self.assertEqual(len(prep_calls), 1)
        self.assertEqual(len(run_calls), 1)
        self.assertNotIn("--inline", run_calls[0])
        self.assertNotIn("--workspace", prep_calls[0])
        self.assertNotIn("--workspace", run_calls[0])
        # Exercise the real prepare_recent_news.py argparse with the exact argv cron_run.sh passed.
        prep_argv = shlex.split(prep_calls[0])[1:]
        real_prep = subprocess.run(
            [sys.executable, str(ROOT / "code" / "prepare_recent_news.py"), *prep_argv],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertEqual(real_prep.returncode, 0, real_prep.stderr)
        self.assertEqual(real_prep.stdout.strip(), "")

    def test_named_experiments_go_to_due(self):
        rc, calls, _ = self.run_cron("axes publish none\n", "axes")
        self.assertEqual(calls[0], "-m redlines.experiments due axes")
        self.assertEqual(self.runs(calls), ["axes"])

    def test_a_failed_published_group_withholds_publication(self):
        rc, calls, log = self.run_cron("airo publish none\nside aside a\n", FAIL="airo")
        self.assertEqual(rc, 1)
        self.assertEqual(self.runs(calls), ["airo", "side"])       # the rest still run
        self.assertNotIn("publish", calls)
        self.assertIn("FATAL: airo did not complete", log)
        self.assertEqual(self.alerts(calls), [("page", "run FAILED")])

    def test_a_top_model_that_cannot_be_run_fails_the_run_and_nothing_stands_in(self):
        rc, calls, log = self.run_cron("airo publish none\n", UNRUNNABLE="the index ranks X above the cut; cannot run them")
        self.assertEqual(rc, 1)
        self.assertEqual(self.runs(calls), [])
        self.assertNotIn("publish", calls)
        self.assertIn("FATAL: the ensemble cannot be seated", log)
        self.assertEqual(self.alerts(calls), [("page", "run FAILED")])

    def test_a_failed_call_outside_the_published_number_is_a_notice(self):
        rc, calls, log = self.run_cron("airo publish none ai-banned\n", ASIDE_FAILS="1")
        self.assertEqual(rc, 0, log)
        self.assertEqual(calls[-1], "publish")
        self.assertEqual(self.alerts(calls), [("notice", "condition failed")])

    def test_a_seat_that_changed_hands_publishes_with_a_notice(self):
        rc, calls, log = self.run_cron("airo publish none\n", SWAPPED="1")
        self.assertEqual(rc, 0, log)
        self.assertEqual(calls[-1], "publish")
        self.assertEqual(self.alerts(calls), [("notice", "model substituted")])
        self.assertTrue(any("Model B for Model A" in c for c in calls))

    def test_a_failed_unpublished_group_does_not(self):
        rc, calls, log = self.run_cron("airo publish none\nside aside a\n", FAIL="side")
        self.assertEqual(rc, 0, log)
        self.assertEqual(calls[-1], "publish")
        self.assertEqual(self.alerts(calls), [("notice", "condition failed")])

    def test_friday_shadow_gets_snapshot_and_failure_does_not_hold_up_publication(self):
        due = "airo publish recent\nairo aside recent-shadow-noairo\n"
        rc, calls, log = self.run_cron(due)
        self.assertEqual(rc, 0, log)
        self.assertIn("code/run_unified.py --experiment airo --condition recent --workers 10", calls)
        self.assertIn("code/run_unified.py --experiment airo --condition recent-shadow-noairo "
                      "--news-snapshot /private/snapshot.json --workers 10", calls)
        self.assertEqual(calls[-1], "publish")

    def test_failed_news_preparation_skips_only_shadow(self):
        rc, calls, log = self.run_cron("airo publish recent\nairo aside recent-shadow-noairo\n", NEWS_FAIL="1")
        self.assertEqual(rc, 0, log)
        runs = [c for c in calls if c.startswith("code/run_unified.py")]
        self.assertEqual(runs, ["code/run_unified.py --experiment airo --condition recent --workers 10"])
        self.assertIn("no fallback", log)
        self.assertEqual(calls[-1], "publish")
        self.assertEqual(self.alerts(calls), [("notice", "news fetch failed")])

    def test_only_unpublished_groups_publish_nothing(self):
        rc, calls, log = self.run_cron("side aside a b\n")
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.runs(calls), ["side"])
        self.assertNotIn("publish", calls)

    def test_unreadable_experiments_fail_loudly(self):
        rc, calls, log = self.run_cron("airo.toml: unknown setting(s) ['harnes']\n", DUE_RC="1")
        self.assertEqual(rc, 1)
        self.assertEqual(self.runs(calls), [])
        self.assertIn("FATAL: experiments/ could not be read: airo.toml: unknown setting", log)


if __name__ == "__main__":
    unittest.main()
