import os
import sqlite3
import tempfile

from app import create_app
from app.db import get_db
from scripts.init_empty_db import init_empty_tables


def test_init_empty_db_creates_empty_tables():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "empty.db")
        init_empty_tables(db_path)
        assert os.path.exists(db_path)

        con = sqlite3.connect(db_path)
        try:
            tables = {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            for expected in ("employees", "attendance", "offices", "shifts", "audit_log", "password_reset_tokens"):
                assert expected in tables
            assert con.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM attendance").fetchone()[0] == 0
        finally:
            con.close()


def test_no_seed_data_directory():
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    assert not os.path.exists(os.path.join(base_dir, "app", "seed_data"))


def test_admin_from_env_forced_password_change_on_first_login(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        selfie_dir = os.path.join(tmp, "selfies")
        monkeypatch.setenv("ADMIN_CODE", "HR999")
        monkeypatch.setenv("ADMIN_PASSWORD", "TempAdmin#2026!")

        app = create_app(
            {
                "TESTING": True,
                "WTF_CSRF_ENABLED": False,
                "DATABASE": db_path,
                "SELFIE_DIR": selfie_dir,
                "DEMO_DATA": False,
            }
        )

        with app.app_context():
            row = get_db().execute(
                "SELECT emp_code, must_change_pw FROM employees WHERE emp_code='HR999'"
            ).fetchone()
            assert row is not None
            assert row["must_change_pw"] == 1

        client = app.test_client()
        # Hardcoded default passwords must be rejected
        bad = client.post(
            "/login/staff",
            data={"emp_code": "HR999", "password": "damo12345", "login_type": "staff"},
            follow_redirects=False,
        )
        assert bad.status_code == 200
        assert b"Invalid employee code or password" in bad.data

        # Valid env password logs in and redirects to /change-password
        res = client.post(
            "/login/staff",
            data={"emp_code": "HR999", "password": "TempAdmin#2026!", "login_type": "staff"},
            follow_redirects=False,
        )
        assert res.status_code == 302
        assert "/change-password" in res.headers["Location"]

        # Protected HR route must still redirect to /change-password until changed
        hr_res = client.get("/hr/dashboard", follow_redirects=False)
        assert hr_res.status_code == 302
        assert "/change-password" in hr_res.headers["Location"]
