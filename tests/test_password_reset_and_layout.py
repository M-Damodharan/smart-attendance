"""Tests for password reset flows and .rows layout fixes across pages."""
import hashlib
import os
import re
import secrets
import time
import unittest

from app import create_app
from app.db import get_db


class TestPasswordResetAndLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["TESTING"] = "1"
        cls.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})

        with cls.app.app_context():
            db = get_db()
            from werkzeug.security import generate_password_hash
            for code, name, role in (
                ("HR001", "HR Admin", "hr"),
                ("EMP_RST", "Mangalaparameswari Longname", "employee"),
            ):
                row = db.execute("SELECT id FROM employees WHERE emp_code=?", (code,)).fetchone()
                if not row:
                    db.execute(
                        "INSERT INTO employees (emp_code, name, role, password_hash, must_change_pw, active, face_registered) "
                        "VALUES (?, ?, ?, ?, 0, 1, 1)",
                        (code, name, role, generate_password_hash("StrongPass@123")),
                    )
            db.commit()

    def _login(self, client, emp_code, password):
        return client.post(
            "/login",
            data={"emp_code": emp_code, "password": password},
            follow_redirects=False,
        )

    def test_hr_reset_password_and_forced_change_flow(self):
        hr_client = self.app.test_client()
        emp_client = self.app.test_client()

        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id, session_version FROM employees WHERE emp_code='EMP_RST'").fetchone()
            emp_id = emp["id"]
            db.execute("UPDATE employees SET must_change_pw=0, active=1 WHERE emp_code='HR001'")
            db.commit()

        # Login as HR
        r_hr = self._login(hr_client, "HR001", "StrongPass@123")
        if r_hr.status_code != 302:
            # HR001 might already exist with a different password in test DB; set session directly
            with self.app.app_context():
                db = get_db()
                hr_row = db.execute("SELECT id, name, session_version FROM employees WHERE emp_code='HR001' AND active=1").fetchone()
            with hr_client.session_transaction() as sess:
                sess["uid"] = hr_row["id"]
                sess["name"] = hr_row["name"]
                sess["role"] = "hr"
                sess["sv"] = hr_row["session_version"] or 1
                sess["login_at"] = int(time.time())
                sess["last_seen"] = int(time.time())

        # HR resets EMP_RST password
        res_reset = hr_client.post(f"/hr/employees/{emp_id}/reset-password", follow_redirects=True)
        self.assertEqual(res_reset.status_code, 200)
        html = res_reset.get_data(as_text=True)
        m = re.search(r"(?:Temporary )?[Pp]assword for EMP_RST reset to ([^\s<]+)", html)
        self.assertIsNotNone(m, "Expected temporary password flash message")
        temp_pw = m.group(1)

        # Employee logs in with temporary password -> redirected to /change-password
        r_login = self._login(emp_client, "EMP_RST", temp_pw)
        self.assertEqual(r_login.status_code, 302)
        self.assertIn("/change-password", r_login.headers["Location"])

        # Mismatched passwords rejected
        r_mismatch = emp_client.post(
            "/change-password",
            data={"current": temp_pw, "new": "NewStrong#2026", "confirm": "Different#2026"},
            follow_redirects=True,
        )
        self.assertIn("New passwords do not match", r_mismatch.get_data(as_text=True))

        # Valid password change succeeds even when session_version was NULL
        r_ok = emp_client.post(
            "/change-password",
            data={"current": temp_pw, "new": "NewStrong#2026", "confirm": "NewStrong#2026"},
            follow_redirects=False,
        )
        self.assertEqual(r_ok.status_code, 302)

        # Can now log in with new password and go to dashboard
        emp_client2 = self.app.test_client()
        r_new = self._login(emp_client2, "EMP_RST", "NewStrong#2026")
        self.assertEqual(r_new.status_code, 302)
        self.assertNotIn("/change-password", r_new.headers["Location"])

    def test_token_reset_password_validation_and_expiry(self):
        raw_tok = secrets.token_urlsafe(24)
        tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        expired_tok = secrets.token_urlsafe(24)
        expired_hash = hashlib.sha256(expired_tok.encode("utf-8")).hexdigest()

        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id FROM employees WHERE emp_code='EMP_RST'").fetchone()
            db.execute(
                "INSERT INTO password_reset_tokens (emp_id, token_hash, expires_at, used) VALUES (?, ?, ?, 0)",
                (emp["id"], tok_hash, int(time.time()) + 600),
            )
            db.execute(
                "INSERT INTO password_reset_tokens (emp_id, token_hash, expires_at, used) VALUES (?, ?, ?, 0)",
                (emp["id"], expired_hash, int(time.time()) - 10),
            )
            db.commit()

        c = self.app.test_client()
        # Expired token fails
        self.assertEqual(c.get(f"/reset-password/{expired_tok}").status_code, 400)
        # Valid token GET renders form
        r_get = c.get(f"/reset-password/{raw_tok}")
        self.assertEqual(r_get.status_code, 200)
        self.assertIn(b"Set New Password", r_get.data)
        # Weak password rejected
        self.assertEqual(
            c.post(f"/reset-password/{raw_tok}", data={"password": "weak", "confirm": "weak"}).status_code,
            400,
        )
        # Mismatch rejected
        self.assertEqual(
            c.post(f"/reset-password/{raw_tok}", data={"password": "ValidStrong#99", "confirm": "OtherStrong#99"}).status_code,
            400,
        )
        # Valid reset succeeds and consumes token
        r_post = c.post(
            f"/reset-password/{raw_tok}",
            data={"password": "ValidStrong#99", "confirm": "ValidStrong#99"},
        )
        self.assertEqual(r_post.status_code, 302)
        # Reuse fails
        self.assertEqual(
            c.post(f"/reset-password/{raw_tok}", data={"password": "ValidStrong#100", "confirm": "ValidStrong#100"}).status_code,
            400,
        )

    def test_rows_layout_classes_and_css(self):
        c = self.app.test_client()
        css_res = c.get("/static/css/style.css")
        self.assertEqual(css_res.status_code, 200)
        css_text = css_res.get_data(as_text=True)
        self.assertIn(".rows.cols3 li", css_text)
        self.assertIn("min-width: 0", css_text)
        self.assertIn(".rows li.empty", css_text)

        # Verify HR dashboard & settings use .rows.cols3
        with self.app.app_context():
            db = get_db()
            hr_row = db.execute("SELECT id, name FROM employees WHERE role='hr' AND active=1 LIMIT 1").fetchone()
        with c.session_transaction() as sess:
            sess["uid"] = hr_row["id"]
            sess["name"] = hr_row["name"]
            sess["role"] = "hr"
            sess["sv"] = 1
            sess["login_at"] = int(time.time())
            sess["last_seen"] = int(time.time())

        dash_res = c.get("/hr/")
        self.assertEqual(dash_res.status_code, 200)
        self.assertIn(b'class="rows cols3"', dash_res.data)

        settings_res = c.get("/hr/settings")
        self.assertEqual(settings_res.status_code, 200)
        self.assertIn(b'class="rows cols3"', settings_res.data)

    def test_duplicate_face_popup_requires_99_percent_and_hr_unlock(self):
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            hr_row = db.execute("SELECT id, name FROM employees WHERE role='hr' AND active=1 LIMIT 1").fetchone()
            emp = db.execute("SELECT id FROM employees WHERE emp_code='EMP_RST'").fetchone()
            thresh = db.execute("SELECT value FROM system_settings WHERE key='ai_buddy_punch_block_threshold'").fetchone()
            self.assertGreaterEqual(float(thresh["value"]), 0.99)

            # Insert a < 99% alert (should NOT pop up)
            db.execute("DELETE FROM ai_face_alerts WHERE emp_id=?", (emp["id"],))
            db.execute(
                "INSERT INTO ai_face_alerts (emp_id, target_emp_id, date, similarity, status, details) "
                "VALUES (?, ?, '2026-12-15', 0.962, 'BLOCKED', 'Below 99% similarity')",
                (emp["id"], hr_row["id"]),
            )
            db.commit()

        with c.session_transaction() as sess:
            sess["uid"] = hr_row["id"]
            sess["name"] = hr_row["name"]
            sess["role"] = "hr"
            sess["sv"] = 1
            sess["login_at"] = int(time.time())
            sess["last_seen"] = int(time.time())

        dash_low = c.get("/hr/")
        self.assertEqual(dash_low.status_code, 200)
        self.assertNotIn(b"Below 99% similarity", dash_low.data)

        # Insert a >= 99% same-face alert (SHOULD block & pop up)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE employees SET active=0 WHERE id=?", (emp["id"],))
            cur = db.execute(
                "INSERT INTO ai_face_alerts (emp_id, target_emp_id, date, similarity, status, details) "
                "VALUES (?, ?, '2026-12-15', 0.992, 'BLOCKED', 'True duplicate 99.2%')",
                (emp["id"], hr_row["id"]),
            )
            alert_id = cur.lastrowid
            db.commit()

        dash_high = c.get("/hr/")
        self.assertEqual(dash_high.status_code, 200)
        self.assertIn(b"True duplicate 99.2%", dash_high.data)

        # HR reviews and unlocks the employee -> active=1 and pop-up clears
        unlock_res = c.post(
            f"/hr/face-security-audit/resolve/{alert_id}",
            data={"action": "unlock", "notes": "Verified by HR"},
            follow_redirects=True,
        )
        self.assertEqual(unlock_res.status_code, 200)
        with self.app.app_context():
            db = get_db()
            emp_after = db.execute("SELECT active FROM employees WHERE id=?", (emp["id"],)).fetchone()
            self.assertEqual(emp_after["active"], 1)
        dash_after = c.get("/hr/")
        self.assertNotIn(b"True duplicate 99.2%", dash_after.data)

    def test_powerbi_analytics_consistency(self):
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            hr_row = db.execute("SELECT id, name, session_version FROM employees WHERE emp_code='HR001' AND active=1").fetchone()
            emp = db.execute("SELECT id FROM employees WHERE emp_code='EMP_RST'").fetchone()
            db.execute(
                "INSERT OR REPLACE INTO attendance (emp_id, date, shift_id, check_in, status, late) "
                "VALUES (?, '2026-12-15', 1, '2026-12-15 09:30:00', NULL, 1)",
                (emp["id"],),
            )
            db.commit()

        with c.session_transaction() as sess:
            sess["uid"] = hr_row["id"]
            sess["name"] = hr_row["name"]
            sess["role"] = "hr"
            sess["sv"] = hr_row["session_version"] or 1
            sess["login_at"] = int(time.time())
            sess["last_seen"] = int(time.time())

        page = c.get("/hr/powerbi-dashboard")
        self.assertEqual(page.status_code, 200)
        res = c.get("/hr/api/powerbi-analytics?date=2026-12-15")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        k = data["kpis"]
        self.assertGreaterEqual(k["present"], 1)
        self.assertLessEqual(k["late"], k["present"])
        for d in data["departments"]:
            self.assertLessEqual(d["late"], d["present"])
        for s in data["shifts"]:
            self.assertLessEqual(s["late"], s["present"])

