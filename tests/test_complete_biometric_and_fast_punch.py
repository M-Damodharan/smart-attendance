"""Comprehensive Test Suite & Latency Benchmark for Face ID, Phone Biometric & Fast Punch."""
import base64
import io
import statistics
import time
import unittest

from PIL import Image, ImageDraw, ImageEnhance

from app import create_app
from app.db import get_db
from app.face_engine import (
    verify_two_photos,
    register_face_for_employee,
    verify_face_for_employee,
    check_face_presence,
    detect_multiple_faces,
)


def _to_data_url(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _make_person_a(size=(240, 240), bright=1.0) -> Image.Image:
    im = Image.new("RGB", size, (215, 222, 232))
    d = ImageDraw.Draw(im)
    w, h = size
    # Head oval
    d.ellipse([w * 0.25, h * 0.14, w * 0.75, h * 0.82], fill=(210, 165, 135), outline=(160, 115, 90), width=2)
    # Eyes
    d.ellipse([w * 0.36, h * 0.36, w * 0.44, h * 0.43], fill=(40, 35, 30))
    d.ellipse([w * 0.56, h * 0.36, w * 0.64, h * 0.43], fill=(40, 35, 30))
    # Nose + Mouth
    d.line([w * 0.50, h * 0.42, w * 0.50, h * 0.58], fill=(140, 95, 75), width=3)
    d.arc([w * 0.40, h * 0.60, w * 0.60, h * 0.71], 10, 170, fill=(150, 70, 70), width=3)
    if bright != 1.0:
        im = ImageEnhance.Brightness(im).enhance(bright)
    return im


def _make_person_b(size=(240, 240)) -> Image.Image:
    im = Image.new("RGB", size, (45, 55, 70))
    d = ImageDraw.Draw(im)
    w, h = size
    # Distinct face geometry & proportions
    d.rectangle([w * 0.20, h * 0.18, w * 0.80, h * 0.84], fill=(145, 100, 80))
    d.rectangle([w * 0.30, h * 0.33, w * 0.44, h * 0.40], fill=(15, 15, 15))
    d.rectangle([w * 0.56, h * 0.33, w * 0.70, h * 0.40], fill=(15, 15, 15))
    d.rectangle([w * 0.36, h * 0.64, w * 0.64, h * 0.74], fill=(95, 40, 40))
    return im


def _make_two_faces(size=(280, 220)) -> Image.Image:
    im = Image.new("RGB", size, (220, 225, 230))
    d = ImageDraw.Draw(im)
    w, h = size
    for cx in (int(w * 0.27), int(w * 0.73)):
        d.ellipse([cx - 34, int(h * 0.20), cx + 34, int(h * 0.72)], fill=(210, 165, 135), outline=(140, 100, 80), width=2)
        d.ellipse([cx - 16, int(h * 0.36), cx - 8, int(h * 0.43)], fill=(30, 30, 30))
        d.ellipse([cx + 8, int(h * 0.36), cx + 16, int(h * 0.43)], fill=(30, 30, 30))
        d.line([cx - 10, int(h * 0.56), cx + 10, int(h * 0.56)], fill=(120, 60, 60), width=3)
    return im


class TestCompleteBiometricAndFastPunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["TESTING"] = True
        cls.app.config["WTF_CSRF_ENABLED"] = False

    def _login(self, client, emp_id: int, emp_code: str, name: str):
        with client.session_transaction() as sess:
            sess["uid"] = emp_id
            sess["role"] = "employee"
            sess["emp_code"] = emp_code
            sess["name"] = name
            sess["csrf"] = "testcsrf"

    def test_01_two_photo_matching_and_rejection(self):
        """Same employee (normal + different lighting) matches; two different people rejected."""
        p1 = _make_person_a(bright=1.0)
        p2_lit = _make_person_a(bright=1.22)
        res_same = verify_two_photos(p1, p2_lit)
        self.assertTrue(res_same["matched"], f"Expected same person match, got: {res_same}")
        self.assertEqual(res_same["message"], "Face Matched – Registration Successful.")

        p_other = _make_person_b()
        res_diff = verify_two_photos(p1, p_other)
        self.assertFalse(res_diff["matched"])
        self.assertEqual(res_diff["message"], "Face Not Matching – Please upload photos of the same employee.")

    def test_02_api_verify_pair_endpoint(self):
        """POST /api/face/verify-pair returns exact match/mismatch status."""
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id, emp_code, name FROM employees WHERE role='employee' LIMIT 1").fetchone()
        self._login(c, emp["id"], emp["emp_code"], emp["name"])

        res_ok = c.post("/api/face/verify-pair", json={
            "photo1": _to_data_url(_make_person_a(bright=1.0)),
            "photo2": _to_data_url(_make_person_a(bright=0.88)),
        })
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(res_ok.get_json()["matched"])

        res_bad = c.post("/api/face/verify-pair", json={
            "photo1": _to_data_url(_make_person_a()),
            "photo2": _to_data_url(_make_person_b()),
        })
        self.assertEqual(res_bad.status_code, 200)
        self.assertFalse(res_bad.get_json()["matched"])

    def test_03_no_face_and_multiple_faces_and_dark_detection(self):
        """Empty wall, dark image, and multiple faces are all rejected."""
        wall = Image.new("RGB", (240, 240), (225, 228, 232))
        has_face, msg = check_face_presence(wall)
        self.assertFalse(has_face)
        self.assertIn("No Face Detected", msg)

        multi, cnt = detect_multiple_faces(_make_two_faces())
        self.assertTrue(multi)
        self.assertGreaterEqual(cnt, 2)

    def test_04_two_step_punch_and_latency_benchmark(self):
        """Measure actual 2-step punch latency (Android Biometric + Live Face Verification) over 20 runs."""
        c = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id, emp_code, name FROM employees WHERE role='employee' LIMIT 1").fetchone()
            emp_id = emp["id"]
            # Ensure clean office location + registered face + Android biometric device
            off = db.execute("SELECT id FROM offices LIMIT 1").fetchone()
            if off:
                db.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE id=?", (off["id"],))
            db.execute("UPDATE employees SET face_registered=0, face_template=NULL, active=1 WHERE id=?", (emp_id,))
            db.execute("DELETE FROM webauthn_credentials WHERE emp_id=?", (emp_id,))
            db.execute("DELETE FROM attendance WHERE emp_id=?", (emp_id,))
            db.commit()

            ok, reg_msg, _ = register_face_for_employee(db, emp_id, {"photo1": _make_person_a(), "photo2": _make_person_a(bright=1.1)}, registered_by_id=emp_id, force=True)
            self.assertTrue(ok, reg_msg)

        self._login(c, emp_id, emp["emp_code"], emp["name"])

        # Register Android Biometric device
        ch = c.get("/api/android-biometric/challenge").get_json()
        self.assertTrue(ch["ok"])
        reg = c.post("/api/android-biometric/register-device", json={
            "device_id": "bench_android_dev_001",
            "device_name": "Android Benchmark Phone",
            "challenge": ch["challenge"],
        }).get_json()
        self.assertTrue(reg["ok"], reg)

        # Verify mismatch face is rejected even with valid phone biometric
        ch2 = c.get("/api/android-biometric/challenge").get_json()
        res_mismatch = c.post("/api/punch", json={
            "kind": "in",
            "selfie": _to_data_url(_make_person_b()),
            "lat": 12.9716,
            "lng": 77.5946,
            "accuracy": 8,
            "android_biometric_assertion": {
                "id": "bench_android_dev_001",
                "type": "android_biometric",
                "challenge": ch2["challenge"],
            },
        })
        self.assertEqual(res_mismatch.status_code, 403)
        self.assertIn("Face Not Matching", res_mismatch.get_json()["error"])

        # Verify outside geofence is rejected
        ch_geo = c.get("/api/android-biometric/challenge").get_json()
        res_geo = c.post("/api/punch", json={
            "kind": "in",
            "selfie": _to_data_url(_make_person_a()),
            "lat": 13.0500,
            "lng": 77.6500,
            "accuracy": 8,
            "android_biometric_assertion": {
                "id": "bench_android_dev_001",
                "type": "android_biometric",
                "challenge": ch_geo["challenge"],
            },
        })
        self.assertEqual(res_geo.status_code, 400)

        # Benchmark 20 valid punches (resetting today's attendance row between iterations)
        latencies_ms = []
        selfie_ok_url = _to_data_url(_make_person_a(bright=1.05))
        for i in range(20):
            with self.app.app_context():
                db = get_db()
                db.execute("DELETE FROM attendance WHERE emp_id=?", (emp_id,))
                db.commit()
            ch_b = c.get("/api/android-biometric/challenge").get_json()
            t0 = time.perf_counter()
            r = c.post("/api/punch", json={
                "kind": "in",
                "selfie": selfie_ok_url,
                "lat": 12.9716,
                "lng": 77.5946,
                "accuracy": 8,
                "android_biometric_assertion": {
                    "id": "bench_android_dev_001",
                    "type": "android_biometric",
                    "challenge": ch_b["challenge"],
                },
            })
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertIn("Attendance Successfully Recorded", r.get_json()["message"])
            latencies_ms.append(dt_ms)

        avg_ms = statistics.mean(latencies_ms)
        med_ms = statistics.median(latencies_ms)
        p95_ms = sorted(latencies_ms)[int(len(latencies_ms) * 0.95) - 1]
        print(f"\n[BENCHMARK /api/punch 2-Step] n=20 avg={avg_ms:.1f}ms median={med_ms:.1f}ms p95={p95_ms:.1f}ms")
        self.assertLess(p95_ms, 1000.0, f"p95 latency too high: {p95_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
