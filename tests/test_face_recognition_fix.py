"""Automated Test Suite for Face Recognition, Alignment, Multi-Face & Liveness Fixes."""
import base64
import os
import time
import unittest
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

from app import create_app
from app.api import d2s, get_department_office, today
from app.db import get_db
from app.face_engine import (
    detect_multiple_faces,
    register_face_for_employee,
    verify_face_for_employee,
)


def _to_data_url(im: Image.Image) -> str:
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _make_synthetic_face(size=(240, 240), skin=(210, 165, 138), eye_sep=28, mouth_w=34, bg=(230, 232, 235), brow_thick=4):
    """Creates a clean, high-contrast synthetic face image for deterministic testing."""
    im = Image.new("RGB", size, bg)
    dr = ImageDraw.Draw(im)
    cx, cy = size[0] // 2, size[1] // 2
    # Head oval
    dr.ellipse([cx - 58, cy - 72, cx + 58, cy + 76], fill=skin, outline=(120, 90, 75), width=2)
    # Hair
    dr.chord([cx - 60, cy - 76, cx + 60, cy - 12], start=180, end=360, fill=(35, 30, 28))
    # Eyebrows
    dr.line([cx - eye_sep - 12, cy - 22, cx - eye_sep + 12, cy - 25], fill=(30, 25, 22), width=brow_thick)
    dr.line([cx + eye_sep - 12, cy - 25, cx + eye_sep + 12, cy - 22], fill=(30, 25, 22), width=brow_thick)
    # Eyes
    dr.ellipse([cx - eye_sep - 10, cy - 14, cx - eye_sep + 10, cy - 2], fill=(250, 250, 250), outline=(40, 40, 40))
    dr.ellipse([cx - eye_sep - 4, cy - 12, cx - eye_sep + 4, cy - 4], fill=(20, 20, 20))
    dr.ellipse([cx + eye_sep - 10, cy - 14, cx + eye_sep + 10, cy - 2], fill=(250, 250, 250), outline=(40, 40, 40))
    dr.ellipse([cx + eye_sep - 4, cy - 12, cx + eye_sep + 4, cy - 4], fill=(20, 20, 20))
    # Nose
    dr.polygon([(cx, cy - 8), (cx - 10, cy + 18), (cx + 10, cy + 18)], fill=(185, 135, 110), outline=(110, 80, 65))
    # Mouth
    dr.arc([cx - mouth_w // 2, cy + 28, cx + mouth_w // 2, cy + 48], start=10, end=170, fill=(150, 50, 55), width=4)
    return im


def _make_distinct_person_b(size=(240, 240)):
    """Creates a geometrically distinct second person (wide jaw, thick glasses/brows, different eye/mouth ratio)."""
    im = Image.new("RGB", size, (45, 55, 70))
    dr = ImageDraw.Draw(im)
    cx, cy = size[0] // 2, size[1] // 2
    dr.rectangle([cx - 66, cy - 68, cx + 66, cy + 72], fill=(165, 120, 95), outline=(60, 40, 30), width=3)
    # Glasses frames (distinct geometry)
    dr.rectangle([cx - 50, cy - 22, cx - 10, cy + 6], outline=(15, 15, 15), width=5)
    dr.rectangle([cx + 10, cy - 22, cx + 50, cy + 6], outline=(15, 15, 15), width=5)
    dr.line([cx - 10, cy - 10, cx + 10, cy - 10], fill=(15, 15, 15), width=4)
    # Thick mustache / wide mouth
    dr.rectangle([cx - 32, cy + 22, cx + 32, cy + 34], fill=(20, 20, 20))
    dr.line([cx - 26, cy + 46, cx + 26, cy + 46], fill=(90, 30, 30), width=5)
    return im


class TestFaceRecognitionFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["TESTING"] = "1"
        cls.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})
        with cls.app.app_context():
            db = get_db()
            from werkzeug.security import generate_password_hash
            for code, name in (("EMP001", "Emp One"), ("EMP002", "Emp Two")):
                row = db.execute("SELECT id FROM employees WHERE emp_code=?", (code,)).fetchone()
                if not row:
                    db.execute(
                        "INSERT INTO employees (emp_code, name, role, password_hash, must_change_pw, active) "
                        "VALUES (?, ?, 'employee', ?, 0, 1)",
                        (code, name, generate_password_hash("StrongPass@123"))
                    )
            db.commit()

        sample_path = os.path.join("backups", "latest", "selfies", "EMP001_20261015_in_084649.jpg")
        if os.path.exists(sample_path):
            cls.emp1_img = Image.open(sample_path).convert("RGB")
        else:
            cls.emp1_img = _make_synthetic_face()
        cls.emp2_img = _make_distinct_person_b()
        cls.unknown_img = _make_synthetic_face(skin=(150, 110, 90), eye_sep=42, mouth_w=18, bg=(20, 80, 50), brow_thick=9)

    def _login_as(self, client, emp_code):
        with self.app.app_context():
            u = get_db().execute("SELECT * FROM employees WHERE emp_code=?", (emp_code,)).fetchone()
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

    def _make_live_burst(self, base_im):
        f1 = _to_data_url(base_im)
        f2 = _to_data_url(ImageEnhance.Brightness(base_im).enhance(0.92))
        f3 = _to_data_url(base_im.rotate(2))
        return [f1, f2, f3]

    def test_01_register_and_verify_same_lighting_and_angles(self):
        with self.app.app_context():
            db = get_db()
            u1 = db.execute("SELECT * FROM employees WHERE emp_code='EMP001'").fetchone()
            u2 = db.execute("SELECT * FROM employees WHERE emp_code='EMP002'").fetchone()

            # Register EMP001 and EMP002 with same pipeline
            ok1, msg1, _ = register_face_for_employee(db, u1["id"], {"photo1": self.emp1_img, "photo2": ImageOps.mirror(self.emp1_img)}, force=True)
            self.assertTrue(ok1, msg1)
            ok2, msg2, _ = register_face_for_employee(db, u2["id"], {"photo1": self.emp2_img, "photo2": self.emp2_img}, force=True)
            self.assertTrue(ok2, msg2)

            # 1. Same registered user -> ACCEPT
            res_same = verify_face_for_employee(db, u1["id"], self.emp1_img)
            self.assertTrue(res_same["verified"], res_same)

            # 2. Same user under dark (0.55x) and bright (1.5x) lighting -> ACCEPT
            res_dark = verify_face_for_employee(db, u1["id"], ImageEnhance.Brightness(self.emp1_img).enhance(0.55))
            self.assertTrue(res_dark["verified"], res_dark)
            res_bright = verify_face_for_employee(db, u1["id"], ImageEnhance.Brightness(self.emp1_img).enhance(1.5))
            self.assertTrue(res_bright["verified"], res_bright)

            # 3. Same user with camera angle tilt (7 deg) & mirrored -> ACCEPT
            res_rot = verify_face_for_employee(db, u1["id"], self.emp1_img.rotate(7))
            self.assertTrue(res_rot["verified"], res_rot)
            res_mir = verify_face_for_employee(db, u1["id"], ImageOps.mirror(self.emp1_img))
            self.assertTrue(res_mir["verified"], res_mir)

            # 4. Different employee's face (EMP002 under EMP001) -> REJECT
            res_other = verify_face_for_employee(db, u1["id"], self.emp2_img)
            self.assertFalse(res_other["verified"])
            self.assertIn("Face Not Matching", res_other["error"])

            # 5. Unknown person's face -> REJECT
            res_unk = verify_face_for_employee(db, u1["id"], self.unknown_img)
            self.assertFalse(res_unk["verified"])
            self.assertIn("Face Not Matching", res_unk["error"])

    def test_02_multiple_faces_rejected(self):
        # Place two well-separated faces side-by-side
        w, h = 420, 240
        two = Image.new("RGB", (w, h), (220, 225, 230))
        f_a = _make_synthetic_face(size=(160, 200))
        f_b = _make_synthetic_face(size=(160, 200), skin=(195, 145, 115))
        two.paste(f_a, (10, 20))
        two.paste(f_b, (250, 20))
        multi, cnt = detect_multiple_faces(two)
        self.assertTrue(multi, f"Expected >=2 faces, got cnt={cnt}")

    def test_03_api_punch_liveness_and_strict_face_auth(self):
        c1 = self.app.test_client()
        u1 = self._login_as(c1, "EMP001")
        with self.app.app_context():
            db = get_db()
            db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('require_face_match', '1')")
            db.execute("DELETE FROM attendance WHERE emp_id=? AND date=?", (u1["id"], d2s(today())))
            db.commit()
            off = get_department_office(db, u1)
            lat, lng = (float(off["lat"]), float(off["lng"])) if off else (12.7409, 77.8253)

        self.app.config["TESTING"] = False
        try:
            # 1) Printed photo / static frames (3 identical frames) -> REJECT
            ch1 = c1.post("/api/challenge", headers={"X-CSRFToken": "testcsrf"}).get_json()["token"]
            static_url = _to_data_url(self.emp1_img)
            r_static = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in", "selfie": static_url, "token": ch1,
                "frames": [static_url, static_url, static_url],
                "lat": lat, "lng": lng, "accuracy": 10.0,
            })
            self.assertEqual(r_static.status_code, 403)
            self.assertIn("Liveness Verification Failed", r_static.get_json()["error"])

            # 2) Video replay loop (frame[0] == frame[2]) -> REJECT
            ch2 = c1.post("/api/challenge", headers={"X-CSRFToken": "testcsrf"}).get_json()["token"]
            f_alt = _to_data_url(ImageEnhance.Brightness(self.emp1_img).enhance(0.85))
            r_loop = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in", "selfie": static_url, "token": ch2,
                "frames": [static_url, f_alt, static_url],
                "lat": lat, "lng": lng, "accuracy": 10.0,
            })
            self.assertEqual(r_loop.status_code, 403)
            self.assertIn("Liveness Verification Failed", r_loop.get_json()["error"])

            # 3) Unknown person with live burst under EMP001 -> REJECT
            ch3 = c1.post("/api/challenge", headers={"X-CSRFToken": "testcsrf"}).get_json()["token"]
            r_unk = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in", "selfie": _to_data_url(self.unknown_img), "token": ch3,
                "frames": self._make_live_burst(self.unknown_img),
                "lat": lat, "lng": lng, "accuracy": 10.0,
            })
            self.assertEqual(r_unk.status_code, 403)
            self.assertIn("Face Not Matching", r_unk.get_json()["error"])

            # 4) Same registered user EMP001 with live burst -> ACCEPT
            ch4 = c1.post("/api/challenge", headers={"X-CSRFToken": "testcsrf"}).get_json()["token"]
            r_ok = c1.post("/api/punch", headers={"X-CSRFToken": "testcsrf"}, json={
                "kind": "in", "selfie": static_url, "token": ch4,
                "frames": self._make_live_burst(self.emp1_img),
                "lat": lat, "lng": lng, "accuracy": 10.0,
            })
            self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
            self.assertTrue(r_ok.get_json()["ok"])
        finally:
            self.app.config["TESTING"] = True
            with self.app.app_context():
                db = get_db()
                db.execute("DELETE FROM attendance WHERE emp_id=? AND date=?", (u1["id"], d2s(today())))
                db.commit()


if __name__ == "__main__":
    unittest.main()
