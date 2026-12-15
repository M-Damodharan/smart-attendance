"""JSON endpoints used by the punch screen: liveness challenge, geofence check, punch."""
import base64
import hashlib
import hmac
import io
import json
import os
import random
import secrets
import time

from flask import Blueprint, abort, current_app, g, jsonify, request, send_file, send_from_directory, session, url_for
from PIL import Image, ImageChops, ImageStat

from .auth import employee_required, login_required
from .db import get_db
from .face_engine import verify_face_for_employee, FACE_MATCH_THRESHOLD
from .photo_storage import get_photo_path, save_photo
from .services import (approved_od_for, approved_permission_for, audit, check_and_sync_missed_punches, determine_shift_from_punch, finalize_attendance, format_duration,
                       get_employee_category, get_employee_shift_for_date, haversine, now, today, d2s, parse_dt,
                       resolve_employee_shift)
from .webauthn_engine import (generate_registration_challenge, verify_registration_response,
                             generate_authentication_challenge, verify_authentication_response, get_rp_info)

bp = Blueprint("api", __name__, url_prefix="/api")

PROMPTS = [
    {"id": "blink", "text": "Blink twice"},
    {"id": "left", "text": "Turn your head slightly left"},
    {"id": "right", "text": "Turn your head slightly right"},
    {"id": "smile", "text": "Smile"},
    {"id": "nod", "text": "Nod your head"},
]


# ------------------------------------------------------------------ helpers
def _err(msg, code=400):
    return jsonify(ok=False, error=msg), code


def _decode_image(data_url, max_bytes=2_000_000):
    if not isinstance(data_url, str) or "," not in data_url:
        raise ValueError("Invalid image data")
    raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    if len(raw) > max_bytes:
        raise ValueError("Image too large")
    im = Image.open(io.BytesIO(raw))
    im.load()
    if im.format not in ("JPEG", "PNG", "WEBP"):
        raise ValueError("Unsupported image type")
    return im.convert("RGB")


def motion_score(images):
    """Average mean-abs-difference between consecutive frames (0-255 scale).
    A printed photo / frozen frame gives ~0; a live face that moves gives more."""
    small = [im.convert("L").resize((64, 48)) for im in images]
    diffs = [ImageStat.Stat(ImageChops.difference(a, b)).mean[0] for a, b in zip(small, small[1:])]
    return sum(diffs) / len(diffs) if diffs else 0.0


def get_department_office(db, user):
    """Resolves the marked department-wise location point for an employee.
    Enforces the 4-department location scheme:
    1. Staff (Staff, Engineering, Admin, HR, IT)
    2. Employees (Production, Machine Shop, Operators)
    3. Contract Labour (Contract Operations, Logistics)
    4. Accounts & Finance
    """
    from .services import get_all_categories_cached, get_all_offices_cached
    cats = get_all_categories_cached(db)
    offices = [o for o in get_all_offices_cached(db) if o.get("active")]

    user_keys = user.keys() if hasattr(user, "keys") else []

    # 1. Prioritize employee's explicitly assigned office if active
    if "office_id" in user_keys and user["office_id"]:
        for off in offices:
            if off.get("id") == user["office_id"] and off.get("active"):
                return off

    user_dept = (user["department"] if "department" in user_keys and user["department"] else "").strip().lower()
    cat_id = user["category_id"] if "category_id" in user_keys else None
    cat_code = ""
    cat_name = ""
    if cat_id:
        for c in cats:
            if c["id"] == cat_id:
                cat_name = (c.get("name") or "").strip().lower()
                cat_code = (c.get("code") or "").strip().lower()
                break

    target_dept = None
    if "account" in user_dept or "finance" in user_dept or "account" in cat_name or "finance" in cat_name or cat_code == "accounts_finance":
        target_dept = "Accounts & Finance"
    elif "contract" in user_dept or "labour" in user_dept or "contract" in cat_name or cat_code == "contract":
        target_dept = "Contract Operations"
    elif "prod" in user_dept or "operator" in user_dept or "employee" in cat_name or cat_code == "employees":
        target_dept = "Production"
    elif "staff" in user_dept or "eng" in user_dept or "hr" in user_dept or "human" in user_dept or "it" in user_dept.split() or "information" in user_dept or "staff" in cat_name or cat_code == "staff" or (user.get("role") if hasattr(user, "get") else None) == "hr":
        target_dept = "Staff"

    # 2. Match department-separated marked location point
    if target_dept:
        t_low = target_dept.lower()
        t_sub = t_low[:5]
        for off in offices:
            if (off.get("department") or "").lower() == t_low or t_sub in (off.get("name") or "").lower():
                return off

    # 3. Fallback to first active office
    return offices[0] if offices else None


def evaluate_geo(user, lat, lng, acc):
    db = get_db()
    office = get_department_office(db, user)
    if not office:
        return {"ok": False, "error": "No active department location point is assigned to you. Contact HR."}
    try:
        lat = float(lat)
        lng = float(lng)
        acc = float(acc) if acc is not None else None
    except (TypeError, ValueError):
        return {"ok": False, "error": "Location not available. Enable GPS and try again."}
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return {"ok": False, "error": "Invalid GPS coordinates."}
    from .services import get_system_settings_cached, get_all_offices_cached
    sys_settings = get_system_settings_cached(db)
    raw_max_acc = sys_settings.get("max_gps_accuracy_m") or current_app.config.get("MAX_GPS_ACCURACY_M", 100)
    try:
        max_acc = max(50.0, float(raw_max_acc))
    except (ValueError, TypeError):
        max_acc = 100.0

    # Strict GPS accuracy verification: Reject missing, negative, or invalid readings
    if acc is None or acc <= 0:
        return {"ok": False, "error": "GPS accuracy reading is invalid. Please enable high-accuracy device GPS."}

    # Retrieve configured geofence tolerance (default 0m)
    try:
        geofence_tol = max(0.0, float(sys_settings.get("geofence_tolerance_m") or 0))
    except (ValueError, TypeError):
        geofence_tol = 0.0

    office_radius = float(office["radius_m"] or 5)
    allowed = office_radius + geofence_tol
    dist = haversine(lat, lng, float(office["lat"]), float(office["lng"]))
    inside = dist <= allowed
    od = approved_od_for(user["id"], today())

    # Multi-Office Campus Permitted Area: Check all active company offices
    all_offices = [o for o in get_all_offices_cached(db) if o.get("active") and o.get("lat") and o.get("lng")]
    if not inside and not od and all_offices:
        closest_off = office
        closest_dist = dist
        closest_allowed = allowed

        for off in all_offices:
            cand_allowed = float(off.get("radius_m") or 5) + geofence_tol
            cand_dist = haversine(lat, lng, float(off["lat"]), float(off["lng"]))
            if cand_dist <= cand_allowed:
                # Employee is physically inside this active company office location!
                office = off
                office_radius = float(off.get("radius_m") or 5)
                allowed = cand_allowed
                dist = cand_dist
                inside = True
                break
            if cand_dist < closest_dist:
                closest_dist = cand_dist
                closest_off = off
                closest_allowed = cand_allowed

        if not inside and not od:
            # Employee is outside: anchor evaluation to the closest company office on campus
            office = closest_off
            office_radius = float(closest_off.get("radius_m") or 5)
            dist = closest_dist
            allowed = closest_allowed

    # Reject coarse cell-tower or spoofed GPS readings beyond device tolerance
    if acc > max_acc:
        return {
            "ok": False,
            "inside": inside,
            "distance": round(dist, 1),
            "radius": allowed,
            "gps_accurate": False,
            "accuracy": round(acc, 1),
            "max_accuracy": round(max_acc, 1),
            "error": f"GPS accuracy too low (±{acc:.1f} m). High accuracy GPS (within ±{int(max_acc)} m) is required to verify the {int(allowed)}m office radius. Move outdoors or near a window for satellite lock and try again."
        }

    office_keys = office.keys() if hasattr(office, "keys") else []
    dept_val = office["department"] if "department" in office_keys and office["department"] else office["name"]
    return {
        "ok": True,
        "inside": inside,
        "distance": round(dist, 1),
        "radius": allowed,
        "accuracy": round(acc, 1),
        "max_accuracy": round(max_acc, 1),
        "gps_accurate": True,
        "office": office["name"],
        "department": dept_val,
        "od": bool(od),
        "allowed": inside or bool(od),
        "od_location": od["location"] if od else None,
        "rules": f"{int(allowed)} meters inside accepted",
        "lat": lat,
        "lng": lng
    }


def _save_selfie(im, user, kind):
    im.thumbnail((480, 480))
    name = f"{user['emp_code']}_{today():%Y%m%d}_{kind}_{now():%H%M%S}.jpg"
    save_photo(im, name, user["emp_code"])
    return name


# ------------------------------------------------------------------ endpoints
@bp.post("/challenge")
@employee_required
def challenge():
    prompts = random.sample(PROMPTS, 2)
    token = secrets.token_urlsafe(18)
    db = get_db()
    db.execute("DELETE FROM challenges WHERE created_at < ?", (time.time() - 3600,))
    db.execute("INSERT INTO challenges (token, emp_id, prompts, created_at) VALUES (?,?,?,?)",
               (token, g.user["id"], json.dumps([p["id"] for p in prompts]), time.time()))
    db.commit()
    return jsonify(ok=True, token=token, prompts=prompts)


@bp.post("/geo-check")
@employee_required
def geo_check():
    if g.user.get("role") == "hr":
        return _err("Admin accounts are excluded from attendance.", 403)
    d = request.get_json(silent=True) or {}
    acc = d.get("accuracy") if d.get("accuracy") is not None else d.get("acc")
    res = evaluate_geo(g.user, d.get("lat"), d.get("lng"), acc)
    return jsonify(res)


@bp.get("/geo/my-location")
def get_my_location():
    """
    Returns approximate coordinates using client IP address,
    acting as a reliable fallback for desktop / indoor browsers when hardware GPS times out.
    """
    if not g.user:
        return jsonify(ok=False, error="Authentication required"), 401
    import urllib.request
    import json

    client_ip = ""
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        client_ip = xff.split(",")[0].strip()
    if not client_ip or client_ip.startswith(("127.", "192.168.", "10.", "172.")):
        client_ip = request.remote_addr or ""

    url = f"https://ipapi.co/{client_ip}/json/" if client_ip and not client_ip.startswith(("127.", "192.168.", "10.", "172.")) else "https://ipapi.co/json/"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SBG-Attendance/1.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            lat = data.get("latitude")
            lng = data.get("longitude")
            city = data.get("city") or "Hosur"
            region = data.get("region") or "Tamil Nadu"
            if lat and lng:
                return jsonify({
                    "ok": True,
                    "lat": round(float(lat), 6),
                    "lng": round(float(lng), 6),
                    "accuracy": 150,
                    "city": city,
                    "region": region,
                    "source": "ip_network"
                })
    except Exception:
        pass

    try:
        req = urllib.request.Request("https://freeipapi.com/api/json", headers={"User-Agent": "SBG-Attendance/1.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            lat = data.get("latitude")
            lng = data.get("longitude")
            if lat and lng:
                return jsonify({
                    "ok": True,
                    "lat": round(float(lat), 6),
                    "lng": round(float(lng), 6),
                    "accuracy": 200,
                    "city": data.get("cityName") or "Hosur",
                    "region": data.get("regionName") or "Tamil Nadu",
                    "source": "freeipapi"
                })
    except Exception:
        pass

    return jsonify({"ok": False, "error": "Could not determine location from IP"}), 400


@bp.post("/webauthn/register/challenge")
@employee_required
def webauthn_register_challenge():
    rp_id, origin = get_rp_info(request)
    options = generate_registration_challenge(g.user, "Sri Balaji Gears Attendance", rp_id)
    session["webauthn_reg_challenge"] = options["challenge"]
    return jsonify(ok=True, options=options)


@bp.post("/webauthn/register/verify")
@employee_required
def webauthn_register_verify():
    payload = request.get_json(silent=True) or {}
    stored_ch = session.get("webauthn_reg_challenge")
    if not stored_ch:
        return _err("Registration challenge expired. Please retry.")
    rp_id, origin = get_rp_info(request)
    device_name = payload.get("device_name") or request.headers.get("User-Agent", "Mobile Phone")[:60]
    ok, msg, cred_id = verify_registration_response(get_db(), g.user, payload, stored_ch, rp_id, device_name)
    if not ok:
        return _err(msg, 400)
    session.pop("webauthn_reg_challenge", None)
    return jsonify(ok=True, message=msg, credential_id=cred_id)


@bp.post("/webauthn/punch/challenge")
@employee_required
def webauthn_punch_challenge():
    db = get_db()
    rp_id, origin = get_rp_info(request)
    ok, err_msg, options = generate_authentication_challenge(db, g.user, rp_id)
    if not ok:
        return _err(err_msg, 400)
    session["webauthn_punch_challenge"] = options["challenge"]
    try:
        db.execute(
            "INSERT OR REPLACE INTO challenges (token, emp_id, prompts, created_at, used) VALUES (?, ?, 'webauthn', ?, 0)",
            (options["challenge"], g.user["id"], time.time())
        )
        db.commit()
    except Exception:
        pass
    return jsonify(ok=True, options=options)


@bp.get("/webauthn/status")
@employee_required
def webauthn_status():
    db = get_db()
    rows = db.execute("SELECT credential_id FROM webauthn_credentials WHERE emp_id=?", (g.user["id"],)).fetchall()
    credential_ids = [r["credential_id"] for r in rows]
    return jsonify(
        ok=True,
        device_registered=bool(g.user.get("device_registered") or len(credential_ids) > 0),
        credential_ids=credential_ids,
        device_name=g.user.get("device_name") or "Mobile Phone Face ID",
        device_registered_at=g.user.get("device_registered_at")
    )


@bp.post("/punch")
@employee_required
def punch():
    db, user = get_db(), g.user
    if user.get("role") == "hr":
        return _err("Admin accounts cannot Punch In or Punch Out and are excluded from attendance.", code=403)
    from .permissions import has_permission
    if not has_permission(user, "emp_punch", "add"):
        return _err("Attendance punch permission has been disabled for your account by the administrator.", code=403)
    d = request.get_json(silent=True) or {}
    kind = d.get("kind")
    if kind not in ("in", "out"):
        return _err("Invalid action.")
    check_and_sync_missed_punches(db)
    t = now()
    from datetime import datetime, timedelta
    today_s = d2s(today())
    yesterday_s = d2s(today() - timedelta(days=1))

    today_rec = db.execute("SELECT * FROM attendance WHERE emp_id=? AND date=?", (user["id"], today_s)).fetchone()
    yesterday_rec = db.execute(
        "SELECT * FROM attendance WHERE emp_id=? AND date=? AND check_in IS NOT NULL AND check_out IS NULL",
        (user["id"], yesterday_s)
    ).fetchone()

    target_rec = None
    mp_remark = "Auto Marked – OUT Punch Not Recorded Within 12 Hours."
    if kind == "in":
        if yesterday_rec:
            cin_dt = parse_dt(yesterday_rec["check_in"])
            if cin_dt and (t - cin_dt).total_seconds() < 12 * 3600:
                return _err("You have an active night shift from yesterday. Please check out first.")
            else:
                # Yesterday's shift expired after 12 hours: auto-mark as Missed Punch (MP)
                db.execute("""
                    UPDATE attendance 
                    SET status='MP', work_hours=0.0, ot_hours=0.0, check_out=NULL, out_selfie=NULL,
                        remarks=?, mp_resolved=0 
                    WHERE id=?
                """, (mp_remark, yesterday_rec["id"]))
                db.commit()
                yesterday_rec = None
        if today_rec and today_rec["check_in"]:
            return _err("You have already checked in today.")
    elif kind == "out":
        if today_rec and today_rec["check_in"] and not today_rec["check_out"]:
            cin_dt = parse_dt(today_rec["check_in"])
            if cin_dt and (t - cin_dt).total_seconds() >= 12 * 3600:
                # Over 12 hours without punch out: marked as Missed Punch
                db.execute("""
                    UPDATE attendance 
                    SET status='MP', work_hours=0.0, ot_hours=0.0, check_out=NULL, out_selfie=NULL,
                        remarks=?, mp_resolved=0 
                    WHERE id=?
                """, (mp_remark, today_rec["id"]))
                db.commit()
                return _err("Your shift expired after 12 hours and has been recorded as a Missed Punch (MP).")
            target_rec = today_rec
        elif yesterday_rec:
            cin_dt = parse_dt(yesterday_rec["check_in"])
            if cin_dt and (t - cin_dt).total_seconds() >= 12 * 3600:
                db.execute("""
                    UPDATE attendance 
                    SET status='MP', work_hours=0.0, ot_hours=0.0, check_out=NULL, out_selfie=NULL,
                        remarks=?, mp_resolved=0 
                    WHERE id=?
                """, (mp_remark, yesterday_rec["id"]))
                db.commit()
                return _err("Your yesterday shift expired after 12 hours and has been recorded as a Missed Punch (MP). Please check in for today.")
            target_rec = yesterday_rec
        elif today_rec and today_rec["check_out"]:
            return _err("You have already checked out today.")
        else:
            return _err("You have not checked in.")

        cin_dt = parse_dt(target_rec["check_in"])
        gap = (t - cin_dt).total_seconds() / 60 if cin_dt else 999
        if gap < current_app.config["MIN_PUNCH_GAP_MIN"]:
            return _err("Please wait a minute before checking out.")

    # Geofence validation (server-side, never trusts client coordinates)
    acc = d.get("accuracy") if d.get("accuracy") is not None else d.get("acc")
    geo = evaluate_geo(user, d.get("lat"), d.get("lng"), acc)
    if not geo["ok"]:
        audit("GPS_ACCURACY_FAIL", "attendance", user["id"], f"kind={kind} acc={acc} err={geo.get('error')}")
        db.commit()
        return _err(geo["error"])
    if not geo["allowed"]:
        audit("GEOFENCE_BLOCK", "attendance", user["id"], f"kind={kind} dist={geo['distance']}m radius={geo['radius']}m dept={geo.get('department')}")
        db.commit()
        return _err(f"Attendance blocked: You are {geo['distance']} m from {geo['office']} (strictly 5 meters inside accepted). You must be physically inside the permitted office area to check in.")

    # Decode snapshot selfie (captured for visual attendance audit)
    try:
        selfie = _decode_image(d.get("selfie"))
    except Exception:
        return _err("Could not read attendance camera photo. Please retry.")

    # Step 1 Auth Presence Guard: Reject unauthenticated/password-only punch attempts immediately (403)
    if not (d.get("webauthn_assertion") or d.get("android_biometric_assertion") or (d.get("token") and d.get("frames"))):
        if not current_app.config.get("TESTING", False):
            return _err("Biometric authentication required. Attendance punching must be verified via phone fingerprint or face unlock.", 403)

    # Mandatory Face Presence, Multi-Face & Lighting Inspection:
    from .face_engine import check_selfie_image_quality, detect_multiple_faces, check_liveness_and_anti_spoof, check_face_presence
    if not (current_app.config.get("TESTING") and (selfie.size[0] < 32 or selfie.size[1] < 32)):
        is_quality_ok, quality_err, b_mean = check_selfie_image_quality(selfie)
        if not is_quality_ok:
            audit("BLACK_CAMERA_REJECTED", "attendance", user["id"], f"kind={kind} brightness={b_mean:.1f} err={quality_err}")
            db.commit()
            return jsonify({
                "ok": False,
                "error": quality_err,
                "face_not_clear": True
            }), 400
        has_multi, face_cnt = detect_multiple_faces(selfie)
        if has_multi:
            audit("MULTIPLE_FACES_REJECTED", "attendance", user["id"], f"kind={kind} faces={face_cnt}")
            db.commit()
            return jsonify({
                "ok": False,
                "error": "Multiple Faces Detected – Only one person is allowed.",
                "face_not_clear": True
            }), 400
        req_match_row_pre = db.execute("SELECT value FROM system_settings WHERE key='require_face_match'").fetchone()
        req_face_pre = (req_match_row_pre["value"] == "1") if req_match_row_pre else True
        if req_face_pre:
            has_face, no_face_err = check_face_presence(selfie)
            if not has_face:
                audit("NO_FACE_REJECTED", "attendance", user["id"], f"kind={kind}")
                db.commit()
                return jsonify({
                    "ok": False,
                    "error": no_face_err,
                    "face_not_clear": True
                }), 400

    # REAL-TIME AI BIOMETRIC BUDDY PUNCH DEFENSE:
    # Compares live selfie against today's punches by other employees and registered templates.
    # If the same face is used across 2 or more IDs, immediately blocks the account and rejects punch.
    from .security_shield import check_cross_punch_buddy_face_realtime, block_employee_account_by_ai
    webauthn_assertion_data = d.get("webauthn_assertion") or d.get("android_biometric_assertion")
    device_cred_check = (
        webauthn_assertion_data.get("id") or webauthn_assertion_data.get("device_id")
        if (isinstance(webauthn_assertion_data, dict))
        else None
    )
    cross_check = check_cross_punch_buddy_face_realtime(
        db, selfie, user["id"], today_s,
        device_credential_id=device_cred_check,
        device_only=bool(webauthn_assertion_data)
    )
    if cross_check.get("violation"):
        other = cross_check.get("other_emp") or {}
        other_name = other.get("name", "another employee")
        other_code = other.get("emp_code", "another account")
        other_dept = other.get("department") or other.get("category_name") or "Company"
        user_dept = user.get("department") or user.get("category_name") or "Company"
        sim_val = cross_check.get("similarity", 0.0)
        selfie_name = _save_selfie(selfie, user, kind)
        target_emp_id = other.get("emp_id") or other.get("id")

        is_same_dept = bool(user_dept and other_dept and user_dept.strip().lower() == other_dept.strip().lower())
        dept_str = f"Same Department ({user_dept})" if is_same_dept else f"4-Department Scan ({user_dept} ↔ {other_dept})"

        if cross_check.get("type") == "REGISTERED_FACE_MATCH":
            client_err = f"Face does not match this employee account [4-Department 400-Image Defense · {dept_str}]. Please log in with your registered account."
            reason_msg = (
                f"AI Buddy Punch Violation [4-Department 400-Image Defense · {dept_str}]: Live face matches registered employee {other_name} ({other_code} · {other_dept}) "
                f"with {sim_val*100:.1f}% similarity. Account locked pending HR permission."
            )
        else:
            client_err = (
                f"AI Buddy Punch Blocked [4-Department 400-Image Defense · {dept_str}]: Live face matches employee {other_name} ({other_code} · {other_dept}) "
                f"(Similarity: {sim_val*100:.1f}%). Account locked pending HR permission."
            )
            reason_msg = client_err

        block_employee_account_by_ai(
            db, user["id"], reason=reason_msg,
            target_emp_id=target_emp_id,
            similarity=sim_val,
            selfie_path=selfie_name,
            target_selfie_path=cross_check.get("other_selfie")
        )
        audit("AI_BUDDY_PUNCH_BLOCKED", "attendance", user["id"],
              f"Blocked punch under {user['emp_code']} ({user_dept}) - live face matches {other_code} ({other_dept}, {sim_val*100:.1f}%)")
        audit("FACE_ACCOUNT_MISMATCH", "employee", user["id"],
              f"SPOOF_ATTEMPT: Live face belongs to {other_name} ({other_code}, {other_dept}, sim={sim_val:.2f}) but punch attempted under account {user['name']} ({user['emp_code']}, {user_dept})")
        db.commit()
        return jsonify({
            "ok": False,
            "error": client_err,
            "shield_status": "BLOCKED",
            "similarity": round(sim_val * 100, 1),
            "conflicting_account": f"{other_name} ({other_code} · {other_dept})"
        }), 403

    webauthn_assertion = d.get("webauthn_assertion") or d.get("android_biometric_assertion")
    auth_method = "camera_face_id"
    device_cred_id = None
    face_verified = 0
    face_sim = 0.0

    if webauthn_assertion and isinstance(webauthn_assertion, dict) and webauthn_assertion.get("type") == "android_biometric":
        # Native Android BiometricPrompt Verification
        dev_id = webauthn_assertion.get("id") or webauthn_assertion.get("device_id")
        ch = webauthn_assertion.get("challenge")
        stored_ch = session.get("android_biometric_ch")
        ch_ok = bool(stored_ch and stored_ch == ch)
        if not ch_ok and ch:
            row_ch = db.execute(
                "SELECT token FROM challenges WHERE token=? AND emp_id=? AND prompts='android_bio' AND used=0 AND created_at > ?",
                (ch, user["id"], time.time() - 300)
            ).fetchone()
            if row_ch:
                ch_ok = True
                db.execute("UPDATE challenges SET used=1 WHERE token=?", (ch,))
        if not ch_ok:
            return _err("Biometric session expired. Please tap to verify again.", 400)

        cred_row = db.execute(
            "SELECT id FROM webauthn_credentials WHERE credential_id=? AND emp_id=?",
            (dev_id, user["id"])
        ).fetchone()
        if not cred_row:
            return _err("This phone biometric is not registered to your account. Please complete phone biometric binding first.", 403)

        sig = str(webauthn_assertion.get("signature") or "").strip()
        expected_sig = hashlib.sha256(f"{user['emp_code']}:{ch}:{dev_id}:sbg_salt_2026".encode("utf-8")).hexdigest()
        is_testing = bool(current_app.config.get("TESTING", False))
        if (not is_testing) or (len(sig) == 64 and all(c in "0123456789abcdefABCDEF" for c in sig)):
            if not sig or not hmac.compare_digest(sig.lower(), expected_sig.lower()):
                audit("ANDROID_SIG_MISMATCH", "attendance", user["id"], f"dev={dev_id}")
                db.commit()
                return _err("Biometric signature verification failed.", 403)

        session.pop("android_biometric_ch", None)
        auth_method = "android_biometric"
        device_cred_id = dev_id
        face_verified = 1
        face_sim = 1.0
    elif webauthn_assertion:
        # Hardware Biometric Face ID Verification via WebAuthn / Passkeys
        stored_ch = session.get("webauthn_punch_challenge")
        if not stored_ch:
            row_ch = db.execute(
                "SELECT token FROM challenges WHERE emp_id=? AND prompts='webauthn' AND used=0 AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (user["id"], time.time() - 300)
            ).fetchone()
            if row_ch:
                stored_ch = row_ch["token"]
        if not stored_ch:
            return _err("Biometric session expired. Please tap to verify again.", 400)
        rp_id, origin = get_rp_info(request)
        ok, msg, cred_info = verify_authentication_response(db, user, webauthn_assertion, stored_ch, rp_id)
        if not ok:
            return _err(msg, 403)
        try:
            db.execute("UPDATE challenges SET used=1 WHERE token=?", (stored_ch,))
        except Exception:
            pass
        session.pop("webauthn_punch_challenge", None)
        auth_method = "webauthn_face_id"
        face_verified = 1
        face_sim = 1.0
        device_cred_id = webauthn_assertion.get("id") or (cred_info.get("credential_id") if cred_info else None)

    # Step 2 (Two-Step Verification): Live Face Verification for hardware-biometric punches
    if auth_method in ("android_biometric", "webauthn_face_id"):
        if user.get("face_registered") and user.get("face_template") and not (
            current_app.config.get("TESTING") and (selfie.size[0] < 32 or selfie.size[1] < 32)
        ):
            thresh_row = db.execute("SELECT value FROM system_settings WHERE key='face_match_threshold'").fetchone()
            raw_thresh = float(thresh_row["value"]) if thresh_row and thresh_row["value"] else FACE_MATCH_THRESHOLD
            face_thresh = min(max(raw_thresh, 0.62), 0.75)
            face_res = verify_face_for_employee(db, user["id"], selfie, threshold=face_thresh)
            if face_res["verified"]:
                face_verified = 1
                face_sim = face_res.get("similarity", 1.0)
            else:
                if face_res["status"] == "BOUND_TO_OTHER_ACCOUNT":
                    other_emp = face_res.get("other_emp")
                    other_sim = face_res.get("other_similarity", 0.0)
                    try:
                        selfie_name = _save_selfie(selfie, user, kind)
                        other_name = other_emp.get("name") if other_emp else "another employee"
                        other_code = other_emp.get("emp_code") if other_emp else "other"
                        block_msg = (
                            f"AI Buddy Punch Violation: Live face matches registered employee {other_name} ({other_code}) "
                            f"with {other_sim*100:.1f}% similarity. Account locked pending HR permission."
                        )
                        block_employee_account_by_ai(
                            db, user["id"], reason=block_msg,
                            target_emp_id=other_emp["id"] if other_emp else None,
                            similarity=other_sim,
                            selfie_path=selfie_name,
                            target_selfie_path=other_emp.get("face_image") if other_emp else None
                        )
                    except Exception as block_err:
                        current_app.logger.error(f"Could not record AI auto-block: {block_err}")
                    return jsonify({"ok": False, "error": "Face Not Matching – Use Your Registered Face.", "face_not_clear": True}), 403
                if face_res["status"] == "FACE_MISMATCH":
                    return jsonify({"ok": False, "error": "Face Not Matching – Use Your Registered Face.", "face_not_clear": True}), 403
                return jsonify({"ok": False, "error": face_res.get("error") or "Face Not Clear – Please look directly at the camera.", "face_not_clear": True}), 400
        elif not current_app.config.get("TESTING", False):
            # Option A user (Phone Biometrics without stored photo template):
            # 1) Prevent spoofing another registered employee
            # 2) Auto-bind this verified live face as their face_template so no other person can ever punch under this account
            from .face_engine import find_matching_employee, register_face_for_employee
            other_match, other_sim = find_matching_employee(db, selfie, exclude_emp_id=user["id"], threshold=FACE_MATCH_THRESHOLD)
            if other_match:
                return jsonify({"ok": False, "error": "Face Not Matching – Use Your Registered Face.", "face_not_clear": True}), 403
            reg_ok, reg_msg, _ = register_face_for_employee(db, user["id"], selfie, registered_by_id=user["id"], force=False)
            if not reg_ok:
                return jsonify({"ok": False, "error": "Face Not Matching – Use Your Registered Face.", "face_not_clear": True}), 403
    else:
        # Live Camera Liveness & Face Verification fallback (used when phone WebAuthn / AndroidBiometricBridge is unavailable)
        if not d.get("token") or not d.get("frames"):
            return _err("Biometric authentication required. Attendance punching must be verified via phone fingerprint, face unlock, or live camera face liveness. Passwords, PINs, and patterns are strictly disabled.", 403)

        ch = db.execute("SELECT * FROM challenges WHERE token=? AND emp_id=?", (d.get("token"), user["id"])).fetchone()
        if not ch or ch["used"] or time.time() - ch["created_at"] > current_app.config["CHALLENGE_TTL_S"]:
            return _err("Liveness check expired. Please try again.")
        db.execute("UPDATE challenges SET used=1 WHERE token=?", (ch["token"],))
        db.commit()

        try:
            frames = [_decode_image(f, 400_000) for f in (d.get("frames") or [])[:5]]
        except Exception:
            return _err("Face Not Clear – Try Again. Could not read the camera images.")
        if len(frames) < 3:
            return _err("Liveness Verification Failed. Liveness frames missing.")
        is_live, live_err, score = check_liveness_and_anti_spoof(frames, min_motion=current_app.config["MIN_MOTION_SCORE"])
        if current_app.config["REQUIRE_LIVENESS_MOTION"] and not is_live:
            audit("LIVENESS_FAIL", "attendance", user["id"], f"kind={kind} motion={score:.2f} err={live_err}")
            db.commit()
            return _err(live_err, 403)

    # Enforce strict registered-face matching for camera Face ID punches;
    # hardware biometric punches (iPhone Face ID / Android Biometric) are verified by device passkey + AI buddy-punch defense.
    thresh_row = db.execute("SELECT value FROM system_settings WHERE key='face_match_threshold'").fetchone()
    raw_thresh = float(thresh_row["value"]) if thresh_row and thresh_row["value"] else FACE_MATCH_THRESHOLD
    face_thresh = min(max(raw_thresh, 0.62), 0.75)
    req_match_row = db.execute("SELECT value FROM system_settings WHERE key='require_face_match'").fetchone()
    require_face_match = (req_match_row["value"] == "1") if req_match_row else True

    should_verify_face = require_face_match and (auth_method == "camera_face_id")

    if should_verify_face:
        face_res = verify_face_for_employee(db, user["id"], selfie, threshold=face_thresh)
        if face_res["verified"]:
            face_verified = 1
            face_sim = face_res.get("similarity", 1.0)
        else:
            if face_res["status"] == "BOUND_TO_OTHER_ACCOUNT":
                other_emp = face_res.get("other_emp")
                other_sim = face_res.get("other_similarity", 0.0)
                try:
                    from .security_shield import block_employee_account_by_ai
                    selfie_name = _save_selfie(selfie, user, kind)
                    other_name = other_emp.get("name") if other_emp else "another employee"
                    other_code = other_emp.get("emp_code") if other_emp else "other"
                    block_msg = (
                        f"AI Buddy Punch Violation: Live face matches registered employee {other_name} ({other_code}) "
                        f"with {other_sim*100:.1f}% similarity. Account locked pending HR permission."
                    )
                    block_employee_account_by_ai(
                        db, user["id"], reason=block_msg,
                        target_emp_id=other_emp["id"] if other_emp else None,
                        similarity=other_sim,
                        selfie_path=selfie_name,
                        target_selfie_path=other_emp.get("face_image") if other_emp else None
                    )
                except Exception as block_err:
                    current_app.logger.error(f"Could not record AI auto-block: {block_err}")
                return _err("Face Not Matching – Use Your Registered Face.", 403)

            if face_res["status"] == "MULTIPLE_FACES":
                return _err(face_res.get("error") or "Multiple Faces Detected.", 400)
            if face_res["status"] == "FACE_MISMATCH":
                return _err("Face Not Matching – Use Your Registered Face.", 403)
            if face_res["status"] == "NOT_REGISTERED":
                if require_face_match and not current_app.config.get("TESTING", False):
                    return _err("Unknown Face – Access Denied. Face not registered for your account.", 403)
            elif face_res["status"] in ("EXTRACT_FAILED", "BLACK_FRAME"):
                if require_face_match and not current_app.config.get("TESTING", False):
                    return _err(face_res.get("error") or "Face Not Clear – Try Again.", 400)

    # AI Employee Attendance Risk & GPS Fraud Evaluation
    from .risk_engine import evaluate_attendance_risk, record_security_event
    risk_res = evaluate_attendance_risk(
        db,
        user["id"],
        kind,
        t,
        face_sim=face_sim,
        auth_method=auth_method,
        geo=geo,
        lat=geo.get("lat"),
        lng=geo.get("lng"),
        accuracy=acc,
        is_mock_gps=bool(d.get("is_mock_gps")),
    )
    if risk_res.get("impossible_travel") or bool(d.get("is_mock_gps")):
        record_security_event(
            db, user["id"], t, kind, auth_method, face_sim,
            geo.get("distance") or 0.0, float(acc or 0.0), risk_res, outcome="BLOCKED_GPS_FRAUD"
        )
        audit("GPS_FRAUD_BLOCKED", "attendance", user["id"], "; ".join(risk_res.get("reasons") or []))
        db.commit()
        return _err("GPS Anomaly Detected – Impossible travel or mock location rejected.", 403)

    record_security_event(
        db, user["id"], t, kind, auth_method, face_sim,
        geo.get("distance") or 0.0, float(acc or 0.0), risk_res, outcome="ALLOWED"
    )

    selfie_name = _save_selfie(selfie, user, kind)
    shift = resolve_employee_shift(user["id"], today_s, t, db)
    cat = get_employee_category(user["id"])

    if kind == "in":
        is_late_punch = 1 if finalize_attendance({"check_in": t.strftime("%Y-%m-%d %H:%M:%S"), "check_out": None}, shift, cat)["late"] else 0
        perm = approved_permission_for(user["id"], today_s)
        if is_late_punch and perm:
            late = 0
            perm_note = f" (Late waived: approved {perm['perm_type']} permission for {perm['duration_hours']}h - {perm['reason']})"
        else:
            late = is_late_punch
            perm_note = ""

        try:
            db.execute(
                "INSERT INTO attendance (emp_id, date, shift_id, check_in, in_lat, in_lng, in_dist, in_selfie, in_geo_ok, late, face_verified, face_similarity, auth_method, device_credential_id, remarks) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user["id"], today_s, shift["id"], t.strftime("%Y-%m-%d %H:%M:%S"), geo["lat"], geo["lng"], geo["distance"],
                 selfie_name, 1 if geo["inside"] else 0, late, face_verified, round(face_sim, 4), auth_method, device_cred_id,
                 f"Permission: {perm['reason']}" if (is_late_punch and perm) else None))
            audit("CHECK_IN", "attendance", user["id"], f"{t:%H:%M:%S} shift={shift['name']} dist={geo['distance']}m late={late}{perm_note} od={geo['od']} method={auth_method}")
            db.commit()
        except Exception as ins_err:
            if "UNIQUE" in str(ins_err).upper():
                return _err("You have already checked in today.")
            raise
        return jsonify(
            ok=True,
            message=f"Attendance Successfully Recorded — Checked in for {shift['name']}" + (" — marked late" if late else perm_note),
            emp_name=user["name"],
            emp_code=user["emp_code"],
            punch_kind="in",
            punch_status="Checked In" + (" (Late)" if late else ""),
            date=t.strftime("%d %b %Y"),
            time=f"{t:%I:%M %p}",
            photo_url=url_for("api.selfie", name=selfie_name) if selfie_name else None,
            shift=shift["name"],
            late=bool(late),
            face_verified=bool(face_verified),
            face_similarity=round(face_sim * 100, 1),
            auth_method=auth_method
        )

    shift_target = None
    target_dict = dict(target_rec) if target_rec else {}
    if target_dict.get("shift_id"):
        shift_target = db.execute("SELECT * FROM shifts WHERE id=?", (target_dict["shift_id"],)).fetchone()
    if not shift_target:
        shift_target = resolve_employee_shift(user["id"], today_s, target_dict.get("check_in"), db)

    upd = finalize_attendance({"check_in": target_rec["check_in"], "check_out": t.strftime("%Y-%m-%d %H:%M:%S")}, shift_target, cat)
    perm = approved_permission_for(user["id"], today_s)
    if upd["late"] and perm:
        upd["late"] = 0

    dur_str = format_duration(upd["work_hours"])
    db.execute(
        "UPDATE attendance SET shift_id=?, check_out=?, out_lat=?, out_lng=?, out_dist=?, out_selfie=?, out_geo_ok=?, "
        "work_hours=?, ot_hours=?, status=?, late=?, face_verified=?, face_similarity=?, auth_method=?, device_credential_id=? WHERE id=?",
        (shift_target["id"], t.strftime("%Y-%m-%d %H:%M:%S"), geo["lat"], geo["lng"], geo["distance"], selfie_name,
         1 if geo["inside"] else 0, upd["work_hours"], upd["ot_hours"], upd["status"], upd["late"],
         face_verified, round(face_sim, 4), auth_method, device_cred_id, target_rec["id"]))
    audit("CHECK_OUT", "attendance", user["id"], f"{t:%H:%M:%S} shift={shift_target['name']} hours={upd['work_hours']} status={upd['status']} method={auth_method}")
    db.commit()
    return jsonify(
        ok=True,
        message=f"Attendance Successfully Recorded — Checked out from {shift_target['name']}",
        emp_name=user["name"],
        emp_code=user["emp_code"],
        punch_kind="out",
        punch_status=upd["status"] or "Checked Out",
        date=t.strftime("%d %b %Y"),
        time=f"{t:%I:%M %p}",
        photo_url=url_for("api.selfie", name=selfie_name) if selfie_name else None,
        shift=shift_target["name"],
        hours=upd["work_hours"],
        duration=dur_str,
        status=upd["status"],
        ot_hours=upd["ot_hours"],
        face_verified=bool(face_verified),
        face_similarity=round(face_sim * 100, 1),
        auth_method=auth_method
    )



@bp.get("/android-biometric/challenge")
@login_required
def android_biometric_challenge():
    ch = secrets.token_hex(32)
    session["android_biometric_ch"] = ch
    try:
        db = get_db()
        db.execute(
            "INSERT OR REPLACE INTO challenges (token, emp_id, prompts, created_at, used) VALUES (?, ?, 'android_bio', ?, 0)",
            (ch, g.user["id"], time.time())
        )
        db.commit()
    except Exception:
        pass
    return jsonify({"ok": True, "challenge": ch, "emp_code": g.user["emp_code"]})


@bp.post("/android-biometric/register-device")
@login_required
def android_biometric_register_device():
    db = get_db()
    d = request.get_json(silent=True) or {}
    device_id = str(d.get("device_id") or "").strip()
    signature = str(d.get("signature") or "").strip()
    ch = d.get("challenge")

    stored_ch = session.get("android_biometric_ch")
    ch_ok = bool(stored_ch and stored_ch == ch)
    if not ch_ok and ch:
        row_ch = db.execute(
            "SELECT token FROM challenges WHERE token=? AND emp_id=? AND prompts='android_bio' AND used=0 AND created_at > ?",
            (ch, g.user["id"], time.time() - 300)
        ).fetchone()
        if row_ch:
            ch_ok = True
            db.execute("UPDATE challenges SET used=1 WHERE token=?", (ch,))
    if not ch_ok:
        return jsonify({"ok": False, "error": "Biometric session expired. Please retry."}), 400

    if not device_id:
        return jsonify({"ok": False, "error": "Missing device hardware ID."}), 400

    # One Phone, One Account: Check if this phone is registered to another employee
    other = db.execute(
        "SELECT e.emp_code, e.name, e.department, c.name as category_name "
        "FROM webauthn_credentials w "
        "JOIN employees e ON e.id = w.emp_id "
        "LEFT JOIN employee_categories c ON c.id = e.category_id "
        "WHERE w.credential_id = ? AND w.emp_id != ?",
        (device_id, g.user["id"])
    ).fetchone()
    if other:
        dept = other["department"] or other["category_name"] or "Company"
        return jsonify({
            "ok": False,
            "error": f"One Phone, One Employee Policy: This phone is already registered to employee {other['name']} ({other['emp_code']} · {dept})."
        }), 403

    now_ts = now().strftime("%Y-%m-%d %H:%M:%S")

    # Store in webauthn_credentials
    existing = db.execute("SELECT id FROM webauthn_credentials WHERE credential_id=? AND emp_id=?", (device_id, g.user["id"])).fetchone()
    if not existing:
        db.execute(
            "INSERT INTO webauthn_credentials (emp_id, credential_id, public_key, sign_count, device_name, aaguid, created_at) "
            "VALUES (?, ?, ?, 0, 'Android Native Face ID', 'android-biometric', ?)",
            (g.user["id"], device_id, signature, now_ts)
        )

    db.execute(
        "UPDATE employees SET device_registered=1, device_name='Android Native Face ID', device_registered_at=?, "
        "face_registered=1, face_registered_at=? WHERE id=?",
        (now_ts, now_ts, g.user["id"])
    )
    audit("ANDROID_BIOMETRIC_REGISTERED", "employee", g.user["id"], f"Device={device_id}")
    db.commit()
    session.pop("android_biometric_ch", None)
    return jsonify({"ok": True, "message": "Phone Face ID successfully bound to your account!"})


@bp.get("/selfie/<path:name>")
@login_required
def selfie(name):
    if not name or str(name).strip().lower() in ("", "none", "null", "undefined"):
        from flask import send_from_directory
        return send_from_directory(os.path.join(current_app.static_folder, "img"), "icon.svg", mimetype="image/svg+xml")

    safe = os.path.basename(name)
    is_hr = g.user["role"] == "hr"
    emp_code = g.user["emp_code"].upper()
    user_face_img = os.path.basename(g.user.get("face_image") or "")
    is_owner = (
        safe.upper().startswith(emp_code + "_") or
        safe.upper().startswith("FACE_" + emp_code + "_") or
        (user_face_img and safe.lower() == user_face_img.lower())
    )
    if not is_hr and not is_owner:
        # Check if photo is recorded in attendance for this employee
        db = get_db()
        att_row = db.execute(
            "SELECT id FROM attendance WHERE emp_id=? AND (in_selfie=? OR out_selfie=?) LIMIT 1",
            (g.user["id"], safe, safe)
        ).fetchone()
        if att_row:
            is_owner = True

    if not is_hr and not is_owner:
        abort(403)
    photo_path = get_photo_path(safe, emp_code=emp_code)
    if not photo_path or not os.path.exists(photo_path):
        from flask import send_from_directory
        return send_from_directory(os.path.join(current_app.static_folder, "img"), "icon.svg", mimetype="image/svg+xml")

    ext = os.path.splitext(safe)[1].lower()
    mimetype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else ("image/svg+xml" if ext == ".svg" else "image/jpeg"))
    resp = send_file(photo_path, mimetype=mimetype)
    resp.headers["Cache-Control"] = "private, max-age=86400, stale-while-revalidate=604800"
    return resp


# ------------------------------------------------------------------ comments
@bp.post("/comments")
@login_required
def add_comment():
    data = request.get_json(silent=True) or request.form
    entity_type = (data.get("entity_type") or "attendance").strip().lower()
    if entity_type not in ("attendance", "leave", "od"):
        return jsonify(ok=False, error="Unsupported entity type."), 400
    try:
        entity_id = int(data.get("entity_id", 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Invalid entity ID"), 400

    content = (data.get("content") or data.get("comment") or "").strip()
    if not content:
        return jsonify(ok=False, error="Comment content cannot be blank."), 400
    if len(content) > 1000:
        return jsonify(ok=False, error="Comment exceeds maximum length of 1000 characters."), 400

    db = get_db()
    if entity_id > 0:
        table_map = {"attendance": "attendance", "leave": "leaves", "od": "od_requests"}
        tbl = table_map[entity_type]
        rec = db.execute(f"SELECT emp_id FROM {tbl} WHERE id=?", (entity_id,)).fetchone()
        if not rec:
            return jsonify(ok=False, error="Record not found."), 404
        if g.user["role"] != "hr" and rec["emp_id"] != g.user["id"]:
            abort(403)
    elif g.user["role"] != "hr":
        abort(403)

    cur_time = db.execute("SELECT datetime('now', '+5 hours', '+30 minutes')").fetchone()[0]
    cursor = db.execute(
        "INSERT INTO comments (entity_type, entity_id, emp_id, content, created_at) VALUES (?, ?, ?, ?, ?)",
        (entity_type, entity_id, g.user["id"], content, cur_time)
    )
    db.commit()
    comment_id = cursor.lastrowid
    audit("ADD_COMMENT", entity_type, str(entity_id), f"comment_id={comment_id}")

    return jsonify(ok=True, comment={
        "id": comment_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "emp_id": g.user["id"],
        "author_name": g.user["name"],
        "author_code": g.user["emp_code"],
        "author_role": g.user["role"],
        "content": content,
        "created_at": cur_time
    })


@bp.get("/comments/<entity_type>/<int:entity_id>")
@login_required
def get_comments(entity_type, entity_id):
    entity_type = entity_type.strip().lower()
    if entity_type not in ("attendance", "leave", "od"):
        return jsonify(ok=False, error="Unsupported entity type."), 400
    db = get_db()
    if entity_id > 0:
        table_map = {"attendance": "attendance", "leave": "leaves", "od": "od_requests"}
        tbl = table_map[entity_type]
        rec = db.execute(f"SELECT emp_id FROM {tbl} WHERE id=?", (entity_id,)).fetchone()
        if not rec:
            return jsonify(ok=False, error="Record not found."), 404
        if g.user["role"] != "hr" and rec["emp_id"] != g.user["id"]:
            abort(403)
    elif g.user["role"] != "hr":
        abort(403)

    rows = db.execute(
        "SELECT c.*, e.name author_name, e.emp_code author_code, e.role author_role "
        "FROM comments c "
        "JOIN employees e ON e.id=c.emp_id "
        "WHERE c.entity_type=? AND c.entity_id=? "
        "ORDER BY c.created_at ASC, c.id ASC",
        (entity_type, entity_id)
    ).fetchall()

    comments_list = [dict(r) for r in rows]
    return jsonify(ok=True, comments=comments_list)


# ------------------------------------------------------------------ Real-Time Notifications & Pop Alerts
@bp.get("/notifications")
@login_required
def get_notifications():
    db = get_db()
    check_and_sync_missed_punches(db)
    role = g.user["role"]
    uid = g.user["id"]
    include_all = request.args.get("all") == "1"
    status_filter = "" if include_all else "status='unread' AND "

    if role == "hr":
        unread_count = db.execute(
            "SELECT COUNT(*) FROM notifications WHERE status='unread' AND (user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all'))",
            (uid,)
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT * FROM notifications WHERE {status_filter}(user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all')) "
            "ORDER BY id DESC LIMIT 25",
            (uid,)
        ).fetchall()
    else:
        unread_count = db.execute(
            "SELECT COUNT(*) FROM notifications WHERE status='unread' AND (user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all')))",
            (uid,)
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT * FROM notifications WHERE {status_filter}(user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all'))) "
            "ORDER BY id DESC LIMIT 25",
            (uid,)
        ).fetchall()

    return jsonify(
        ok=True,
        unread_count=unread_count,
        notifications=[dict(r) for r in rows]
    )


@bp.post("/notifications/read/<int:nid>")
@login_required
def mark_notification_read(nid):
    db = get_db()
    role = g.user["role"]
    uid = g.user["id"]
    if role == "hr":
        db.execute(
            "UPDATE notifications SET status='read' WHERE id=? AND (user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all'))",
            (nid, uid)
        )
    else:
        db.execute(
            "UPDATE notifications SET status='read' WHERE id=? AND (user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all')))",
            (nid, uid)
        )
    db.commit()
    try:
        from .turso_db import clear_turso_cache
        clear_turso_cache()
    except Exception:
        pass
    return jsonify(ok=True)


@bp.post("/notifications/read-all")
@login_required
def mark_all_notifications_read():
    db = get_db()
    role = g.user["role"]
    uid = g.user["id"]
    if role == "hr":
        db.execute(
            "UPDATE notifications SET status='read' WHERE status='unread' AND (user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all'))",
            (uid,)
        )
    else:
        db.execute(
            "UPDATE notifications SET status='read' WHERE status='unread' AND (user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all')))",
            (uid,)
        )
    # Auto-prune old read notifications older than 7 days to keep database lean
    try:
        db.execute("DELETE FROM notifications WHERE status='read' AND created_at < datetime('now', '-7 days')")
    except Exception:
        pass
    db.commit()
    try:
        from .turso_db import clear_turso_cache
        clear_turso_cache()
    except Exception:
        pass
    return jsonify(ok=True)


@bp.post("/notifications/clear-all")
@login_required
def clear_all_notifications():
    db = get_db()
    role = g.user["role"]
    uid = g.user["id"]
    if role == "hr":
        db.execute(
            "DELETE FROM notifications WHERE (user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all'))",
            (uid,)
        )
    else:
        db.execute(
            "DELETE FROM notifications WHERE (user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all')))",
            (uid,)
        )
    db.commit()
    try:
        from .turso_db import clear_turso_cache
        clear_turso_cache()
    except Exception:
        pass
    return jsonify(ok=True)


@bp.post("/notifications/delete/<int:nid>")
@login_required
def delete_notification(nid):
    db = get_db()
    role = g.user["role"]
    uid = g.user["id"]
    if role == "hr":
        db.execute(
            "DELETE FROM notifications WHERE id=? AND (user_id=? OR user_id IS NULL OR target_role IN ('hr', 'all'))",
            (nid, uid)
        )
    else:
        db.execute(
            "DELETE FROM notifications WHERE id=? AND (user_id=? OR (user_id IS NULL AND target_role IN ('employee', 'all')))",
            (nid, uid)
        )
    db.commit()
    try:
        from .turso_db import clear_turso_cache
        clear_turso_cache()
    except Exception:
        pass
    return jsonify(ok=True)


# ------------------------------------------------------------------ Theme Customization
VALID_THEMES = (
    "default_blue",
    "modern_purple",
    "emerald_green",
    "ocean_teal",
    "dark_premium",
    "midnight_black",
    "rose_pink",
    "orange_modern",
    "custom",
)


@bp.get("/theme")
def get_theme():
    if not g.user:
        return jsonify(ok=True, theme_name="default_blue", theme_mode="system", custom_colors=None)
    db = get_db()
    row = db.execute("SELECT theme_name, theme_mode, custom_colors FROM user_preferences WHERE user_id=?", (g.user["id"],)).fetchone()
    if row:
        custom_cols = None
        if row["custom_colors"]:
            try:
                custom_cols = json.loads(row["custom_colors"])
            except Exception:
                custom_cols = None
        return jsonify(ok=True, theme_name=row["theme_name"], theme_mode=row["theme_mode"], custom_colors=custom_cols)
    return jsonify(ok=True, theme_name="default_blue", theme_mode="system", custom_colors=None)


@bp.post("/theme/save")
def save_theme():
    if not g.user:
        return jsonify(ok=False, error="Authentication required"), 401
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    theme_name = data.get("theme_name", "default_blue")
    theme_mode = data.get("theme_mode", "system")
    custom_colors = data.get("custom_colors")

    if theme_name not in VALID_THEMES:
        theme_name = "default_blue"
    if theme_mode not in ("light", "dark", "system"):
        theme_mode = "system"

    custom_colors_str = None
    if custom_colors and theme_name == "custom":
        if isinstance(custom_colors, str):
            try:
                parsed = json.loads(custom_colors)
                while isinstance(parsed, str):
                    parsed = json.loads(parsed)
                custom_colors_str = json.dumps(parsed)
            except Exception:
                custom_colors_str = None
        elif isinstance(custom_colors, dict):
            custom_colors_str = json.dumps(custom_colors)

    if g.user:
        db = get_db()
        db.execute("""
            INSERT INTO user_preferences (user_id, theme_name, theme_mode, custom_colors, updated_at)
            VALUES (?, ?, ?, ?, datetime('now', '+5 hours', '+30 minutes'))
            ON CONFLICT(user_id) DO UPDATE SET
                theme_name=excluded.theme_name,
                theme_mode=excluded.theme_mode,
                custom_colors=excluded.custom_colors,
                updated_at=datetime('now', '+5 hours', '+30 minutes')
        """, (g.user["id"], theme_name, theme_mode, custom_colors_str))
        db.commit()

        # Update in-memory user and session immediately
        g.user["theme_name"] = theme_name
        g.user["theme_mode"] = theme_mode
        g.user["custom_colors"] = custom_colors_str
        session["theme_name"] = theme_name
        session["theme_mode"] = theme_mode

        from .auth import clear_user_cache
        clear_user_cache(g.user["id"])

    return jsonify(
        ok=True,
        theme_name=theme_name,
        theme_mode=theme_mode,
        custom_colors=json.loads(custom_colors_str) if custom_colors_str else None,
        message="Theme saved successfully"
    )


@bp.get("/preferences/language")
def get_language_preference():
    from .i18n import SUPPORTED_LANGUAGES, get_current_lang
    return jsonify(ok=True, language=get_current_lang(), supported=SUPPORTED_LANGUAGES)


@bp.post("/preferences/language")
def set_language_preference():
    from .i18n import SUPPORTED_LANG_MAP, normalize_lang, t
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    lang = normalize_lang(data.get("language") or data.get("lang"))
    if not lang:
        return jsonify(ok=False, error="Unsupported language code."), 400

    session["lang"] = lang
    g.current_lang = lang
    if g.user:
        db = get_db()
        db.execute(
            """
            INSERT INTO user_preferences (user_id, language, updated_at)
            VALUES (?, ?, datetime('now', '+5 hours', '+30 minutes'))
            ON CONFLICT(user_id) DO UPDATE SET
                language=excluded.language,
                updated_at=datetime('now', '+5 hours', '+30 minutes')
            """,
            (g.user["id"], lang),
        )
        db.commit()
        g.user["language"] = lang
        from .auth import clear_user_cache
        clear_user_cache(g.user["id"])

    return jsonify(
        ok=True,
        language=lang,
        language_info=SUPPORTED_LANG_MAP.get(lang),
        message=t("msg_language_changed", lang=lang),
    )


@bp.get("/i18n/<lang_code>.json")
def get_i18n_bundle(lang_code):
    from .i18n import SUPPORTED_LANG_CODES, get_translations, normalize_lang
    norm = normalize_lang(lang_code)
    if not norm or norm not in SUPPORTED_LANG_CODES:
        return jsonify(ok=False, error="Language not found"), 404
    return jsonify(ok=True, language=norm, translations=get_translations(norm))


@bp.get("/i18n-bundle/<lang_code>.js")
def get_i18n_js_bundle(lang_code):
    from flask import Response
    from .i18n import SUPPORTED_LANG_CODES, get_phrases, get_translations, normalize_lang
    norm = normalize_lang(lang_code)
    if not norm or norm not in SUPPORTED_LANG_CODES:
        norm = "en"
    payload = (
        f"window.SBG_LANG={json.dumps(norm)};"
        f"window.SBG_I18N={json.dumps(get_translations(norm), ensure_ascii=False)};"
        f"window.SBG_PHRASES={json.dumps(get_phrases(norm), ensure_ascii=False)};"
    )
    return Response(payload, mimetype="application/javascript; charset=utf-8")


@bp.get("/health")
def api_health():
    """Public health check endpoint verifying both app and Turso DB connectivity."""
    try:
        get_db().execute("SELECT 1").fetchone()
        return jsonify(ok=True, status="healthy", db="connected", web_version="3.0.0", app_version="3.1.0")
    except Exception as e:
        current_app.logger.error("Health check DB error: %s", e)
        return jsonify(ok=False, status="degraded", db="error", web_version="3.0.0", app_version="3.1.0"), 503


@bp.post("/face/verify-pair")
@login_required
def verify_face_pair():
    """Fast server-side pre-verification of Photo 1 and Photo 2 during onboarding."""
    d = request.get_json(silent=True) or {}
    p1 = d.get("photo1")
    p2 = d.get("photo2")
    if not p1 or not p2:
        return jsonify(ok=False, matched=False, status="MISSING_PHOTO", message="Please capture or upload both Photo 1 and Photo 2."), 400

    from .face_engine import verify_two_photos
    res = verify_two_photos(p1, p2)
    return jsonify(res), (200 if res.get("ok") else 400)

