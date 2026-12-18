"""Initialize a fresh SQLite database with empty tables (no seed data or passwords).

Usage:
    python scripts/init_empty_db.py
    python scripts/init_empty_db.py --db-path path/to/attendance.db
"""
import argparse
import os
import sqlite3
import sys

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app.db import SCHEMA  # noqa: E402
from config import Config  # noqa: E402

EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER REFERENCES employees(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);
CREATE INDEX IF NOT EXISTS idx_pw_reset_emp ON password_reset_tokens(emp_id, used);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, status);
CREATE INDEX IF NOT EXISTS idx_notif_role ON notifications(target_role, status);
"""


def init_empty_tables(db_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
        con.executescript(EXTRA_SCHEMA)
        con.commit()
    finally:
        con.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Create empty database tables for Smart Attendance.")
    parser.add_argument("--db-path", default=Config.DATABASE, help="Target SQLite database path.")
    args = parser.parse_args()
    init_empty_tables(args.db_path)
    print(f"Initialized empty tables at: {args.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
