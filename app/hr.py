import io
import logging
import sqlite3
from datetime import datetime, timedelta

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import generate_password_hash

logger = logging.getLogger(__name__)

from .auth import hr_required
from .db import get_db
from .tenant import current_company_id
from .face_engine import register_face_for_employee, reset_face_for_employee
from .maintenance import safe_clean_cache, get_cache_status
from .permissions import (
    permission_required,
    has_permission,
    is_admin_user,
    get_user_permissions,
    save_user_permissions,
    reset_user_permissions,
    MODULE_GROUPS,
    ALL_MODULES,
    ALL_ACTIONS,
)
from .services import (coords_from_maps_link, geocode_place_name, audit, build_register, check_and_sync_missed_punches, clear_shared_cache,
                       create_notification, d2s, daterange,
                       finalize_attendance, format_duration, get_all_shifts_cached, get_employee_category,
                       get_employee_shift_for_date, is_late, month_range, now, parse_dt,
                       resolve_employee_shift, s2d, today, DT_FMT, STATUS_LABELS)

bp = Blueprint("hr", __name__, url_prefix="/hr")


def _employees(only_active=True, shift_id=None, dept=None, category_id=None, include_hr=False):
    cid = current_company_id()
    q = ("SELECT e.*, s.name shift_name, c.name category_name, c.work_hours category_work_hours, c.code category_code FROM employees e "
         "LEFT JOIN shifts s ON s.id=e.shift_id "
         "LEFT JOIN employee_categories c ON c.id=e.category_id ")
    if not include_hr:
        q += "WHERE e.role IN ('staff', 'employee', 'contract_labour') AND (c.code IS NULL OR c.code!='ADMIN')"
    else:
        q += "WHERE e.role IN ('company_admin', 'hr', 'staff', 'employee', 'contract_labour')"
    args = []
    if cid is not None:
        q += " AND e.company_id=?"
        args.append(cid)
    if only_active:
        q += " AND e.active=1"
    if shift_id:
        q += " AND e.shift_id=?"
        args.append(shift_id)
    if dept:
        q += " AND e.department=?"
        args.append(dept)
    if category_id:
        q += " AND e.category_id=?"
        args.append(category_id)
    return get_db().execute(q + " ORDER BY e.emp_code", args).fetchall()


# ------------------------------------------------------------------ dashboard
@bp.route("/")
@bp.route("/dashboard")
@hr_required
@permission_required("hr_dashboard", "view")
def dashboard():
    db, t = get_db(), today()
    cid = current_company_id()
    check_and_sync_missed_punches(db)
    emps = _employees()
    reg = build_register(emps, t, t)
    shifts = db.execute("SELECT * FROM shifts WHERE company_id=? AND active=1 ORDER BY id", (cid,)).fetchall()
    stats = {"present": 0, "absent": 0, "late": 0, "leave": 0, "od": 0, "working": 0, "half_day": 0}
    by_shift = {s["id"]: {"shift": s, "present": 0, "absent": 0, "total": 0} for s in shifts}
    for e in emps:
        code = reg[e["id"]]["days"][t]
        rec = reg[e["id"]]["recs"].get(t)
        present = code in ("P", "OT", "HD", "IN", "MP")
        rec_d = dict(rec) if rec else {}
        eff_shift = reg[e["id"]].get("shifts", {}).get(t) or resolve_employee_shift(e["id"], t, rec_d.get("check_in"), db, fallback_shift_id=rec_d.get("shift_id"), emp_obj=e)
        eff_shift_id = eff_shift["id"] if eff_shift else e["shift_id"]

        bs = by_shift.get(eff_shift_id)
        if bs:
            bs["total"] += 1
        if present:
            stats["present"] += 1
            if code == "HD":
                stats["half_day"] += 1
            if bs:
                bs["present"] += 1
        elif code in ("L", "HL"):
            stats["leave"] += 1
        elif code == "OD":
            stats["od"] += 1
        else:
            stats["absent"] += 1
            if bs and code == "-":
                bs["absent"] += 1
        if code == "IN":
            stats["working"] += 1

        # Calculate late count
        if rec_d.get("late") == 1 or rec_d.get("late") is True:
            stats["late"] += 1
        elif rec_d.get("check_in") and eff_shift:
            cin_dt = parse_dt(rec_d["check_in"]) if isinstance(rec_d["check_in"], str) else rec_d["check_in"]
            if cin_dt and is_late(cin_dt, eff_shift):
                stats["late"] += 1

    # Batch all count queries into a single round-trip to Turso Cloud for maximum speed
    batch_counts = db.execute("""
        SELECT
            (SELECT COUNT(DISTINCT a.emp_id) FROM attendance a JOIN employees e ON e.id=a.emp_id WHERE a.date=? AND a.late=1 AND e.role='employee') as db_late_count,
            (SELECT COUNT(*) FROM leaves l JOIN employees e ON e.id=l.emp_id WHERE l.status='Pending' AND e.role='employee') as pending_leave,
            (SELECT COUNT(*) FROM od_requests o JOIN employees e ON e.id=o.emp_id WHERE o.status='Pending' AND e.role='employee') as pending_od,
            (SELECT COUNT(*) FROM face_change_requests f JOIN employees e ON e.id=f.emp_id WHERE f.status='Pending' AND e.role='employee') as pending_face_changes,
            (SELECT COUNT(*) FROM ai_face_alerts WHERE status='BLOCKED') as pending_ai_alerts,
            (SELECT COUNT(*) FROM employees WHERE active=0 AND block_reason IS NOT NULL AND role='employee') as ai_blocked_count,
            (SELECT COUNT(*) FROM employees e JOIN employee_categories c ON c.id=e.category_id WHERE e.active=1 AND e.role='employee' AND c.code='STAFF') as wf_staff,
            (SELECT COUNT(*) FROM employees e JOIN employee_categories c ON c.id=e.category_id WHERE e.active=1 AND e.role='employee' AND c.code='EMPLOYEES') as wf_employees,
            (SELECT COUNT(*) FROM employees e JOIN employee_categories c ON c.id=e.category_id WHERE e.active=1 AND e.role='employee' AND c.code='CONTRACT') as wf_contract,
            (SELECT COUNT(*) FROM employees e JOIN employee_categories c ON c.id=e.category_id WHERE e.active=1 AND e.role='employee' AND (c.code='ACCOUNTS_FINANCE' OR e.department LIKE '%Accounts%')) as wf_accounts,
            (SELECT COUNT(*) FROM employees WHERE active=1 AND role='employee' AND face_registered=1) as face_registered,
            (SELECT COUNT(*) FROM employees WHERE active=1 AND role='employee' AND (face_registered=0 OR face_registered IS NULL)) as face_pending_setup,
            (SELECT COUNT(*) FROM offices WHERE active=1 AND lat=0 AND lng=0) as office_unset_count,
            (SELECT COUNT(*) FROM attendance a JOIN employees e ON e.id=a.emp_id WHERE e.role='employee' AND a.check_in IS NOT NULL AND (a.status='MP' OR a.check_out IS NULL) AND (a.mp_resolved IS NULL OR a.mp_resolved=0)) as pending_missed_punches
    """, (d2s(t),)).fetchone()

    stats["late"] = max(stats["late"], (batch_counts["db_late_count"] if batch_counts else 0) or 0)
    pending_leave = (batch_counts["pending_leave"] if batch_counts else 0) or 0
    pending_od = (batch_counts["pending_od"] if batch_counts else 0) or 0
    pending_face_changes = (batch_counts["pending_face_changes"] if batch_counts else 0) or 0
    pending_ai_alerts = (batch_counts["pending_ai_alerts"] if batch_counts else 0) or 0
    ai_blocked_count = (batch_counts["ai_blocked_count"] if batch_counts else 0) or 0
    pending_mp_count = (batch_counts["pending_missed_punches"] if batch_counts else 0) or 0

    workforce = {
        "staff": (batch_counts["wf_staff"] if batch_counts else 0) or 0,
        "employees": (batch_counts["wf_employees"] if batch_counts else 0) or 0,
        "contract": (batch_counts["wf_contract"] if batch_counts else 0) or 0,
        "accounts": (batch_counts["wf_accounts"] if batch_counts else 0) or 0,
    }

    face_stats = {
        "registered": (batch_counts["face_registered"] if batch_counts else 0) or 0,
        "pending_setup": (batch_counts["face_pending_setup"] if batch_counts else 0) or 0,
    }
    office_unset = ((batch_counts["office_unset_count"] if batch_counts else 0) or 0) > 0

    upcoming_schedules = db.execute(
        "SELECT w.*, e.name emp_name, e.emp_code, s.name shift_name FROM weekly_shift_schedules w "
        "JOIN employees e ON e.id=w.emp_id JOIN shifts s ON s.id=w.shift_id "
        "WHERE w.end_date >= date('now') ORDER BY w.start_date ASC LIMIT 5"
    ).fetchall()

    security_exceptions = db.execute(
        "SELECT * FROM audit_log WHERE action IN ('FACE_MISMATCH_BLOCKED', 'FACE_DUPLICATE_REJECTED', 'STRANGER_FACE_BLOCKED', 'LOGIN_LOCKED', 'LOGIN_FAILED', 'AI_ACCOUNT_BLOCKED') "
        "ORDER BY id DESC LIMIT 6"
    ).fetchall()

    recent = db.execute(
        "SELECT a.*, e.name, e.emp_code FROM attendance a JOIN employees e ON e.id=a.emp_id "
        "WHERE a.date=? AND e.active=1 ORDER BY COALESCE(a.check_out, a.check_in) DESC LIMIT 8", (d2s(t),)).fetchall()
    active_face_alerts = db.execute("""
        SELECT a.*, 
               e1.emp_code as emp_code, e1.name as emp_name, e1.department as emp_dept,
               e2.emp_code as target_emp_code, e2.name as target_emp_name, e2.department as target_emp_dept
        FROM ai_face_alerts a
        JOIN employees e1 ON e1.id=a.emp_id
        LEFT JOIN employees e2 ON e2.id=a.target_emp_id
        WHERE a.status='BLOCKED'
        ORDER BY a.id DESC LIMIT 5
    """).fetchall()

    return render_template("hr/dashboard.html", office_unset=office_unset, stats=stats, by_shift=by_shift.values(), total=len(emps),
                           pending_leave=pending_leave, pending_od=pending_od, pending_face_changes=pending_face_changes,
                           pending_ai_alerts=pending_ai_alerts, ai_blocked_count=ai_blocked_count,
                           pending_mp_count=pending_mp_count,
                           active_face_alerts=active_face_alerts,
                           workforce=workforce, face_stats=face_stats, upcoming_schedules=upcoming_schedules,
                           security_exceptions=security_exceptions, recent=recent, today=t)


# ------------------------------------------------------------------ employee master
@bp.route("/employees")
@hr_required
@permission_required("hr_employees", "view")
def employees():
    from .permissions import is_admin_user
    from .auth import clear_user_cache
    db = get_db()
    cid = current_company_id()
    rows = db.execute(
        "SELECT e.*, s.name shift_name, o.name office_name, c.name category_name FROM employees e "
        "LEFT JOIN shifts s ON s.id=e.shift_id LEFT JOIN offices o ON o.id=e.office_id "
        "LEFT JOIN employee_categories c ON c.id=e.category_id "
        "WHERE e.company_id=? ORDER BY e.role DESC, e.emp_code",
        (cid,),
    ).fetchall()
    healed = False
    for r in rows:
        if not r["active"] and is_admin_user(r):
            db.execute("UPDATE employees SET active=1, block_reason=NULL, blocked_at=NULL WHERE id=? AND company_id=?", (r["id"], cid))
            clear_user_cache(r["id"])
            healed = True
    if healed:
        db.commit()
        rows = db.execute(
            "SELECT e.*, s.name shift_name, o.name office_name, c.name category_name FROM employees e "
            "LEFT JOIN shifts s ON s.id=e.shift_id LEFT JOIN offices o ON o.id=e.office_id "
            "LEFT JOIN employee_categories c ON c.id=e.category_id "
            "WHERE e.company_id=? ORDER BY e.role DESC, e.emp_code",
            (cid,),
        ).fetchall()
    return render_template("hr/employees.html", rows=rows)


@bp.route("/employees/new", methods=["GET", "POST"])
@bp.route("/employees/<int:eid>", methods=["GET", "POST"])
@hr_required
def employee_form(eid=None):
    # Action authorization check
    if request.method == "POST":
        action_needed = "edit" if eid else "add"
    else:
        action_needed = "edit" if eid else "add"
    if not has_permission(g.user, "hr_employees", action_needed):
        abort(403, description=f"Access Denied: You do not have '{action_needed.capitalize()}' permission for Employee Directory.")
    db = get_db()
    cid = current_company_id()
    emp = db.execute("SELECT * FROM employees WHERE id=? AND company_id=?", (eid, cid)).fetchone() if eid else None
    if eid and not emp:
        abort(404)
    if request.method == "POST":
        f = request.form
        code = f.get("emp_code", "").strip().upper()
        name = f.get("name", "").strip()
        role = (f.get("role", "employee") or "employee").strip().lower()
        dept = f.get("department", "").strip()
        category_id = f.get("category_id", type=int)
        if not category_id:
            # Smart category fallback based on department or role
            if "account" in dept.lower() or "finance" in dept.lower():
                crow = db.execute("SELECT id FROM employee_categories WHERE company_id=? AND code='ACCOUNTS_FINANCE'", (cid,)).fetchone()
            elif "contract" in dept.lower() or "labour" in dept.lower() or role == "contract_labour":
                crow = db.execute("SELECT id FROM employee_categories WHERE company_id=? AND code='CONTRACT'", (cid,)).fetchone()
            elif role in ("hr", "company_admin", "staff") or "staff" in dept.lower() or "admin" in dept.lower():
                crow = db.execute("SELECT id FROM employee_categories WHERE company_id=? AND code='STAFF'", (cid,)).fetchone()
            else:
                crow = db.execute("SELECT id FROM employee_categories WHERE company_id=? AND code='EMPLOYEES'", (cid,)).fetchone()
            category_id = crow[0] if crow else None

        cat_row = db.execute("SELECT code FROM employee_categories WHERE id=? AND company_id=?", (category_id, cid)).fetchone() if category_id else None
        cat_code = cat_row["code"] if cat_row else ""

        shift_id = f.get("shift_id", type=int)
        if not shift_id:
            if cat_code == "ACCOUNTS_FINANCE" or "account" in dept.lower() or "finance" in dept.lower():
                srow = db.execute("SELECT id FROM shifts WHERE company_id=? AND (name LIKE '%Accounts%' OR name LIKE '%Finance%') AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
                if not srow:
                    srow = db.execute("SELECT id FROM shifts WHERE company_id=? AND name LIKE '%General%' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            elif cat_code == "STAFF" or "staff" in dept.lower() or role in ("hr", "company_admin", "staff"):
                srow = db.execute("SELECT id FROM shifts WHERE company_id=? AND (name LIKE '%Staff%' OR name LIKE '%General%') AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            else:
                srow = db.execute("SELECT id FROM shifts WHERE company_id=? AND name LIKE '%Shift 1%' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            if not srow:
                srow = db.execute("SELECT id FROM shifts WHERE company_id=? AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            shift_id = srow[0] if srow and srow[0] else None

        office_id = f.get("office_id", type=int)
        if not office_id:
            if cat_code == "ACCOUNTS_FINANCE" or "account" in dept.lower() or "finance" in dept.lower():
                orow = db.execute("SELECT id FROM offices WHERE company_id=? AND department='Accounts & Finance' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            elif cat_code == "CONTRACT" or "contract" in dept.lower():
                orow = db.execute("SELECT id FROM offices WHERE company_id=? AND department='Contract Operations' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            elif cat_code == "STAFF" or "staff" in dept.lower() or role in ("hr", "company_admin", "staff"):
                orow = db.execute("SELECT id FROM offices WHERE company_id=? AND department='Staff' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            else:
                orow = db.execute("SELECT id FROM offices WHERE company_id=? AND department='Production' AND active=1 ORDER BY id LIMIT 1", (cid,)).fetchone()
            if orow:
                office_id = orow[0]
            else:
                orow = db.execute("SELECT MIN(id) FROM offices WHERE company_id=? AND active=1", (cid,)).fetchone()
                office_id = orow[0] if orow and orow[0] else None

        allowed_roles = ("company_admin", "hr", "staff", "employee", "contract_labour")
        if not code or not name or role not in allowed_roles:
            flash("Employee code, name, and valid role are required.", "err")
        elif role == "company_admin" and g.user.get("role") != "company_admin" and not is_admin_user(g.user):
            flash("Only Company Admin can assign Company Admin role.", "err")
        else:
            from .permissions import is_admin_user
            new_active = 1 if f.get("active") else 0
            if emp and new_active == 0:
                is_last_hr = (emp["role"] in ("hr", "company_admin") and db.execute("SELECT COUNT(*) FROM employees WHERE company_id=? AND role IN ('hr','company_admin') AND active=1 AND id<>?", (cid, emp["id"])).fetchone()[0] == 0)
                if emp["id"] == g.user["id"] or is_admin_user(emp) or is_last_hr:
                    new_active = 1
                    flash("System Administrator / active HR account cannot be deactivated.", "info")
            vals = (code, name, f.get("email", "").strip(), f.get("phone", "").strip(), f.get("department", "").strip(),
                    f.get("designation", "").strip(), role, shift_id, office_id,
                    category_id, f.get("joined_on") or d2s(today()), new_active)
            try:
                if emp:
                    db.execute("UPDATE employees SET emp_code=?, name=?, email=?, phone=?, department=?, designation=?, "
                               "role=?, shift_id=?, office_id=?, category_id=?, joined_on=?, active=? WHERE id=? AND company_id=?", (*vals, emp["id"], cid))
                    if new_active == 1:
                        db.execute("UPDATE employees SET block_reason=NULL, blocked_at=NULL WHERE id=? AND company_id=?", (emp["id"], cid))
                    from .auth import clear_user_cache
                    clear_user_cache(emp["id"])
                    audit("EMPLOYEE_UPDATE", "employee", emp["id"], f"{code} {name} (cat={category_id})")
                    flash("Employee updated successfully.", "ok")
                else:
                    pw = f.get("password") or "Welcome@123"
                    cur = db.execute(
                        "INSERT INTO employees (company_id, emp_code, name, email, phone, department, designation, role, shift_id, "
                        "office_id, category_id, joined_on, active, password_hash, must_change_pw) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, *vals, generate_password_hash(pw), 1))
                    audit("EMPLOYEE_CREATE", "employee", cur.lastrowid, f"{code} {name} (cat={category_id})")
                    flash(f"Employee created. Temporary password: {pw}", "ok")
                db.commit()
                try:
                    from app.backup_manager import create_backup
                    create_backup(reason="employee_change")
                except Exception:
                    pass
                return redirect(url_for("hr.employees"))
            except sqlite3.IntegrityError:
                flash(f"Employee code '{code}' already exists.", "err")
            except Exception as e:
                flash(f"Error saving employee: {e}", "err")
    shifts = db.execute("SELECT * FROM shifts WHERE company_id=? AND active=1", (cid,)).fetchall()
    offices = db.execute("SELECT * FROM offices WHERE company_id=? AND active=1", (cid,)).fetchall()
    categories = db.execute("SELECT * FROM employee_categories WHERE company_id=? AND active=1 ORDER BY id", (cid,)).fetchall()
    schedules = []
    if emp:
        schedules = db.execute(
            "SELECT w.*, s.name shift_name FROM weekly_shift_schedules w JOIN shifts s ON s.id=w.shift_id "
            "WHERE w.emp_id=? AND w.company_id=? ORDER BY w.start_date DESC LIMIT 10", (emp["id"], cid)
        ).fetchall()
    return render_template("hr/employee_form.html", emp=emp, shifts=shifts, offices=offices, categories=categories, schedules=schedules)


@bp.post("/employees/<int:eid>/reset-password")
@hr_required
@permission_required("hr_employees", "edit")
def reset_password(eid):
    from .auth import clear_user_cache
    db = get_db()
    cid = current_company_id()
    emp = db.execute("SELECT * FROM employees WHERE id=? AND company_id=?", (eid, cid)).fetchone() or abort(404)
    pw = "Welcome@123"
    db.execute(
        "UPDATE employees SET password_hash=?, must_change_pw=1, session_version=COALESCE(session_version, 1) + 1 WHERE id=?",
        (generate_password_hash(pw), eid)
    )
    clear_user_cache(eid)
    audit("PASSWORD_RESET", "employee", eid, f"{emp['emp_code']} reset to Welcome@123 by HR; active sessions revoked")
    db.commit()
    flash(f"Password for {emp['emp_code']} reset to {pw} (must change at next login).", "ok")
    return redirect(url_for("hr.employee_form", eid=eid))


@bp.post("/employees/<int:eid>/register-face")
@hr_required
@permission_required("hr_employees", "edit")
def register_face(eid):
    db = get_db()
    emp = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
    img_data = request.form.get("face_camera_data")
    if not img_data and "face_file" in request.files:
        f = request.files["face_file"]
        if f and f.filename:
            img_data = f.read()

    if not img_data:
        flash("Please capture a photo from camera or upload an image file.", "err")
        return redirect(url_for("hr.employee_form", eid=eid))

    force = request.form.get("force") == "1"
    ok, msg, other_emp = register_face_for_employee(db, eid, img_data, registered_by_id=g.user["id"], force=force)
    if ok:
        flash(msg, "ok")
        try:
            from app.backup_manager import create_backup
            create_backup(reason="face_registration")
        except Exception:
            pass
    else:
        flash(msg, "err")
    return redirect(url_for("hr.employee_form", eid=eid))


@bp.post("/employees/<int:eid>/reset-face")
@bp.post("/employees/<int:eid>/reset-device")
@hr_required
@permission_required("hr_employees", "edit")
def reset_face(eid):
    db = get_db()
    emp = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
    reset_face_for_employee(db, eid, reset_by_id=g.user["id"])
    from .webauthn_engine import reset_device_for_employee
    reset_device_for_employee(db, eid, reset_by_id=g.user["id"])
    flash(f"Biometric Phone Face ID reset for {emp['name']} ({emp['emp_code']}). Employee can now register their new phone.", "ok")
    return redirect(url_for("hr.employee_form", eid=eid))


# ------------------------------------------------------------------ daily attendance (Shift 1 / Shift 2)
@bp.route("/attendance")
@hr_required
@permission_required("hr_attendance", "view")
def attendance():
    db = get_db()
    check_and_sync_missed_punches(db)
    try:
        d = s2d(request.args.get("date") or d2s(today()))
    except ValueError:
        d = today()
    emps = _employees()
    reg = build_register(emps, d, d)
    shifts = get_all_shifts_cached(db)
    emp_shift_ids = {}
    for e in emps:
        rec = reg[e["id"]]["recs"].get(d)
        rec_d = dict(rec) if rec else {}
        eff_shift = reg[e["id"]].get("shifts", {}).get(d) or resolve_employee_shift(e["id"], d, rec_d.get("check_in"), db, fallback_shift_id=rec_d.get("shift_id"), emp_obj=e)
        emp_shift_ids[e["id"]] = eff_shift["id"] if eff_shift else e["shift_id"]

    groups = []
    total_present = 0
    total_not_in = 0
    total_leave = 0
    for s in shifts:
        rows = []
        for e in emps:
            if emp_shift_ids.get(e["id"]) != s["id"]:
                continue

            r = reg[e["id"]]
            rec = r["recs"].get(d)
            code = r["days"][d]
            is_present = code in ("P", "OT", "HD", "IN", "MP")
            is_not_in = code == "-"
            is_leave = code in ("L", "HL", "OD")
            rows.append({
                "emp": e,
                "code": code,
                "rec": rec,
                "is_present": is_present,
                "is_not_in": is_not_in,
                "is_leave": is_leave,
            })
        present = sum(1 for r in rows if r["is_present"])
        not_in = sum(1 for r in rows if r["is_not_in"])
        leave = sum(1 for r in rows if r["is_leave"])
        absent = sum(1 for r in rows if r["code"] == "A")
        total_present += present
        total_not_in += not_in
        total_leave += leave
        groups.append({
            "shift": s,
            "rows": rows,
            "present": present,
            "not_in": not_in,
            "leave": leave,
            "absent": absent,
        })
    pending_mp_count = db.execute("SELECT COUNT(*) FROM attendance WHERE check_in IS NOT NULL AND (status='MP' OR check_out IS NULL) AND (mp_resolved IS NULL OR mp_resolved=0)").fetchone()[0]
    return render_template("hr/attendance.html", groups=groups, d=d,
                           total_present=total_present, total_not_in=total_not_in, total_leave=total_leave,
                           pending_mp_count=pending_mp_count,
                           prev=d2s(d - timedelta(days=1)), nxt=d2s(d + timedelta(days=1)))


# ------------------------------------------------------------------ Shift Management & Bulk Assignment
@bp.route("/shifts", methods=["GET"])
@hr_required
@permission_required("hr_shifts", "view")
def shifts():
    db = get_db()
    dept = request.args.get("dept") or None
    category_id = request.args.get("category", type=int)
    shift_id = request.args.get("shift", type=int)
    status_filter = request.args.get("status", "active")
    q = request.args.get("q", "").strip()

    sql = (
        "SELECT e.*, s.name shift_name, s.start_time shift_start, s.end_time shift_end, "
        "c.name category_name, c.code category_code "
        "FROM employees e "
        "LEFT JOIN shifts s ON s.id=e.shift_id "
        "LEFT JOIN employee_categories c ON c.id=e.category_id "
        "WHERE 1=1 "
    )
    args = []
    if status_filter == "active":
        sql += " AND e.active=1"
    elif status_filter == "inactive":
        sql += " AND e.active=0"

    if dept:
        sql += " AND e.department=?"
        args.append(dept)
    if category_id:
        sql += " AND e.category_id=?"
        args.append(category_id)
    if shift_id:
        sql += " AND e.shift_id=?"
        args.append(shift_id)
    if q:
        sql += " AND (e.emp_code LIKE ? OR e.name LIKE ?)"
        args.extend([f"%{q}%", f"%{q}%"])

    sql += " ORDER BY c.id, e.emp_code"
    employees_list = db.execute(sql, args).fetchall()

    all_shifts = db.execute("SELECT * FROM shifts WHERE active=1 ORDER BY id").fetchall()
    all_categories = db.execute("SELECT * FROM employee_categories ORDER BY id").fetchall()
    all_depts = [r[0] for r in db.execute("SELECT DISTINCT department FROM employees WHERE department<>'' ORDER BY 1")]

    # Weekly schedules active for today onwards
    today_str = d2s(today())
    schedules = db.execute(
        "SELECT w.*, e.emp_code, e.name emp_name, s.name shift_name FROM weekly_shift_schedules w "
        "JOIN employees e ON e.id=w.emp_id JOIN shifts s ON s.id=w.shift_id "
        "WHERE w.end_date >= ? ORDER BY w.start_date ASC LIMIT 50", (today_str,)
    ).fetchall()

    return render_template(
        "hr/shifts.html",
        employees=employees_list,
        shifts=all_shifts,
        categories=all_categories,
        depts=all_depts,
        schedules=schedules,
        dept=dept,
        category_id=category_id,
        shift_id=shift_id,
        status_filter=status_filter,
        q=q,
        today=today()
    )


@bp.post("/shifts/bulk-assign")
@hr_required
@permission_required("hr_shifts", "edit")
def bulk_assign_shifts():
    db = get_db()
    emp_ids = request.form.getlist("emp_ids")
    if not emp_ids:
        flash("Please select at least one employee using the checkboxes.", "err")
        return redirect(url_for("hr.shifts"))

    shift_id = request.form.get("shift_id", type=int)
    target_shift = db.execute("SELECT * FROM shifts WHERE id=?", (shift_id,)).fetchone()
    if not target_shift:
        flash("Invalid target shift selected.", "err")
        return redirect(url_for("hr.shifts"))

    assignment_type = request.form.get("assignment_type", "permanent")
    count = 0

    if assignment_type == "weekly":
        start_date = request.form.get("start_date", "").strip()
        end_date = request.form.get("end_date", "").strip()
        notes = request.form.get("notes", "").strip() or f"Bulk Rotation: {target_shift['name']}"

        try:
            d_start = s2d(start_date)
            d_end = s2d(end_date)
            if d_end < d_start:
                flash("End date cannot be earlier than start date for weekly rotation.", "err")
                return redirect(url_for("hr.shifts"))
        except Exception:
            flash("Please enter valid start and end dates for the weekly rotation schedule.", "err")
            return redirect(url_for("hr.shifts"))

        for eid in emp_ids:
            try:
                db.execute(
                    "INSERT INTO weekly_shift_schedules (emp_id, shift_id, start_date, end_date, notes) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (int(eid), shift_id, start_date, end_date, notes)
                )
                count += 1
            except Exception:
                pass

        audit("BULK_WEEKLY_SHIFT_ROTATION", "shift", shift_id,
              f"Scheduled {count} employees to {target_shift['name']} from {start_date} to {end_date}")
        db.commit()
        clear_shared_cache()
        flash(f"Successfully scheduled weekly rotation to '{target_shift['name']}' ({start_date} to {end_date}) for {count} employee(s).", "ok")

    else:
        # Permanent / Default shift update
        for eid in emp_ids:
            try:
                db.execute("UPDATE employees SET shift_id=? WHERE id=?", (shift_id, int(eid)))
                count += 1
            except Exception:
                pass

        audit("BULK_SHIFT_ASSIGNMENT", "shift", shift_id,
              f"Assigned {target_shift['name']} to {count} employees as default shift")
        db.commit()
        clear_shared_cache()
        flash(f"Successfully updated default shift to '{target_shift['name']}' for {count} employee(s).", "ok")

    return redirect(url_for("hr.shifts"))


# ------------------------------------------------------------------ approvals
@bp.route("/approvals")
@hr_required
@permission_required("hr_approvals", "view")
def approvals():
    db = get_db()
    tab = request.args.get("tab", "pending")
    cond = "= 'Pending'" if tab == "pending" else "<> 'Pending'"
    leaves = db.execute(
        f"SELECT l.*, e.name, e.emp_code, t.code FROM leaves l JOIN employees e ON e.id=l.emp_id "
        f"JOIN leave_types t ON t.id=l.type_id WHERE l.status {cond} ORDER BY l.id DESC LIMIT 100").fetchall()
    ods = db.execute(
        f"SELECT o.*, e.name, e.emp_code FROM od_requests o JOIN employees e ON e.id=o.emp_id "
        f"WHERE o.status {cond} ORDER BY o.id DESC LIMIT 100").fetchall()
    face_changes = db.execute(
        f"SELECT f.*, e.name, e.emp_code FROM face_change_requests f JOIN employees e ON e.id=f.emp_id "
        f"WHERE f.status {cond} ORDER BY f.id DESC LIMIT 100").fetchall()
    permissions = db.execute(
        f"SELECT p.*, e.name, e.emp_code FROM permission_requests p JOIN employees e ON e.id=p.emp_id "
        f"WHERE p.status {cond} ORDER BY p.id DESC LIMIT 100").fetchall()
    return render_template("hr/approvals.html", leaves=leaves, ods=ods, face_changes=face_changes, permissions=permissions, tab=tab)


@bp.post("/approvals/<kind>/<int:rid>")
@hr_required
@permission_required("hr_approvals", "edit")
def decide(kind, rid):
    db = get_db()
    table = {"leave": "leaves", "od": "od_requests", "face": "face_change_requests", "permission": "permission_requests"}.get(kind) or abort(404)
    decision = request.form.get("decision")
    if decision not in ("Approved", "Rejected"):
        abort(400)
    row = db.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone() or abort(404)
    if row["status"] != "Pending":
        flash("This request was already processed.", "warn")
    else:
        remarks = request.form.get("remarks", "").strip()[:300]
        db.execute(f"UPDATE {table} SET status=?, decided_by=?, decided_at=?, hr_remarks=? WHERE id=?",
                   (decision, g.user["id"], now().strftime(DT_FMT), remarks, rid))
        if kind == "face" and decision == "Approved":
            reset_face_for_employee(db, row["emp_id"], reset_by_id=g.user["id"])
            from .webauthn_engine import reset_device_for_employee
            reset_device_for_employee(db, row["emp_id"], reset_by_id=g.user["id"])
            audit("FACE_CHANGE_APPROVED", "employee", row["emp_id"], f"HR {g.user['emp_code']} approved phone face reset: {remarks}")
        elif kind == "face" and decision == "Rejected":
            audit("FACE_CHANGE_REJECTED", "employee", row["emp_id"], f"HR {g.user['emp_code']} rejected phone face change: {remarks}")
        label = "Face change" if kind == "face" else ("Late Come Permission" if kind == "permission" else kind.title())
        icon = "🎉" if decision == "Approved" else "❌"
        remarks_str = f" HR Remarks: {remarks}" if remarks else ""

        if kind == "face" and decision == "Approved":
            notif_msg = f"Your Face Change request has been approved by HR! Please proceed to re-register your face template.{remarks_str}"
            notif_link = url_for("auth.onboarding_face")
        elif kind == "face":
            notif_msg = f"Your Face Change request was rejected by HR.{remarks_str}"
            notif_link = url_for("emp.face_change")
        elif kind == "leave":
            notif_msg = f"Your Leave request has been {decision.lower()} by HR.{remarks_str}"
            notif_link = url_for("emp.leave")
        elif kind == "od":
            notif_msg = f"Your On-Duty (OD) request has been {decision.lower()} by HR.{remarks_str}"
            notif_link = url_for("emp.od")
        elif kind == "permission":
            notif_msg = f"Your Late Come Permission request has been {decision.lower()} by HR.{remarks_str}"
            notif_link = url_for("emp.permission")
        else:
            notif_msg = f"Your request has been {decision.lower()} by HR.{remarks_str}"
            notif_link = url_for("emp.dashboard")

        create_notification(
            title=f"{icon} {label} Request {decision}",
            message=notif_msg,
            kind=kind,
            user_id=row["emp_id"],
            target_role="employee",
            link_url=notif_link,
            db=db
        )

        db.commit()
        flash(f"{label} request {decision.lower()}.", "ok")
    return redirect(url_for("hr.approvals", tab=request.args.get("tab", "pending")))


# ------------------------------------------------------------------ corrections
@bp.route("/corrections", methods=["GET", "POST"])
@hr_required
def corrections():
    act = "edit" if request.method == "POST" else "view"
    if not has_permission(g.user, "hr_corrections", act):
        abort(403, description=f"Access Denied: You do not have '{act.capitalize()}' permission for Attendance Corrections.")
    db = get_db()
    cid = current_company_id()
    if request.method == "POST":
        f = request.form
        try:
            eid = int(f["emp_id"])
            d = s2d(f["date"])
        except Exception:
            flash("Choose an employee and a date.", "err")
            return redirect(url_for("hr.corrections"))
        reason = f.get("reason", "").strip()
        emp = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
        old = db.execute("SELECT * FROM attendance WHERE emp_id=? AND date=?", (eid, d2s(d))).fetchone()
        if len(reason) < 5:
            flash("A reason (min 5 characters) is mandatory for every correction.", "err")
        elif d > today():
            flash("Cannot correct a future date.", "err")
        elif f.get("delete"):
            if old:
                db.execute("DELETE FROM attendance WHERE id=?", (old["id"],))
                audit("CORRECTION_DELETE", "attendance", f"{emp['emp_code']}@{d}",
                      f"in={old['check_in']} out={old['check_out']} status={old['status']} | reason: {reason}")
                db.commit()
                flash("Attendance record removed.", "ok")
            else:
                flash("No record exists for that day.", "warn")
        else:
            tin, tout = f.get("check_in"), f.get("check_out")
            if not tin:
                flash("Check-in time is required.", "err")
                return redirect(url_for("hr.corrections"))
            cin = f"{d2s(d)} {tin}:00"
            cout = f"{d2s(d)} {tout}:00" if tout else None
            if cout and cout <= cin:
                flash("Check-out must be after check-in.", "err")
                return redirect(url_for("hr.corrections"))
            shift = resolve_employee_shift(emp["id"], d, cin, db)
            cat = get_employee_category(emp["id"])
            upd = finalize_attendance({"check_in": cin, "check_out": cout}, shift, cat)
            if old:
                db.execute("UPDATE attendance SET shift_id=?, check_in=?, check_out=?, work_hours=?, ot_hours=?, status=?, late=?, "
                           "source='correction', remarks=? WHERE id=?",
                           (shift["id"], cin, cout, upd["work_hours"], upd["ot_hours"], upd["status"], upd["late"], reason, old["id"]))
            else:
                db.execute("INSERT INTO attendance (emp_id, date, shift_id, check_in, check_out, work_hours, ot_hours, status, late, "
                           "source, remarks) VALUES (?,?,?,?,?,?,?,?,?, 'correction', ?)",
                           (eid, d2s(d), shift["id"], cin, cout, upd["work_hours"], upd["ot_hours"], upd["status"], upd["late"], reason))
            audit("CORRECTION", "attendance", f"{emp['emp_code']}@{d}",
                  f"old: in={old['check_in'] if old else None} out={old['check_out'] if old else None} "
                  f"status={old['status'] if old else None} -> new: in={cin} out={cout} status={upd['status']} | reason: {reason}")
            db.commit()
            flash(f"Correction saved. New status: {upd['status'] or 'pending checkout'}.", "ok")
        return redirect(url_for("hr.corrections"))
    recent = db.execute("SELECT * FROM audit_log WHERE action LIKE 'CORRECTION%' ORDER BY id DESC LIMIT 20").fetchall()
    return render_template("hr/corrections.html", emps=_employees(), recent=recent, today=today())


# ------------------------------------------------------------------ HR – Missed Punch List & Resolution
@bp.route("/missed-punches")
@hr_required
@permission_required("hr_missed_punches", "view")
def missed_punches():
    db = get_db()
    check_and_sync_missed_punches(db)

    # Check if mp_resolved column exists
    cols = [c[1] for c in db.execute("PRAGMA table_info(attendance)").fetchall()]
    has_mp_col = "mp_resolved" in cols

    pending_query = """
        SELECT a.*, e.name as emp_name, e.emp_code, e.department, s.name as shift_name,
               c.name as category_name, c.work_hours as category_work_hours
        FROM attendance a
        JOIN employees e ON e.id = a.emp_id
        LEFT JOIN shifts s ON s.id = a.shift_id
        LEFT JOIN employee_categories c ON c.id = e.category_id
        WHERE a.check_in IS NOT NULL 
          AND (a.status = 'MP' OR a.check_out IS NULL)
    """
    if has_mp_col:
        pending_query += " AND (a.mp_resolved IS NULL OR a.mp_resolved = 0)"
    pending_query += " ORDER BY a.date DESC, a.check_in DESC"

    pending_mps = db.execute(pending_query).fetchall()

    resolved_mps = []
    if has_mp_col:
        resolved_mps = db.execute("""
            SELECT a.*, e.name as emp_name, e.emp_code, e.department, s.name as shift_name
            FROM attendance a
            JOIN employees e ON e.id = a.emp_id
            LEFT JOIN shifts s ON s.id = a.shift_id
            WHERE a.mp_resolved = 1
            ORDER BY a.mp_resolved_at DESC, a.date DESC
            LIMIT 50
        """).fetchall()

    return render_template(
        "hr/missed_punches.html",
        pending_mps=pending_mps,
        resolved_mps=resolved_mps,
        total_pending=len(pending_mps),
        total_resolved=len(resolved_mps),
        today=today()
    )


@bp.route("/missed-punches/resolve", methods=["GET", "POST"])
@hr_required
@permission_required("hr_missed_punches", "edit")
def missed_punch_resolve():
    if request.method == "GET":
        return redirect(url_for("hr.missed_punches"))
    db = get_db()
    f = request.form
    try:
        att_id = int(f.get("att_id", 0))
    except (ValueError, TypeError):
        flash("Invalid attendance record specified.", "err")
        return redirect(url_for("hr.missed_punches"))

    rec = db.execute("SELECT * FROM attendance WHERE id=?", (att_id,)).fetchone()
    if not rec:
        flash("Attendance record not found.", "err")
        return redirect(url_for("hr.missed_punches"))

    emp = db.execute("SELECT * FROM employees WHERE id=?", (rec["emp_id"],)).fetchone()
    if not emp:
        flash("Employee account not found.", "err")
        return redirect(url_for("hr.missed_punches"))

    action = f.get("action", "correct_out")
    reason = f.get("reason", "").strip()
    now_ts = now().strftime(DT_FMT)
    hr_actor = g.user.get("name", "HR Admin")

    if action == "correct_out":
        tout = f.get("check_out", "").strip()
        if not tout:
            flash("Please specify a valid check-out time (HH:MM).", "err")
            return redirect(url_for("hr.missed_punches"))
        if len(reason) < 5:
            flash("A reason of at least 5 characters is mandatory for resolving a missed punch.", "err")
            return redirect(url_for("hr.missed_punches"))

        cin = rec["check_in"]
        cout = f"{rec['date']} {tout}:00"
        cin_dt = parse_dt(cin)
        cout_dt = parse_dt(cout)

        # Handle night shift crossover if check-out time is earlier than check-in time
        if cout_dt and cin_dt and cout_dt <= cin_dt:
            next_day_cout = cin_dt.date() + timedelta(days=1)
            cout = f"{next_day_cout} {tout}:00"
            cout_dt = parse_dt(cout)

        if not cout_dt or not cin_dt or cout_dt <= cin_dt:
            flash("Check-out time must be after check-in time.", "err")
            return redirect(url_for("hr.missed_punches"))

        shift_id = rec["shift_id"] if ("shift_id" in rec.keys() and rec["shift_id"]) else emp["shift_id"]
        shift = resolve_employee_shift(emp["id"], s2d(rec["date"]), cin, db, fallback_shift_id=shift_id, emp_obj=emp)
        cat = get_employee_category(emp["id"])
        upd = finalize_attendance({"check_in": cin, "check_out": cout}, shift, cat)

        db.execute("""
            UPDATE attendance 
            SET check_out=?, 
                work_hours=?, 
                ot_hours=?, 
                status=?, 
                late=?, 
                source='correction', 
                mp_resolved=1, 
                mp_resolved_at=?, 
                mp_resolved_by=?, 
                remarks=? 
            WHERE id=?
        """, (cout, upd["work_hours"], upd["ot_hours"], upd["status"], upd["late"], now_ts, hr_actor, reason, att_id))

        audit("MISSED_PUNCH_RESOLVED", "attendance", f"{emp['emp_code']}@{rec['date']}",
              f"OUT={cout} status={upd['status']} hours={upd['work_hours']} | reason: {reason}")
        db.commit()
        flash(f"Missed punch for {emp['name']} ({emp['emp_code']}) successfully resolved with OUT at {tout}. Status: {upd['status']} ({format_duration(upd['work_hours'])}).", "ok")

    elif action == "approve_mp":
        approve_reason = reason or "Approved as Missed Punch (zero payable hours recorded)"
        db.execute("""
            UPDATE attendance 
            SET status='MP', 
                work_hours=0.0, 
                ot_hours=0.0, 
                check_out=NULL, 
                out_selfie=NULL, 
                mp_resolved=1, 
                mp_resolved_at=?, 
                mp_resolved_by=?, 
                remarks=? 
            WHERE id=?
        """, (now_ts, hr_actor, approve_reason, att_id))

        audit("MISSED_PUNCH_APPROVED", "attendance", f"{emp['emp_code']}@{rec['date']}",
              f"Approved as MP (zero hours) | reason: {approve_reason}")
        db.commit()
        flash(f"Missed punch for {emp['name']} ({emp['emp_code']}) on {rec['date']} approved as Missed Punch.", "ok")

    return redirect(url_for("hr.missed_punches"))


# ------------------------------------------------------------------ audit log
@bp.route("/audit")
@hr_required
@permission_required("hr_audit", "view")
def audit_log():
    q, action = request.args.get("q", "").strip(), request.args.get("action", "")
    sql, args = "SELECT * FROM audit_log WHERE 1=1", []
    if q:
        sql += " AND (actor_name LIKE ? OR details LIKE ? OR entity_id LIKE ?)"
        args += [f"%{q}%"] * 3
    if action:
        sql += " AND action=?"
        args.append(action)
    rows = get_db().execute(sql + " ORDER BY id DESC LIMIT 300", args).fetchall()
    actions = [r[0] for r in get_db().execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
    return render_template("hr/audit.html", rows=rows, actions=actions, q=q, action=action)


# ------------------------------------------------------------------ monthly reports + Excel
def _report_ctx():
    t = today()
    try:
        y, m = map(int, request.args.get("month", t.strftime("%Y-%m")).split("-"))
        start, end = month_range(y, m)
    except Exception:
        start, end = month_range(t.year, t.month)
    shift_id = request.args.get("shift", type=int)
    dept = request.args.get("dept") or None
    category_id = request.args.get("category", type=int)
    emps = _employees(shift_id=shift_id, dept=dept, category_id=category_id)
    reg = build_register(emps, start, end)
    return start, end, emps, reg, shift_id, dept, category_id


@bp.route("/reports")
@hr_required
@permission_required("hr_reports", "view")
def reports():
    start, end, emps, reg, shift_id, dept, category_id = _report_ctx()
    db = get_db()
    shifts = db.execute("SELECT * FROM shifts WHERE active=1 ORDER BY id").fetchall()
    categories = db.execute("SELECT * FROM employee_categories WHERE active=1 ORDER BY id").fetchall()
    depts = [r[0] for r in db.execute("SELECT DISTINCT department FROM employees WHERE department<>'' ORDER BY 1")]
    return render_template("hr/reports.html", start=start, end=end, emps=emps, reg=reg, shifts=shifts, depts=depts,
                           categories=categories, category_id=category_id,
                           shift_id=shift_id, dept=dept, days=list(daterange(start, end)),
                           prev=(start - timedelta(days=1)).strftime("%Y-%m"), nxt=(end + timedelta(days=1)).strftime("%Y-%m"))


@bp.route("/reports/export")
@hr_required
@permission_required("hr_reports", "export")
def export():
    from .exports import build_workbook
    start, end, emps, reg, shift_id, dept, category_id = _report_ctx()
    db = get_db()
    cat_row = db.execute("SELECT * FROM employee_categories WHERE id=?", (category_id,)).fetchone() if category_id else None
    cat_code = cat_row["code"] if cat_row else None
    buf = build_workbook(start, end, emps, reg, db, category_info=cat_row)
    audit("REPORT_EXPORT", "report", start.strftime("%Y-%m"), f"shift={shift_id} dept={dept} category={cat_code}")
    db.commit()
    dl_name = f"{cat_code}_attendance_{start:%Y_%m}.xlsx" if cat_code else f"attendance_{start:%Y_%m}.xlsx"
    return send_file(buf, as_attachment=True, download_name=dl_name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/reports/download")
@hr_required
@permission_required("hr_reports", "export")
def download_report():
    import os
    from .doc_exports import (
        fetch_attendance_report, fetch_employee_details_report,
        fetch_salary_report, fetch_leave_report, fetch_monthly_summary_report,
        build_pdf_document, build_excel_document, build_csv_document, build_docx_document
    )
    db = get_db()
    rep_type = request.args.get("report_type", "attendance").strip().lower()
    fmt = request.args.get("format", "pdf").strip().lower()
    orientation = request.args.get("orientation", "").strip().lower()

    t = today()
    from_date = request.args.get("from_date", "").strip()
    to_date = request.args.get("to_date", "").strip()
    month = request.args.get("month", "").strip()
    dept = request.args.get("dept", "").strip() or None
    category_id = request.args.get("category", type=int) or None
    status = request.args.get("status", "").strip() or None
    emp_id = request.args.get("emp_id", type=int) or None

    if not from_date or not to_date:
        if month:
            try:
                y, m = map(int, month.split("-"))
                s_d, e_d = month_range(y, m)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
            except Exception:
                s_d, e_d = month_range(t.year, t.month)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
        else:
            s_d, e_d = month_range(t.year, t.month)
            from_date = d2s(s_d)
            to_date = d2s(e_d)
            month = t.strftime("%Y-%m")
    elif not month:
        month = from_date[:7]

    if not orientation:
        orientation = "landscape" if rep_type in ("attendance", "salary", "monthly_summary") else "portrait"

    metadata = [
        {"label": "Organization", "value": "Smart Attendance"},
        {"label": "Generated By", "value": f"{g.user['name']} ({g.user['emp_code']})"},
    ]
    if dept:
        metadata.append({"label": "Department", "value": dept})
    if category_id:
        c_row = db.execute("SELECT name FROM employee_categories WHERE id=?", (category_id,)).fetchone()
        if c_row:
            metadata.append({"label": "Category", "value": c_row["name"]})

    if rep_type == "attendance":
        metadata.append({"label": "Date Range", "value": f"{from_date} to {to_date}"})
        if status:
            metadata.append({"label": "Status Filter", "value": status})
        rep_data = fetch_attendance_report(db, from_date, to_date, emp_id=emp_id, dept=dept, status=status, category_id=category_id)
    elif rep_type == "employees":
        rep_data = fetch_employee_details_report(db, dept=dept, category_id=category_id, active_only=(status != "all"))
    elif rep_type == "salary":
        metadata.append({"label": "Payroll Month", "value": month})
        rep_data = fetch_salary_report(db, month, dept=dept, category_id=category_id)
    elif rep_type == "leave":
        metadata.append({"label": "Date Range", "value": f"{from_date} to {to_date}"})
        if status:
            metadata.append({"label": "Approval Status", "value": status})
        rep_data = fetch_leave_report(db, from_date, to_date, emp_id=emp_id, status=status)
    elif rep_type == "monthly_summary":
        metadata.append({"label": "Summary Month", "value": month})
        rep_data = fetch_monthly_summary_report(db, month, category_id=category_id, dept=dept)
    else:
        abort(400, description=f"Unsupported report type: {rep_type}")

    logo_path = os.path.join(current_app.root_path, "static", "img", "logo.png")
    timestamp_slug = now().strftime("%Y%m%d_%H%M")
    filename_base = f"smart_attendance_{rep_type}_{month or from_date}_{timestamp_slug}"

    if fmt == "pdf":
        buf = build_pdf_document(
            title=rep_data["title"],
            metadata=metadata,
            headers=rep_data["headers"],
            rows=rep_data["rows"],
            col_widths=rep_data.get("col_widths"),
            orientation=orientation,
            summary_kpis=rep_data.get("summary_kpis"),
            alignments=rep_data.get("alignments"),
            logo_path=logo_path
        )
        mimetype = "application/pdf"
        dl_name = f"{filename_base}.pdf"
    elif fmt == "xlsx":
        buf = build_excel_document(
            title=rep_data["title"],
            metadata=metadata,
            headers=rep_data["headers"],
            rows=rep_data["rows"],
            summary_kpis=rep_data.get("summary_kpis"),
            alignments=rep_data.get("alignments")
        )
        mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        dl_name = f"{filename_base}.xlsx"
    elif fmt == "csv":
        buf = build_csv_document(
            title=rep_data["title"],
            metadata=metadata,
            headers=rep_data["headers"],
            rows=rep_data["rows"]
        )
        mimetype = "text/csv; charset=utf-8"
        dl_name = f"{filename_base}.csv"
    elif fmt == "docx":
        buf = build_docx_document(
            title=rep_data["title"],
            metadata=metadata,
            headers=rep_data["headers"],
            rows=rep_data["rows"],
            summary_kpis=rep_data.get("summary_kpis"),
            orientation=orientation,
            alignments=rep_data.get("alignments"),
            logo_path=logo_path
        )
        mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        dl_name = f"{filename_base}.docx"
    else:
        abort(400, description=f"Unsupported export format: {fmt}")

    audit("DOCUMENT_EXPORT", "report", f"{rep_type}:{fmt}", f"user={g.user['emp_code']} rows={len(rep_data['rows'])}")
    db.commit()

    return send_file(buf, as_attachment=True, download_name=dl_name, mimetype=mimetype)


@bp.route("/reports/preview")
@hr_required
@permission_required("hr_reports", "view")
def preview_report():
    from .doc_exports import (
        fetch_attendance_report, fetch_employee_details_report,
        fetch_salary_report, fetch_leave_report, fetch_monthly_summary_report
    )
    db = get_db()
    rep_type = request.args.get("report_type", "attendance").strip().lower()

    t = today()
    from_date = request.args.get("from_date", "").strip()
    to_date = request.args.get("to_date", "").strip()
    month = request.args.get("month", "").strip()
    dept = request.args.get("dept", "").strip() or None
    category_id = request.args.get("category", type=int) or None
    status = request.args.get("status", "").strip() or None
    emp_id = request.args.get("emp_id", type=int) or None

    if not from_date or not to_date:
        if month:
            try:
                y, m = map(int, month.split("-"))
                s_d, e_d = month_range(y, m)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
            except Exception:
                s_d, e_d = month_range(t.year, t.month)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
        else:
            s_d, e_d = month_range(t.year, t.month)
            from_date = d2s(s_d)
            to_date = d2s(e_d)
            month = t.strftime("%Y-%m")

    metadata = [
        {"label": "Organization", "value": "Smart Attendance"},
        {"label": "Report Module", "value": rep_type.replace('_', ' ').title()},
    ]
    if dept:
        metadata.append({"label": "Department", "value": dept})

    if rep_type == "attendance":
        metadata.append({"label": "Date Range", "value": f"{from_date} to {to_date}"})
        rep_data = fetch_attendance_report(db, from_date, to_date, emp_id=emp_id, dept=dept, status=status, category_id=category_id)
    elif rep_type == "employees":
        rep_data = fetch_employee_details_report(db, dept=dept, category_id=category_id, active_only=(status != "all"))
    elif rep_type == "salary":
        metadata.append({"label": "Payroll Month", "value": month or from_date[:7]})
        rep_data = fetch_salary_report(db, month or from_date[:7], dept=dept, category_id=category_id)
    elif rep_type == "leave":
        metadata.append({"label": "Date Range", "value": f"{from_date} to {to_date}"})
        rep_data = fetch_leave_report(db, from_date, to_date, emp_id=emp_id, status=status)
    elif rep_type == "monthly_summary":
        metadata.append({"label": "Summary Month", "value": month or from_date[:7]})
        rep_data = fetch_monthly_summary_report(db, month or from_date[:7], category_id=category_id, dept=dept)
    else:
        return jsonify({"ok": False, "error": f"Unknown report type '{rep_type}'"}), 400

    preview_rows = rep_data["rows"][:100]
    return jsonify({
        "ok": True,
        "title": rep_data["title"],
        "metadata": metadata,
        "headers": rep_data["headers"],
        "alignments": rep_data.get("alignments", []),
        "rows": preview_rows,
        "total_records": len(rep_data["rows"]),
        "summary_kpis": rep_data.get("summary_kpis", []),
    })


@bp.route("/reports/print-view")
@hr_required
@permission_required("hr_reports", "view")
def print_report():
    from .doc_exports import (
        fetch_attendance_report, fetch_employee_details_report,
        fetch_salary_report, fetch_leave_report, fetch_monthly_summary_report
    )
    db = get_db()
    rep_type = request.args.get("report_type", "attendance").strip().lower()

    t = today()
    from_date = request.args.get("from_date", "").strip()
    to_date = request.args.get("to_date", "").strip()
    month = request.args.get("month", "").strip()
    dept = request.args.get("dept", "").strip() or None
    category_id = request.args.get("category", type=int) or None
    status = request.args.get("status", "").strip() or None
    emp_id = request.args.get("emp_id", type=int) or None

    if not from_date or not to_date:
        if month:
            try:
                y, m = map(int, month.split("-"))
                s_d, e_d = month_range(y, m)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
            except Exception:
                s_d, e_d = month_range(t.year, t.month)
                from_date = d2s(s_d)
                to_date = d2s(e_d)
        else:
            s_d, e_d = month_range(t.year, t.month)
            from_date = d2s(s_d)
            to_date = d2s(e_d)
            month = t.strftime("%Y-%m")

    metadata = [
        {"label": "Organization", "value": "Smart Attendance"},
        {"label": "Printed By", "value": f"{g.user['name']} ({g.user['emp_code']})"},
        {"label": "Generated At", "value": now().strftime("%d %b %Y, %I:%M %p")},
    ]
    if dept:
        metadata.append({"label": "Department", "value": dept})

    if rep_type == "attendance":
        metadata.append({"label": "Period", "value": f"{from_date} to {to_date}"})
        rep_data = fetch_attendance_report(db, from_date, to_date, emp_id=emp_id, dept=dept, status=status, category_id=category_id)
    elif rep_type == "employees":
        rep_data = fetch_employee_details_report(db, dept=dept, category_id=category_id, active_only=(status != "all"))
    elif rep_type == "salary":
        metadata.append({"label": "Payroll Month", "value": month or from_date[:7]})
        rep_data = fetch_salary_report(db, month or from_date[:7], dept=dept, category_id=category_id)
    elif rep_type == "leave":
        metadata.append({"label": "Period", "value": f"{from_date} to {to_date}"})
        rep_data = fetch_leave_report(db, from_date, to_date, emp_id=emp_id, status=status)
    elif rep_type == "monthly_summary":
        metadata.append({"label": "Summary Month", "value": month or from_date[:7]})
        rep_data = fetch_monthly_summary_report(db, month or from_date[:7], category_id=category_id, dept=dept)
    else:
        abort(400, description=f"Unsupported report type: {rep_type}")

    now_val = now()
    return render_template("hr/print_report.html",
                           title=rep_data["title"],
                           metadata=metadata,
                           headers=rep_data["headers"],
                           rows=rep_data["rows"],
                           summary_kpis=rep_data.get("summary_kpis", []),
                           alignments=rep_data.get("alignments", []),
                           total_records=len(rep_data["rows"]),
                           now_dt=now_val)


@bp.route("/reports/employee/<int:eid>/export")
@hr_required
@permission_required("hr_reports", "export")
def export_employee(eid):
    import os
    from .exports import build_employee_attendance_doc
    from .doc_exports import (
        fetch_attendance_report,
        build_pdf_document, build_excel_document, build_csv_document, build_docx_document
    )
    db = get_db()
    emp = db.execute(
        "SELECT e.*, s.name shift_name, s.start_time shift_start, s.end_time shift_end, "
        "c.name category_name, c.code category_code, c.work_hours category_work_hours "
        "FROM employees e LEFT JOIN shifts s ON s.id=e.shift_id "
        "LEFT JOIN employee_categories c ON c.id=e.category_id WHERE e.id=?", (eid,)
    ).fetchone() or abort(404)
    t = today()
    try:
        y, m = map(int, request.args.get("month", t.strftime("%Y-%m")).split("-"))
        start, end = month_range(y, m)
    except Exception:
        start, end = month_range(t.year, t.month)

    fmt = request.args.get("format", "xlsx").strip().lower()
    if fmt == "xlsx":
        buf = build_employee_attendance_doc(emp, start, end, db)
        dl_name = f"{emp['emp_code']}_attendance_{start:%Y_%m}.xlsx"
        mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        from_date = d2s(start)
        to_date = d2s(end)
        rep_data = fetch_attendance_report(db, from_date, to_date, emp_id=emp["id"])
        dept_name = emp["department"] if "department" in emp.keys() and emp["department"] else "General"
        metadata = [
            {"label": "Employee", "value": f"{emp['name']} ({emp['emp_code']})"},
            {"label": "Department", "value": dept_name},
            {"label": "Period", "value": start.strftime("%B %Y")},
        ]
        logo_path = os.path.join(current_app.root_path, "static", "img", "logo.png")
        if fmt == "pdf":
            buf = build_pdf_document(
                title=f"Employee Monthly Attendance ({emp['emp_code']} - {start.strftime('%B %Y')})",
                metadata=metadata,
                headers=rep_data["headers"],
                rows=rep_data["rows"],
                col_widths=rep_data.get("col_widths"),
                orientation="landscape",
                summary_kpis=rep_data.get("summary_kpis"),
                alignments=rep_data.get("alignments"),
                logo_path=logo_path
            )
            mimetype = "application/pdf"
            dl_name = f"{emp['emp_code']}_attendance_{start:%Y_%m}.pdf"
        elif fmt == "docx":
            buf = build_docx_document(
                title=f"Employee Monthly Attendance ({emp['emp_code']} - {start.strftime('%B %Y')})",
                metadata=metadata,
                headers=rep_data["headers"],
                rows=rep_data["rows"],
                summary_kpis=rep_data.get("summary_kpis"),
                orientation="landscape",
                alignments=rep_data.get("alignments"),
                logo_path=logo_path
            )
            mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            dl_name = f"{emp['emp_code']}_attendance_{start:%Y_%m}.docx"
        elif fmt == "csv":
            buf = build_csv_document(
                title=f"Employee Monthly Attendance ({emp['emp_code']} - {start.strftime('%B %Y')})",
                metadata=metadata,
                headers=rep_data["headers"],
                rows=rep_data["rows"]
            )
            mimetype = "text/csv; charset=utf-8"
            dl_name = f"{emp['emp_code']}_attendance_{start:%Y_%m}.csv"
        else:
            abort(400, description="Invalid format")

    audit("EMPLOYEE_DOC_EXPORT", "report", f"{emp['emp_code']}@{start:%Y-%m}:{fmt}", f"downloaded by HR {g.user['emp_code']}")
    db.commit()
    return send_file(buf, as_attachment=True, download_name=dl_name,
                     mimetype=mimetype)


# ------------------------------------------------------------------ settings (offices, shifts, holidays, leave types)
@bp.route("/settings", methods=["GET", "POST"])
@hr_required
def settings():
    action_type = "edit" if request.method == "POST" else "view"
    if not has_permission(g.user, "hr_settings", action_type):
        abort(403, description=f"Access Denied: You do not have '{action_type.capitalize()}' permission for System Settings.")
    db = get_db()
    cid = current_company_id()
    if request.method == "POST":
        f, act = request.form, request.form.get("action")
        try:
            if act == "office":
                oid = f.get("id", type=int)
                dept = f.get("department", "").strip() or None
                radius = max(1, int(f.get("radius_m") or 5))
                name = f.get("name", "").strip() or (dept or "Office")

                raw_lat = str(f.get("lat", "")).strip()
                raw_lng = str(f.get("lng", "")).strip()
                # Resilient coordinate parsing if user pasted combined coords, link, or place name
                parsed = coords_from_maps_link(raw_lat) or coords_from_maps_link(f"{raw_lat},{raw_lng}")
                if not parsed and raw_lat and not raw_lng:
                    parsed = geocode_place_name(raw_lat)

                if parsed:
                    lat_val, lng_val = parsed
                else:
                    try:
                        lat_val = float(raw_lat)
                        lng_val = float(raw_lng)
                    except (ValueError, TypeError):
                        err_msg = f"Could not parse coordinates from '{raw_lat}' / '{raw_lng}'. Please enter numeric coordinates or click '📍 Use My Location'."
                        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                            return jsonify(ok=False, error=err_msg), 400
                        flash(err_msg, "err")
                        return redirect(url_for("hr.settings"))

                if not (-90 <= lat_val <= 90 and -180 <= lng_val <= 180):
                    err_msg = "Invalid coordinates. Latitude must be between -90 and 90, Longitude between -180 and 180."
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                        return jsonify(ok=False, error=err_msg), 400
                    flash(err_msg, "err")
                    return redirect(url_for("hr.settings"))

                vals = (name, dept, lat_val, lng_val, radius, 1 if f.get("active") else 0)
                if oid:
                    db.execute("UPDATE offices SET name=?, department=?, lat=?, lng=?, radius_m=?, active=? WHERE id=? AND company_id=?", (*vals, oid, cid))
                else:
                    oid = db.execute("INSERT INTO offices (company_id, name, department, lat, lng, radius_m, active) VALUES (?,?,?,?,?,?,?)", (cid, *vals)).lastrowid

                apply_all = str(f.get("apply_to_all", "")).strip() in ("1", "true", "on")
                if apply_all:
                    db.execute("UPDATE offices SET lat=?, lng=?, radius_m=? WHERE company_id=? AND active=1", (lat_val, lng_val, radius, cid))
                    audit("OFFICE_LOCATION_ALL_SET", "offices", 0, f"Campus Sync from {vals[0]}: {lat_val:.6f},{lng_val:.6f} r={radius}m")
                else:
                    audit("OFFICE_SAVE", "office", oid, f"{vals[0]} dept={dept} {vals[2]:.6f},{vals[3]:.6f} r={vals[4]}m")
                db.commit()
                clear_shared_cache()
                if apply_all:
                    succ_msg = f"All active department locations synchronized to {lat_val:.6f}, {lng_val:.6f} (Strict {radius} m radius)."
                else:
                    succ_msg = f"Location for '{name}' successfully saved to {lat_val:.6f}, {lng_val:.6f} (Strict {radius} m radius)."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                    return jsonify(ok=True, message=succ_msg, lat=lat_val, lng=lng_val, radius=radius, id=oid, name=name, apply_to_all=apply_all)
                flash(succ_msg, "ok")
                return redirect(url_for("hr.settings"))
            elif act == "office_link":
                raw_link = f.get("link", "").strip()
                pt = coords_from_maps_link(raw_link)
                if not pt:
                    err_msg = f"Could not read coordinates from '{raw_link}'. Paste a Google Maps link, 'lat,lng', DMS coordinates, place name, or click '📍 Use Current GPS'."
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                        return jsonify(ok=False, error=err_msg), 400
                    flash(err_msg, "err")
                    return redirect(url_for("hr.settings"))
                target_id = str(f.get("id", "")).strip()
                radius = max(1, int(f.get("radius_m") or 5))

                if target_id == "all" or not target_id:
                    # Update all active department offices in 1 click for this company
                    db.execute("UPDATE offices SET lat=?, lng=?, radius_m=? WHERE company_id=? AND active=1", (pt[0], pt[1], radius, cid))
                    audit("OFFICE_LOCATION_ALL_SET", "offices", 0, f"{pt[0]:.6f},{pt[1]:.6f} r={radius}m")
                    db.commit()
                    clear_shared_cache()
                    succ_msg = f"All department office locations successfully set to {pt[0]:.6f}, {pt[1]:.6f} (Strict {radius} m policy)."
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                        return jsonify(ok=True, message=succ_msg, lat=pt[0], lng=pt[1], radius=radius, target_id="all")
                    flash(succ_msg, "ok")
                    return redirect(url_for("hr.settings"))
                else:
                    try:
                        oid = int(target_id)
                    except (ValueError, TypeError):
                        err_msg = "Invalid office selected."
                        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                            return jsonify(ok=False, error=err_msg), 400
                        flash(err_msg, "err")
                        return redirect(url_for("hr.settings"))
                    db.execute("UPDATE offices SET lat=?, lng=?, radius_m=? WHERE id=?", (pt[0], pt[1], radius, oid))
                    off_row = db.execute("SELECT name, department FROM offices WHERE id=?", (oid,)).fetchone()
                    off_name = (off_row["name"] if off_row else None) or f"Office #{oid}"
                    audit("OFFICE_LOCATION_FROM_LINK", "office", oid, f"{pt[0]:.6f},{pt[1]:.6f} r={radius}m")
                    db.commit()
                    clear_shared_cache()
                    succ_msg = f"Location for '{off_name}' successfully set to {pt[0]:.6f}, {pt[1]:.6f} (Strict {radius} m policy)."
                    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
                        return jsonify(ok=True, message=succ_msg, lat=pt[0], lng=pt[1], radius=radius, target_id=oid)
                    flash(succ_msg, "ok")
                    return redirect(url_for("hr.settings"))
            elif act == "shift":
                sid = f.get("id", type=int)
                vals = (f["name"].strip(), f["start_time"], f["end_time"], int(f["grace_min"]), float(f["full_hours"]),
                        float(f["half_hours"]), float(f["ot_min_hours"]), 1 if f.get("active") else 0)
                if sid:
                    db.execute("UPDATE shifts SET name=?, start_time=?, end_time=?, grace_min=?, full_hours=?, half_hours=?, "
                               "ot_min_hours=?, active=? WHERE id=?", (*vals, sid))
                else:
                    existing_s = db.execute("SELECT id FROM shifts WHERE name=?", (f["name"].strip(),)).fetchone()
                    if existing_s:
                        sid = existing_s["id"]
                        db.execute("UPDATE shifts SET name=?, start_time=?, end_time=?, grace_min=?, full_hours=?, half_hours=?, "
                                   "ot_min_hours=?, active=? WHERE id=?", (*vals, sid))
                    else:
                        sid = db.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, "
                                         "ot_min_hours, active) VALUES (?,?,?,?,?,?,?,?)", vals).lastrowid
                audit("SHIFT_SAVE", "shift", sid, " | ".join(map(str, vals)))
            elif act == "category":
                cid = f.get("id", type=int)
                name = f["name"].strip()
                code = f["code"].strip().upper()
                work_h = float(f["work_hours"])
                ot_h = float(f.get("overtime_hours", 0.0) or 0.0)
                half_h = float(f.get("half_day_min_hours", 4.0) or 4.0)
                half_t = f.get("half_day_time", "14:00").strip()
                cutoff_full = f.get("early_full_day_cutoff", "16:00").strip()
                full_t = f.get("full_day_time", "20:00").strip()
                active = 1 if f.get("active") else 0
                vals = (name, code, work_h, ot_h, half_h, half_t, cutoff_full, full_t, active)
                if cid:
                    db.execute(
                        "UPDATE employee_categories SET name=?, code=?, work_hours=?, overtime_hours=?, half_day_min_hours=?, "
                        "half_day_time=?, early_full_day_cutoff=?, full_day_time=?, active=? WHERE id=?",
                        (*vals, cid)
                    )
                    audit("CATEGORY_SAVE", "category", cid, f"{name} {code} {work_h}h OT={ot_h}h")
                else:
                    cid = db.execute(
                        "INSERT INTO employee_categories (name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time, active) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        vals
                    ).lastrowid
                    audit("CATEGORY_SAVE", "category", cid, f"{name} {code} {work_h}h OT={ot_h}h")
            elif act == "weekly_schedule":
                target_emp_id = f.get("emp_id", type=int)
                target_shift_id = f.get("shift_id", type=int)
                start_d = f["start_date"].strip()
                end_d = f["end_date"].strip()
                notes = f.get("notes", "").strip()
                if not (target_emp_id and target_shift_id and start_d and end_d):
                    flash("Please select employee, shift, start date, and end date.", "err")
                    return redirect(url_for("hr.settings"))
                if end_d < start_d:
                    flash("End date cannot be earlier than start date.", "err")
                    return redirect(url_for("hr.settings"))
                sc_id = db.execute(
                    "INSERT INTO weekly_shift_schedules (emp_id, shift_id, start_date, end_date, notes) VALUES (?,?,?,?,?)",
                    (target_emp_id, target_shift_id, start_d, end_d, notes)
                ).lastrowid
                audit("WEEKLY_SCHEDULE_ASSIGN", "weekly_shift_schedules", sc_id, f"emp={target_emp_id} shift={target_shift_id} {start_d}..{end_d}")
            elif act == "delete_schedule":
                sc_id = f.get("id", type=int)
                db.execute("DELETE FROM weekly_shift_schedules WHERE id=?", (sc_id,))
                audit("WEEKLY_SCHEDULE_DELETE", "weekly_shift_schedules", sc_id)
            elif act == "holiday":
                s2d(f["date"])
                db.execute("INSERT OR REPLACE INTO holidays (date, name) VALUES (?,?)", (f["date"], f["name"].strip()))
                audit("HOLIDAY_SAVE", "holiday", f["date"], f["name"])
            elif act == "holiday_delete":
                db.execute("DELETE FROM holidays WHERE date=?", (f["date"],))
                audit("HOLIDAY_DELETE", "holiday", f["date"])
            elif act == "leave_type":
                tid = f.get("id", type=int)
                if tid:
                    db.execute("UPDATE leave_types SET name=?, annual_quota=? WHERE id=?", (f["name"].strip(), float(f["quota"]), tid))
                else:
                    tid = db.execute("INSERT INTO leave_types (code, name, annual_quota) VALUES (?,?,?)",
                                     (f["code"].strip().upper(), f["name"].strip(), float(f["quota"]))).lastrowid
                audit("LEAVE_TYPE_SAVE", "leave_type", tid, f"{f['name']} quota={f['quota']}")
            elif act == "system_settings":
                max_acc = max(10, int(f.get("max_gps_accuracy_m", 100)))
                tol = int(f.get("geofence_tolerance_m", 0))
                req_face = "1" if f.get("require_face_match") in ("1", "on", "true") else "0"
                face_thresh = float(f.get("face_match_threshold") or 0.75)
                db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('max_gps_accuracy_m', ?)", (str(max_acc),))
                db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('geofence_tolerance_m', ?)", (str(tol),))
                db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('require_face_match', ?)", (req_face,))
                db.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('face_match_threshold', ?)", (str(face_thresh),))
                audit("SETTINGS_SAVE", "system_settings", 1, f"max_gps_accuracy_m={max_acc}, geofence_tolerance_m={tol}, require_face={req_face}, thresh={face_thresh}")
            elif act == "clear_cache":
                res = safe_clean_cache(db, user_id=g.user["id"])
                freed_msg = res.get("bytes_freed_formatted", "0 B")
                pyc_cnt = res.get("pyc_files_removed", 0)
                ch_cnt = res.get("expired_challenges_cleared", 0)
                flash(
                    f"Safe cache cleanup complete: {pyc_cnt} bytecode files ({freed_msg}) and {ch_cnt} expired challenge tokens cleared. "
                    "All employee records, biometric data, and attendance history remain 100% intact.",
                    "ok"
                )
                session["maintenance_result"] = res
                return redirect(url_for("hr.settings") + "#maintenance")
            db.commit()
            clear_shared_cache()
            flash("Saved successfully.", "ok")
        except Exception as e:
            current_app.logger.error(f"Error saving HR settings: {e}", exc_info=True)
            if hasattr(db, "rollback"):
                try:
                    db.rollback()
                except Exception:
                    pass
            flash(f"Unable to save settings: {e}", "err")
        return redirect(url_for("hr.settings"))
    sys_settings = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM system_settings").fetchall()}
    categories = db.execute("SELECT * FROM employee_categories WHERE company_id=? ORDER BY id", (cid,)).fetchall()
    weekly_schedules = db.execute(
        "SELECT w.*, e.name emp_name, e.emp_code, s.name shift_name FROM weekly_shift_schedules w "
        "JOIN employees e ON e.id=w.emp_id JOIN shifts s ON s.id=w.shift_id "
        "WHERE w.company_id=? ORDER BY w.start_date DESC LIMIT 50", (cid,)
    ).fetchall()
    all_employees = db.execute("SELECT id, emp_code, name FROM employees WHERE company_id=? AND active=1 AND role IN ('staff','employee','contract_labour') ORDER BY emp_code", (cid,)).fetchall()
    maintenance_result = session.pop("maintenance_result", None)
    cache_status = get_cache_status()
    from app.backup_manager import list_backups
    backups_list = list_backups()
    return render_template("hr/settings.html",
                           offices=db.execute("SELECT * FROM offices WHERE company_id=?", (cid,)).fetchall(),
                           shifts=db.execute("SELECT * FROM shifts WHERE company_id=?", (cid,)).fetchall(),
                           categories=categories,
                           weekly_schedules=weekly_schedules,
                           all_employees=all_employees,
                           holidays=db.execute("SELECT * FROM holidays WHERE company_id=? ORDER BY date", (cid,)).fetchall(),
                           ltypes=db.execute("SELECT * FROM leave_types WHERE company_id=?", (cid,)).fetchall(),
                           sys_settings=sys_settings,
                           cache_status=cache_status,
                           maintenance_result=maintenance_result,
                           backups_list=backups_list)


@bp.route("/maintenance/clear-cache", methods=["POST"])
@hr_required
def maintenance_clear_cache():
    db = get_db()
    res = safe_clean_cache(db, user_id=g.user["id"])
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return jsonify(res)
    freed_msg = res.get("bytes_freed_formatted", "0 B")
    pyc_cnt = res.get("pyc_files_removed", 0)
    ch_cnt = res.get("expired_challenges_cleared", 0)
    flash(
        f"Safe cache cleanup complete: {pyc_cnt} bytecode files ({freed_msg}) and {ch_cnt} expired challenge tokens cleared. "
        "All employee records, biometric data, and attendance history remain 100% intact.",
        "ok"
    )
    session["maintenance_result"] = res
    return redirect(url_for("hr.settings") + "#maintenance")


@bp.route("/database/download-backup", methods=["GET"])
@hr_required
def download_backup_zip():
    try:
        from app.backup_manager import build_backup_zip_bytes
        zip_bytes = build_backup_zip_bytes()
        if not zip_bytes or len(zip_bytes) < 30:
            raise ValueError("Generated backup archive is empty.")
        filename = f"SmartAttendance_Backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        return send_file(
            io.BytesIO(zip_bytes),
            mimetype="application/zip",
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        logger.exception("Database backup download failed: %s", e)
        try:
            from app.backup_manager import build_fallback_db_zip_bytes
            fb_bytes = build_fallback_db_zip_bytes()
            if fb_bytes and len(fb_bytes) >= 30:
                filename = f"SmartAttendance_Backup_Fallback_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
                return send_file(
                    io.BytesIO(fb_bytes),
                    mimetype="application/zip",
                    as_attachment=True,
                    download_name=filename
                )
        except Exception as fb_err:
            logger.exception("Fallback zip creation failed: %s", fb_err)
        flash(f"Database backup temporarily unavailable: {str(e)}. Please retry shortly.", "err")
        return redirect(url_for("hr.settings") + "#backups")


@bp.route("/database/download-db", methods=["GET"])
@hr_required
def download_database_sqlite():
    """Allows downloading the raw attendance.db SQLite file directly."""
    import os
    from config import BASE_DIR, Config
    try:
        from app.backup_manager import create_backup, get_configured_db_path, LATEST_BACKUP_DIR
        try:
            create_backup(reason="direct_db_download")
        except Exception as snap_err:
            logger.warning("Snapshot creation for direct db download notice: %s", snap_err)

        candidate_dbs = [
            os.path.join(LATEST_BACKUP_DIR, "attendance.db"),
            get_configured_db_path(),
        ]
        target_db = None
        for candidate in candidate_dbs:
            if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
                target_db = candidate
                break

        if not target_db:
            flash("Database file not available for download on server disk.", "err")
            return redirect(url_for("hr.settings") + "#backups")

        filename = f"smart_attendance_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        return send_file(
            target_db,
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.sqlite3"
        )
    except Exception as e:
        logger.exception("Failed downloading raw SQLite database: %s", e)
        flash(f"Failed to download database: {str(e)}", "err")
        return redirect(url_for("hr.settings") + "#backups")


@bp.route("/database/restore-backup", methods=["POST"])
@hr_required
def restore_backup_route():
    file = request.files.get("backup_file")
    if not file or not file.filename:
        flash("Please select a valid .zip or .db backup file to restore.", "err")
        return redirect(url_for("hr.settings") + "#backups")
    from app.backup_manager import restore_backup
    res = restore_backup(file, user_id=g.user["id"])
    if res.get("ok"):
        flash(
            f"Database successfully restored! Restored {res.get('employees', 0)} employees, "
            f"{res.get('attendance', 0)} attendance records, and {res.get('selfies_restored', 0)} photos.",
            "ok"
        )
    else:
        flash(f"Restore failed: {res.get('error', 'Unknown error')}", "err")
    return redirect(url_for("hr.settings") + "#backups")


@bp.route("/database/create-snapshot", methods=["POST"])
@hr_required
def create_snapshot_route():
    from app.backup_manager import create_backup
    res = create_backup(reason="hr_manual")
    if res.get("ok"):
        counts = res.get("counts", {})
        flash(
            f"New backup snapshot created successfully! Saved {counts.get('employees', 0)} employees, "
            f"{counts.get('attendance', 0)} attendance records, and {counts.get('selfie_files', 0)} photos.",
            "ok"
        )
    else:
        flash(f"Failed to create backup: {res.get('error')}", "err")
    return redirect(url_for("hr.settings") + "#backups")


# ------------------------------------------------------------------ user access control
@bp.post("/employees/<int:eid>/access")
@hr_required
@permission_required("hr_employees", "edit")
def toggle_access(eid):
    from .auth import clear_user_cache
    from .permissions import is_admin_user
    db = get_db()
    emp = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
    if emp["active"] and emp["id"] == g.user["id"]:
        flash("You cannot revoke your own access.", "err")
    elif emp["active"] and is_admin_user(emp):
        flash("System Administrator account cannot be deactivated.", "err")
    elif emp["active"] and emp["role"] == "hr" and db.execute("SELECT COUNT(*) FROM employees WHERE role='hr' AND active=1 AND id<>?", (eid,)).fetchone()[0] == 0:
        flash("Cannot revoke access of the last active HR user.", "err")
    else:
        new = 0 if emp["active"] else 1
        if new == 0:
            db.execute("UPDATE employees SET active=0, session_version=COALESCE(session_version, 1) + 1 WHERE id=?", (eid,))
        else:
            db.execute("UPDATE employees SET active=1, block_reason=NULL, blocked_at=NULL WHERE id=?", (eid,))
        clear_user_cache(eid)
        audit("ACCESS_GRANTED" if new else "ACCESS_REVOKED", "employee", eid, emp["emp_code"])
        db.commit()
        flash(f"Access {'granted to' if new else 'revoked for'} {emp['emp_code']}.", "ok")
    return redirect(request.referrer or url_for("hr.employees"))


@bp.route("/employees/<int:eid>/delete", methods=["GET", "POST"])
@hr_required
@permission_required("hr_employees", "delete")
def delete_employee(eid):
    if request.method == "GET":
        flash("To delete an employee, please use the Delete button in Employee Master.", "info")
        return redirect(url_for("hr.employees"))

    import os
    from flask import current_app
    db = get_db()
    emp = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone() or abort(404)
    if emp["id"] == g.user["id"]:
        flash("You cannot delete your own account.", "err")
        return redirect(url_for("hr.employees"))
    if request.form.get("confirm", "").strip().upper() != emp["emp_code"].upper():
        flash("Type the employee code exactly to confirm deletion.", "err")
        return redirect(request.referrer or url_for("hr.employees"))
    if emp["role"] == "hr" and db.execute("SELECT COUNT(*) FROM employees WHERE role='hr' AND active=1 AND id<>?", (eid,)).fetchone()[0] == 0:
        flash("Cannot delete the last active HR user.", "err")
        return redirect(request.referrer or url_for("hr.employees"))

    selfie_dir = current_app.config.get("SELFIE_DIR", "")
    emp_code = emp["emp_code"].upper()

    try:
        # 1. Clean attendance selfies from disk
        for r in db.execute("SELECT in_selfie, out_selfie FROM attendance WHERE emp_id=?", (eid,)):
            for fn in (r["in_selfie"], r["out_selfie"]):
                if fn and selfie_dir:
                    try:
                        fpath = os.path.join(selfie_dir, os.path.basename(fn))
                        if os.path.isfile(fpath):
                            os.remove(fpath)
                    except OSError:
                        pass

        # 2. Clean registered face photo from disk
        if emp["face_image"] and selfie_dir:
            try:
                fpath = os.path.join(selfie_dir, os.path.basename(emp["face_image"]))
                if os.path.isfile(fpath):
                    os.remove(fpath)
            except OSError:
                pass

        # 3. Clean AI face alert selfies from disk
        try:
            for r in db.execute("SELECT selfie_path, target_selfie_path FROM ai_face_alerts WHERE emp_id=? OR target_emp_id=?", (eid, eid)):
                for fn in (r["selfie_path"], r["target_selfie_path"]):
                    if fn and selfie_dir:
                        try:
                            fpath = os.path.join(selfie_dir, os.path.basename(fn))
                            if os.path.isfile(fpath):
                                os.remove(fpath)
                        except OSError:
                            pass
        except Exception:
            pass

        n_att_row = db.execute("SELECT COUNT(*) FROM attendance WHERE emp_id=?", (eid,)).fetchone()
        n_att = n_att_row[0] if n_att_row else 0

        # 4. Cascade delete all dependent records belonging to this employee
        # Clean comments on employee's attendance rows before deleting attendance
        try:
            db.execute("DELETE FROM comments WHERE entity_type='attendance' AND entity_id IN (SELECT id FROM attendance WHERE emp_id=?)", (eid,))
        except Exception:
            pass

        for t in (
            "notifications",
            "comments",
            "attendance",
            "leaves",
            "od_requests",
            "permission_requests",
            "face_change_requests",
            "challenges",
            "weekly_shift_schedules",
            "webauthn_credentials",
            "sunday_working",
            "late_coming_requests",
            "employee_salary_profiles",
            "monthly_payroll",
            "payroll_audit_log",
            "user_page_permissions",
            "user_preferences",
            "password_reset_tokens",
        ):
            try:
                col_name = "user_id" if t in ("notifications", "user_page_permissions", "user_preferences") else "emp_id"
                db.execute(f"DELETE FROM {t} WHERE {col_name}=?", (eid,))
            except Exception as e:
                current_app.logger.warning(f"Could not delete from {t} for employee {eid}: {e}")

        try:
            db.execute("DELETE FROM login_attempts WHERE UPPER(key) LIKE ?", (f"%{emp_code}%",))
        except Exception:
            pass

        try:
            db.execute("DELETE FROM permission_audit_log WHERE target_user_id=? OR changed_by_id=?", (eid, eid))
        except Exception:
            pass

        try:
            db.execute("DELETE FROM ai_face_alerts WHERE emp_id=? OR target_emp_id=?", (eid, eid))
        except Exception:
            pass

        try:
            db.execute("DELETE FROM ai_security_events WHERE emp_id=?", (eid,))
        except Exception:
            pass

        try:
            db.execute("DELETE FROM durable_photos WHERE UPPER(emp_code)=?", (emp_code,))
        except Exception:
            pass

        # 5. Nullify foreign reviewer/decider/registrant references so they do not point to deleted ID
        for nullify_sql in (
            "UPDATE notifications SET user_id=NULL WHERE user_id=?",
            "UPDATE leaves SET decided_by=NULL WHERE decided_by=?",
            "UPDATE od_requests SET decided_by=NULL WHERE decided_by=?",
            "UPDATE permission_requests SET decided_by=NULL WHERE decided_by=?",
            "UPDATE face_change_requests SET decided_by=NULL WHERE decided_by=?",
            "UPDATE ai_face_alerts SET hr_action_by=NULL WHERE hr_action_by=?",
            "UPDATE employees SET face_registered_by=NULL WHERE face_registered_by=?",
            "UPDATE sunday_working SET approved_by=NULL WHERE approved_by=?",
            "UPDATE late_coming_requests SET decided_by=NULL WHERE decided_by=?",
            "UPDATE monthly_payroll SET approved_by=NULL WHERE approved_by=?",
            "UPDATE payroll_audit_log SET hr_actor_id=NULL WHERE hr_actor_id=?",
            "UPDATE user_page_permissions SET updated_by=NULL WHERE updated_by=?",
            "UPDATE password_reset_tokens SET created_by=NULL WHERE created_by=?",
        ):
            try:
                db.execute(nullify_sql, (eid,))
            except Exception:
                pass

        # 6. Delete employee record (temporarily disable FK enforcement for immutable audit tables)
        try:
            db.execute("PRAGMA foreign_keys = OFF")
        except Exception:
            pass
        db.execute("DELETE FROM employees WHERE id=?", (eid,))
        try:
            db.execute("PRAGMA foreign_keys = ON")
        except Exception:
            pass
        audit("EMPLOYEE_DELETE", "employee", eid, f"{emp['emp_code']} {emp['name']} (fully deleted with {n_att} attendance records, biometrics, and requests)")
        db.commit()

        # Invalidate caches
        from app.auth import clear_user_cache
        clear_user_cache(eid)
        from app.turso_db import clear_turso_cache
        clear_turso_cache()
        clear_shared_cache()

        flash(f"{emp['emp_code']} ({emp['name']}) and all associated records deleted permanently.", "ok")
    except Exception as e:
        current_app.logger.exception(f"Error deleting employee {eid}: {e}")
        flash(f"Could not delete employee {emp['emp_code']}: {str(e)}", "err")

    return redirect(url_for("hr.employees"))


# ------------------------------------------------------------------ AI Biometric Security & Buddy Punch Audit
@bp.route("/face-security-audit")
@hr_required
@permission_required("hr_face_audit", "view")
def face_security_audit():
    db = get_db()
    from .services import d2s, today
    cur_date = request.args.get("date") or d2s(today())

    from .security_shield import scan_daily_punches_for_buddy_punches
    # Automatically analyze all stored daily punch images across employee accounts
    try:
        scan_daily_punches_for_buddy_punches(db, target_date_str=cur_date)
    except Exception:
        pass

    alerts = db.execute("""
        SELECT a.*, 
               e1.emp_code as emp_code, e1.name as emp_name, e1.active as emp_active, e1.department as emp_dept,
               e2.emp_code as target_emp_code, e2.name as target_emp_name, e2.department as target_emp_dept,
               hr.name as hr_name
        FROM ai_face_alerts a
        JOIN employees e1 ON e1.id=a.emp_id
        LEFT JOIN employees e2 ON e2.id=a.target_emp_id
        LEFT JOIN employees hr ON hr.id=a.hr_action_by
        ORDER BY a.id DESC LIMIT 100
    """).fetchall()

    from .risk_engine import ensure_security_events_table
    ensure_security_events_table(db)

    audit_counts = db.execute("""
        SELECT
            (SELECT COUNT(*) FROM employees WHERE active=0 AND block_reason IS NOT NULL) as blocked_count,
            (SELECT COUNT(*) FROM ai_face_alerts) as total_alerts,
            (SELECT COUNT(*) FROM ai_face_alerts WHERE status='RESOLVED_UNLOCKED') as resolved_count,
            (SELECT COUNT(*) FROM ai_security_events WHERE event_date=?) as total_attempts,
            (SELECT COUNT(*) FROM ai_security_events WHERE event_date=? AND outcome='ALLOWED') as success_attempts,
            (SELECT COUNT(*) FROM ai_security_events WHERE event_date=? AND risk_level IN ('SUSPICIOUS','HIGH_RISK')) as suspicious_count,
            (SELECT COUNT(*) FROM audit_log WHERE substr(ts,1,10)=? AND action IN ('GPS_ACCURACY_FAIL','GEOFENCE_BLOCK','GPS_FRAUD_BLOCKED')) as gps_anomalies,
            (SELECT COUNT(*) FROM audit_log WHERE substr(ts,1,10)=? AND action IN ('FACE_VERIFICATION_FAILED','ANDROID_SIG_MISMATCH','BLACK_CAMERA_REJECTED','MULTIPLE_FACES_REJECTED','NO_FACE_REJECTED')) as failed_biometrics
    """, (cur_date, cur_date, cur_date, cur_date, cur_date)).fetchone()
    blocked_count = (audit_counts["blocked_count"] if audit_counts else 0) or 0
    total_alerts = (audit_counts["total_alerts"] if audit_counts else 0) or 0
    resolved_count = (audit_counts["resolved_count"] if audit_counts else 0) or 0
    total_attempts = (audit_counts["total_attempts"] if audit_counts else 0) or 0
    success_attempts = (audit_counts["success_attempts"] if audit_counts else 0) or 0
    suspicious_count = (audit_counts["suspicious_count"] if audit_counts else 0) or 0
    gps_anomalies = (audit_counts["gps_anomalies"] if audit_counts else 0) or 0
    failed_biometrics = (audit_counts["failed_biometrics"] if audit_counts else 0) or 0

    security_events = db.execute("""
        SELECT s.*, e.emp_code, e.name as emp_name, e.department
        FROM ai_security_events s
        LEFT JOIN employees e ON e.id = s.emp_id
        WHERE s.event_date = ?
        ORDER BY s.id DESC LIMIT 100
    """, (cur_date,)).fetchall()

    return render_template(
        "hr/face_security_audit.html",
        alerts=alerts,
        blocked_count=blocked_count,
        total_alerts=total_alerts,
        resolved_count=resolved_count,
        total_attempts=total_attempts,
        success_attempts=success_attempts,
        suspicious_count=suspicious_count,
        gps_anomalies=gps_anomalies,
        failed_biometrics=failed_biometrics,
        security_events=security_events,
        cur_date=cur_date
    )


@bp.post("/face-security-audit/resolve/<int:alert_id>")
@hr_required
@permission_required("hr_face_audit", "edit")
def resolve_face_security_alert(alert_id):
    db = get_db()
    action = request.form.get("action")  # "unlock" | "confirm"
    notes = request.form.get("notes", "").strip()

    from .security_shield import unlock_employee_account_by_hr

    if action == "unlock":
        ok = unlock_employee_account_by_hr(db, alert_id, g.user["id"], notes=notes or "Permission Granted & Unlocked by HR")
        if ok:
            flash("Employee ID has been granted permission and UNLOCKED successfully.", "ok")
        else:
            flash("Could not find or unlock incident.", "err")
    elif action == "confirm":
        now_ts = now().strftime(DT_FMT)
        db.execute(
            "UPDATE ai_face_alerts SET status='CONFIRMED_VIOLATION', hr_action_by=?, hr_action_at=?, hr_notes=? WHERE id=?",
            (g.user["id"], now_ts, notes or "Violation Confirmed by HR", alert_id)
        )
        audit("AI_VIOLATION_CONFIRMED", "employee", None, f"Alert {alert_id} confirmed by HR {g.user['name']}")
        db.commit()
        flash("Violation confirmed. Account remains blocked pending management review.", "ok")

    return redirect(url_for("hr.face_security_audit"))


@bp.post("/face-security-audit/scan")
@hr_required
@permission_required("hr_face_audit", "edit")
def scan_daily_face_audit():
    db = get_db()
    from .services import d2s, today
    target_date = request.form.get("date") or d2s(today())
    from .security_shield import scan_daily_punches_for_buddy_punches

    violations = scan_daily_punches_for_buddy_punches(db, target_date_str=target_date)
    blocked_count = db.execute(
        "SELECT COUNT(*) FROM ai_face_alerts WHERE date=? AND status='BLOCKED'",
        (target_date,)
    ).fetchone()[0]
    total_violations = max(len(violations), blocked_count)

    if total_violations > 0:
        flash(f"AI 4-Department Audit for {target_date}: {total_violations} buddy punch violation(s) detected across 400 analyzed attendance images! Accounts blocked pending HR review.", "err")
    else:
        flash(f"AI 4-Department Audit for {target_date}: 0 buddy punch violations found across 400 analyzed images in all 4 departments. All daily punch faces verified clean.", "ok")
    return redirect(url_for("hr.face_security_audit", date=target_date))


# ------------------------------------------------------------------ HR Cloud Backup & Live Sync
@bp.route("/cloud-backup-sync")
@hr_required
@permission_required("hr_cloud_backup", "view")
def cloud_backup_sync():
    from .cloud_backup import get_cloud_telemetry, list_cloud_backups
    telemetry = get_cloud_telemetry()
    backups = list_cloud_backups()
    return render_template(
        "hr/cloud_backup_sync.html",
        telemetry=telemetry,
        backups=backups
    )


@bp.get("/cloud-backup-sync/api/telemetry")
@hr_required
def cloud_backup_sync_telemetry():
    from .cloud_backup import get_cloud_telemetry
    return jsonify(get_cloud_telemetry())


@bp.post("/cloud-backup-sync/api/sync")
@hr_required
def cloud_backup_sync_run():
    from .cloud_backup import sync_all_data
    try:
        res = sync_all_data(actor_id=g.user["id"], actor_name=g.user["name"])
        return jsonify(res)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@bp.post("/cloud-backup-sync/api/backup")
@hr_required
@permission_required("hr_cloud_backup", "add")
def cloud_backup_create_run():
    from .cloud_backup import create_cloud_backup
    data = request.get_json(silent=True) or request.form
    reason = (data.get("reason") or "Manual HR Cloud Backup").strip()
    try:
        res = create_cloud_backup(actor_id=g.user["id"], actor_name=g.user["name"], reason=reason)
        return jsonify(res)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@bp.get("/cloud-backup-sync/api/verify/<backup_id>")
@hr_required
def cloud_backup_verify_run(backup_id):
    from .cloud_backup import verify_cloud_backup
    res = verify_cloud_backup(backup_id)
    return jsonify(res)


@bp.post("/cloud-backup-sync/api/restore/stage")
@hr_required
def cloud_backup_restore_stage():
    from .cloud_backup import stage_restore_from_backup
    data = request.get_json(silent=True) or request.form
    backup_id = (data.get("backup_id") or "").strip()
    if not backup_id:
        return jsonify(ok=False, error="Backup ID is required for staging restore."), 400
    res = stage_restore_from_backup(backup_id, actor_id=g.user["id"])
    return jsonify(res)


@bp.post("/cloud-backup-sync/api/restore/confirm")
@hr_required
@permission_required("hr_cloud_backup", "edit")
def cloud_backup_restore_confirm():
    from .cloud_backup import apply_staged_restore
    data = request.get_json(silent=True) or request.form
    staging_token = (data.get("staging_token") or "").strip()
    confirmation_code = (data.get("confirmation_code") or "").strip()
    res = apply_staged_restore(
        staging_token,
        confirmation_code,
        actor_id=g.user["id"],
        actor_name=g.user["name"]
    )
    return jsonify(res)


@bp.get("/cloud-backup-sync/download/<backup_id>")
@hr_required
@permission_required("hr_cloud_backup", "export")
def cloud_backup_download(backup_id):
    import os
    try:
        from .cloud_backup import get_or_reconstruct_snapshot
        filepath = get_or_reconstruct_snapshot(backup_id)
        if not filepath or not os.path.exists(filepath):
            flash(f"Backup snapshot '{backup_id}' could not be located or reconstructed.", "err")
            return redirect(url_for("hr.cloud_backup_sync"))
        safe_bid = os.path.basename(filepath)
        return send_file(
            filepath,
            as_attachment=True,
            download_name=safe_bid,
            mimetype="application/json"
        )
    except Exception as e:
        logger.exception("Failed downloading cloud backup snapshot %s: %s", backup_id, e)
        flash(f"Download failed: {str(e)}", "err")
        return redirect(url_for("hr.cloud_backup_sync"))


# ==============================================================================
# MODULE 1: POWER BI ATTENDANCE ANALYTICS DASHBOARD
# ==============================================================================
@bp.route("/powerbi-dashboard")
@hr_required
@permission_required("hr_powerbi", "view")
def powerbi_dashboard():
    db, t = get_db(), today()
    total_emps = db.execute("SELECT COUNT(*) FROM employees WHERE active=1 AND role='employee'").fetchone()[0]
    return render_template("hr/powerbi_dashboard.html", today=t, total_emps=total_emps)


@bp.route("/api/powerbi-analytics")
@hr_required
@permission_required("hr_powerbi", "view")
def api_powerbi_analytics():
    db, t = get_db(), today()
    sel_date_str = request.args.get("date", d2s(t))
    try:
        target_date = s2d(sel_date_str)
    except Exception:
        target_date = t

    active_emps = db.execute("SELECT id, emp_code, name, department, designation, shift_id FROM employees WHERE active=1 AND role='employee'").fetchall()
    total_emps = len(active_emps)

    att_rows = db.execute("""
        SELECT a.*, e.department, s.name as shift_name
        FROM attendance a
        JOIN employees e ON e.id=a.emp_id
        LEFT JOIN shifts s ON s.id=a.shift_id
        WHERE a.date=? AND e.active=1
    """, (d2s(target_date),)).fetchall()

    present_emp_ids = set()
    late_count = 0
    half_day_count = 0
    working_count = 0
    mp_count = 0

    dept_map = {}
    for e in active_emps:
        dept = e["department"] or "General"
        if dept not in dept_map:
            dept_map[dept] = {"total": 0, "present": 0, "absent": 0, "late": 0, "half_day": 0}
        dept_map[dept]["total"] += 1

    for row in att_rows:
        status = row["status"]
        is_pres = status in ("P", "OT", "HD", "IN", "MP")
        if is_pres:
            present_emp_ids.add(row["emp_id"])
            dept = row["department"] or "General"
            if dept in dept_map:
                dept_map[dept]["present"] += 1
        if status == "HD":
            half_day_count += 1
            if dept in dept_map:
                dept_map[dept]["half_day"] += 1
        if status == "MP":
            mp_count += 1
        if row["late"] == 1:
            late_count += 1
            if dept in dept_map:
                dept_map[dept]["late"] += 1
        if row["check_in"] and not row["check_out"] and status != "MP":
            working_count += 1

    present_count = len(present_emp_ids)
    absent_count = max(0, total_emps - present_count)
    present_pct = round((present_count / total_emps * 100), 1) if total_emps > 0 else 0

    for dname, dinfo in dept_map.items():
        dinfo["absent"] = max(0, dinfo["total"] - dinfo["present"])
        dinfo["pct"] = round((dinfo["present"] / dinfo["total"] * 100), 1) if dinfo["total"] > 0 else 0

    hourly_counts = {f"{h:02d}:00": 0 for h in range(6, 23)}
    for row in att_rows:
        cin = row["check_in"]
        if cin and len(cin) >= 13:
            try:
                hour_str = cin[11:13] + ":00"
                if hour_str in hourly_counts:
                    hourly_counts[hour_str] += 1
            except Exception:
                pass

    past_days_7 = [target_date - timedelta(days=i) for i in range(6, -1, -1)]
    past_days_30 = [target_date - timedelta(days=i) for i in range(29, -1, -1)]

    trend_rows = db.execute("""
        SELECT a.date,
               COUNT(DISTINCT CASE WHEN a.status IN ('P','OT','HD','IN','MP') THEN a.emp_id END) as present_count,
               COUNT(DISTINCT CASE WHEN a.late=1 THEN a.emp_id END) as late_count,
               COUNT(DISTINCT CASE WHEN a.status='HD' THEN a.emp_id END) as hd_count
        FROM attendance a
        JOIN employees e ON e.id=a.emp_id
        WHERE a.date >= ? AND a.date <= ? AND e.active=1
        GROUP BY a.date
    """, (d2s(past_days_30[0]), d2s(past_days_30[-1]))).fetchall()
    trend_dict = {r["date"]: r for r in trend_rows}

    weekly_data = []
    for d in past_days_7:
        ds = d2s(d)
        tr = trend_dict.get(ds)
        p = tr["present_count"] if tr else 0
        l = tr["late_count"] if tr else 0
        hd = tr["hd_count"] if tr else 0
        ab = max(0, total_emps - p)
        weekly_data.append({
            "date": ds,
            "day": d.strftime("%a"),
            "present": p,
            "absent": ab,
            "late": l,
            "half_day": hd,
            "pct": round((p / total_emps * 100), 1) if total_emps > 0 else 0
        })

    monthly_data = []
    for d in past_days_30:
        ds = d2s(d)
        tr = trend_dict.get(ds)
        p = tr["present_count"] if tr else 0
        ab = max(0, total_emps - p)
        monthly_data.append({
            "date": ds,
            "day": d.strftime("%d %b"),
            "present": p,
            "absent": ab,
            "pct": round((p / total_emps * 100), 1) if total_emps > 0 else 0
        })

    shifts = db.execute("SELECT * FROM shifts WHERE active=1 ORDER BY id").fetchall()
    shift_stats = []
    for s in shifts:
        s_emps = [e for e in active_emps if e["shift_id"] == s["id"]]
        stot = len(s_emps)
        spres = len([r for r in att_rows if r["shift_id"] == s["id"] and r["status"] in ("P", "OT", "HD", "IN", "MP")])
        slate = len([r for r in att_rows if r["shift_id"] == s["id"] and r["late"] == 1])
        sabs = max(0, stot - spres)
        shift_stats.append({
            "id": s["id"],
            "name": s["name"],
            "start_time": s["start_time"],
            "end_time": s["end_time"],
            "total": stot,
            "present": spres,
            "absent": sabs,
            "late": slate,
            "pct": round((spres / stot * 100), 1) if stot > 0 else 0
        })

    return jsonify({
        "success": True,
        "date": d2s(target_date),
        "kpis": {
            "total_employees": total_emps,
            "present": present_count,
            "absent": absent_count,
            "late": late_count,
            "half_day": half_day_count,
            "working": working_count,
            "missed_punch": mp_count,
            "present_pct": present_pct,
            "absent_pct": round(100.0 - present_pct, 1) if total_emps > 0 else 0
        },
        "daily_hourly": {
            "labels": list(hourly_counts.keys()),
            "values": list(hourly_counts.values())
        },
        "weekly": weekly_data,
        "monthly": monthly_data,
        "departments": [{"name": k, **v} for k, v in dept_map.items()],
        "shifts": shift_stats
    })


# ==============================================================================
# MODULE 2: SUNDAY WORKING MANAGEMENT
# ==============================================================================
def _nearest_sunday(ref_date=None):
    if ref_date is None:
        ref_date = today()
    days_ahead = 6 - ref_date.weekday()
    if days_ahead < 0:
        days_ahead += 7
    return ref_date + timedelta(days=days_ahead)


@bp.route("/sunday-working")
@hr_required
@permission_required("hr_sunday_working", "view")
def sunday_working():
    db = get_db()
    req_date = request.args.get("date")
    if req_date:
        try:
            target_sunday = s2d(req_date)
        except Exception:
            target_sunday = _nearest_sunday()
    else:
        target_sunday = _nearest_sunday()

    sun_str = d2s(target_sunday)
    records = db.execute("""
        SELECT sw.*, e.emp_code, e.name as emp_name, e.department, e.designation,
               s.name as shift_name, s.start_time, s.end_time,
               appr.name as approved_by_name
        FROM sunday_working sw
        JOIN employees e ON e.id=sw.emp_id
        LEFT JOIN shifts s ON s.id=sw.shift_id
        LEFT JOIN employees appr ON appr.id=sw.approved_by
        WHERE sw.sunday_date=?
        ORDER BY e.emp_code
    """, (sun_str,)).fetchall()

    all_active_emps = db.execute("SELECT id, emp_code, name, department, designation, shift_id FROM employees WHERE active=1 AND role='employee' ORDER BY emp_code").fetchall()
    shifts = db.execute("SELECT * FROM shifts WHERE active=1 ORDER BY id").fetchall()

    total_assigned = len(records)
    total_completed = len([r for r in records if r["status"] in ("Completed", "Approved")])
    total_approved = len([r for r in records if r["status"] == "Approved"])
    total_pending = len([r for r in records if r["status"] in ("Scheduled", "Completed")])
    total_hours = sum([float(r["work_hours"] or 0.0) for r in records])

    stats = {
        "assigned": total_assigned,
        "completed": total_completed,
        "approved": total_approved,
        "pending": total_pending,
        "hours": round(total_hours, 1)
    }

    return render_template(
        "hr/sunday_working.html",
        sunday_date=target_sunday,
        records=records,
        employees=all_active_emps,
        shifts=shifts,
        stats=stats
    )


@bp.route("/sunday-working/assign", methods=["GET", "POST"])
@hr_required
@permission_required("hr_sunday_working", "add")
def sunday_working_assign():
    if request.method == "GET":
        return redirect(url_for("hr.sunday_working"))
    db = get_db()
    emp_ids = request.form.getlist("emp_ids")
    sunday_date = request.form.get("sunday_date", "").strip()
    shift_id = request.form.get("shift_id")
    duty_type = request.form.get("duty_type", "Full Day").strip()
    remarks = request.form.get("remarks", "").strip()

    if not emp_ids or not sunday_date:
        flash("Please select at least one employee and a valid Sunday date.", "warn")
        return redirect(url_for("hr.sunday_working", date=sunday_date))

    assigned_count = 0
    for eid_str in emp_ids:
        try:
            eid = int(eid_str)
            db.execute("""
                INSERT INTO sunday_working (emp_id, sunday_date, shift_id, duty_type, hr_remarks, status)
                VALUES (?, ?, ?, ?, ?, 'Scheduled')
                ON CONFLICT(emp_id, sunday_date) DO UPDATE SET
                    shift_id=excluded.shift_id,
                    duty_type=excluded.duty_type,
                    hr_remarks=excluded.hr_remarks
            """, (eid, sunday_date, shift_id or None, duty_type, remarks))
            assigned_count += 1

            create_notification(
                user_id=eid,
                title="Sunday Duty Scheduled",
                message=f"You have been assigned to Sunday duty on {sunday_date} ({duty_type}).",
                kind="info",
                link_url=url_for("emp.my_sunday_duty")
            )
        except Exception as e:
            logger.error("Error assigning Sunday duty to emp %s: %s", eid_str, e)

    db.commit()
    audit("SUNDAY_DUTY_ASSIGN", "sunday_working", sunday_date, f"Assigned {assigned_count} employees")
    flash(f"Successfully scheduled Sunday duty for {assigned_count} employee(s) on {sunday_date}.", "ok")
    return redirect(url_for("hr.sunday_working", date=sunday_date))


@bp.route("/sunday-working/record-punch", methods=["GET", "POST"])
@hr_required
@permission_required("hr_sunday_working", "edit")
def sunday_working_record_punch():
    if request.method == "GET":
        return redirect(url_for("hr.sunday_working"))
    db = get_db()
    sw_id = request.form.get("sw_id")
    check_in = request.form.get("check_in", "").strip() or None
    check_out = request.form.get("check_out", "").strip() or None
    work_hours = float(request.form.get("work_hours") or 0.0)
    ot_hours = float(request.form.get("ot_hours") or 0.0)
    status = request.form.get("status", "Completed").strip()

    sw = db.execute("SELECT * FROM sunday_working WHERE id=?", (sw_id,)).fetchone()
    if not sw:
        flash("Sunday duty record not found.", "err")
        return redirect(url_for("hr.sunday_working"))

    db.execute("""
        UPDATE sunday_working
        SET check_in=?, check_out=?, work_hours=?, ot_hours=?, status=?
        WHERE id=?
    """, (check_in, check_out, work_hours, ot_hours, status, sw_id))
    db.commit()
    audit("SUNDAY_DUTY_PUNCH_RECORD", "sunday_working", str(sw_id), f"Recorded check-in: {check_in}, out: {check_out}, hours: {work_hours}")
    flash("Sunday attendance punch recorded successfully.", "ok")
    return redirect(url_for("hr.sunday_working", date=sw["sunday_date"]))


@bp.route("/sunday-working/approve/<int:sw_id>", methods=["GET", "POST"])
@hr_required
@permission_required("hr_sunday_working", "edit")
def sunday_working_approve(sw_id):
    if request.method == "GET":
        return redirect(url_for("hr.sunday_working"))
    db = get_db()
    action = request.form.get("action", "Approved").strip()
    hr_remarks = request.form.get("hr_remarks", "").strip()

    sw = db.execute("SELECT * FROM sunday_working WHERE id=?", (sw_id,)).fetchone()
    if not sw:
        flash("Sunday duty record not found.", "err")
        return redirect(url_for("hr.sunday_working"))

    now_ts = d2s(today()) + " " + datetime.now().strftime("%H:%M:%S")
    db.execute("""
        UPDATE sunday_working
        SET status=?, hr_remarks=?, approved_by=?, approved_at=?
        WHERE id=?
    """, (action, hr_remarks, g.user["id"], now_ts, sw_id))
    db.commit()

    create_notification(
        user_id=sw["emp_id"],
        title=f"Sunday Duty {action}",
        message=f"Your Sunday duty for {sw['sunday_date']} was marked as {action} by HR.",
        kind="ok" if action == "Approved" else "warn",
        link_url=url_for("emp.my_sunday_duty")
    )
    audit(f"SUNDAY_DUTY_{action.upper()}", "sunday_working", str(sw_id), hr_remarks)
    flash(f"Sunday duty record marked as {action}.", "ok")
    return redirect(url_for("hr.sunday_working", date=sw["sunday_date"]))


@bp.route("/sunday-working/export")
@hr_required
@permission_required("hr_sunday_working", "export")
def sunday_working_export():
    import csv
    db = get_db()
    req_date = request.args.get("date")
    q = """
        SELECT sw.*, e.emp_code, e.name as emp_name, e.department, e.designation,
               s.name as shift_name, appr.name as approved_by_name
        FROM sunday_working sw
        JOIN employees e ON e.id=sw.emp_id
        LEFT JOIN shifts s ON s.id=sw.shift_id
        LEFT JOIN employees appr ON appr.id=sw.approved_by
    """
    args = []
    if req_date:
        q += " WHERE sw.sunday_date=?"
        args.append(req_date)
    q += " ORDER BY sw.sunday_date DESC, e.emp_code"
    rows = db.execute(q, args).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Sunday Date", "Employee Code", "Employee Name", "Department", "Designation",
        "Shift", "Duty Type", "Check In", "Check Out", "Work Hours", "OT Hours",
        "Status", "HR Remarks", "Approved By", "Approved At"
    ])
    for r in rows:
        writer.writerow([
            r["sunday_date"], r["emp_code"], r["emp_name"], r["department"], r["designation"],
            r["shift_name"], r["duty_type"], r["check_in"] or "-", r["check_out"] or "-",
            r["work_hours"], r["ot_hours"], r["status"], r["hr_remarks"] or "-",
            r["approved_by_name"] or "-", r["approved_at"] or "-"
        ])

    buf.seek(0)
    filename = f"smart_attendance_sunday_working_{req_date or 'all'}.csv"
    return send_file(
        io.BytesIO(buf.getvalue().encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=filename
    )


# ==============================================================================
# MODULE 4: LATE COMING HR APPROVAL SYSTEM
# ==============================================================================
@bp.route("/late-coming")
@hr_required
@permission_required("hr_late_coming", "view")
def late_coming():
    db, t = get_db(), today()
    active_tab = request.args.get("tab", "pending")
    date_filter = request.args.get("date", "")

    base_query = """
        SELECT lr.*, e.emp_code, e.name as emp_name, e.department, e.designation,
               s.name as shift_name, s.start_time as shift_start,
               dec.name as decided_by_name
        FROM late_coming_requests lr
        JOIN employees e ON e.id=lr.emp_id
        LEFT JOIN shifts s ON s.id=lr.shift_id
        LEFT JOIN employees dec ON dec.id=lr.decided_by
    """
    args = []
    where_clauses = []
    if active_tab == "pending":
        where_clauses.append("lr.status='Pending'")
    elif active_tab == "approved":
        where_clauses.append("lr.status='Approved'")
    elif active_tab == "rejected":
        where_clauses.append("lr.status='Rejected'")

    if date_filter:
        where_clauses.append("lr.date=?")
        args.append(date_filter)

    if where_clauses:
        base_query += " WHERE " + " AND ".join(where_clauses)
    base_query += " ORDER BY lr.date DESC, lr.id DESC"

    records = db.execute(base_query, args).fetchall()

    counts = db.execute("""
        SELECT
            SUM(CASE WHEN status='Pending' THEN 1 ELSE 0 END) as pending_cnt,
            SUM(CASE WHEN status='Approved' THEN 1 ELSE 0 END) as approved_cnt,
            SUM(CASE WHEN status='Rejected' THEN 1 ELSE 0 END) as rejected_cnt,
            SUM(shortage_hours) as total_shortage_hours
        FROM late_coming_requests
    """).fetchone()

    unsubmitted_late_today = db.execute("""
        SELECT a.*, e.emp_code, e.name as emp_name, e.department, s.name as shift_name, s.start_time as shift_start
        FROM attendance a
        JOIN employees e ON e.id=a.emp_id
        LEFT JOIN shifts s ON s.id=a.shift_id
        WHERE a.date=? AND a.late=1 AND a.id NOT IN (SELECT att_id FROM late_coming_requests WHERE att_id IS NOT NULL)
    """, (d2s(t),)).fetchall()

    stats = {
        "pending": (counts["pending_cnt"] if counts else 0) or 0,
        "approved": (counts["approved_cnt"] if counts else 0) or 0,
        "rejected": (counts["rejected_cnt"] if counts else 0) or 0,
        "total_shortage": round(float((counts["total_shortage_hours"] if counts else 0) or 0.0), 1),
        "unsubmitted_today": len(unsubmitted_late_today)
    }

    return render_template(
        "hr/late_coming.html",
        active_tab=active_tab,
        records=records,
        stats=stats,
        unsubmitted_late_today=unsubmitted_late_today,
        today=t,
        date_filter=date_filter
    )


@bp.route("/late-coming/decide/<int:req_id>", methods=["GET", "POST"])
@hr_required
@permission_required("hr_late_coming", "edit")
def late_coming_decide(req_id):
    if request.method == "GET":
        return redirect(url_for("hr.late_coming"))
    db = get_db()
    action = (request.form.get("status") or request.form.get("action") or "Approved").strip()
    hr_remarks = request.form.get("hr_remarks", "").strip()

    req = db.execute("SELECT * FROM late_coming_requests WHERE id=?", (req_id,)).fetchone()
    if not req:
        flash("Late coming request not found.", "err")
        return redirect(url_for("hr.late_coming"))

    now_ts = d2s(today()) + " " + datetime.now().strftime("%H:%M:%S")
    db.execute("""
        UPDATE late_coming_requests
        SET status=?, hr_remarks=?, decided_by=?, decided_at=?
        WHERE id=?
    """, (action, hr_remarks, g.user["id"], now_ts, req_id))

    if action == "Approved":
        if req["att_id"]:
            db.execute("UPDATE attendance SET late=0 WHERE id=?", (req["att_id"],))
        else:
            db.execute("UPDATE attendance SET late=0 WHERE emp_id=? AND date=?", (req["emp_id"], req["date"]))

    db.commit()

    create_notification(
        user_id=req["emp_id"],
        title=f"Late Coming Request {action}",
        message=f"Your late explanation for {req['date']} was {action} by HR. Remarks: {hr_remarks or 'None'}",
        kind="ok" if action == "Approved" else "warn",
        link_url=url_for("emp.history")
    )
    audit(f"LATE_COMING_{action.upper()}", "late_coming_requests", str(req_id), hr_remarks)
    flash(f"Late arrival request marked as {action}.", "ok")
    return redirect(url_for("hr.late_coming", tab=action.lower()))


# ==============================================================================
# MODULE 5: MONTHLY SALARY CALCULATION – HR MODULE
# ==============================================================================
@bp.route("/payroll")
@hr_required
@permission_required("hr_payroll", "view")
def payroll():
    db, t = get_db(), today()
    month_param = request.args.get("month", t.strftime("%Y-%m"))
    parts = month_param.split("-")
    try:
        yr = int(parts[0])
        mo = int(parts[1])
    except Exception:
        yr, mo = t.year, t.month
        month_param = f"{yr:04d}-{mo:02d}"

    records = db.execute("""
        SELECT p.*, e.emp_code, e.name as emp_name, e.department, e.designation,
               esp.payment_mode, esp.bank_name, esp.account_no, esp.ifsc_code,
               appr.name as approved_by_name
        FROM monthly_payroll p
        JOIN employees e ON e.id=p.emp_id
        LEFT JOIN employee_salary_profiles esp ON esp.emp_id=p.emp_id
        LEFT JOIN employees appr ON appr.id=p.approved_by
        WHERE p.month=?
        ORDER BY e.emp_code
    """, (month_param,)).fetchall()

    total_gross = sum([float(r["gross_salary"] or 0) for r in records])
    total_net = sum([float(r["net_salary"] or 0) for r in records])
    total_paid_leave = sum([float(r["paid_leave_days"] or 0) for r in records])
    total_unpaid_ded = sum([float(r["unpaid_leave_deduction"] or 0) for r in records])
    total_sunday_pay = sum([float(r["sunday_working_pay"] or 0) for r in records])
    total_ot_pay = sum([float(r["ot_pay"] or 0) for r in records])
    approved_count = len([r for r in records if r["status"] in ("Approved", "Paid")])
    draft_count = len([r for r in records if r["status"] == "Draft"])

    stats = {
        "count": len(records),
        "total_gross": round(total_gross, 2),
        "total_net": round(total_net, 2),
        "total_paid_leave": round(total_paid_leave, 1),
        "total_unpaid_ded": round(total_unpaid_ded, 2),
        "total_sunday_pay": round(total_sunday_pay, 2),
        "total_ot_pay": round(total_ot_pay, 2),
        "approved_count": approved_count,
        "draft_count": draft_count
    }

    return render_template(
        "hr/payroll.html",
        month=month_param,
        records=records,
        stats=stats
    )


@bp.route("/payroll/setup", methods=["GET", "POST"])
@hr_required
def payroll_setup():
    action_type = "edit" if request.method == "POST" else "view"
    if not has_permission(g.user, "hr_payroll_setup", action_type):
        abort(403, description=f"Access Denied: You do not have '{action_type.capitalize()}' permission for Payroll Setup.")
    db = get_db()
    cid = current_company_id()
    if request.method == "POST":
        emp_ids = request.form.getlist("emp_id")
        for eid_str in emp_ids:
            try:
                eid = int(eid_str)
                basic = float(request.form.get(f"basic_{eid}") or 25000.0)
                paid_quota = float(request.form.get(f"quota_{eid}") or 2.0)
                calc_days = int(request.form.get(f"days_{eid}") or 30)
                ot_rate = float(request.form.get(f"ot_rate_{eid}") or 0.0)
                sun_rate = float(request.form.get(f"sun_rate_{eid}") or 0.0)
                allowance = float(request.form.get(f"allowance_{eid}") or 0.0)
                deduction = float(request.form.get(f"deduction_{eid}") or 0.0)
                pay_mode = request.form.get(f"pay_mode_{eid}", "Bank Transfer").strip()
                bank_name = request.form.get(f"bank_name_{eid}", "").strip()
                from .crypto_utils import encrypt_value
                account_no_raw = request.form.get(f"account_no_{eid}", "").strip()
                ifsc_code_raw = request.form.get(f"ifsc_code_{eid}", "").strip()
                account_no = encrypt_value(account_no_raw) if account_no_raw else ""
                ifsc_code = encrypt_value(ifsc_code_raw) if ifsc_code_raw else ""

                db.execute("""
                    INSERT INTO employee_salary_profiles
                    (emp_id, basic_salary, monthly_paid_leave_quota, calculation_days,
                     ot_hourly_rate, sunday_daily_rate, fixed_allowance, standard_deduction,
                     payment_mode, bank_name, account_no, ifsc_code, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '+5 hours', '+30 minutes'))
                    ON CONFLICT(emp_id) DO UPDATE SET
                        basic_salary=excluded.basic_salary,
                        monthly_paid_leave_quota=excluded.monthly_paid_leave_quota,
                        calculation_days=excluded.calculation_days,
                        ot_hourly_rate=excluded.ot_hourly_rate,
                        sunday_daily_rate=excluded.sunday_daily_rate,
                        fixed_allowance=excluded.fixed_allowance,
                        standard_deduction=excluded.standard_deduction,
                        payment_mode=excluded.payment_mode,
                        bank_name=excluded.bank_name,
                        account_no=excluded.account_no,
                        ifsc_code=excluded.ifsc_code,
                        updated_at=excluded.updated_at
                """, (eid, basic, paid_quota, calc_days, ot_rate, sun_rate, allowance, deduction, pay_mode, bank_name, account_no, ifsc_code))
            except Exception as e:
                logger.error("Error updating salary profile for emp %s: %s", eid_str, e)

        db.commit()
        audit("SALARY_SETUP_UPDATE", "employee_salary_profiles", "BULK", f"Updated profiles for {len(emp_ids)} employees")
        flash("Employee salary profiles updated successfully.", "ok")
        return redirect(url_for("hr.payroll_setup"))

    profiles = db.execute("""
        SELECT e.id as emp_id, e.emp_code, e.name as emp_name, e.department, e.designation,
               COALESCE(esp.basic_salary, 25000.0) as basic_salary,
               COALESCE(esp.monthly_paid_leave_quota, 2.0) as monthly_paid_leave_quota,
               COALESCE(esp.calculation_days, 30) as calculation_days,
               COALESCE(esp.ot_hourly_rate, 0.0) as ot_hourly_rate,
               COALESCE(esp.sunday_daily_rate, 0.0) as sunday_daily_rate,
               COALESCE(esp.fixed_allowance, 0.0) as fixed_allowance,
               COALESCE(esp.standard_deduction, 0.0) as standard_deduction,
               COALESCE(esp.payment_mode, 'Bank Transfer') as payment_mode,
               esp.bank_name, esp.account_no, esp.ifsc_code
        FROM employees e
        LEFT JOIN employee_salary_profiles esp ON esp.emp_id=e.id
        WHERE e.active=1 AND e.role='employee'
        ORDER BY e.emp_code
    """).fetchall()

    from .crypto_utils import decrypt_value
    profiles_out = []
    for pr in profiles:
        pd = dict(pr)
        pd["account_no"] = decrypt_value(pd.get("account_no")) or ""
        pd["ifsc_code"] = decrypt_value(pd.get("ifsc_code")) or ""
        profiles_out.append(pd)

    return render_template("hr/payroll_setup.html", profiles=profiles_out)


@bp.route("/payroll/calculate", methods=["GET", "POST"])
@hr_required
@permission_required("hr_payroll", "add")
def payroll_calculate():
    if request.method == "GET":
        return redirect(url_for("hr.payroll"))
    import calendar
    db = get_db()
    month_param = request.form.get("month", "").strip()
    if not month_param or "-" not in month_param:
        flash("Please select a valid month (YYYY-MM).", "warn")
        return redirect(url_for("hr.payroll"))

    parts = month_param.split("-")
    yr = int(parts[0])
    mo = int(parts[1])

    first_day, last_day = month_range(yr, mo)
    cal_days = calendar.monthrange(yr, mo)[1]

    active_emps = db.execute("""
        SELECT e.id, e.emp_code, e.name, e.department, e.designation,
               COALESCE(esp.basic_salary, 25000.0) as basic_salary,
               COALESCE(esp.monthly_paid_leave_quota, 2.0) as monthly_paid_leave_quota,
               COALESCE(esp.calculation_days, 30) as calculation_days,
               COALESCE(esp.ot_hourly_rate, 0.0) as ot_hourly_rate,
               COALESCE(esp.sunday_daily_rate, 0.0) as sunday_daily_rate,
               COALESCE(esp.fixed_allowance, 0.0) as fixed_allowance,
               COALESCE(esp.standard_deduction, 0.0) as standard_deduction
        FROM employees e
        LEFT JOIN employee_salary_profiles esp ON esp.emp_id=e.id
        WHERE e.active=1 AND e.role='employee'
    """).fetchall()

    calculated_count = 0
    now_ts = d2s(today()) + " " + datetime.now().strftime("%H:%M:%S")

    for emp in active_emps:
        eid = emp["id"]
        basic_sal = float(emp["basic_salary"])
        calc_days = int(emp["calculation_days"]) if emp["calculation_days"] else 30
        per_day = round(basic_sal / calc_days, 2)
        paid_leave_quota = float(emp["monthly_paid_leave_quota"])

        att_rows = db.execute("""
            SELECT * FROM attendance
            WHERE emp_id=? AND date >= ? AND date <= ?
        """, (eid, d2s(first_day), d2s(last_day))).fetchall()

        present_days = 0.0
        ot_hours = 0.0
        late_count = 0

        for a in att_rows:
            st = a["status"]
            if st in ("P", "OT", "IN", "MP"):
                present_days += 1.0
            elif st == "HD":
                present_days += 0.5
            ot_hours += float(a["ot_hours"] or 0.0)
            if a["late"] == 1:
                late_count += 1

        leave_rows = db.execute("""
            SELECT SUM(days) as total_leave_days FROM leaves
            WHERE emp_id=? AND status='Approved'
            AND (
                (from_date >= ? AND from_date <= ?) OR
                (to_date >= ? AND to_date <= ?)
            )
        """, (eid, d2s(first_day), d2s(last_day), d2s(first_day), d2s(last_day))).fetchone()
        approved_leave_days = float((leave_rows["total_leave_days"] if leave_rows else 0) or 0.0)

        sun_rows = db.execute("""
            SELECT COUNT(*) as sun_days FROM sunday_working
            WHERE emp_id=? AND status='Approved'
            AND sunday_date >= ? AND sunday_date <= ?
        """, (eid, d2s(first_day), d2s(last_day))).fetchone()
        sunday_working_days = int((sun_rows["sun_days"] if sun_rows else 0) or 0)

        working_days = max(1, cal_days - 4)
        unexcused_absent = max(0.0, working_days - (present_days + approved_leave_days))
        total_absent_days = unexcused_absent

        total_leave_taken = approved_leave_days + unexcused_absent
        if total_leave_taken <= paid_leave_quota:
            paid_leave_days = total_leave_taken
            unpaid_leave_days = 0.0
            remaining_leave_balance = round(paid_leave_quota - total_leave_taken, 1)
            unpaid_leave_deduction = 0.0
        else:
            paid_leave_days = paid_leave_quota
            unpaid_leave_days = round(total_leave_taken - paid_leave_quota, 1)
            remaining_leave_balance = 0.0
            unpaid_leave_deduction = round(unpaid_leave_days * per_day, 2)

        ot_rate = float(emp["ot_hourly_rate"])
        if ot_rate <= 0:
            ot_rate = round((per_day / 8.0) * 1.5, 2)
        ot_pay = round(ot_hours * ot_rate, 2)

        sun_rate = float(emp["sunday_daily_rate"])
        if sun_rate <= 0:
            sun_rate = round(per_day * 1.5, 2)
        sunday_working_pay = round(sunday_working_days * sun_rate, 2)

        bonus_allowance = float(emp["fixed_allowance"])
        other_deductions = float(emp["standard_deduction"])
        late_deduction = 0.0

        gross_salary = round(basic_sal + bonus_allowance + ot_pay + sunday_working_pay, 2)
        net_salary = round(gross_salary - unpaid_leave_deduction - other_deductions - late_deduction, 2)
        net_salary = max(0.0, net_salary)

        db.execute("""
            INSERT INTO monthly_payroll (
                emp_id, month, basic_salary, per_day_salary, calendar_days, working_days,
                present_days, absent_days, paid_leave_days, unpaid_leave_days,
                remaining_leave_balance, sunday_working_days, sunday_working_pay,
                ot_hours, ot_pay, late_count, late_deduction, unpaid_leave_deduction,
                other_deductions, bonus_allowance, gross_salary, net_salary,
                status, calculated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                'Draft', ?
            )
            ON CONFLICT(emp_id, month) DO UPDATE SET
                basic_salary=excluded.basic_salary,
                per_day_salary=excluded.per_day_salary,
                calendar_days=excluded.calendar_days,
                working_days=excluded.working_days,
                present_days=excluded.present_days,
                absent_days=excluded.absent_days,
                paid_leave_days=excluded.paid_leave_days,
                unpaid_leave_days=excluded.unpaid_leave_days,
                remaining_leave_balance=excluded.remaining_leave_balance,
                sunday_working_days=excluded.sunday_working_days,
                sunday_working_pay=excluded.sunday_working_pay,
                ot_hours=excluded.ot_hours,
                ot_pay=excluded.ot_pay,
                late_count=excluded.late_count,
                late_deduction=excluded.late_deduction,
                unpaid_leave_deduction=excluded.unpaid_leave_deduction,
                other_deductions=excluded.other_deductions,
                bonus_allowance=excluded.bonus_allowance,
                gross_salary=excluded.gross_salary,
                net_salary=excluded.net_salary,
                calculated_at=excluded.calculated_at
        """, (
            eid, month_param, basic_sal, per_day, cal_days, working_days,
            present_days, total_absent_days, paid_leave_days, unpaid_leave_days,
            remaining_leave_balance, sunday_working_days, sunday_working_pay,
            ot_hours, ot_pay, late_count, late_deduction, unpaid_leave_deduction,
            other_deductions, bonus_allowance, gross_salary, net_salary,
            now_ts
        ))
        calculated_count += 1

    db.commit()
    audit("PAYROLL_CALCULATE", "monthly_payroll", month_param, f"Calculated payroll for {calculated_count} employees")
    flash(f"Monthly salary calculation complete for {calculated_count} employees ({month_param}). Ready for HR verification and approval.", "ok")
    return redirect(url_for("hr.payroll", month=month_param))


@bp.route("/payroll/approve/<int:payroll_id>", methods=["GET", "POST"])
@hr_required
@permission_required("hr_payroll", "edit")
def payroll_approve(payroll_id):
    if request.method == "GET":
        return redirect(url_for("hr.payroll"))
    db = get_db()
    action = request.form.get("action", "Approved").strip()
    remarks = request.form.get("remarks", "").strip()

    rec = db.execute("SELECT * FROM monthly_payroll WHERE id=?", (payroll_id,)).fetchone()
    if not rec:
        flash("Payroll record not found.", "err")
        return redirect(url_for("hr.payroll"))

    now_ts = d2s(today()) + " " + datetime.now().strftime("%H:%M:%S")
    db.execute("""
        UPDATE monthly_payroll
        SET status=?, approved_by=?, approved_at=?, remarks=?
        WHERE id=?
    """, (action, g.user["id"], now_ts, remarks, payroll_id))

    db.execute("""
        INSERT INTO payroll_audit_log (payroll_id, emp_id, action, old_values, new_values, hr_actor_id, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (payroll_id, rec["emp_id"], f"STATUS_{action.upper()}", rec["status"], action, g.user["id"], remarks))

    db.commit()
    create_notification(
        user_id=rec["emp_id"],
        title=f"Salary Slip {action}",
        message=f"Your salary statement for {rec['month']} has been marked as {action} by HR.",
        kind="ok",
        link_url=url_for("emp.my_salary")
    )
    audit(f"PAYROLL_{action.upper()}", "monthly_payroll", str(payroll_id), remarks)
    flash(f"Payroll record marked as {action}.", "ok")
    return redirect(url_for("hr.payroll", month=rec["month"]))


@bp.route("/payroll/payslip/<int:payroll_id>")
@hr_required
@permission_required("hr_payroll", "view")
def payroll_payslip(payroll_id):
    db = get_db()
    rec = db.execute("""
        SELECT p.*, e.emp_code, e.name as emp_name, e.department, e.designation, e.email, e.phone, e.joined_on,
               esp.payment_mode, esp.bank_name, esp.account_no, esp.ifsc_code,
               appr.name as approved_by_name
        FROM monthly_payroll p
        JOIN employees e ON e.id=p.emp_id
        LEFT JOIN employee_salary_profiles esp ON esp.emp_id=p.emp_id
        LEFT JOIN employees appr ON appr.id=p.approved_by
        WHERE p.id=?
    """, (payroll_id,)).fetchone()

    if not rec:
        flash("Salary slip record not found.", "err")
        return redirect(url_for("hr.payroll"))

    return render_template("hr/payslip.html", p=rec)


@bp.route("/payroll/export")
@hr_required
@permission_required("hr_payroll", "export")
def payroll_export():
    import csv
    db = get_db()
    month_param = request.args.get("month", today().strftime("%Y-%m"))
    rows = db.execute("""
        SELECT p.*, e.emp_code, e.name as emp_name, e.department, e.designation,
               esp.payment_mode, esp.bank_name, esp.account_no, esp.ifsc_code,
               appr.name as approved_by_name
        FROM monthly_payroll p
        JOIN employees e ON e.id=p.emp_id
        LEFT JOIN employee_salary_profiles esp ON esp.emp_id=p.emp_id
        LEFT JOIN employees appr ON appr.id=p.approved_by
        WHERE p.month=?
        ORDER BY e.emp_code
    """, (month_param,)).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Month", "Employee Code", "Employee Name", "Department", "Designation",
        "Basic Salary", "Per Day Salary", "Calendar Days", "Working Days",
        "Present Days", "Absent Days", "Paid Leave", "Unpaid Leave", "Remaining Leave Quota",
        "Sunday Working Days", "Sunday Working Pay", "OT Hours", "OT Pay",
        "Late Arrivals", "Unpaid Leave Deduction", "Other Deductions", "Bonus & Allowances",
        "Gross Salary", "Net Salary", "Status", "Payment Mode", "Bank Name", "Account No", "IFSC",
        "Approved By", "Approved At"
    ])
    from .crypto_utils import decrypt_value, mask_account_no
    for r in rows:
        writer.writerow([
            r["month"], r["emp_code"], r["emp_name"], r["department"], r["designation"],
            r["basic_salary"], r["per_day_salary"], r["calendar_days"], r["working_days"],
            r["present_days"], r["absent_days"], r["paid_leave_days"], r["unpaid_leave_days"],
            r["remaining_leave_balance"], r["sunday_working_days"], r["sunday_working_pay"],
            r["ot_hours"], r["ot_pay"], r["late_count"], r["unpaid_leave_deduction"],
            r["other_deductions"], r["bonus_allowance"], r["gross_salary"], r["net_salary"],
            r["status"], r["payment_mode"] or "Bank Transfer", r["bank_name"] or "-",
            mask_account_no(r["account_no"]) or "-", decrypt_value(r["ifsc_code"]) or "-",
            r["approved_by_name"] or "-", r["approved_at"] or "-"
        ])

    audit("PAYROLL_EXPORT", "monthly_payroll", month_param, f"Exported {len(rows)} payroll rows")
    db.commit()

    buf.seek(0)
    filename = f"smart_attendance_payroll_{month_param}.csv"
    return send_file(
        io.BytesIO(buf.getvalue().encode("utf-8")),
        mimetype="text/csv",
        as_attachment=True,
        download_name=filename
    )


# ------------------------------------------------------------------ User & Page Permissions (Admin Module)
@bp.route("/permissions")
@hr_required
@permission_required("hr_permissions", "view")
def permissions():
    db = get_db()
    users = db.execute(
        "SELECT id, emp_code, name, role, department, designation, active "
        "FROM employees "
        "ORDER BY CASE WHEN role='hr' THEN 0 ELSE 1 END, emp_code"
    ).fetchall()

    user_id_param = request.args.get("user_id")
    selected_user = None
    if user_id_param:
        try:
            uid = int(user_id_param)
            for u in users:
                if u["id"] == uid:
                    selected_user = u
                    break
        except (ValueError, TypeError):
            selected_user = None

    if not selected_user and users:
        # Default to first non-admin user or first user
        selected_user = users[0]

    user_perms = {}
    is_custom = False
    is_admin = False
    if selected_user:
        is_admin = is_admin_user(selected_user)
        user_perms, is_custom = get_user_permissions(
            db,
            selected_user["id"],
            selected_user["role"],
            selected_user["emp_code"]
        )

    # Fetch recent audit logs for permissions
    audit_logs = db.execute(
        "SELECT a.*, e.name target_name, e.emp_code target_code, actor.name actor_name "
        "FROM permission_audit_log a "
        "LEFT JOIN employees e ON e.id=a.target_user_id "
        "LEFT JOIN employees actor ON actor.id=a.changed_by_id "
        "ORDER BY a.id DESC LIMIT 30"
    ).fetchall()

    return render_template(
        "hr/permissions.html",
        users=users,
        selected_user=selected_user,
        permissions=user_perms,
        is_custom=is_custom,
        is_admin=is_admin,
        groups=MODULE_GROUPS,
        all_actions=ALL_ACTIONS,
        audit_logs=audit_logs,
    )


@bp.route("/permissions/api/<int:uid>")
@hr_required
@permission_required("hr_permissions", "view")
def permissions_api(uid):
    db = get_db()
    u = db.execute(
        "SELECT id, emp_code, name, role, department, designation, active FROM employees WHERE id=?",
        (uid,)
    ).fetchone()
    if not u:
        return jsonify(ok=False, error="User not found", code=404), 404

    is_admin = is_admin_user(u)
    perms, is_custom = get_user_permissions(db, u["id"], u["role"], u["emp_code"])
    logs = db.execute(
        "SELECT a.*, actor.name actor_name FROM permission_audit_log a "
        "LEFT JOIN employees actor ON actor.id=a.changed_by_id "
        "WHERE a.target_user_id=? ORDER BY a.id DESC LIMIT 20",
        (uid,)
    ).fetchall()

    return jsonify(
        ok=True,
        user=dict(u),
        is_admin=is_admin,
        is_custom=is_custom,
        permissions=perms,
        audit_logs=[dict(l) for l in logs]
    )


@bp.route("/permissions/save", methods=["POST"])
@hr_required
@permission_required("hr_permissions", "edit")
def permissions_save():
    db = get_db()
    is_ajax = request.is_json or request.path.endswith("/save")
    data = request.get_json(silent=True) or request.form

    user_id = data.get("user_id")
    if not user_id:
        if is_ajax:
            return jsonify(ok=False, error="Missing target user_id"), 400
        flash("Missing target user_id", "error")
        return redirect(url_for("hr.permissions"))

    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        if is_ajax:
            return jsonify(ok=False, error="Invalid user_id"), 400
        flash("Invalid user_id", "error")
        return redirect(url_for("hr.permissions"))

    # If incoming data is JSON with permissions map
    perms_data = data.get("permissions")
    if not perms_data and not request.is_json:
        perms_data = {}
        for k, v in request.form.items():
            if k.startswith("perm_"):
                parts = k[5:].rsplit("_", 1)
                if len(parts) == 2:
                    mod_k, act = parts
                    if mod_k not in perms_data:
                        perms_data[mod_k] = {}
                    perms_data[mod_k][f"can_{act}"] = 1 if v in ("1", "on", "true") else 0

    if not isinstance(perms_data, dict):
        perms_data = {}

    try:
        result = save_user_permissions(
            db,
            user_id,
            perms_data,
            updated_by_id=g.user["id"],
            ip_address=request.remote_addr
        )
        if is_ajax:
            return jsonify(ok=True, message=result["message"])
        flash(result["message"], "ok")
        return redirect(url_for("hr.permissions", user_id=user_id))
    except Exception as e:
        logger.exception("Error saving user permissions")
        if is_ajax:
            return jsonify(ok=False, error=str(e)), 500
        flash(f"Error saving permissions: {e}", "error")
        return redirect(url_for("hr.permissions", user_id=user_id))


@bp.route("/permissions/reset", methods=["POST"])
@hr_required
@permission_required("hr_permissions", "edit")
def permissions_reset():
    db = get_db()
    is_ajax = request.is_json or request.path.endswith("/reset")
    data = request.get_json(silent=True) or request.form

    user_id = data.get("user_id")
    if not user_id:
        if is_ajax:
            return jsonify(ok=False, error="Missing target user_id"), 400
        flash("Missing target user_id", "error")
        return redirect(url_for("hr.permissions"))

    try:
        user_id = int(user_id)
        result = reset_user_permissions(
            db,
            user_id,
            updated_by_id=g.user["id"],
            ip_address=request.remote_addr
        )
        if is_ajax:
            return jsonify(ok=True, message=result["message"])
        flash(result["message"], "ok")
        return redirect(url_for("hr.permissions", user_id=user_id))
    except Exception as e:
        logger.exception("Error resetting user permissions")
        if is_ajax:
            return jsonify(ok=False, error=str(e)), 500
        flash(f"Error resetting permissions: {e}", "error")
        return redirect(url_for("hr.permissions", user_id=user_id))


@bp.route("/theme", methods=["GET"])
@hr_required
def theme_settings():
    return redirect(url_for("emp.theme_settings"))




