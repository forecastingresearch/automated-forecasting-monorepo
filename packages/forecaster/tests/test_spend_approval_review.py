"""Regression tests from the independent security review of the spend approval guard (PR #168)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fri_forecaster.service import JobStore
from fri_forecaster.service.store import BudgetExceededError

ALICE = "alice@forecastingresearch.org"
PANEL = {"members": [{"key": "m1", "epoch_name": "M1", "lab": "L1", "pi_model": "l1/m1", "eci": 160.0, "weight": 1.0}]}


def _spec(title: str = "Review batch") -> dict:
    return {
        "schema_version": "1",
        "project": "spend-guard",
        "title": title,
        "mode": "questions",
        "questions": [],
        "execution": {"batch_mode": "batched", "max_retries": 2},
    }


def _epoch(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> float:
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()


class SpendApprovalReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "queue.db"
        self.now = [_epoch(2026, 11, 30, 23, 55)]
        self.store = JobStore(self.db, now_fn=lambda: self.now[0])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create(self, est: float, *, status: str = "pending_approval", budget: float = 200.0, title: str = "t") -> dict:
        job, _ = self.store.create_job(
            caller_id=ALICE,
            caller_name="fri-staff",
            spec=_spec(title),
            panel_info=PANEL,
            estimated_cost_usd=est,
            monthly_budget_usd=budget,
            initial_status=status,
        )
        return job

    def test_approval_across_month_boundary_charges_and_checks_the_new_month(self) -> None:
        # Held on Nov 30 at 23:55, approved on Dec 1 at 00:05 (inside the 15-minute window).
        held = self._create(150.0)
        self.assertEqual(held["month_utc"], "2026-11")

        self.now[0] = _epoch(2026, 12, 1, 0, 0)
        self._create(120.0, status="queued", title="december spend")  # $120 of December's $200 already committed

        self.now[0] = _epoch(2026, 12, 1, 0, 5)
        # $120 + $150 > $200 for December: must be refused even though November is empty.
        with self.assertRaises(BudgetExceededError):
            self.store.decide_approval(
                token=held["approval_token"], caller_id=ALICE, decision="approve", monthly_budget_usd=200.0
            )
        self.assertEqual(self.store.get_job(held["job_id"])["status"], "pending_approval")

    def test_approved_job_is_attributed_to_the_approval_month(self) -> None:
        held = self._create(60.0)
        self.now[0] = _epoch(2026, 12, 1, 0, 5)
        outcome, _, job = self.store.decide_approval(
            token=held["approval_token"], caller_id=ALICE, decision="approve", monthly_budget_usd=200.0
        )
        self.assertEqual(outcome, "approved")
        self.assertEqual(job["month_utc"], "2026-12")
        self.assertEqual(self.store.monthly_spend(ALICE, "2026-12"), 60.0)
        self.assertEqual(self.store.monthly_spend(ALICE, "2026-11"), 0.0)

    def test_migration_rechecks_schema_under_write_lock(self) -> None:
        # Simulate a second process that read the legacy DDL before the first process migrated:
        # the stale pre-check says "needs migration", but the in-lock re-check must see it is done
        # and leave live rows (including approval_expires_at) untouched.
        held = self._create(75.0)
        self.assertIsNotNone(held["approval_expires_at"])
        real = JobStore._jobs_ddl_is_current
        seen = []

        def stale_then_real(ddl):
            if not seen:  # first (unlocked) check sees the stale legacy schema
                seen.append(ddl)
                return False
            return real(ddl)

        with mock.patch.object(JobStore, "_jobs_ddl_is_current", staticmethod(stale_then_real)):
            conn = self.store._connect()
            try:
                self.store._migrate_jobs_table_if_needed(conn)
            finally:
                conn.close()
        after = self.store.get_job(held["job_id"])
        self.assertEqual(after["status"], "pending_approval")
        self.assertEqual(after["approval_expires_at"], held["approval_expires_at"])


if __name__ == "__main__":
    unittest.main()
