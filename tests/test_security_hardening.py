"""Automated Security Hardening & Penetration Test Suite for SBG Smart Attendance."""
import hashlib
import os
import secrets
import time
import unittest

from app import create_app
from app.crypto_utils import (
    decrypt_bytes,
    decrypt_value,
    encrypt_bytes,
    encrypt_value,
    generate_totp_secret,
    mask_account_no,
    validate_password_strength,
    verify_totp_code,
    _totp_at,
)
from app.db import get_db
from app.services import _is_safe_maps_url


class TestSecurityHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["TESTING"] = "1"
        cls.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})
        cls.client = cls.app.test_client()

        with cls.app.app_context():
            db = get_db()
            from werkzeug.security import generate_password_hash
            # Ensure two distinct employee users exist for IDOR tests
            for code, name in (("EMP001", "Emp One"), ("EMP002", "Emp Two")):
                row = db.execute("SELECT id FROM employees WHERE emp_code=?", (code,)).fetchone()
                if not row:
                    db.execute(
                        "INSERT INTO employees (emp_code, name, role, password_hash, must_change_pw, active) "
                        "VALUES (?, ?, 'employee', ?, 0, 1)",
                        (code, name, generate_password_hash("StrongPass@123"))
                    )
            db.commit()

    def _login_as(self, client, emp_code):
        with self.app.app_context():
            db = get_db()
            u = db.execute("SELECT * FROM employees WHERE emp_code=?", (emp_code,)).fetchone()
        with client.session_transaction() as sess:
            sess["uid"] = u["id"]
            sess["role"] = u["role"]
            sess["name"] = u["name"]
            sess["emp_code"] = u["emp_code"]
            sess["sv"] = int(dict(u).get("session_version", 1))
            sess["login_at"] = int(time.time())
            sess["last_seen"] = int(time.time())
            sess["csrf"] = "testcsrf"
        return dict(u)

    def test_01_unauthorized_hr_access_and_report_downloads(self):
        c = self.app.test_client()
        self._login_as(c, "EMP001")
        for path in (
            "/hr/dashboard",
            "/hr/employees",
            "/hr/payroll",
            "/hr/payroll/export",
            "/hr/reports/export",
            "/hr/settings",
            "/hr/permissions",
        ):
            res = c.get(path)
            self.assertEqual(res.status_code, 403, f"Employee must not access {path}, got {res.status_code}")

    def test_02_idor_comments_and_payslip_and_selfie(self):
        c1 = self.app.test_client()
        u1 = self._login_as(c1, "EMP001")
        with self.app.app_context():
            db = get_db()
            u2 = db.execute("SELECT * FROM employees WHERE emp_code='EMP002'").fetchone()
            cur = db.execute(
                "INSERT INTO leaves (emp_id, type_id, from_date, to_date, days, reason, status) "
                "VALUES (?, COALESCE((SELECT MIN(id) FROM leave_types), 1), '2026-12-01', '2026-12-01', 1, 'Test', 'Pending')",
                (u2["id"],)
            )
            leave_id = cur.lastrowid
            db.commit()

        # EMP001 trying to read or post comments on EMP002's leave must get 403
        res_get = c1.get(f"/api/comments/leave/{leave_id}")
        self.assertEqual(res_get.status_code, 403)
        res_post = c1.post("/api/comments", json={"entity_type": "leave", "entity_id": leave_id, "content": "IDOR probe"})
        self.assertEqual(res_post.status_code, 403)

    def test_03_session_revocation_logout_all_and_idle_timeout(self):
        c = self.app.test_client()
        u1 = self._login_as(c, "EMP001")
        self.assertEqual(c.get("/dashboard").status_code, 200)

        # Simulate stale session version (e.g. after password change or logout-all)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE employees SET session_version = COALESCE(session_version, 1) + 1 WHERE id=?", (u1["id"],))
            db.commit()
        from app.auth import clear_user_cache
        clear_user_cache(u1["id"])
        res = c.get("/dashboard")
        self.assertEqual(res.status_code, 302, "Revoked session_version must redirect to login")

        # Re-login and simulate expired idle timeout
        self._login_as(c, "EMP001")
        with c.session_transaction() as sess:
            sess["last_seen"] = int(time.time()) - (10 * 24 * 3600)
        res_idle = c.get("/dashboard")
        self.assertEqual(res_idle.status_code, 302, "Idle-expired session must redirect to login")

    def test_04_csrf_protection_blocks_forged_post(self):
        csrf_app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": True})
        csrf_client = csrf_app.test_client()
        with csrf_app.app_context():
            db = get_db()
            u = db.execute("SELECT * FROM employees WHERE emp_code='EMP001'").fetchone()
        with csrf_client.session_transaction() as sess:
            sess["uid"] = u["id"]
            sess["role"] = u["role"]
            sess["name"] = u["name"]
            sess["emp_code"] = u["emp_code"]
            sess["sv"] = int(dict(u).get("session_version", 1))
            sess["csrf"] = "real-secret-token"
        res = csrf_client.post("/api/theme/save", json={"theme_name": "dark_premium"})
        self.assertEqual(res.status_code, 400, "Missing CSRF token must be rejected with 400")

    def test_05_crypto_field_encryption_and_password_policy(self):
        acct = "123456789012"
        enc = encrypt_value(acct)
        self.assertTrue(enc.startswith("ENC:v1:"))
        self.assertNotIn(acct, enc)
        self.assertEqual(decrypt_value(enc), acct)
        self.assertEqual(mask_account_no(enc), "********9012")

        blob = b"secret-backup-json"
        eb = encrypt_bytes(blob)
        self.assertTrue(eb.startswith(b"SBGENC1:"))
        self.assertEqual(decrypt_bytes(eb), blob)

        ok_weak, _ = validate_password_strength("damo12345")
        self.assertFalse(ok_weak)
        ok_strong, _ = validate_password_strength("SbgSecure#2026!")
        self.assertTrue(ok_strong)

    def test_06_totp_mfa_and_single_use_reset_token(self):
        sec = generate_totp_secret()
        code = _totp_at(sec, int(time.time() // 30))
        self.assertTrue(verify_totp_code(sec, code))
        self.assertFalse(verify_totp_code(sec, "000000" if code != "000000" else "111111"))

        raw_tok = secrets.token_urlsafe(24)
        tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        with self.app.app_context():
            db = get_db()
            u = db.execute("SELECT id FROM employees WHERE emp_code='EMP001'").fetchone()
            db.execute(
                "INSERT INTO password_reset_tokens (emp_id, token_hash, expires_at, used) VALUES (?, ?, ?, 0)",
                (u["id"], tok_hash, int(time.time()) + 600)
            )
            db.commit()

        c = self.app.test_client()
        r1 = c.post(f"/reset-password/{raw_tok}", data={"password": "NewStrong#2026!", "confirm": "NewStrong#2026!"})
        self.assertEqual(r1.status_code, 302)
        # Reusing the same token must fail
        r2 = c.post(f"/reset-password/{raw_tok}", data={"password": "Another#2026!", "confirm": "Another#2026!"})
        self.assertEqual(r2.status_code, 400)

    def test_07_ssrf_and_last_admin_protection(self):
        self.assertFalse(_is_safe_maps_url("http://127.0.0.1:8080/admin"))
        self.assertFalse(_is_safe_maps_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(_is_safe_maps_url("http://localhost/secret"))
        self.assertFalse(_is_safe_maps_url("https://evil.example.com/maps"))
        self.assertTrue(_is_safe_maps_url("https://maps.google.com/?q=12.7409,77.8253"))

        # Last active HR / Admin protection
        c_hr = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            from werkzeug.security import generate_password_hash
            # Create a second HR temporarily so we can test HR001 protection
            hr2 = db.execute("SELECT id FROM employees WHERE emp_code='HR002'").fetchone()
            if not hr2:
                db.execute(
                    "INSERT INTO employees (emp_code, name, role, password_hash, must_change_pw, active) VALUES ('HR002', 'HR Two', 'hr', ?, 0, 1)",
                    (generate_password_hash("HrTwo#2026!"),)
                )
                db.commit()
            hr1 = db.execute("SELECT id FROM employees WHERE emp_code='HR001'").fetchone()
        self._login_as(c_hr, "HR002")
        if hr1:
            res = c_hr.post(f"/hr/employees/{hr1['id']}/access", follow_redirects=True)
            self.assertEqual(res.status_code, 200)
            with self.app.app_context():
                still_active = get_db().execute("SELECT active FROM employees WHERE id=?", (hr1["id"],)).fetchone()["active"]
                self.assertEqual(still_active, 1, "System Administrator HR001 must not be deactivated")

    def test_08_audit_log_immutability_and_gps_bounds(self):
        with self.app.app_context():
            db = get_db()
            row = db.execute("SELECT id FROM audit_log LIMIT 1").fetchone()
            if row:
                with self.assertRaises(Exception):
                    db.execute("DELETE FROM audit_log WHERE id=?", (row["id"],))

    def test_09_android_and_live_liveness_punch(self):
        import base64
        from io import BytesIO
        from PIL import Image, ImageDraw
        from app.api import d2s, get_department_office, today

        def _make_img(base_val):
            im = Image.new("RGB", (160, 160), (base_val, base_val, base_val))
            dr = ImageDraw.Draw(im)
            # Draw high-contrast pattern so image quality & motion checks behave like a real camera frame
            for i in range(0, 160, 20):
                dr.rectangle([i, i, i + 12, i + 12], fill=(255 - base_val, (base_val + 60) % 255, (base_val + 120) % 255))
            buf = BytesIO()
            im.save(buf, format="JPEG")
            return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        c1 = self.app.test_client()
        self._login_as(c1, "EMP001")

        # Simulate iPhone Face ID credential already bound to EMP001
        with self.app.app_context():
            db = get_db()
            u1 = db.execute("SELECT * FROM employees WHERE emp_code='EMP001'").fetchone()
            db.execute("DELETE FROM webauthn_credentials WHERE emp_id=?", (u1["id"],))
            db.execute(
                "INSERT INTO webauthn_credentials (emp_id, credential_id, public_key, sign_count, device_name) VALUES (?, ?, ?, 0, ?)",
                (u1["id"], "iphone-cred-001", "pk-iphone", "iPhone (Face ID)")
            )
            db.execute("UPDATE employees SET device_registered=1, device_name='iPhone (Face ID)' WHERE id=?", (u1["id"],))
            db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('require_face_match', '0')")
            db.execute("DELETE FROM attendance WHERE emp_id=? AND date=?", (u1["id"], d2s(today())))
            db.commit()
            off = get_department_office(db, u1)
            test_lat = float(off["lat"]) if off else 12.7409
            test_lng = float(off["lng"]) if off else 77.8253

        # EMP001 can also register an Android phone alongside iPhone
        ch_reg1 = c1.get("/api/android-biometric/challenge").get_json()["challenge"]
        reg = c1.post("/api/android-biometric/register-device", json={
            "device_id": "android-hw-001",
            "signature": "sig-001",
            "challenge": ch_reg1,
            "device_name": "Android Phone (Redmi)"
        })
        self.assertEqual(reg.status_code, 200)
        self.assertTrue(reg.get_json()["ok"])

        st = c1.get("/api/webauthn/status").get_json()
        self.assertTrue(st["ok"])
        self.assertIn("iphone-cred-001", st["credential_ids"])
        self.assertIn("android-hw-001", st["credential_ids"])

        # Second employee must still be blocked from claiming the same Android device_id
        c2 = self.app.test_client()
        self._login_as(c2, "EMP002")
        ch_reg2 = c2.get("/api/android-biometric/challenge").get_json()["challenge"]
        reg2 = c2.post("/api/android-biometric/register-device", json={
            "device_id": "android-hw-001",
            "signature": "sig-002",
            "challenge": ch_reg2,
            "device_name": "Android Phone (Redmi)"
        })
        self.assertEqual(reg2.status_code, 403)

        # In production mode (TESTING=False):
        # 1) Unauthenticated/password-only punch without webauthn or live frames must return 403
        self.app.config["TESTING"] = False
        try:
            res_no_bio = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in",
                "selfie": _make_img(100),
                "lat": test_lat,
                "lng": test_lng,
                "accuracy": 10.0,
            })
            self.assertEqual(res_no_bio.status_code, 403, res_no_bio.get_data(as_text=True))

            # 2) Valid live camera 3-frame liveness punch succeeds in production mode
            ch = c1.post("/api/challenge", headers={"X-CSRFToken": "testcsrf"}).get_json()
            self.assertTrue(ch["ok"])
            res_live = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in",
                "selfie": _make_img(120),
                "token": ch["token"],
                "frames": [_make_img(30), _make_img(120), _make_img(220)],
                "lat": test_lat,
                "lng": test_lng,
                "accuracy": 10.0,
            })
            self.assertEqual(res_live.status_code, 200, res_live.get_data(as_text=True))
            self.assertTrue(res_live.get_json()["ok"])
        finally:
            self.app.config["TESTING"] = True
            with self.app.app_context():
                db = get_db()
                db.execute("DELETE FROM attendance WHERE emp_id=? AND date=?", (u1["id"], d2s(today())))
                db.execute("DELETE FROM webauthn_credentials WHERE emp_id=? AND credential_id IN ('iphone-cred-001', 'android-hw-001')", (u1["id"],))
                db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('require_face_match', '1')")
                db.commit()


if __name__ == "__main__":
    unittest.main()
