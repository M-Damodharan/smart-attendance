"""Multi-tenant isolation, role eligibility, and subscription gate helpers."""
from datetime import date, datetime
from functools import wraps
from flask import abort, g, jsonify, redirect, request, url_for

from .db import get_db

ATTENDANCE_ELIGIBLE_ROLES = ("staff", "employee", "contract_labour")
ADMIN_ROLES = ("company_admin", "hr")
ALL_ROLES = ("super_admin", "company_admin", "hr", "staff", "employee", "contract_labour")


def current_company_id():
    """Return the authenticated user's company_id strictly from server session/g.user.
    Never trusts browser-supplied company_id.
    """
    if getattr(g, "company_id", None) is not None:
        return g.company_id
    u = getattr(g, "user", None)
    if u:
        return u.get("company_id")
    return None


def is_super_admin(user=None) -> bool:
    u = user or getattr(g, "user", None)
    return bool(u and u.get("role") == "super_admin")


def is_company_admin(user=None) -> bool:
    u = user or getattr(g, "user", None)
    return bool(u and u.get("role") == "company_admin")


def is_hr_or_admin(user=None) -> bool:
    u = user or getattr(g, "user", None)
    return bool(u and u.get("role") in ("company_admin", "hr"))


def is_attendance_eligible(user=None, company=None) -> bool:
    """Enforce the attendance rule:
    Only Staff, Employee, and enabled Contract Labour accounts can punch attendance.
    Super Admin, Company Admin, and HR accounts cannot punch and are not counted as present.
    """
    u = user or getattr(g, "user", None)
    if not u:
        return False
    role = (u.get("role") or "").strip().lower()
    if role in ("super_admin", "company_admin", "hr"):
        return False
    if role in ("staff", "employee"):
        return True
    if role == "contract_labour":
        comp = company or getattr(g, "company", None)
        if comp is None and u.get("company_id"):
            try:
                comp = get_db().execute(
                    "SELECT contract_labour_punch_enabled FROM companies WHERE id=?",
                    (u["company_id"],),
                ).fetchone()
            except Exception:
                comp = None
        if comp is not None:
            enabled = comp["contract_labour_punch_enabled"] if hasattr(comp, "__getitem__") else 1
            return bool(enabled)
        return True
    return False


def super_admin_required(view):
    """Restrict access exclusively to the SaaS Application Owner (super_admin)."""
    @wraps(view)
    def wrapped(*a, **kw):
        if not getattr(g, "user", None):
            return redirect(url_for("auth.login", next=request.path))
        if not is_super_admin(g.user):
            abort(403)
        return view(*a, **kw)
    return wrapped


def get_company_subscription(db, company_id: int):
    """Fetch company + active/latest subscription + plan. Auto-expires if past expiry_date."""
    if not company_id:
        return None, None
    comp = db.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
    if not comp:
        return None, None

    sub = db.execute(
        """
        SELECT s.*, p.code AS plan_code, p.name AS plan_name, p.yearly_price_inr,
               p.max_employees, p.trial_days
        FROM subscriptions s
        JOIN subscription_plans p ON p.id = s.plan_id
        WHERE s.company_id = ?
        ORDER BY s.id DESC LIMIT 1
        """,
        (company_id,),
    ).fetchone()

    comp_d = dict(comp)
    sub_d = dict(sub) if sub else None

    if sub_d and sub_d.get("expiry_date") and sub_d.get("status") in ("trial", "active"):
        today_str = date.today().strftime("%Y-%m-%d")
        if sub_d["expiry_date"] < today_str:
            db.execute(
                "UPDATE subscriptions SET status='expired', updated_at=datetime('now','+5 hours','+30 minutes') WHERE id=?",
                (sub_d["id"],),
            )
            db.execute(
                "UPDATE companies SET status='expired', updated_at=datetime('now','+5 hours','+30 minutes') WHERE id=? AND status IN ('trial','active')",
                (company_id,),
            )
            db.commit()
            sub_d["status"] = "expired"
            if comp_d["status"] in ("trial", "active"):
                comp_d["status"] = "expired"

    if sub_d and sub_d.get("expiry_date"):
        try:
            exp_dt = datetime.strptime(sub_d["expiry_date"][:10], "%Y-%m-%d").date()
            sub_d["days_remaining"] = (exp_dt - date.today()).days
        except Exception:
            sub_d["days_remaining"] = None

    return comp_d, sub_d


def check_subscription_access():
    """Enforce active subscription for tenant users on every request."""
    g.company_id = None
    g.company = None
    g.subscription = None
    g.subscription_warning = None

    path = request.path or "/"
    if path.startswith("/static/") or path in (
        "/favicon.ico", "/sw.js", "/healthz", "/webhooks/razorpay",
        "/logout", "/login", "/register", "/features", "/pricing",
        "/about", "/contact", "/privacy", "/terms", "/refund",
    ):
        return

    u = getattr(g, "user", None)
    if not u:
        return

    if is_super_admin(u):
        return

    cid = u.get("company_id")
    if not cid:
        return

    g.company_id = cid
    db = get_db()
    comp, sub = get_company_subscription(db, cid)
    g.company = comp
    g.subscription = sub

    # Allow billing, renewal, support, super-admin (enforces its own 403), and password change
    allowed_prefixes = (
        "/subscription/", "/api/billing/", "/webhooks/",
        "/change-password", "/support", "/auth/", "/super-admin",
    )
    if path == "/" or any(path.startswith(p) for p in allowed_prefixes):
        return

    if not comp:
        return

    comp_status = comp.get("status", "active")
    sub_status = sub.get("status", "active") if sub else "expired"

    is_blocked = comp_status in ("expired", "suspended", "deactivated", "pending_payment") or sub_status in ("expired", "cancelled", "pending")
    if is_blocked:
        if path.startswith("/api/") or request.is_json:
            return jsonify(
                ok=False,
                error="Company subscription is inactive or expired. Please renew to continue.",
                subscription_status=comp_status,
                renew_url="/subscription/renew",
            ), 402
        return redirect(url_for("public.renew_subscription"))

    if sub and sub.get("days_remaining") is not None and 0 <= sub["days_remaining"] <= 30:
        g.subscription_warning = {
            "days_remaining": sub["days_remaining"],
            "expiry_date": sub["expiry_date"],
            "is_trial": bool(sub.get("is_trial")),
        }
