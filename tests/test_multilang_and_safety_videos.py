"""Local integration tests for Multi-Language Support & Company Safety Video Module."""
import os
import time
import unittest

from app import create_app
from app.db import get_db
from app.i18n import SUPPORTED_LANGUAGES, get_translations, t


class TestMultiLangAndSafetyVideos(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["TESTING"] = "1"
        cls.app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})
        with cls.app.app_context():
            db = get_db()
            from werkzeug.security import generate_password_hash
            for code, name, role in (
                ("HR001", "HR Admin", "hr"),
                ("EMP_I18N", "Tamil Employee", "employee"),
            ):
                row = db.execute("SELECT id FROM employees WHERE emp_code=?", (code,)).fetchone()
                if not row:
                    db.execute(
                        "INSERT INTO employees (emp_code, name, role, password_hash, must_change_pw, active, face_registered) "
                        "VALUES (?, ?, ?, ?, 0, 1, 1)",
                        (code, name, role, generate_password_hash("StrongPass@123")),
                    )
            db.execute("DELETE FROM user_preferences WHERE user_id IN (SELECT id FROM employees WHERE emp_code='EMP_I18N')")
            db.commit()

    def _login_hr(self, client):
        with self.app.app_context():
            db = get_db()
            hr = db.execute("SELECT id, name FROM employees WHERE role='hr' AND active=1 LIMIT 1").fetchone()
        with client.session_transaction() as sess:
            sess["uid"] = hr["id"]
            sess["name"] = hr["name"]
            sess["role"] = "hr"
            sess["sv"] = 1
            sess["login_at"] = int(time.time())
            sess["last_seen"] = int(time.time())

    def test_01_all_supported_languages_load_and_translate(self):
        self.assertGreaterEqual(len(SUPPORTED_LANGUAGES), 10)
        for lang in SUPPORTED_LANGUAGES:
            code = lang["code"]
            bundle = get_translations(code)
            self.assertIn("safety_title", bundle)
            self.assertTrue(len(bundle["safety_title"]) > 0)
            self.assertEqual(t("safety_title", lang=code), bundle["safety_title"])
        # Tamil & Hindi translations differ from English
        self.assertNotEqual(t("safety_title", lang="ta"), t("safety_title", lang="en"))
        self.assertNotEqual(t("safety_title", lang="hi"), t("safety_title", lang="en"))

    def test_02_first_login_auto_detects_device_language_and_allows_change(self):
        c = self.app.test_client()
        # First login with device_lang='ta-IN'
        r = c.post(
            "/login",
            data={"emp_code": "EMP_I18N", "password": "StrongPass@123", "device_lang": "ta-IN"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 302)

        with self.app.app_context():
            db = get_db()
            emp = db.execute("SELECT id FROM employees WHERE emp_code='EMP_I18N'").fetchone()
            pref = db.execute("SELECT language FROM user_preferences WHERE user_id=?", (emp["id"],)).fetchone()
            self.assertEqual(pref["language"], "ta")

        # Dashboard renders Tamil translations
        dash = c.get("/dashboard")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("பாதுகாப்பு பயிற்சி வீடியோக்கள்", dash.get_data(as_text=True))

        # Switch language to Hindi anytime via API
        sw = c.post("/api/preferences/language", json={"language": "hi"})
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(sw.get_json()["language"], "hi")

        dash_hi = c.get("/dashboard")
        self.assertIn("सुरक्षा प्रशिक्षण वीडियो", dash_hi.get_data(as_text=True))

        # Subsequent login preserves Hindi even if device_lang is en-US
        c2 = self.app.test_client()
        c2.post("/login", data={"emp_code": "EMP_I18N", "password": "StrongPass@123", "device_lang": "en-US"})
        dash_hi2 = c2.get("/dashboard")
        self.assertIn("सुरक्षा प्रशिक्षण वीडियो", dash_hi2.get_data(as_text=True))

    def test_03_language_based_safety_videos_and_download_policy(self):
        c = self.app.test_client()
        c.post("/login", data={"emp_code": "EMP_I18N", "password": "StrongPass@123"})
        c.post("/api/preferences/language", json={"language": "ta"})

        res_ta = c.get("/safety-videos")
        self.assertEqual(res_ta.status_code, 200)
        html_ta = res_ta.get_data(as_text=True)
        # Tamil videos appear for all 9 categories
        self.assertIn("5S பணியிட பாதுகாப்பு", html_ta)

        # Verify all 10 supported languages have seeded videos
        with self.app.app_context():
            db = get_db()
            langs_with_videos = {r[0] for r in db.execute("SELECT DISTINCT language FROM safety_videos WHERE active=1").fetchall()}
            for lang in SUPPORTED_LANGUAGES:
                self.assertIn(lang["code"], langs_with_videos)

            # Temporarily hide one Tamil category to verify fallback notice
            db.execute("UPDATE safety_videos SET active=0 WHERE language='ta' AND category='Fire Safety'")
            db.commit()

        res_fb = c.get("/safety-videos")
        self.assertIn("நீங்கள் தேர்ந்தெடுத்த மொழியில் இல்லை", res_fb.get_data(as_text=True))

        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE safety_videos SET active=1 WHERE language='ta' AND category='Fire Safety'")
            db.commit()

        # Insert a temporary hosted downloadable video to test authorized offline download vs YouTube 403
        with self.app.app_context():
            db = get_db()
            cur = db.execute(
                "INSERT INTO safety_videos (title, category, language, video_source, video_url, download_allowed, active) "
                "VALUES ('Hosted Test Clip', '5S Workplace Safety', 'en', 'hosted', '/static/videos/safety_5s_demo.mp4', 1, 1)"
            )
            hosted_id = cur.lastrowid
            yt = db.execute("SELECT id FROM safety_videos WHERE video_source='youtube' LIMIT 1").fetchone()
            db.commit()
            self.assertIsNotNone(yt)

        # Authorized hosted offline download succeeds
        dl_ok = c.get(f"/safety-videos/{hosted_id}/download")
        self.assertEqual(dl_ok.status_code, 200)
        self.assertIn("attachment", dl_ok.headers.get("Content-Disposition", ""))
        dl_ok.close()

        # YouTube video download is strictly forbidden (403)
        dl_yt = c.get(f"/safety-videos/{yt['id']}/download")
        self.assertEqual(dl_yt.status_code, 403)

        with self.app.app_context():
            db = get_db()
            db.execute("DELETE FROM safety_videos WHERE id=?", (hosted_id,))
            db.commit()

    def test_04_completion_tracking_and_admin_management(self):
        emp_c = self.app.test_client()
        emp_c.post("/login", data={"emp_code": "EMP_I18N", "password": "StrongPass@123"})
        with self.app.app_context():
            db = get_db()
            vid = db.execute("SELECT id FROM safety_videos WHERE active=1 LIMIT 1").fetchone()["id"]

        # Employee marks video completed
        prog = emp_c.post(f"/api/safety-videos/{vid}/progress", json={"watched_seconds": 120, "completed": 1})
        self.assertEqual(prog.status_code, 200)
        self.assertTrue(prog.get_json()["completed"])

        # HR Admin adds, edits, views completion tracking, and deletes a video
        hr_c = self.app.test_client()
        self._login_hr(hr_c)
        add_res = hr_c.post(
            "/hr/safety-videos/save",
            data={
                "title": "Test Telugu Electrical Safety",
                "category": "Electrical Safety",
                "language": "te",
                "video_source": "youtube",
                "video_url": "https://www.youtube.com/watch?v=9x2Y3z4A5B6",
                "download_allowed": "on",  # Must be forced to 0 for YouTube!
                "duration_minutes": "7",
                "is_mandatory": "1",
                "active": "1",
            },
            follow_redirects=True,
        )
        self.assertEqual(add_res.status_code, 200)
        html_hr = add_res.get_data(as_text=True)
        self.assertIn("Test Telugu Electrical Safety", html_hr)
        self.assertIn("EMP_I18N", html_hr)

        with self.app.app_context():
            db = get_db()
            created = db.execute("SELECT id, download_allowed FROM safety_videos WHERE title='Test Telugu Electrical Safety'").fetchone()
            self.assertIsNotNone(created)
            self.assertEqual(created["download_allowed"], 0)
            new_vid = created["id"]

        # Delete the test video
        del_res = hr_c.post(f"/hr/safety-videos/{new_vid}/delete", follow_redirects=True)
        self.assertEqual(del_res.status_code, 200)
        with self.app.app_context():
            db = get_db()
            self.assertIsNone(db.execute("SELECT id FROM safety_videos WHERE id=?", (new_vid,)).fetchone())
