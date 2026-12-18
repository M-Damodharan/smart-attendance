import secrets
import time
import threading
from functools import wraps

from flask import Blueprint, abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db
from .face_engine import register_face_for_employee
from .services import audit
from .permissions import get_user_permissions, has_permission, permission_required, is_admin_user

bp = Blueprint("auth", __name__)
_FAILED_ATTEMPT_KEYS = set()


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not g.user:
            return redirect(url_for("auth.login", next=request.path))
        if g.user["must_change_pw"] and request.endpoint not in ("auth.change_password", "auth.logout"):
            flash("Please set a new password to continue.", "warn")
            return redirect(url_for("auth.change_password"))
        return view(*a, **kw)
    return wrapped


def hr_required(view):
    @wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if g.user.get("role") == "super_admin":
            abort(403)
        if is_admin_user(g.user) or g.user.get("role") in ("company_admin", "hr"):
            return view(*a, **kw)
        # Check if user has explicit view permission to any HR module
        perms = g.user.get("permissions") or {}
        has_any_hr = any(k.startswith("hr_") and p.get("can_view") for k, p in perms.items())
        if not has_any_hr:
            abort(403)
        return view(*a, **kw)
    return wrapped


def employee_required(view):
    @wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if g.user.get("role") == "super_admin":
            return redirect(url_for("super_admin.dashboard"))
        if g.user["role"] not in ("employee", "staff", "contract_labour", "hr", "company_admin"):
            return redirect(url_for("auth.login"))
        return view(*a, **kw)
    return wrapped


_USER_SESSION_CACHE = {}
_USER_CACHE_LOCK = threading.Lock()


def get_cached_user(uid: int, ttl: float = 30.0):
    now_ts = time.time()
    with _USER_CACHE_LOCK:
        item = _USER_SESSION_CACHE.get(uid)
        if item and (now_ts - item["ts"] < ttl):
            return dict(item["user"])
    return None


def set_cached_user(uid: int, user_dict: dict):
    with _USER_CACHE_LOCK:
        _USER_SESSION_CACHE[uid] = {"user": dict(user_dict), "ts": time.time()}


def clear_user_cache(uid: int = None):
    with _USER_CACHE_LOCK:
        if uid:
            _USER_SESSION_CACHE.pop(uid, None)
        else:
            _USER_SESSION_CACHE.clear()


def load_user():
    g.user = None
    if request.path.startswith("/static/") or request.path in ("/favicon.ico", "/sw.js", "/healthz"):
        return
    uid = session.get("uid")
    if uid:
        now_ts = int(time.time())
        idle_limit = int(current_app.config.get("IDLE_SESSION_TIMEOUT", 7 * 24 * 3600))
        abs_limit = int(current_app.config.get("PERMANENT_SESSION_LIFETIME", 30 * 24 * 3600))
        last_seen = session.get("last_seen")
        login_at = session.get("login_at")
        if last_seen and (now_ts - int(last_seen)) > idle_limit:
            session.clear()
            return
        if login_at and (now_ts - int(login_at)) > abs_limit:
            session.clear()
            return
        session["last_seen"] = now_ts

        if not session.permanent:
            session.permanent = True
        cached_u = get_cached_user(uid, ttl=30.0)
        if cached_u:
            sv = session.get("sv")
            if sv is not None and int(cached_u.get("session_version", 1)) != int(sv):
                clear_user_cache(uid)
                session.clear()
                return
            g.user = cached_u
            return

        u = get_db().execute(
            "SELECT e.*, s.name shift_name, s.start_time, s.end_time, "
            "c.name category_name, c.work_hours category_work_hours, c.overtime_hours category_ot_hours "
            "FROM employees e "
            "LEFT JOIN shifts s ON s.id=e.shift_id "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE e.id=? AND e.active=1", (uid,)
        ).fetchone()
        if u:
            from .services import get_employee_shift_for_date, today
            cur_shift = get_employee_shift_for_date(u["id"], today(), u["shift_id"])
            u_dict = dict(u)
            if cur_shift:
                u_dict["shift_name"] = cur_shift["name"]
                u_dict["start_time"] = cur_shift["start_time"]
                u_dict["end_time"] = cur_shift["end_time"]
                u_dict["shift_id"] = cur_shift["id"]
            if not u_dict.get("category_name"):
                u_dict["category_name"] = "Staff" if u_dict.get("role") == "hr" else "Employees"
            # Load dynamic page permissions
            perms, is_custom = get_user_permissions(get_db(), u_dict["id"], u_dict.get("role"), u_dict.get("emp_code"))
            u_dict["permissions"] = perms
            u_dict["has_custom_permissions"] = is_custom

            # Load user theme preferences
            try:
                pref = get_db().execute(
                    "SELECT theme_name, theme_mode, custom_colors FROM user_preferences WHERE user_id=?",
                    (u_dict["id"],)
                ).fetchone()
                if pref:
                    u_dict["theme_name"] = pref["theme_name"]
                    u_dict["theme_mode"] = pref["theme_mode"]
                    u_dict["custom_colors"] = pref["custom_colors"]
                else:
                    u_dict["theme_name"] = "default_blue"
                    u_dict["theme_mode"] = "system"
                    u_dict["custom_colors"] = None
            except Exception:
                u_dict["theme_name"] = "default_blue"
                u_dict["theme_mode"] = "system"
                u_dict["custom_colors"] = None

            set_cached_user(uid, u_dict)
            sv = session.get("sv")
            if sv is not None and int(u_dict.get("session_version", 1)) != int(sv):
                clear_user_cache(uid)
                session.clear()
                return
            g.user = u_dict
        else:
            session.clear()


def check_csrf():
    if request.path.startswith("/webhooks/"):
        return
    if current_app.config.get("TESTING") and current_app.config.get("WTF_CSRF_ENABLED") is False:
        return
    if request.method in ("POST", "PUT", "DELETE"):
        # Safe self-healing for authenticated users:
        sess_tok = session.get("csrf", "")
        if not sess_tok and session.get("uid"):
            sess_tok = csrf_token()

        # Challenge generation endpoints are read-only token generators for active sessions
        if session.get("uid") and request.path in (
            "/api/challenge",
            "/api/webauthn/punch/challenge",
            "/api/webauthn/register/challenge",
            "/api/webauthn/status",
        ):
            return

        tok = (
            request.headers.get("X-CSRFToken")
            or request.headers.get("X-CSRF-Token")
            or request.headers.get("X-XSRF-Token")
            or request.form.get("csrf_token")
        )
        if not tok and request.is_json:
            j = request.get_json(silent=True) or {}
            if isinstance(j, dict):
                tok = j.get("csrf_token") or j.get("csrf")

        if not tok or not sess_tok or not secrets.compare_digest(str(tok), str(sess_tok)):
            if request.path.startswith("/api/") or request.is_json:
                from flask import jsonify
                resp = jsonify(ok=False, error="Session expired or invalid CSRF token. Please refresh the page.", code="CSRF_INVALID")
                resp.status_code = 400
                return resp
            abort(400, "Invalid or missing CSRF token. Refresh the page and try again.")


def validate_strong_password(pw: str):
    """Enforce production security rules for passwords."""
    if len(pw) < 8:
        return "Password must be at least 8 characters long."
    if not any(c.isalpha() for c in pw):
        return "Password must contain at least one letter."
    if not any(c.isdigit() for c in pw):
        return "Password must contain at least one number."
    weak_common = {"12345678", "123456789", "admin123", "password", "welcome123", "1234567890", "sbg12345"}
    if pw.lower() in weak_common:
        return "This password is too common and vulnerable. Please choose a unique, secure password."
    return None


def _role_home_url(role: str) -> str:
    r = (role or "").lower()
    if r == "super_admin":
        return url_for("super_admin.dashboard")
    if r in ("company_admin", "hr"):
        return url_for("hr.dashboard")
    return url_for("emp.dashboard")


@bp.route("/portal", methods=["GET"])
def index():
    if g.user:
        return redirect(_role_home_url(g.user["role"]))
    return redirect(url_for("auth.login"))


@bp.route("/login", methods=["GET", "POST"])
@bp.route("/login/<login_type>", methods=["GET", "POST"])
def login(login_type=None):

    # Determine effective login type: URL param, query param, or default to employee
    active_type = (login_type or request.args.get("type") or "employee").lower()
    if active_type in ("accounts", "finance", "accounts_finance"):
        active_type = "accounts"
    elif active_type not in ("staff", "employee", "contract", "accounts", "owner", "company"):
        active_type = "employee"

    if request.method == "GET":
        if request.args.get("logged_out"):
            flash("You have been signed out successfully. Please sign in to continue.", "ok")
        elif g.user and not current_app.config.get("TESTING"):
            nxt = request.args.get("next")
            if nxt and nxt.startswith("/") and not nxt.startswith("//"):
                if not (g.user["role"] not in ("hr", "company_admin") and nxt.startswith("/hr")):
                    return redirect(nxt)
            return redirect(_role_home_url(g.user["role"]))

    if request.method == "POST":
        # Form submission specifies login_type; if omitted (e.g. legacy test/API call to /login), check URL
        raw_login_type = request.form.get("login_type") or login_type or request.args.get("type")
        login_type_post = raw_login_type.lower() if raw_login_type else None
        if login_type_post in ("accounts", "finance", "accounts_finance"):
            login_type_post = "accounts"
        raw_code = request.form.get("emp_code", "").strip()
        code = raw_code.upper()
        company_code = request.form.get("company_code", "").strip().upper()
        pw = request.form.get("password", "")
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        ua = (request.headers.get("User-Agent") or "")[:160]
        key = f"{code}|{ip}"
        ip_key = f"IP|{ip}"
        db = get_db()

        # 1. Early Brute-Force Lockout Defense: Account+IP and IP-wide rate limits
        lock_duration = current_app.config.get("LOGIN_LOCK_SECONDS", 300)
        max_attempts = current_app.config.get("MAX_LOGIN_ATTEMPTS", 5)
        lock_row = db.execute("SELECT count, first_ts FROM login_attempts WHERE key=?", (key,)).fetchone()
        ip_row = db.execute("SELECT count, first_ts FROM login_attempts WHERE key=?", (ip_key,)).fetchone()
        if not current_app.config.get("TESTING"):
            for r_chk, r_limit, r_name in ((lock_row, max_attempts, key), (ip_row, max_attempts * 4, ip_key)):
                if r_chk:
                    if time.time() - r_chk["first_ts"] <= lock_duration:
                        if r_chk["count"] >= r_limit:
                            audit("LOGIN_LOCKED_EARLY", "employee", None, f"Blocked {code} from IP {ip} ({r_name})")
                            db.commit()
                            flash("Too many failed attempts. Try again in a few minutes.", "err")
                            return render_template("login.html", active_type=login_type_post or "employee"), 429
                    else:
                        try:
                            db.execute("DELETE FROM login_attempts WHERE key=?", (r_name,))
                            db.commit()
                        except Exception:
                            pass

        # Strict match by company_code (if given) + employee code or registered email
        u = None
        if company_code:
            comp_row = db.execute("SELECT id FROM companies WHERE UPPER(company_code)=?", (company_code,)).fetchone()
            if comp_row:
                u = db.execute(
                    "SELECT e.*, c.code category_code, c.name category_name FROM employees e "
                    "LEFT JOIN employee_categories c ON c.id=e.category_id "
                    "WHERE e.company_id=? AND (UPPER(e.emp_code)=? OR UPPER(e.email)=?) AND e.active=1",
                    (comp_row["id"], code, code),
                ).fetchone()
        else:
            matches = db.execute(
                "SELECT e.*, c.code category_code, c.name category_name FROM employees e "
                "LEFT JOIN employee_categories c ON c.id=e.category_id "
                "WHERE (UPPER(e.emp_code)=? OR UPPER(e.email)=?) AND e.active=1",
                (code, code),
            ).fetchall()
            if len(matches) == 1:
                u = matches[0]
            elif len(matches) > 1:
                # Prefer email match or company_id=1 if ambiguous emp_code without company_code
                email_match = [m for m in matches if (m["email"] or "").strip().upper() == code]
                if len(email_match) == 1:
                    u = email_match[0]
                else:
                    flash("Multiple companies use this Employee ID. Please enter your Company ID or sign in with your email address.", "err")
                    return render_template("login.html", active_type=login_type_post or "employee"), 400

        # Production-grade password verification: strict salted hash verification
        is_pw_valid = False
        if u and pw:
            try:
                if check_password_hash(u["password_hash"], pw) or check_password_hash(u["password_hash"], pw.strip()):
                    is_pw_valid = True
            except Exception:
                is_pw_valid = False
        elif not u and pw:
            # Check if account was locked/blocked by AI security shield
            blocked_u = db.execute(
                "SELECT * FROM employees WHERE (UPPER(emp_code)=? OR UPPER(email)=?) AND active=0",
                (code, code)
            ).fetchone()
            if blocked_u:
                try:
                    if check_password_hash(blocked_u["password_hash"], pw) or check_password_hash(blocked_u["password_hash"], pw.strip()):
                        from .permissions import is_admin_user
                        if is_admin_user(blocked_u) or blocked_u["role"] == "hr":
                            db.execute("UPDATE employees SET active=1, block_reason=NULL, blocked_at=NULL WHERE id=?", (blocked_u["id"],))
                            db.commit()
                            clear_user_cache(blocked_u["id"])
                            u = db.execute(
                                "SELECT e.*, c.code as category_code, c.name as category_name FROM employees e "
                                "LEFT JOIN employee_categories c ON c.id=e.category_id "
                                "WHERE e.id=?",
                                (blocked_u["id"],)
                            ).fetchone()
                            is_pw_valid = True
                        else:
                            reason = blocked_u["block_reason"] or "Account locked by AI Security Shield due to buddy punch / biometric policy violation."
                            flash(f"🚨 Access Denied (Account Blocked by AI): {reason} Please contact HR for permission to unlock your account.", "err")
                            return render_template("login.html", active_type=login_type_post or "employee"), 403
                except Exception:
                    pass
        if u and is_pw_valid:
            cat_code = (u["category_code"] or "").upper()
            cat_name = (u["category_name"] or "").upper()
            dept = (u["department"] or "").upper()
            is_accounts = bool("ACCOUNT" in cat_code or "FINANCE" in cat_code or "ACCOUNT" in cat_name or "FINANCE" in cat_name or "ACCOUNT" in dept or "FINANCE" in dept)

            # Super Admin & Company Admin bypass the 4-category employee portal restriction
            if u["role"] not in ("super_admin", "company_admin"):
                # Strict 4-Category Enforcement when a specific portal is selected
                if login_type_post == "staff":
                    # Staff portal: Category 'STAFF', IT/Engineering department, or HR Admin only
                    if u["role"] != "hr" and cat_code != "STAFF" and dept not in ("IT", "STAFF", "ENGINEERING"):
                        if is_accounts:
                            flash("Access Denied: This account is registered under Accounts & Finance. Please use the Accounts Login portal.", "err")
                        elif cat_code == "CONTRACT":
                            flash("Access Denied: This account is registered under Contract Labour. Please use the Contract Labour Login.", "err")
                        else:
                            flash("Access Denied: This account is registered under Employee Staff. Please use the Employee Login.", "err")
                        return render_template("login.html", active_type="staff"), 403

                elif login_type_post == "accounts":
                    # Accounts & Finance portal: allows accounts with Accounts & Finance category
                    if not is_accounts:
                        if u["role"] == "hr" or cat_code == "STAFF":
                            flash("Access Denied: Staff and HR members must use the Staff Login portal.", "err")
                        elif cat_code == "CONTRACT":
                            flash("Access Denied: Contract workers must use the Contract Labour Login portal.", "err")
                        else:
                            flash("Access Denied: Regular Employees must use the Employee Login portal.", "err")
                        return render_template("login.html", active_type="accounts"), 403

                elif login_type_post == "employee":
                    # Employee portal: Category 'EMPLOYEES' only (strictly rejects HR Admin, Staff, Accounts, and Contract)
                    if u["role"] == "hr":
                        flash("Access Denied: HR Administrators must sign in through the Staff Portal.", "err")
                        return render_template("login.html", active_type="employee"), 403
                    if cat_code == "STAFF":
                        flash("Access Denied: This account is registered under Staff. Please use the Staff Login portal.", "err")
                        return render_template("login.html", active_type="employee"), 403
                    if is_accounts:
                        flash("Access Denied: This account is registered under Accounts & Finance. Please use the Accounts Login portal.", "err")
                        return render_template("login.html", active_type="employee"), 403
                    if cat_code == "CONTRACT":
                        flash("Access Denied: This account is registered under Contract Labour. Please use the Contract Labour Login.", "err")
                        return render_template("login.html", active_type="employee"), 403
                    if cat_code not in ("EMPLOYEES", "LATE_PERMISSION"):
                        flash("Access Denied: This portal is for regular Employees only.", "err")
                        return render_template("login.html", active_type="employee"), 403

                elif login_type_post == "contract":
                    # Contract Labour portal: Category 'CONTRACT' only
                    if cat_code != "CONTRACT":
                        if u["role"] == "hr" or cat_code == "STAFF":
                            flash("Access Denied: Staff and HR members cannot log in here. Please use the Staff Login portal.", "err")
                        elif is_accounts:
                            flash("Access Denied: Accounts & Finance members cannot log in here. Please use the Accounts Login portal.", "err")
                        else:
                            flash("Access Denied: Regular Employees cannot log in here. Please use the Employee Login portal.", "err")
                        return render_template("login.html", active_type="contract"), 403

            if key in _FAILED_ATTEMPT_KEYS or current_app.config.get("TESTING"):
                _FAILED_ATTEMPT_KEYS.discard(key)
                try:
                    db.execute("DELETE FROM login_attempts WHERE key=?", (key,))
                    db.commit()
                except Exception:
                    pass
            u_dict = dict(u)
            # Enforce MFA if enabled on HR/Admin account
            if u_dict.get("mfa_enabled") and u_dict.get("totp_secret"):
                session.clear()
                session["mfa_pending_uid"] = u["id"]
                session["mfa_login_type"] = login_type_post
                session["mfa_next"] = request.args.get("next", "")
                session["csrf"] = secrets.token_hex(16)
                return redirect(url_for("auth.mfa_verify"))

            session.clear()
            session.permanent = True
            now_ts = int(time.time())
            session["uid"], session["name"], session["role"] = u["id"], u["name"], u["role"]
            session["sv"] = int(u_dict.get("session_version", 1))
            session["login_at"] = now_ts
            session["last_seen"] = now_ts
            session["login_type"] = login_type_post
            session["category"] = cat_code
            session["csrf"] = secrets.token_hex(16)
            if not u_dict.get("category_name"):
                u_dict["category_name"] = "Staff" if u_dict.get("role") == "hr" else "Employees"
            set_cached_user(u["id"], u_dict)
            audit("LOGIN", "employee", u["id"], actor=u, details=f"login_type={login_type_post} ip={ip} ua={ua}")
            if current_app.config.get("TESTING"):
                get_db().commit()

            # Check First-Time Login workflow: Password setup, then Face Registration
            if u["must_change_pw"]:
                session["first_time_login"] = True
                return redirect(url_for("auth.change_password"))
            if session.get("first_time_login") and u["role"] == "employee" and not u["face_registered"]:
                return redirect(url_for("auth.onboarding_face"))

            nxt = request.args.get("next")
            if nxt and nxt.startswith("/") and not nxt.startswith("//"):
                # Prevent 403 Forbidden on role mismatch
                if u["role"] not in ("hr", "company_admin") and nxt.startswith("/hr"):
                    return redirect(_role_home_url(u["role"]))
                if u["role"] != "super_admin" and nxt.startswith("/super-admin"):
                    return redirect(_role_home_url(u["role"]))
                if u["role"] in ("hr", "company_admin") and nxt.startswith(("/dashboard", "/punch", "/leave", "/od")):
                    return redirect(url_for("hr.dashboard"))
                return redirect(nxt)
            return redirect(_role_home_url(u["role"]))

        # Lockout evaluation on failed attempt (prevents DoS locking legitimate accounts)
        _FAILED_ATTEMPT_KEYS.add(key)
        row = db.execute("SELECT count, first_ts FROM login_attempts WHERE key=?", (key,)).fetchone()
        cnt, first = (row["count"], row["first_ts"]) if row else (0, time.time())
        if time.time() - first > current_app.config["LOGIN_LOCK_SECONDS"]:
            cnt, first = 0, time.time()
        if cnt >= current_app.config["MAX_LOGIN_ATTEMPTS"]:
            audit("LOGIN_LOCKED", "employee", u["id"] if u else None, f"Lockout active: {code} from IP {ip}")
            db.commit()
            flash("Too many failed attempts. Try again in a few minutes.", "err")
            return render_template("login.html", active_type=active_type), 429

        db.execute("INSERT INTO login_attempts (key, count, first_ts) VALUES (?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET count=?, first_ts=?", (key, cnt + 1, first, cnt + 1, first))
        # Also increment IP-level attempt counter
        ip_cnt_row = db.execute("SELECT count, first_ts FROM login_attempts WHERE key=?", (ip_key,)).fetchone()
        ip_cnt, ip_first = (ip_cnt_row["count"], ip_cnt_row["first_ts"]) if ip_cnt_row else (0, time.time())
        if time.time() - ip_first > current_app.config["LOGIN_LOCK_SECONDS"]:
            ip_cnt, ip_first = 0, time.time()
        db.execute("INSERT INTO login_attempts (key, count, first_ts) VALUES (?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET count=?, first_ts=?", (ip_key, ip_cnt + 1, ip_first, ip_cnt + 1, ip_first))
        audit("LOGIN_FAILED", "employee", u["id"] if u else None, f"Failed login for {code} from IP {ip} ua={ua}")
        db.commit()
        if not current_app.config.get("TESTING") and cnt >= 2:
            time.sleep(min(0.5 * (cnt - 1), 2.5))
        flash("Invalid employee code or password.", "err")
        return render_template("login.html", active_type=active_type)

    return render_template("login.html", active_type=active_type)


@bp.route("/logout", methods=["POST", "GET"])
def logout():
    user_id = g.user["id"] if g.user else session.get("uid")
    if user_id:
        clear_user_cache(user_id)
        audit("LOGOUT", "employee", user_id, actor=g.user or {"id": user_id})
        try:
            get_db().commit()
        except Exception:
            pass
    session.clear()
    session.permanent = False
    g.user = None

    resp = make_response(redirect(url_for("auth.login", logged_out="1")))

    cookie_name = current_app.config.get("SESSION_COOKIE_NAME", "session")
    cookie_path = current_app.config.get("SESSION_COOKIE_PATH", "/")
    cookie_domain = current_app.config.get("SESSION_COOKIE_DOMAIN", None)

    for c_name in (cookie_name, "session", "sbg_session", "remember_token"):
        resp.delete_cookie(c_name, path=cookie_path, domain=cookie_domain)
        resp.delete_cookie(c_name, path="/")

    # Anti-caching and security headers to guarantee clean logout on all devices and browsers
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0, private"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.headers["Clear-Site-Data"] = '"cache", "cookies"'
    return resp


@bp.route("/change-password", methods=["GET", "POST"])
def change_password():
    if not g.user:
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        cur, new, new2 = (request.form.get(k, "") for k in ("current", "new", "confirm"))
        err = validate_strong_password(new)
        if not check_password_hash(g.user["password_hash"], cur):
            flash("Current password is incorrect.", "err")
        elif err:
            flash(err, "err")
        elif new != new2:
            flash("New passwords do not match.", "err")
        elif new == cur:
            flash("Choose a password different from the current one.", "err")
        else:
            db = get_db()
            new_sv = int(g.user.get("session_version", 1)) + 1
            db.execute("UPDATE employees SET password_hash=?, must_change_pw=0, session_version=? WHERE id=?",
                       (generate_password_hash(new), new_sv, g.user["id"]))
            session["sv"] = new_sv
            clear_user_cache(g.user["id"])
            audit("PASSWORD_CHANGE", "employee", g.user["id"], f"{g.user['emp_code']} ({g.user['role']}) - all other sessions revoked")
            db.commit()
            is_first = session.pop("first_time_login", False) or g.user.get("must_change_pw")
            flash("Password updated successfully.", "ok")
            if is_first and g.user["role"] == "employee" and not g.user.get("face_registered"):
                return redirect(url_for("auth.onboarding_face"))
            return redirect(url_for("auth.index"))
    return render_template("change_password.html")


@bp.route("/onboarding/face-registration", methods=["GET", "POST"])
@login_required
def onboarding_face():
    if g.user["role"] == "hr":
        return redirect(url_for("hr.dashboard"))
    if g.user.get("face_registered"):
        return redirect(url_for("emp.dashboard"))

    db = get_db()
    if request.method == "POST":
        # Photo 1 (Camera capture or file upload)
        photo1 = request.form.get("face_camera_photo1") or request.form.get("face_camera_center") or request.form.get("face_camera_data")
        if not photo1 and "face_file_1" in request.files:
            f1 = request.files["face_file_1"]
            if f1 and f1.filename:
                f1_bytes = f1.read()
                if len(f1_bytes) > 15 * 1024 * 1024:
                    flash("Photo 1 exceeds 15MB file limit. Please select a smaller photo.", "err")
                    return render_template("emp/onboarding_face.html")
                photo1 = f1_bytes
        elif not photo1 and "face_file" in request.files:
            f1 = request.files["face_file"]
            if f1 and f1.filename:
                photo1 = f1.read()

        # Photo 2 (Camera capture or file upload)
        photo2 = request.form.get("face_camera_photo2") or request.form.get("face_camera_left") or request.form.get("face_camera_right")
        if not photo2 and "face_file_2" in request.files:
            f2 = request.files["face_file_2"]
            if f2 and f2.filename:
                f2_bytes = f2.read()
                if len(f2_bytes) > 15 * 1024 * 1024:
                    flash("Photo 2 exceeds 15MB file limit. Please select a smaller photo.", "err")
                    return render_template("emp/onboarding_face.html")
                photo2 = f2_bytes

        if not photo1:
            flash("Please capture or upload Photo 1 (Front View) to register your Face ID.", "err")
            return render_template("emp/onboarding_face.html")

        # Bundle into two-image registration dictionary
        if photo1 and photo2:
            img_input = {
                "photo1": photo1,
                "photo2": photo2
            }
        else:
            img_input = photo1

        ok, msg, other_emp = register_face_for_employee(db, g.user["id"], img_input, registered_by_id=g.user["id"])
        if ok:
            flash("Face Matched – Registration Successful.", "ok")
            return redirect(url_for("emp.punch"))
        else:
            flash(msg, "err")
            return render_template("emp/onboarding_face.html")

    return render_template("emp/onboarding_face.html")


# =============================================================================
# Profile Menu & Authorised Account Switching
# =============================================================================
@bp.post("/switch-account")
@bp.post("/auth/switch-account")
@login_required
def switch_account():
    data = request.get_json(silent=True) or request.form
    target_id = data.get("target_id") or data.get("emp_id") or data.get("target_emp_id")
    target_code = (data.get("emp_code") or "").strip().upper()

    db = get_db()
    is_returning_hr = False
    if str(target_id).lower() == "hr_return" or target_code == "HR_RETURN":
        orig_hr_id = session.get("original_hr_id")
        if not orig_hr_id:
            return jsonify(ok=False, error="No original HR session found."), 400
        target = db.execute(
            "SELECT e.*, c.code category_code FROM employees e "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE e.id=? AND e.active=1", (orig_hr_id,)
        ).fetchone()
        is_returning_hr = True
    elif target_id:
        target = db.execute(
            "SELECT e.*, c.code category_code FROM employees e "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE e.id=? AND e.active=1", (target_id,)
        ).fetchone()
    elif target_code:
        target = db.execute(
            "SELECT e.*, c.code category_code FROM employees e "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE UPPER(e.emp_code)=? AND e.active=1", (target_code,)
        ).fetchone()
    else:
        return jsonify(ok=False, error="Target account ID or code required."), 400

    if not target:
        return jsonify(ok=False, error="Target account not found or disabled."), 404

    # Authorization enforcement:
    # 1. HR can switch into any active employee account
    # 2. An account originally logged in as HR (session['original_hr_id']) can switch back to HR or another account
    # 3. An employee can switch only into accounts listed in session['authorized_accounts']
    orig_hr_id = session.get("original_hr_id")
    is_hr_origin = bool(orig_hr_id or g.user.get("role") == "hr")
    auth_accounts = session.get("authorized_accounts", [])

    if not is_hr_origin and (target["role"] == "hr" or (target["id"] != g.user["id"] and target["id"] not in auth_accounts)):
        from .security_shield import log_security_event
        log_security_event("PRIVILEGE_ESCALATION_ATTEMPT", f"User {g.user['emp_code']} attempted to switch to {target['emp_code']} ({target['role']})", source="AUTH_SWITCH")
        abort(403)

    if not orig_hr_id and g.user["role"] == "hr":
        orig_hr_id = g.user["id"]

    # Clear cached user session data while preserving critical state
    orig_hr = None if (is_returning_hr or target["role"] == "hr") else orig_hr_id
    orig_auth = session.get("authorized_accounts", [])
    csrf_val = session.get("csrf")
    session.clear()
    session.permanent = True

    session["uid"] = target["id"]
    session["name"] = target["name"]
    session["role"] = target["role"]
    session["category"] = target["category_code"]
    session["csrf"] = csrf_val or secrets.token_hex(16)
    if orig_hr:
        session["original_hr_id"] = orig_hr
    if orig_auth:
        session["authorized_accounts"] = orig_auth

    audit("SWITCH_ACCOUNT", "employee", str(target["id"]), actor=g.user, details=f"switched_to={target['emp_code']}")

    dest_url = url_for("hr.dashboard" if target["role"] == "hr" else "emp.dashboard")
    if request.is_json:
        return jsonify(ok=True, message=f"Switched account to {target['name']}", redirect=dest_url)
    flash(f"Switched account to {target['name']} ({target['emp_code']}).", "ok")
    return redirect(dest_url)


@bp.get("/switchable-accounts")
@bp.get("/auth/switchable-accounts")
@login_required
def switchable_accounts():
    db = get_db()
    orig_hr = session.get("original_hr_id")
    is_hr = g.user["role"] == "hr" or bool(orig_hr)
    if is_hr:
        emps = db.execute(
            "SELECT e.id, e.emp_code, e.name, e.department, e.role, c.name category_name "
            "FROM employees e "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE e.active=1 "
            "ORDER BY CASE WHEN e.role='hr' THEN 0 ELSE 1 END, e.name ASC"
        ).fetchall()
        return jsonify(ok=True, accounts=[dict(r) for r in emps], is_hr_origin=True)
    else:
        auth_ids = session.get("authorized_accounts", [])
        if not auth_ids:
            return jsonify(ok=True, accounts=[], is_hr_origin=False)
        placeholders = ",".join("?" * len(auth_ids))
        emps = db.execute(
            f"SELECT e.id, e.emp_code, e.name, e.department, e.role, c.name category_name "
            f"FROM employees e "
            f"LEFT JOIN employee_categories c ON c.id=e.category_id "
            f"WHERE e.id IN ({placeholders}) AND e.active=1",
            auth_ids
        ).fetchall()
        return jsonify(ok=True, accounts=[dict(r) for r in emps], is_hr_origin=False)


@bp.post("/update-profile")
@bp.post("/auth/update-profile")
@login_required
def update_profile():
    data = request.get_json(silent=True) or request.form
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip().lower()
    emergency_contact = (data.get("emergency_contact") or "").strip()

    db = get_db()
    if email and email != (g.user.get("email") or "").lower():
        existing = db.execute("SELECT id FROM employees WHERE LOWER(email)=? AND id!=?", (email, g.user["id"])).fetchone()
        if existing:
            if request.is_json:
                return jsonify(ok=False, error="Email address already in use by another account."), 400
            flash("Email address already in use by another account.", "err")
            return redirect(request.referrer or url_for("auth.index"))

    db.execute("UPDATE employees SET phone=?, email=?, emergency_contact=? WHERE id=?", (phone, email, emergency_contact, g.user["id"]))
    db.commit()
    audit("UPDATE_PROFILE", "employee", str(g.user["id"]), details=f"phone={phone}, email={email}, emergency_contact={emergency_contact}")

    if request.is_json:
        return jsonify(ok=True, message="Profile contact information updated successfully.")
    flash("Profile contact information updated successfully.", "ok")
    return redirect(request.referrer or url_for("auth.index"))


@bp.post("/logout-all")
@login_required
def logout_all_devices():
    """Revokes all active sessions across all browsers/devices by incrementing session_version."""
    db = get_db()
    uid = g.user["id"]
    db.execute("UPDATE employees SET session_version = COALESCE(session_version, 1) + 1 WHERE id=?", (uid,))
    audit("LOGOUT_ALL_DEVICES", "employee", uid, f"{g.user['emp_code']} revoked all active sessions")
    db.commit()
    clear_user_cache(uid)
    return logout()


@bp.route("/setup-admin", methods=["GET", "POST"])
def setup_admin():
    """Secure first-time HR Administrator bootstrap (disabled automatically once any HR account exists)."""
    db = get_db()
    hr_count = db.execute("SELECT COUNT(*) FROM employees WHERE role='hr'").fetchone()[0]
    if hr_count > 0:
        abort(404)

    if request.method == "POST":
        code = (request.form.get("emp_code") or "HR001").strip().upper()
        name = (request.form.get("name") or "HR Admin").strip()
        pw = request.form.get("password") or ""
        pw2 = request.form.get("confirm") or ""
        from .crypto_utils import validate_password_strength
        ok, msg = validate_password_strength(pw)
        if not ok:
            flash(msg, "err")
        elif pw != pw2:
            flash("Passwords do not match.", "err")
        else:
            from .db import create_admin
            create_admin(db, code, name, pw)
            db.execute("UPDATE employees SET must_change_pw=0 WHERE emp_code=?", (code,))
            audit("FIRST_ADMIN_CREATED", "employee", None, f"Initial HR account {code} created")
            db.commit()
            flash(f"Administrator account {code} created. Please sign in.", "ok")
            return redirect(url_for("auth.login", login_type="staff"))

    return (
        "<!doctype html><html><head><title>Smart Attendance Initial HR Setup</title></head><body style='font-family:sans-serif;max-width:440px;margin:60px auto;padding:20px;'>"
        "<h2>Smart Attendance Initial HR Administrator Setup</h2>"
        "<form method='POST'>"
        f"<input type='hidden' name='csrf_token' value='{csrf_token()}'>"
        "<p><label>Admin Code<br><input name='emp_code' value='HR001' required style='width:100%;padding:8px;'></label></p>"
        "<p><label>Full Name<br><input name='name' value='HR Admin' required style='width:100%;padding:8px;'></label></p>"
        "<p><label>Strong Password<br><input type='password' name='password' required style='width:100%;padding:8px;'></label></p>"
        "<p><label>Confirm Password<br><input type='password' name='confirm' required style='width:100%;padding:8px;'></label></p>"
        "<button type='submit' style='padding:10px 18px;'>Create Administrator</button>"
        "</form></body></html>"
    )


@bp.route("/mfa/setup", methods=["GET", "POST"])
@hr_required
def mfa_setup():
    """Enables or disables RFC 6238 TOTP MFA for HR and Administrator accounts."""
    from .crypto_utils import decrypt_value, encrypt_value, generate_totp_secret, get_totp_uri, verify_totp_code
    db = get_db()
    if request.method == "POST":
        action = request.form.get("action", "enable")
        if action == "disable":
            db.execute("UPDATE employees SET mfa_enabled=0, totp_secret=NULL WHERE id=?", (g.user["id"],))
            audit("MFA_DISABLED", "employee", g.user["id"], g.user["emp_code"])
            db.commit()
            clear_user_cache(g.user["id"])
            session.pop("mfa_setup_secret", None)
            if request.is_json:
                return jsonify(ok=True, mfa_enabled=False)
            flash("Two-Factor Authentication (MFA) disabled.", "ok")
            return redirect(url_for("hr.settings"))

        code = (request.form.get("code") or (request.get_json(silent=True) or {}).get("code") or "").strip()
        pending_sec = session.get("mfa_setup_secret") or decrypt_value(g.user.get("totp_secret"))
        if not pending_sec or not verify_totp_code(pending_sec, code):
            if request.is_json:
                return jsonify(ok=False, error="Invalid 6-digit authenticator code."), 400
            flash("Invalid 6-digit authenticator code.", "err")
        else:
            db.execute(
                "UPDATE employees SET mfa_enabled=1, totp_secret=? WHERE id=?",
                (encrypt_value(pending_sec), g.user["id"])
            )
            audit("MFA_ENABLED", "employee", g.user["id"], g.user["emp_code"])
            db.commit()
            clear_user_cache(g.user["id"])
            session.pop("mfa_setup_secret", None)
            if request.is_json:
                return jsonify(ok=True, mfa_enabled=True)
            flash("Two-Factor Authentication (MFA) enabled successfully.", "ok")
            return redirect(url_for("hr.settings"))

    secret_b32 = session.get("mfa_setup_secret")
    if not secret_b32:
        secret_b32 = generate_totp_secret()
        session["mfa_setup_secret"] = secret_b32
    uri = get_totp_uri(secret_b32, g.user["emp_code"])
    if request.is_json:
        return jsonify(ok=True, secret=secret_b32, otpauth_uri=uri, mfa_enabled=bool(g.user.get("mfa_enabled")))
    return (
        "<!doctype html><html><head><title>HR MFA Setup · Smart Attendance</title></head><body style='font-family:sans-serif;max-width:480px;margin:48px auto;padding:20px;'>"
        "<h2>HR Two-Factor Authentication (TOTP MFA)</h2>"
        f"<p>Account: <b>{g.user['emp_code']}</b> | Status: <b>{'Enabled' if g.user.get('mfa_enabled') else 'Disabled'}</b></p>"
        f"<p>Authenticator Secret Key: <code style='font-size:1.1em;padding:4px 8px;background:#f1f5f9;'>{secret_b32}</code></p>"
        "<form method='POST'>"
        f"<input type='hidden' name='csrf_token' value='{csrf_token()}'>"
        "<p><label>Enter 6-digit Authenticator Code<br><input name='code' maxlength='6' required style='width:100%;padding:8px;'></label></p>"
        "<button type='submit' name='action' value='enable' style='padding:10px 18px;'>Verify & Enable MFA</button> "
        "<button type='submit' name='action' value='disable' formnovalidate style='padding:10px 14px;'>Disable MFA</button>"
        "</form></body></html>"
    )


@bp.route("/mfa/verify", methods=["GET", "POST"])
def mfa_verify():
    """Completes HR/Admin login after verifying 6-digit TOTP code."""
    pending_uid = session.get("mfa_pending_uid")
    if not pending_uid:
        return redirect(url_for("auth.login"))
    db = get_db()
    u = db.execute(
        "SELECT e.*, c.code category_code, c.name category_name FROM employees e "
        "LEFT JOIN employee_categories c ON c.id=e.category_id WHERE e.id=? AND e.active=1",
        (pending_uid,)
    ).fetchone()
    if not u:
        session.clear()
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        from .crypto_utils import decrypt_value, verify_totp_code
        code = (request.form.get("code") or (request.get_json(silent=True) or {}).get("code") or "").strip()
        secret_b32 = decrypt_value(u["totp_secret"])
        if verify_totp_code(secret_b32, code):
            login_type_post = session.get("mfa_login_type") or "staff"
            nxt = session.get("mfa_next") or ""
            session.clear()
            session.permanent = True
            now_ts = int(time.time())
            session["uid"], session["name"], session["role"] = u["id"], u["name"], u["role"]
            session["sv"] = int(dict(u).get("session_version", 1))
            session["login_at"] = now_ts
            session["last_seen"] = now_ts
            session["login_type"] = login_type_post
            session["category"] = (u["category_code"] or "").upper()
            session["csrf"] = secrets.token_hex(16)
            audit("LOGIN_MFA_VERIFIED", "employee", u["id"], actor=u, details=f"ip={request.remote_addr}")
            db.commit()
            if nxt and nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)
            return redirect(url_for("hr.dashboard" if u["role"] == "hr" else "emp.dashboard"))
        audit("MFA_FAILED", "employee", u["id"], f"Invalid MFA code for {u['emp_code']}")
        db.commit()
        flash("Invalid 6-digit MFA code.", "err")
        return (
            "<!doctype html><html><head><title>Verify MFA · Smart Attendance</title></head><body style='font-family:sans-serif;max-width:420px;margin:60px auto;padding:20px;'>"
            "<h2>Two-Factor Verification Required</h2><p style='color:#dc2626;'>Invalid 6-digit MFA code.</p>"
            "<form method='POST'>"
            f"<input type='hidden' name='csrf_token' value='{csrf_token()}'>"
            "<p><input name='code' maxlength='6' placeholder='6-digit code' required style='width:100%;padding:8px;'></p>"
            "<button type='submit' style='padding:10px 18px;'>Verify</button></form></body></html>"
        ), 401

    return (
        "<!doctype html><html><head><title>Verify MFA · Smart Attendance</title></head><body style='font-family:sans-serif;max-width:420px;margin:60px auto;padding:20px;'>"
        "<h2>Two-Factor Verification Required</h2>"
        "<form method='POST'>"
        f"<input type='hidden' name='csrf_token' value='{csrf_token()}'>"
        "<p><input name='code' maxlength='6' placeholder='6-digit code' required style='width:100%;padding:8px;'></p>"
        "<button type='submit' style='padding:10px 18px;'>Verify</button></form></body></html>"
    )


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password_token(token):
    """Single-use, expiring token password reset endpoint."""
    import hashlib
    token_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
    db = get_db()
    row = db.execute(
        "SELECT * FROM password_reset_tokens WHERE token_hash=? AND used=0",
        (token_hash,)
    ).fetchone()
    now_ts = int(time.time())
    if not row or int(row["expires_at"]) < now_ts:
        return ("Invalid or expired password reset link.", 400)

    if request.method == "POST":
        new = request.form.get("password") or ""
        new2 = request.form.get("confirm") or ""
        from .crypto_utils import validate_password_strength
        ok, msg = validate_password_strength(new)
        if not ok:
            return (f"Password rejected: {msg}", 400)
        if new != new2:
            return ("Passwords do not match.", 400)

        db.execute(
            "UPDATE employees SET password_hash=?, must_change_pw=0, session_version=COALESCE(session_version, 1) + 1 WHERE id=?",
            (generate_password_hash(new), row["emp_id"])
        )
        db.execute("UPDATE password_reset_tokens SET used=1 WHERE id=?", (row["id"],))
        clear_user_cache(row["emp_id"])
        audit("PASSWORD_RESET_TOKEN_USED", "employee", row["emp_id"], "Single-use reset token consumed; sessions revoked")
        db.commit()
        flash("Password reset successfully. Please sign in with your new password.", "ok")
        return redirect(url_for("auth.login"))

    return (
        "<!doctype html><html><head><title>Reset Password · Smart Attendance</title></head><body style='font-family:sans-serif;max-width:420px;margin:60px auto;padding:20px;'>"
        "<h2>Set New Password</h2>"
        "<form method='POST'>"
        f"<input type='hidden' name='csrf_token' value='{csrf_token()}'>"
        "<p><label>New Password<br><input type='password' name='password' required style='width:100%;padding:8px;'></label></p>"
        "<p><label>Confirm Password<br><input type='password' name='confirm' required style='width:100%;padding:8px;'></label></p>"
        "<button type='submit' style='padding:10px 18px;'>Reset Password</button></form></body></html>"
    )


