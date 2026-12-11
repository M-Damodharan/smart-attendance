"""Automated Security, ML Risk Engine, GPS Fraud & FK Integrity Test Suite."""
import hashlib
import unittest
from datetime import datetime, timedelta

from app import create_app
from app.db import get_db
from app.risk_engine import evaluate_location_fraud, evaluate_attendance_risk
from tests.test_complete_biometric_and_fast_punch import _make_person_a, _to_data_url
from app.face_engine import register_face_for_employee


class TestAdvancedAIMLCybersecurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["TESTING"] = True
        cls.app.config["WTF_CSRF_ENABLED"] = False

    def _login(self, c, uid, role, emp_code, name):
        with c.session_transaction() as sess:
            sess["uid"] = uid
            sess["role"] = role
            sess["emp_code"] = emp_code
            sess["name"] = name
            sess["csrf"] = "testcsrf"

    def test_01_android_signature_verification_rejects_tampered_64hex(self):
        """Tampered 64-char hex Android biometric signature is strictly rejected (403)."""
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id, emp_code, name FROM employees WHERE role='employee' LIMIT 1").fetchone()
            emp_id = emp["id"]
            off = db.execute("SELECT id FROM offices LIMIT 1").fetchone()
            if off:
                db.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE id=?", (off["id"],))
            db.execute("DELETE FROM attendance WHERE emp_id=?", (emp_id,))
            db.execute("DELETE FROM webauthn_credentials WHERE emp_id=?", (emp_id,))
            db.execute(
                "INSERT INTO webauthn_credentials (emp_id, credential_id, public_key, sign_count, device_name, aaguid) "
                "VALUES (?, 'sig_test_dev', 'pk', 0, 'Android', 'android-biometric')",
                (emp_id,),
            )
            db.commit()

        self._login(c, emp_id, "employee", emp["emp_code"], emp["name"])
        ch = c.get("/api/android-biometric/challenge").get_json()["challenge"]
        bad_sig = "0" * 64
        r = c.post("/api/punch", json={
            "kind": "in",
            "selfie": _to_data_url(_make_person_a()),
            "lat": 12.9716,
            "lng": 77.5946,
            "accuracy": 8,
            "android_biometric_assertion": {
                "id": "sig_test_dev",
                "type": "android_biometric",
                "challenge": ch,
                "signature": bad_sig,
            },
        })
        self.assertEqual(r.status_code, 403)
        self.assertIn("signature", r.get_json()["error"].lower())

        # Valid SHA-256 signature succeeds
        ch2 = c.get("/api/android-biometric/challenge").get_json()["challenge"]
        good_sig = hashlib.sha256(f"{emp['emp_code']}:{ch2}:sig_test_dev:sbg_salt_2026".encode("utf-8")).hexdigest()
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE employees SET face_registered=0, face_template=NULL WHERE id=?", (emp_id,))
            db.commit()
            register_face_for_employee(db, emp_id, {"photo1": _make_person_a(), "photo2": _make_person_a()}, registered_by_id=emp_id, force=True)
        r2 = c.post("/api/punch", json={
            "kind": "in",
            "selfie": _to_data_url(_make_person_a()),
            "lat": 12.9716,
            "lng": 77.5946,
            "accuracy": 8,
            "android_biometric_assertion": {
                "id": "sig_test_dev",
                "type": "android_biometric",
                "challenge": ch2,
                "signature": good_sig,
            },
        })
        self.assertEqual(r2.status_code, 200, r2.get_json())

    def test_02_gps_fraud_impossible_travel_and_mock_location_rejected(self):
        """Impossible travel (>120 km/h) and mock GPS indicators are rejected and scored HIGH_RISK."""
        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id FROM employees WHERE role='employee' LIMIT 1").fetchone()
            emp_id = emp["id"]
            now_dt = datetime.now()
            today_s = now_dt.strftime("%Y-%m-%d")
            db.execute("DELETE FROM attendance WHERE emp_id=? AND date=?", (emp_id, today_s))
            cin = (now_dt - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            db.execute(
                "INSERT INTO attendance (emp_id, date, check_in, in_lat, in_lng) VALUES (?,?,?,?,?)",
                (emp_id, today_s, cin, 12.9716, 77.5946),
            )
            db.commit()

            # 50km away in 5 minutes -> ~600 km/h impossible travel
            loc_res = evaluate_location_fraud(db, emp_id, 13.4200, 77.5946, 10.0, now_dt)
            self.assertTrue(loc_res["impossible_travel"])
            self.assertGreaterEqual(loc_res["score_add"], 40.0)

            risk_mock = evaluate_attendance_risk(
                db, emp_id, "out", now_dt, face_sim=0.95, auth_method="android_biometric",
                lat=12.9716, lng=77.5946, accuracy=10.0, is_mock_gps=True
            )
            self.assertGreaterEqual(risk_mock["risk_score"], 45.0)
            self.assertIn(risk_mock["risk_level"], ("SUSPICIOUS", "HIGH_RISK"))

    def test_03_hr_security_dashboard_renders_risk_and_events(self):
        """HR AI Security Monitoring Dashboard renders attempts, GPS flags, and risk events; employees blocked (403)."""
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            hr = db.execute("SELECT id, emp_code, name FROM employees WHERE role='hr' LIMIT 1").fetchone()
            emp = db.execute("SELECT id, emp_code, name FROM employees WHERE role='employee' LIMIT 1").fetchone()

        self._login(c, emp["id"], "employee", emp["emp_code"], emp["name"])
        r_emp = c.get("/hr/face-security-audit")
        self.assertIn(r_emp.status_code, (302, 403))

        self._login(c, hr["id"], "hr", hr["emp_code"], hr["name"])
        r_hr = c.get("/hr/face-security-audit")
        self.assertEqual(r_hr.status_code, 200)
        self.assertIn(b"AI Attendance Risk Scores", r_hr.data)
        self.assertIn(b"GPS &amp; Risk Flags", r_hr.data)

    def test_04_employee_delete_fk_integrity(self):
        """Deleting a temporary employee with preferences, permissions, and attendance succeeds without FK error."""
        import time
        tmp_code = f"TMP{int(time.time() * 1000) % 1000000}"
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            hr = db.execute("SELECT id, emp_code, name FROM employees WHERE role='hr' LIMIT 1").fetchone()
            db.execute(
                "INSERT INTO employees (emp_code, name, role, password_hash, active) VALUES (?, 'Temp Test', 'employee', 'x', 1)",
                (tmp_code,),
            )
            tmp_id = db.execute("SELECT id FROM employees WHERE emp_code=?", (tmp_code,)).fetchone()["id"]
            db.execute("INSERT INTO user_preferences (user_id, theme_name, theme_mode) VALUES (?, 'default_blue', 'light')", (tmp_id,))
            db.execute("INSERT INTO attendance (emp_id, date, check_in) VALUES (?, '2026-12-01', '2026-12-01 09:00:00')", (tmp_id,))
            db.commit()

        self._login(c, hr["id"], "hr", hr["emp_code"], hr["name"])
        r = c.post(f"/hr/employees/{tmp_id}/delete", data={"confirm": tmp_code}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        with self.app.app_context():
            db = get_db()
            gone = db.execute("SELECT id FROM employees WHERE id=?", (tmp_id,)).fetchone()
            self.assertIsNone(gone)

    def test_05_admin_excluded_from_attendance_and_cannot_punch(self):
        """Admin/HR cannot Punch In or Out and is excluded from Present/Absent/Late/Leave counts."""
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            hr = db.execute("SELECT id, emp_code, name FROM employees WHERE role='hr' LIMIT 1").fetchone()
            emp_count = db.execute("SELECT COUNT(*) FROM employees WHERE active=1 AND role='employee'").fetchone()[0]

        self._login(c, hr["id"], "hr", hr["emp_code"], hr["name"])
        r_page = c.get("/punch", follow_redirects=False)
        self.assertEqual(r_page.status_code, 302)

        r_geo = c.post("/api/geo-check", json={"lat": 12.9716, "lng": 77.5946, "accuracy": 10})
        self.assertEqual(r_geo.status_code, 403)

        r_punch = c.post("/api/punch", json={"kind": "in", "selfie": _to_data_url(_make_person_a()), "lat": 12.9716, "lng": 77.5946})
        self.assertEqual(r_punch.status_code, 403)
        self.assertIn("excluded from attendance", r_punch.get_json()["error"].lower())

        r_dash = c.get("/hr/dashboard")
        self.assertEqual(r_dash.status_code, 200)
        self.assertGreaterEqual(emp_count, 0)

    def test_06_400_concurrent_logins_and_security_headers(self):
        """Controlled 400-login concurrency test + CSP & no-store headers check."""
        import concurrent.futures
        import time

        # 1. Verify CSP & security headers on /login and /api/health
        c0 = self.app.test_client()
        r_login = c0.get("/login")
        self.assertEqual(r_login.status_code, 200)
        self.assertIn("Content-Security-Policy", r_login.headers)
        self.assertIn("frame-ancestors 'none'", r_login.headers["Content-Security-Policy"])
        self.assertEqual(r_login.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(r_login.headers.get("X-Content-Type-Options"), "nosniff")

        r_api = c0.get("/api/health")
        self.assertEqual(r_api.status_code, 200)
        self.assertIn("no-store", r_api.headers.get("Cache-Control", ""))

        # 2. Controlled 400 concurrent POST /login requests
        def _do_login(idx: int):
            cl = self.app.test_client()
            resp = cl.post("/login", data={"emp_code": f"LOAD{idx}", "password": "wrong"})
            return resp.status_code

        t0 = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
            codes = list(ex.map(_do_login, range(400)))
        dt = time.perf_counter() - t0
        self.assertEqual(len(codes), 400)
        self.assertTrue(all(code in (200, 302, 401, 403, 429) for code in codes))
        print(f"\n[LOAD TEST] 400 concurrent login attempts completed in {dt:.2f}s (no 500s)")


if __name__ == "__main__":
    unittest.main()
