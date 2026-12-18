"""Application Owner (Super Admin) SaaS Management Portal."""
import json
from datetime import date, datetime, timedelta

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .db import get_db
from .saas_billing import process_trial_refund, register_company_and_admin, run_subscription_reminders
from .services import now
from .tenant import super_admin_required

bp = Blueprint("super_admin", __name__, url_prefix="/super-admin")


def _sa_audit(db, action: str, target_company_id=None, details: str = ""):
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    db.execute(
        "INSERT INTO super_admin_audit_log (actor_id, actor_name, action, target_company_id, details, ip) VALUES (?,?,?,?,?,?)",
        (g.user["id"], g.user["name"], action, target_company_id, details, ip),
    )


@bp.route("/")
@bp.route("/dashboard")
@super_admin_required
def dashboard():
    db = get_db()
    total_companies = db.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    active_subs = db.execute("SELECT COUNT(*) FROM companies WHERE status='active'").fetchone()[0]
    expired_subs = db.execute("SELECT COUNT(*) FROM companies WHERE status='expired'").fetchone()[0]
    trial_companies = db.execute("SELECT COUNT(*) FROM companies WHERE status='trial'").fetchone()[0]
    suspended_companies = db.execute("SELECT COUNT(*) FROM companies WHERE status IN ('suspended','deactivated')").fetchone()[0]
    total_employees = db.execute(
        "SELECT COUNT(*) FROM employees WHERE role IN ('staff','employee','contract_labour') AND active=1"
    ).fetchone()[0]
    total_revenue = db.execute(
        "SELECT COALESCE(SUM(total_amount_inr), 0) FROM payments WHERE status='paid'"
    ).fetchone()[0]

    # Yearly revenue report (SQLite/Postgres compatible substr on paid_at/created_at)
    yearly_rev = db.execute(
        """
        SELECT SUBSTR(COALESCE(paid_at, created_at), 1, 4) AS yr,
               COUNT(*) AS txns,
               COALESCE(SUM(amount_inr), 0) AS subtotal,
               COALESCE(SUM(gst_amount_inr), 0) AS gst,
               COALESCE(SUM(total_amount_inr), 0) AS total
        FROM payments
        WHERE status='paid'
        GROUP BY SUBSTR(COALESCE(paid_at, created_at), 1, 4)
        ORDER BY yr DESC
        """
    ).fetchall()

    recent_companies = db.execute(
        """
        SELECT c.*, s.status AS sub_status, s.expiry_date, p.name AS plan_name,
               (SELECT COUNT(*) FROM employees e WHERE e.company_id=c.id AND e.role IN ('staff','employee','contract_labour') AND e.active=1) AS emp_count
        FROM companies c
        LEFT JOIN subscriptions s ON s.id = (SELECT MAX(id) FROM subscriptions WHERE company_id=c.id)
        LEFT JOIN subscription_plans p ON p.id = s.plan_id
        ORDER BY c.id DESC LIMIT 10
        """
    ).fetchall()

    open_tickets = db.execute("SELECT COUNT(*) FROM support_tickets WHERE status IN ('open','in_progress')").fetchone()[0]

    return render_template(
        "super_admin/dashboard.html",
        metrics={
            "total_companies": total_companies,
            "active_subs": active_subs,
            "expired_subs": expired_subs,
            "trial_companies": trial_companies,
            "suspended_companies": suspended_companies,
            "total_employees": total_employees,
            "total_revenue": float(total_revenue or 0),
            "open_tickets": open_tickets,
        },
        yearly_rev=[dict(r) for r in yearly_rev],
        recent_companies=[dict(r) for r in recent_companies],
    )


@bp.route("/companies")
@super_admin_required
def companies():
    db = get_db()
    q = (request.args.get("q") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().lower()
    sql = """
        SELECT c.*, s.id AS sub_id, s.status AS sub_status, s.start_date, s.expiry_date, s.is_trial,
               p.name AS plan_name, p.yearly_price_inr,
               (SELECT COUNT(*) FROM employees e WHERE e.company_id=c.id AND e.role IN ('staff','employee','contract_labour') AND e.active=1) AS emp_count
        FROM companies c
        LEFT JOIN subscriptions s ON s.id = (SELECT MAX(id) FROM subscriptions WHERE company_id=c.id)
        LEFT JOIN subscription_plans p ON p.id = s.plan_id
        WHERE 1=1
    """
    args = []
    if q:
        sql += " AND (LOWER(c.name) LIKE ? OR LOWER(c.company_code) LIKE ? OR LOWER(c.email) LIKE ?)"
        args.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    if status_filter:
        sql += " AND c.status=?"
        args.append(status_filter)
    sql += " ORDER BY c.id DESC"
    rows = [dict(r) for r in db.execute(sql, args).fetchall()]
    plans = [dict(p) for p in db.execute("SELECT * FROM subscription_plans WHERE is_active=1 ORDER BY sort_order, id").fetchall()]
    return render_template("super_admin/companies.html", companies=rows, plans=plans, q=q, status_filter=status_filter)


@bp.route("/companies/create", methods=["POST"])
@super_admin_required
def create_company():
    db = get_db()
    try:
        res = register_company_and_admin(
            db,
            company_name=request.form.get("company_name", ""),
            company_email=request.form.get("company_email", ""),
            phone=request.form.get("phone", ""),
            address=request.form.get("address", ""),
            admin_name=request.form.get("admin_name", "Company Admin"),
            employee_count=int(request.form.get("employee_count") or 10),
            password=request.form.get("password", ""),
            plan_id=int(request.form.get("plan_id") or 1),
        )
        # If owner marks activate_immediately, activate for 365 days
        if request.form.get("activate_immediately") == "1":
            today_s = date.today().strftime("%Y-%m-%d")
            exp_s = (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")
            db.execute("UPDATE companies SET status='active' WHERE id=?", (res["company_id"],))
            db.execute(
                "UPDATE subscriptions SET status='active', is_trial=0, start_date=?, expiry_date=? WHERE id=?",
                (today_s, exp_s, res["subscription_id"]),
            )
            db.execute(
                "INSERT INTO subscription_renewals (company_id, subscription_id, action, new_expiry_date, actor_id, notes) VALUES (?,?, 'activated', ?, ?, 'Created & activated by Super Admin')",
                (res["company_id"], res["subscription_id"], exp_s, g.user["id"]),
            )
        _sa_audit(db, "CREATE_COMPANY", res["company_id"], f"Created company {res['company_code']}")
        db.commit()
        flash(f"Company registered successfully. Company ID: {res['company_code']}", "ok")
    except Exception as e:
        flash(str(e), "err")
    return redirect(url_for("super_admin.companies"))


@bp.route("/companies/<int:cid>/status", methods=["POST"])
@super_admin_required
def update_company_status(cid):
    db = get_db()
    new_status = (request.form.get("status") or "").strip().lower()
    if new_status not in ("active", "suspended", "deactivated"):
        flash("Invalid status.", "err")
        return redirect(url_for("super_admin.companies"))

    comp = db.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
    if not comp:
        flash("Company not found.", "err")
        return redirect(url_for("super_admin.companies"))

    now_s = now().strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE companies SET status=?, updated_at=? WHERE id=?", (new_status, now_s, cid))
    sub = db.execute("SELECT * FROM subscriptions WHERE company_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    if sub:
        sub_st = "active" if new_status == "active" else "cancelled"
        if new_status == "active" and (not sub["expiry_date"] or sub["expiry_date"] < date.today().strftime("%Y-%m-%d")):
            new_exp = (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")
            db.execute("UPDATE subscriptions SET status='active', expiry_date=?, updated_at=? WHERE id=?", (new_exp, now_s, sub["id"]))
        else:
            db.execute("UPDATE subscriptions SET status=?, updated_at=? WHERE id=?", (sub_st, now_s, sub["id"]))
        db.execute(
            "INSERT INTO subscription_renewals (company_id, subscription_id, action, old_expiry_date, new_expiry_date, actor_id, notes) VALUES (?,?,?,?,?,?,?)",
            (cid, sub["id"], "reactivated" if new_status == "active" else new_status, sub["expiry_date"], sub["expiry_date"], g.user["id"], f"Status set to {new_status} by Owner"),
        )
    _sa_audit(db, f"COMPANY_{new_status.upper()}", cid, f"Set {comp['name']} status to {new_status}")
    db.commit()
    flash(f"Company '{comp['name']}' marked as {new_status}.", "ok")
    return redirect(url_for("super_admin.companies"))


@bp.route("/companies/<int:cid>/extend", methods=["POST"])
@super_admin_required
def extend_subscription(cid):
    db = get_db()
    days = int(request.form.get("days") or 30)
    if days < 1 or days > 1825:
        flash("Extension days must be between 1 and 1825.", "err")
        return redirect(url_for("super_admin.companies"))

    sub = db.execute("SELECT * FROM subscriptions WHERE company_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    if not sub:
        flash("No subscription found for this company.", "err")
        return redirect(url_for("super_admin.companies"))

    base_d = date.today()
    old_exp = sub["expiry_date"]
    if old_exp:
        try:
            parsed = datetime.strptime(old_exp[:10], "%Y-%m-%d").date()
            if parsed > base_d:
                base_d = parsed
        except Exception:
            pass
    new_exp = (base_d + timedelta(days=days)).strftime("%Y-%m-%d")
    now_s = now().strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        "UPDATE subscriptions SET status='active', expiry_date=?, updated_at=? WHERE id=?",
        (new_exp, now_s, sub["id"]),
    )
    db.execute("UPDATE companies SET status='active', updated_at=? WHERE id=?", (now_s, cid))
    db.execute(
        "INSERT INTO subscription_renewals (company_id, subscription_id, action, old_expiry_date, new_expiry_date, actor_id, notes) VALUES (?, ?, 'extended', ?, ?, ?, ?)",
        (cid, sub["id"], old_exp, new_exp, g.user["id"], f"Extended by {days} days by Owner"),
    )
    db.execute(
        "INSERT INTO notifications (company_id, target_role, title, message, kind, link_url) VALUES (?, 'company_admin', 'Subscription Extended', ?, 'ok', '/subscription/renew')",
        (cid, f"Your subscription has been extended by {days} days. New expiry date: {new_exp}."),
    )
    _sa_audit(db, "EXTEND_SUBSCRIPTION", cid, f"Extended by {days} days to {new_exp}")
    db.commit()
    flash(f"Subscription extended by {days} days (new expiry: {new_exp}).", "ok")
    return redirect(url_for("super_admin.companies"))


@bp.route("/companies/<int:cid>/remind", methods=["POST"])
@super_admin_required
def send_company_reminder(cid):
    db = get_db()
    comp = db.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
    sub = db.execute("SELECT * FROM subscriptions WHERE company_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    if comp and sub:
        db.execute(
            "INSERT INTO notifications (company_id, target_role, title, message, kind, link_url) VALUES (?, 'company_admin', 'Renewal Reminder', ?, 'warn', '/subscription/renew')",
            (cid, f"Reminder: Your subscription for {comp['name']} expires on {sub['expiry_date'] or 'soon'}. Please renew to avoid service interruption."),
        )
        _sa_audit(db, "SEND_REMINDER", cid, f"Manual renewal reminder sent to {comp['name']}")
        db.commit()
        flash(f"Renewal reminder sent to {comp['name']}.", "ok")
    return redirect(url_for("super_admin.companies"))


@bp.route("/plans", methods=["GET", "POST"])
@super_admin_required
def plans():
    db = get_db()
    if request.method == "POST":
        plan_id = request.form.get("plan_id")
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        desc = (request.form.get("description") or "").strip()
        price = float(request.form.get("yearly_price_inr") or 0)
        max_emp = int(request.form.get("max_employees") or 50)
        trial_days = int(request.form.get("trial_days") or 14)
        is_active = 1 if request.form.get("is_active") == "1" else 0
        feats = [f.strip() for f in (request.form.get("features") or "").splitlines() if f.strip()]
        if plan_id:
            db.execute(
                "UPDATE subscription_plans SET name=?, description=?, yearly_price_inr=?, max_employees=?, trial_days=?, features_json=?, is_active=? WHERE id=?",
                (name, desc, price, max_emp, trial_days, json.dumps(feats), is_active, int(plan_id)),
            )
            _sa_audit(db, "UPDATE_PLAN", None, f"Updated plan {name} (Rs.{price}/yr)")
            flash(f"Plan '{name}' updated.", "ok")
        else:
            db.execute(
                "INSERT INTO subscription_plans (code, name, description, yearly_price_inr, max_employees, trial_days, features_json, is_active) VALUES (?,?,?,?,?,?,?,?)",
                (code, name, desc, price, max_emp, trial_days, json.dumps(feats), is_active),
            )
            _sa_audit(db, "CREATE_PLAN", None, f"Created plan {code} - {name} (Rs.{price}/yr)")
            flash(f"Plan '{name}' created.", "ok")
        db.commit()
        return redirect(url_for("super_admin.plans"))

    all_plans = []
    for p in db.execute("SELECT * FROM subscription_plans ORDER BY sort_order, id").fetchall():
        d = dict(p)
        try:
            d["features_list"] = json.loads(d.get("features_json") or "[]")
        except Exception:
            d["features_list"] = []
        all_plans.append(d)
    return render_template("super_admin/plans.html", plans=all_plans)


@bp.route("/payments")
@super_admin_required
def payments():
    db = get_db()
    rows = db.execute(
        """
        SELECT p.*, c.name AS company_name, c.company_code, pl.name AS plan_name, i.invoice_no
        FROM payments p
        JOIN companies c ON c.id = p.company_id
        LEFT JOIN subscription_plans pl ON pl.id = p.plan_id
        LEFT JOIN invoices i ON i.payment_id = p.id
        ORDER BY p.id DESC LIMIT 200
        """
    ).fetchall()
    renewals = db.execute(
        """
        SELECT r.*, c.name AS company_name, c.company_code
        FROM subscription_renewals r
        JOIN companies c ON c.id = r.company_id
        ORDER BY r.id DESC LIMIT 200
        """
    ).fetchall()
    return render_template("super_admin/payments.html", payments=[dict(r) for r in rows], renewals=[dict(r) for r in renewals])


@bp.route("/payments/<int:pid>/refund", methods=["POST"])
@super_admin_required
def refund_payment(pid):
    db = get_db()
    try:
        process_trial_refund(db, pid, g.user["id"])
        _sa_audit(db, "PROCESS_REFUND", None, f"Processed Rs. 1,000 trial refund for payment #{pid}")
        db.commit()
        flash("Refund processed and marked as REFUNDED.", "ok")
    except Exception as e:
        flash(str(e), "err")
    return redirect(url_for("super_admin.payments"))


@bp.route("/run-reminders", methods=["POST"])
@super_admin_required
def trigger_reminders():
    db = get_db()
    res = run_subscription_reminders(db)
    _sa_audit(db, "RUN_REMINDERS", None, f"Expired={res['expired']}, Reminded={res['reminded']}")
    db.commit()
    flash(f"Subscription check complete: {res['reminded']} reminder(s) sent, {res['expired']} expired.", "ok")
    return redirect(url_for("super_admin.dashboard"))


@bp.route("/support", methods=["GET", "POST"])
@super_admin_required
def support():
    db = get_db()
    if request.method == "POST":
        tid = int(request.form.get("ticket_id"))
        status = request.form.get("status", "resolved")
        reply = (request.form.get("owner_reply") or "").strip()
        now_s = now().strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "UPDATE support_tickets SET status=?, owner_reply=?, replied_at=?, updated_at=? WHERE id=?",
            (status, reply, now_s, now_s, tid),
        )
        _sa_audit(db, "REPLY_SUPPORT", None, f"Ticket #{tid} -> {status}")
        db.commit()
        flash(f"Support ticket #{tid} updated.", "ok")
        return redirect(url_for("super_admin.support"))

    tickets = db.execute(
        """
        SELECT t.*, c.name AS company_name, c.company_code
        FROM support_tickets t
        LEFT JOIN companies c ON c.id = t.company_id
        ORDER BY t.id DESC LIMIT 200
        """
    ).fetchall()
    return render_template("super_admin/support.html", tickets=[dict(t) for t in tickets])


@bp.route("/audit-logs")
@super_admin_required
def audit_logs():
    db = get_db()
    logs = db.execute(
        """
        SELECT l.*, c.name AS company_name
        FROM super_admin_audit_log l
        LEFT JOIN companies c ON c.id = l.target_company_id
        ORDER BY l.id DESC LIMIT 250
        """
    ).fetchall()
    return render_template("super_admin/audit_logs.html", logs=[dict(r) for r in logs])


@bp.route("/settings", methods=["GET", "POST"])
@super_admin_required
def settings():
    db = get_db()
    if request.method == "POST":
        keys = ("platform_name", "support_email", "gst_rate", "default_trial_days", "maintenance_mode", "razorpay_mode", "allow_public_registration")
        now_s = now().strftime("%Y-%m-%d %H:%M:%S")
        for k in keys:
            if k in request.form:
                db.execute(
                    "INSERT INTO saas_settings (key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=?, updated_at=?",
                    (k, request.form[k].strip(), now_s, request.form[k].strip(), now_s),
                )
        _sa_audit(db, "UPDATE_SAAS_SETTINGS", None, "Updated global platform settings")
        db.commit()
        flash("Global SaaS settings saved.", "ok")
        return redirect(url_for("super_admin.settings"))

    rows = db.execute("SELECT key, value FROM saas_settings").fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    return render_template("super_admin/settings.html", cfg=cfg)
