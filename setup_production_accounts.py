"""Provision or reset initial production HR admin account without hardcoded passwords.

Reads ADMIN_CODE, ADMIN_NAME, ADMIN_PASSWORD from environment variables, or prompts
interactively via getpass. Always sets must_change_pw=1 so the user is forced to
set a new password on first login.
"""
import getpass
import os
import sqlite3
import sys

from werkzeug.security import generate_password_hash

from app.crypto_utils import validate_password_strength
from config import Config


def _get_password(env_var: str, label: str) -> str:
    pw = os.environ.get(env_var, "").strip()
    if not pw:
        pw = getpass.getpass(f"Enter temporary {label} password: ").strip()
    ok, msg = validate_password_strength(pw)
    if not ok:
        raise ValueError(f"Weak {label} password: {msg}")
    return pw


def main() -> int:
    db_path = Config.DATABASE
    if not os.path.exists(db_path):
        print(f"Database not found at {db_path}. Run scripts/init_empty_db.py first.", file=sys.stderr)
        return 1

    admin_code = (os.environ.get("ADMIN_CODE") or "HR001").strip().upper()
    admin_name = (os.environ.get("ADMIN_NAME") or "HR Admin").strip()
    try:
        admin_pw = _get_password("ADMIN_PASSWORD", f"HR Admin ({admin_code})")
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        hr_hash = generate_password_hash(admin_pw)
        existing = con.execute("SELECT id FROM employees WHERE emp_code=?", (admin_code,)).fetchone()
        if existing:
            con.execute(
                "UPDATE employees SET password_hash=?, must_change_pw=1, active=1 WHERE id=?",
                (hr_hash, existing["id"]),
            )
            print(f"Updated {admin_code} (password change required on first login).")
        else:
            con.execute(
                "INSERT INTO employees (emp_code, name, department, designation, role, password_hash, must_change_pw, active) "
                "VALUES (?, ?, 'Human Resources', 'HR', 'hr', ?, 1, 1)",
                (admin_code, admin_name, hr_hash),
            )
            print(f"Created {admin_code} (password change required on first login).")

        con.execute("DELETE FROM login_attempts")
        con.commit()
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
