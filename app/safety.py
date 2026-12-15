"""Company Safety Training Video Module & Completion Tracking."""
import os
import re
from urllib.parse import parse_qs, urlparse

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from .auth import audit, hr_required, login_required
from .db import get_db
from .i18n import SUPPORTED_LANG_CODES, SUPPORTED_LANG_MAP, get_current_lang, normalize_lang, t

bp = Blueprint("safety", __name__)

SAFETY_CATEGORIES = [
    "5S Workplace Safety",
    "Factory Safety Rules",
    "Machine Operating Safety",
    "PPE (Personal Protective Equipment)",
    "Fire Safety",
    "Electrical Safety",
    "Material Handling Safety",
    "Workplace Accident Prevention",
    "Emergency Procedures",
]

CATEGORY_I18N_KEYS = {
    "5S Workplace Safety": "cat_5s",
    "Factory Safety Rules": "cat_factory",
    "Machine Operating Safety": "cat_machine",
    "PPE (Personal Protective Equipment)": "cat_ppe",
    "Fire Safety": "cat_fire",
    "Electrical Safety": "cat_electrical",
    "Material Handling Safety": "cat_material",
    "Workplace Accident Prevention": "cat_accident",
    "Emergency Procedures": "cat_emergency",
}

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")


def extract_youtube_id(url: str) -> str:
    """Extract YouTube video ID from watch, short, or embed URLs."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    if "youtu.be" in host:
        vid = parsed.path.strip("/").split("/")[0]
        return vid if _YT_ID_RE.match(vid) else ""
    if "youtube.com" in host or "youtube-nocookie.com" in host:
        if parsed.path.startswith("/embed/"):
            vid = parsed.path.split("/embed/", 1)[1].split("/")[0]
            return vid if _YT_ID_RE.match(vid) else ""
        if parsed.path.startswith("/shorts/"):
            vid = parsed.path.split("/shorts/", 1)[1].split("/")[0]
            return vid if _YT_ID_RE.match(vid) else ""
        qs = parse_qs(parsed.query)
        vid = (qs.get("v") or [""])[0]
        return vid if _YT_ID_RE.match(vid) else ""
    return ""


def build_embed_url(video_url: str, lang_code: str = "en") -> str:
    """Build privacy-enhanced official YouTube embed URL with subtitle preferences."""
    vid = extract_youtube_id(video_url)
    if not vid:
        return ""
    lang = normalize_lang(lang_code) or "en"
    return (
        f"https://www.youtube-nocookie.com/embed/{vid}"
        f"?rel=0&modestbranding=1&cc_load_policy=1&cc_lang_pref={lang}&hl={lang}"
    )


def _enrich_video(row, app_lang: str, completion_map: dict):
    v = dict(row)
    v["category_label"] = t(CATEGORY_I18N_KEYS.get(v["category"], ""), lang=app_lang)
    if v["category_label"] == CATEGORY_I18N_KEYS.get(v["category"], ""):
        v["category_label"] = v["category"]
    lang_info = SUPPORTED_LANG_MAP.get(v["language"], {"name": v["language"].upper(), "native_name": v["language"].upper(), "flag": "🌐"})
    v["language_name"] = lang_info["name"]
    v["language_native"] = lang_info["native_name"]
    v["language_flag"] = lang_info["flag"]
    v["is_primary_lang"] = v["language"] == app_lang
    v["embed_url"] = build_embed_url(v["video_url"], app_lang) if v["video_source"] == "youtube" else ""
    # Strict policy: YouTube videos can NEVER be downloaded
    v["can_download"] = bool(v["video_source"] == "hosted" and int(v.get("download_allowed") or 0) == 1)
    comp = completion_map.get(v["id"], {})
    v["completed"] = bool(comp.get("completed"))
    v["completed_at"] = comp.get("completed_at")
    v["watched_seconds"] = int(comp.get("watched_seconds") or 0)
    sub_langs = [s.strip() for s in (v.get("subtitle_languages") or "").split(",") if s.strip()]
    v["subtitle_lang_list"] = sub_langs
    v["has_app_lang_subtitle"] = app_lang in sub_langs
    return v


@bp.get("/safety-videos")
@login_required
def safety_videos_page():
    """Employee & HR Safety Training Videos portal with language-based selection."""
    db = get_db()
    app_lang = get_current_lang()
    filter_lang = (request.args.get("lang") or app_lang).strip().lower()
    if filter_lang != "all":
        filter_lang = normalize_lang(filter_lang) or app_lang
    filter_cat = (request.args.get("category") or "").strip()
    search_q = (request.args.get("q") or "").strip().lower()

    all_rows = db.execute(
        "SELECT * FROM safety_videos WHERE active=1 ORDER BY is_mandatory DESC, id ASC"
    ).fetchall()
    comp_rows = db.execute(
        "SELECT video_id, watched_seconds, completed, completed_at FROM safety_video_completions WHERE emp_id=?",
        (g.user["id"],),
    ).fetchall()
    completion_map = {r["video_id"]: dict(r) for r in comp_rows}

    enriched = [_enrich_video(r, app_lang, completion_map) for r in all_rows]

    # Language-based selection + fallback handling
    primary_videos = []
    fallback_videos = []
    if filter_lang == "all":
        primary_videos = enriched
    else:
        exact_cats = set()
        for v in enriched:
            if v["language"] == filter_lang:
                primary_videos.append(v)
                exact_cats.add(v["category"])
        # For categories not available in the selected language, offer videos with subtitles / alternate language
        seen_fallback_cats = set()
        for v in enriched:
            if v["category"] not in exact_cats and v["category"] not in seen_fallback_cats:
                # Prefer English or video with matching subtitle
                if v["has_app_lang_subtitle"] or v["language"] == "en":
                    fallback_videos.append(v)
                    seen_fallback_cats.add(v["category"])
        for v in enriched:
            if v["category"] not in exact_cats and v["category"] not in seen_fallback_cats:
                fallback_videos.append(v)
                seen_fallback_cats.add(v["category"])

    def _matches(v):
        if filter_cat and v["category"] != filter_cat:
            return False
        if search_q and search_q not in (v["title"] or "").lower() and search_q not in (v["description"] or "").lower() and search_q not in (v["category"] or "").lower():
            return False
        return True

    primary_videos = [v for v in primary_videos if _matches(v)]
    fallback_videos = [v for v in fallback_videos if _matches(v)]

    mandatory_total = sum(1 for v in enriched if v["is_mandatory"])
    mandatory_done = sum(1 for v in enriched if v["is_mandatory"] and v["completed"])
    progress_pct = int(round((mandatory_done / mandatory_total) * 100)) if mandatory_total else 100

    return render_template(
        "safety_videos.html",
        primary_videos=primary_videos,
        fallback_videos=fallback_videos,
        categories=SAFETY_CATEGORIES,
        category_i18n=CATEGORY_I18N_KEYS,
        filter_lang=filter_lang,
        filter_cat=filter_cat,
        search_q=request.args.get("q", ""),
        app_lang=app_lang,
        mandatory_total=mandatory_total,
        mandatory_done=mandatory_done,
        progress_pct=progress_pct,
    )


@bp.post("/api/safety-videos/<int:vid>/progress")
@login_required
def api_safety_video_progress(vid):
    """Track employee video watch progress and completion."""
    db = get_db()
    video = db.execute("SELECT * FROM safety_videos WHERE id=? AND active=1", (vid,)).fetchone()
    if not video:
        return jsonify(ok=False, error="Video not found"), 404

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    watched_seconds = max(0, int(data.get("watched_seconds") or 0))
    completed = 1 if str(data.get("completed", "0")).lower() in ("1", "true", "yes") else 0

    existing = db.execute(
        "SELECT completed, completed_at FROM safety_video_completions WHERE video_id=? AND emp_id=?",
        (vid, g.user["id"]),
    ).fetchone()
    already_done = bool(existing and existing["completed"])
    final_completed = 1 if (already_done or completed) else 0

    if final_completed and not already_done:
        db.execute(
            """
            INSERT INTO safety_video_completions (video_id, emp_id, watched_seconds, completed, completed_at, last_watched_at)
            VALUES (?, ?, ?, 1, datetime('now', '+5 hours', '+30 minutes'), datetime('now', '+5 hours', '+30 minutes'))
            ON CONFLICT(video_id, emp_id) DO UPDATE SET
                watched_seconds=MAX(safety_video_completions.watched_seconds, excluded.watched_seconds),
                completed=1,
                completed_at=COALESCE(safety_video_completions.completed_at, datetime('now', '+5 hours', '+30 minutes')),
                last_watched_at=datetime('now', '+5 hours', '+30 minutes')
            """,
            (vid, g.user["id"], watched_seconds),
        )
        audit("SAFETY_VIDEO_COMPLETED", "safety_video", vid, f"{g.user['emp_code']} completed '{video['title']}'")
    else:
        db.execute(
            """
            INSERT INTO safety_video_completions (video_id, emp_id, watched_seconds, completed, last_watched_at)
            VALUES (?, ?, ?, ?, datetime('now', '+5 hours', '+30 minutes'))
            ON CONFLICT(video_id, emp_id) DO UPDATE SET
                watched_seconds=MAX(safety_video_completions.watched_seconds, excluded.watched_seconds),
                last_watched_at=datetime('now', '+5 hours', '+30 minutes')
            """,
            (vid, g.user["id"], watched_seconds, final_completed),
        )
    db.commit()

    return jsonify(ok=True, video_id=vid, completed=bool(final_completed), message=t("msg_video_completed"))


@bp.get("/safety-videos/<int:vid>/download")
@login_required
def download_safety_video(vid):
    """Serve authorized company-hosted safety video for offline viewing only."""
    db = get_db()
    video = db.execute("SELECT * FROM safety_videos WHERE id=? AND active=1", (vid,)).fetchone()
    if not video:
        abort(404)
    # Strictly prohibit downloading YouTube videos or unauthorized videos
    if video["video_source"] != "hosted" or int(video["download_allowed"] or 0) != 1:
        return ("Offline download is not authorized for this video.", 403)

    url_path = (video["video_url"] or "").strip()
    if not url_path.startswith("/static/videos/"):
        return ("Video file is not hosted for direct offline download.", 403)

    filename = os.path.basename(url_path)
    videos_dir = os.path.join(current_app.static_folder, "videos")
    full_path = os.path.abspath(os.path.join(videos_dir, filename))
    if not full_path.startswith(os.path.abspath(videos_dir)) or not os.path.isfile(full_path):
        abort(404)

    audit("SAFETY_VIDEO_DOWNLOADED", "safety_video", vid, f"{g.user['emp_code']} downloaded '{filename}' for offline viewing")
    db.commit()
    return send_from_directory(videos_dir, filename, as_attachment=True)


# =============================================================================
# Admin / HR Safety Video Management & Employee Completion Tracking
# =============================================================================
@bp.get("/hr/safety-videos")
@hr_required
def hr_safety_videos():
    db = get_db()
    app_lang = get_current_lang()
    videos = db.execute("SELECT * FROM safety_videos ORDER BY active DESC, id DESC").fetchall()
    video_list = [_enrich_video(v, app_lang, {}) for v in videos]

    # Per-video completion counts
    comp_counts = {}
    for r in db.execute(
        "SELECT video_id, COUNT(*) AS cnt FROM safety_video_completions WHERE completed=1 GROUP BY video_id"
    ).fetchall():
        comp_counts[r["video_id"]] = r["cnt"]
    for v in video_list:
        v["completion_count"] = comp_counts.get(v["id"], 0)

    # Employee completion tracking summary
    active_emps = db.execute(
        "SELECT id, emp_code, name, department FROM employees WHERE active=1 AND role='employee' ORDER BY emp_code"
    ).fetchall()
    mandatory_count = db.execute("SELECT COUNT(*) FROM safety_videos WHERE active=1 AND is_mandatory=1").fetchone()[0]
    emp_completions = {}
    for r in db.execute(
        """
        SELECT c.emp_id, COUNT(*) AS done_cnt, MAX(c.completed_at) AS last_completed
        FROM safety_video_completions c
        JOIN safety_videos v ON v.id = c.video_id
        WHERE c.completed=1 AND v.active=1
        GROUP BY c.emp_id
        """
    ).fetchall():
        emp_completions[r["emp_id"]] = dict(r)

    emp_tracking = []
    for e in active_emps:
        st = emp_completions.get(e["id"], {})
        done = int(st.get("done_cnt") or 0)
        emp_tracking.append({
            "emp_code": e["emp_code"],
            "name": e["name"],
            "department": e["department"] or "General",
            "completed_count": done,
            "mandatory_count": mandatory_count,
            "pct": min(100, int(round((done / mandatory_count) * 100))) if mandatory_count else 100,
            "last_completed": st.get("last_completed") or "—",
        })

    recent_completions = db.execute(
        """
        SELECT c.completed_at, e.emp_code, e.name AS emp_name, v.title AS video_title, v.category, v.language
        FROM safety_video_completions c
        JOIN employees e ON e.id = c.emp_id
        JOIN safety_videos v ON v.id = c.video_id
        WHERE c.completed=1
        ORDER BY c.completed_at DESC
        LIMIT 25
        """
    ).fetchall()

    return render_template(
        "hr/safety_videos.html",
        videos=video_list,
        categories=SAFETY_CATEGORIES,
        emp_tracking=emp_tracking,
        recent_completions=recent_completions,
        total_active_emps=len(active_emps),
    )


@bp.post("/hr/safety-videos/save")
@hr_required
def hr_safety_video_save():
    db = get_db()
    vid = request.form.get("id")
    title = (request.form.get("title") or "").strip()
    description = (request.form.get("description") or "").strip()
    category = (request.form.get("category") or "").strip()
    language = normalize_lang(request.form.get("language")) or "en"
    video_source = (request.form.get("video_source") or "youtube").strip().lower()
    video_url = (request.form.get("video_url") or "").strip()
    subtitle_url = (request.form.get("subtitle_url") or "").strip()
    subtitle_languages = (request.form.get("subtitle_languages") or language).strip()
    duration_minutes = max(1, min(240, int(request.form.get("duration_minutes") or 5)))
    is_mandatory = 1 if request.form.get("is_mandatory") else 0
    active = 1 if request.form.get("active", "1") in ("1", "on", "true", "yes") else 0

    if not title or not video_url or category not in SAFETY_CATEGORIES:
        flash("Title, valid manufacturing category, and video URL are required.", "err")
        return redirect(url_for("safety.hr_safety_videos"))

    if video_source not in ("youtube", "hosted"):
        video_source = "youtube"

    if video_source == "youtube" and not extract_youtube_id(video_url):
        flash("Please enter a valid official YouTube video URL.", "err")
        return redirect(url_for("safety.hr_safety_videos"))

    # Strict rule: Never allow downloading YouTube videos
    download_allowed = 1 if (video_source == "hosted" and request.form.get("download_allowed")) else 0

    if vid:
        db.execute(
            """
            UPDATE safety_videos
            SET title=?, description=?, category=?, language=?, video_source=?, video_url=?,
                subtitle_url=?, subtitle_languages=?, download_allowed=?, duration_minutes=?,
                is_mandatory=?, active=?, updated_at=datetime('now', '+5 hours', '+30 minutes')
            WHERE id=?
            """,
            (
                title, description, category, language, video_source, video_url,
                subtitle_url, subtitle_languages, download_allowed, duration_minutes,
                is_mandatory, active, int(vid),
            ),
        )
        audit("SAFETY_VIDEO_UPDATED", "safety_video", int(vid), f"Updated '{title}' ({language}, {category})")
    else:
        cur = db.execute(
            """
            INSERT INTO safety_videos
            (title, description, category, language, video_source, video_url, subtitle_url,
             subtitle_languages, download_allowed, duration_minutes, is_mandatory, active, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title, description, category, language, video_source, video_url,
                subtitle_url, subtitle_languages, download_allowed, duration_minutes,
                is_mandatory, active, g.user["id"],
            ),
        )
        audit("SAFETY_VIDEO_ADDED", "safety_video", cur.lastrowid, f"Added '{title}' ({language}, {category})")
    db.commit()
    flash(t("msg_video_saved"), "ok")
    return redirect(url_for("safety.hr_safety_videos"))


@bp.post("/hr/safety-videos/<int:vid>/delete")
@hr_required
def hr_safety_video_delete(vid):
    db = get_db()
    row = db.execute("SELECT title FROM safety_videos WHERE id=?", (vid,)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM safety_videos WHERE id=?", (vid,))
    audit("SAFETY_VIDEO_DELETED", "safety_video", vid, f"Deleted '{row['title']}'")
    db.commit()
    flash(t("msg_video_deleted"), "ok")
    return redirect(url_for("safety.hr_safety_videos"))
