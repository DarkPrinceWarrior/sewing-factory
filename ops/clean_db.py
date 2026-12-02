#!/usr/bin/env python3
"""Clean all demo and transactional data from a factory SQLite database for production start."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.db import SCHEMA, connect, migrate, today, transaction

CLEAN_TABLES = (
    "sessions",
    "events",
    "assignments",
    "material_snapshots",
    "hourly_works",
    "lines",
    "movements",
    "balances",
    "documents",
    "payroll_adjustments",
    "overhead",
    "norms",
    "rates",
    "specs",
    "items",
)


def clean_db(db_path: str | Path) -> dict[str, int]:
    """Clean demo/transactional rows while preserving warehouses, users, grants, and account staff."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database file not found: {path}")

    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        with transaction(db):
            migrate(db)
            db.execute("UPDATE documents SET source_doc = NULL WHERE source_doc IS NOT NULL")
            for table in CLEAN_TABLES:
                db.execute(f"DELETE FROM {table}")
            db.execute(
                "DELETE FROM staff WHERE id NOT IN (SELECT staff_id FROM users WHERE staff_id IS NOT NULL)"
            )
            db.execute("UPDATE staff SET travel_eligible = 0, travel_amount = 0, pay_type = 'piece', monthly_salary = 0")
            current_month = today()[:7]
            for key, value in (
                ("seeded", "1"),
                ("open_month", current_month),
                ("company", "Швейная фабрика"),
                ("language", "Русский"),
                ("loader_rate", "28000"),
            ):
                db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))

        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        db.execute("VACUUM")

        table_names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        counts = {
            name: db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            for name in table_names
        }
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean demo data from factory SQLite database.")
    parser.add_argument("db_path", help="Path to the SQLite database file to clean")
    args = parser.parse_args(argv)
    try:
        counts = clean_db(args.db_path)
    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Cleaned database: {args.db_path}")
    for table, count in counts.items():
        print(f"  {table}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
