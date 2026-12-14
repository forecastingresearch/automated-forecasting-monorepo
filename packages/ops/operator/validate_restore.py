"""Offline custodian check for a separately authorized, sealed restore candidate."""
import contextlib
import os
import sqlite3
import sys

from operator319 import require, tree_digest


def validate():
    before = tree_digest()
    with contextlib.closing(sqlite3.connect(
            'file:queue.db?mode=ro&immutable=1', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA temp_store=MEMORY')
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table'")}
        require({'jobs', 'job_models', 'usage_ledger', 'job_approvals', 'approval_csrf'} <= tables)
        require(db.execute('PRAGMA integrity_check(1)').fetchone() == ('ok',))
        require(db.execute('PRAGMA foreign_key_check').fetchone() is None)
        # A restore must never silently schedule or resume work.
        for query in (
            "SELECT 1 FROM jobs NOT INDEXED WHERE status IS NULL OR status NOT IN "
            "('succeeded','partial','failed','canceled','expired') LIMIT 1",
            "SELECT 1 FROM job_models NOT INDEXED WHERE status IS NULL OR status NOT IN "
            "('succeeded','failed','canceled') LIMIT 1",
        ):
            require(db.execute(query).fetchone() is None)
    require(tree_digest() == before)
    return before


if __name__ == '__main__':
    try:
        require(os.getuid() != 0 and sys.argv[1:] == ['--offline-staged-copy'])
        print(validate())
    except Exception:
        sys.exit(1)
