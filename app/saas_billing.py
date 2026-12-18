"""SaaS Billing, Company Registration, Razorpay Integration, Invoices, and Expiry Reminders."""
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
from datetime import date, datetime, timedelta

import requests
from flask import current_app
from werkzeug.security import generate_password_hash

from .db import seed_company_defaults
from .services import IST, now

logger = logging.getLogger(__name__)


def generate_company_code(db) -> str:
    for _ in range(10):
        code = "CMP-" + secrets.token_hex(3).upper()
        if not db.execute("SELECT id FROM companies WHERE company_code=?", (code,)).fetchone():
            return code
    return "CMP-" + secrets.token_hex(4).upper()


def generate_txn_id() -> str:
    ts = datetime.now(IST).strftime("%Y%m%d%H%M%S")
    return f"TXN-{ts}-{secrets.token_hex(4).upper()}"


def generate_invoice_no(db) -> str:
    yr = datetime.now(IST).strftime("%Y")
    cnt_row = db.execute("SELECT COUNT(*) FROM invoices").fetchone()
    seq = (cnt_row[0] if cnt_row else 0) + 1
    candidate = f"INV-{yr}-{seq:05d}"
    while db.execute("SELECT id FROM invoices WHERE invoice_no=?", (candidate,)).fetchone():
        seq += 1
        candidate = f"INV-{yr}-{seq:05d}"
    return candidate


def get_gst_rate(db) -> float:
    row = db.execute("SELECT value FROM saas_settings WHERE key='gst_rate'").fetchone()
    try:
        return float(row["value"] if row else current_app.config.get("GST_RATE", 18.0))
    except Exception:
        return 18.0


def register_company_and_admin(
    db,
    company_name: str,
    company_email: str,
    phone: str,
    address: str,
    admin_name: str,
    employee_count: int,
    password: str,
    plan_id: int,
):
    """Register a new tenant company, seed isolated defaults, create Company Admin, and assign plan."""
    email_norm = company_email.strip().lower()
    if db.execute("SELECT id FROM companies WHERE LOWER(email)=?", (email_norm,)).fetchone():
        raise ValueError("A company with this email address is already registered.")
    if db.execute("SELECT id FROM employees WHERE LOWER(email)=?", (email_norm,)).fetchone():
        raise ValueError("This email address is already in use.")

    plan = db.execute("SELECT * FROM subscription_plans WHERE id=? AND is_active=1", (plan_id,)).fetchone()
    if not plan:
        raise ValueError("Selected subscription plan is invalid or inactive.")

    comp_code = generate_company_code(db)
    is_trial_plan = (plan["code"].upper() == "TRIAL")
    requires_payment = float(plan["yearly_price_inr"] or 0) > 0
    is_free_trial = is_trial_plan and not requires_payment
    comp_status = "trial" if is_free_trial else "pending_payment"

    cur = db.execute(
        """
        INSERT INTO companies (company_code, name, email, phone, address, employee_count_declared, status)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (comp_code, company_name.strip(), email_norm, phone.strip(), address.strip(), max(1, int(employee_count)), comp_status),
    )
    company_id = cur.lastrowid

    # Seed isolated default offices, shifts, categories, leave types, and settings
    seed_company_defaults(db, company_id, address=address)

    # Create Company Admin account
    staff_cat = db.execute(
        "SELECT id FROM employee_categories WHERE company_id=? AND code='STAFF' LIMIT 1", (company_id,)
    ).fetchone()
    shift_row = db.execute("SELECT id FROM shifts WHERE company_id=? ORDER BY id LIMIT 1", (company_id,)).fetchone()
    office_row = db.execute("SELECT id FROM offices WHERE company_id=? ORDER BY id LIMIT 1", (company_id,)).fetchone()

    admin_code = "ADMIN001"
    admin_cur = db.execute(
        """
        INSERT INTO employees (
            company_id, emp_code, name, email, phone, department, designation,
            role, shift_id, office_id, category_id, password_hash, must_change_pw, active, joined_on
        )
        VALUES (?, ?, ?, ?, ?, 'Administration', 'Company Admin', 'company_admin', ?, ?, ?, ?, 0, 1, date('now'))
        """,
        (
            company_id,
            admin_code,
            admin_name.strip(),
            email_norm,
            phone.strip(),
            shift_row["id"] if shift_row else None,
            office_row["id"] if office_row else None,
            staff_cat["id"] if staff_cat else None,
            generate_password_hash(password),
        ),
    )
    admin_id = admin_cur.lastrowid

    today_d = date.today()
    if is_free_trial:
        t_days = int(plan["trial_days"] or 7)
        start_str = today_d.strftime("%Y-%m-%d")
        exp_str = (today_d + timedelta(days=t_days)).strftime("%Y-%m-%d")
        sub_cur = db.execute(
            """
            INSERT INTO subscriptions (company_id, plan_id, status, is_trial, start_date, expiry_date)
            VALUES (?, ?, 'trial', 1, ?, ?)
            """,
            (company_id, plan["id"], start_str, exp_str),
        )
        sub_id = sub_cur.lastrowid
        db.execute(
            """
            INSERT INTO subscription_renewals (company_id, subscription_id, action, new_expiry_date, actor_id, notes)
            VALUES (?, ?, 'trial_started', ?, ?, ?)
            """,
            (company_id, sub_id, exp_str, admin_id, f"Started {t_days}-day trial on {plan['name']}"),
        )
        db.execute(
            """
            INSERT INTO notifications (company_id, user_id, target_role, title, message, kind, link_url)
            VALUES (?, ?, 'company_admin', 'Welcome! Trial Activated', ?, 'ok', '/hr/dashboard')
            """,
            (company_id, admin_id, f"Your {t_days}-day trial for {company_name.strip()} is active until {exp_str}."),
        )
    else:
        sub_cur = db.execute(
            """
            INSERT INTO subscriptions (company_id, plan_id, status, is_trial)
            VALUES (?, ?, 'pending', ?)
            """,
            (company_id, plan["id"], 1 if is_trial_plan else 0),
        )
        sub_id = sub_cur.lastrowid

    db.commit()
    return {
        "company_id": company_id,
        "company_code": comp_code,
        "admin_id": admin_id,
        "admin_code": admin_code,
        "subscription_id": sub_id,
        "is_trial": is_free_trial,
        "is_trial_plan": is_trial_plan,
        "requires_payment": requires_payment,
        "plan": dict(plan),
    }


def create_razorpay_order(db, company_id: int, plan_id: int, payment_method: str = "upi"):
    """Create a Razorpay order (or local test order in TESTING mode) and record pending payment."""
    plan = db.execute("SELECT * FROM subscription_plans WHERE id=? AND is_active=1", (plan_id,)).fetchone()
    if not plan:
        raise ValueError("Selected plan not found.")
    subtotal = round(float(plan["yearly_price_inr"] or 0), 2)
    if subtotal <= 0:
        raise ValueError("Free trial plans do not require payment.")

    gst_rate = get_gst_rate(db)
    gst_amt = round(subtotal * (gst_rate / 100.0), 2)
    total = round(subtotal + gst_amt, 2)
    amount_paise = int(round(total * 100))

    sub_row = db.execute(
        "SELECT id FROM subscriptions WHERE company_id=? ORDER BY id DESC LIMIT 1", (company_id,)
    ).fetchone()
    sub_id = sub_row["id"] if sub_row else None

    txn_id = generate_txn_id()
    key_id = current_app.config.get("RAZORPAY_KEY_ID", "")
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET", "")

    gateway_order_id = None
    gateway_configured = bool(key_id and key_secret)
    if gateway_configured:
        resp = requests.post(
            "https://api.razorpay.com/v1/orders",
            auth=(key_id, key_secret),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": txn_id,
                "notes": {"company_id": str(company_id), "plan_id": str(plan_id)},
            },
            timeout=15,
        )
        if resp.status_code not in (200, 201):
            logger.error("Razorpay order creation failed: %s %s", resp.status_code, resp.text)
            raise RuntimeError("Payment gateway order creation failed. Please try again.")
        gateway_order_id = resp.json().get("id")
    else:
        gateway_order_id = f"order_test_{secrets.token_hex(8)}"

    cur = db.execute(
        """
        INSERT INTO payments (
            company_id, subscription_id, plan_id, txn_id, gateway, gateway_order_id,
            amount_inr, gst_amount_inr, total_amount_inr, currency, payment_method, status
        )
        VALUES (?, ?, ?, ?, 'razorpay', ?, ?, ?, ?, 'INR', ?, 'created')
        """,
        (company_id, sub_id, plan_id, txn_id, gateway_order_id, subtotal, gst_amt, total, payment_method),
    )
    db.commit()

    return {
        "payment_db_id": cur.lastrowid,
        "txn_id": txn_id,
        "gateway_order_id": gateway_order_id,
        "amount_paise": amount_paise,
        "subtotal_inr": subtotal,
        "gst_inr": gst_amt,
        "total_inr": total,
        "currency": "INR",
        "key_id": key_id,
        "gateway_configured": gateway_configured,
        "plan_name": plan["name"],
    }


def verify_razorpay_signature(order_id: str, payment_id: str, signature: str, secret: str) -> bool:
    if not (order_id and payment_id and signature and secret):
        return False
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_razorpay_webhook_signature(payload_bytes: bytes, signature: str, webhook_secret: str) -> bool:
    if not (payload_bytes and signature and webhook_secret):
        return False
    expected = hmac.new(webhook_secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def activate_subscription_from_payment(
    db,
    payment_row,
    verified_via: str,
    gateway_payment_id: str,
    gateway_signature: str = "",
    payment_method: str = None,
):
    """Idempotently mark payment as paid, activate/extend yearly subscription, and generate GST invoice."""
    if payment_row["status"] == "paid":
        inv = db.execute("SELECT * FROM invoices WHERE payment_id=?", (payment_row["id"],)).fetchone()
        return {"already_paid": True, "invoice": dict(inv) if inv else None}

    company_id = payment_row["company_id"]
    plan_id = payment_row["plan_id"]
    plan = db.execute("SELECT * FROM subscription_plans WHERE id=?", (plan_id,)).fetchone()
    plan_name = plan["name"] if plan else "Annual Plan"

    now_str = now().strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """
        UPDATE payments
        SET status='paid', gateway_payment_id=?, gateway_signature=?,
            payment_method=COALESCE(?, payment_method), verified_via=?, paid_at=?
        WHERE id=?
        """,
        (gateway_payment_id, gateway_signature, payment_method, verified_via, now_str, payment_row["id"]),
    )

    today_d = date.today()
    cur_sub = db.execute(
        "SELECT * FROM subscriptions WHERE company_id=? ORDER BY id DESC LIMIT 1", (company_id,)
    ).fetchone()

    old_exp = cur_sub["expiry_date"] if cur_sub else None
    base_date = today_d
    action = "activated"
    if cur_sub and cur_sub["status"] == "active" and cur_sub["expiry_date"]:
        try:
            exp_dt = datetime.strptime(cur_sub["expiry_date"][:10], "%Y-%m-%d").date()
            if exp_dt > today_d:
                base_date = exp_dt
                action = "renewed"
        except Exception:
            pass

    is_trial_plan = bool(plan and plan["code"].upper() == "TRIAL")
    duration_days = int(plan["trial_days"] or 7) if is_trial_plan else 365
    new_sub_status = "trial" if is_trial_plan else "active"
    new_comp_status = "trial" if is_trial_plan else "active"

    start_str = today_d.strftime("%Y-%m-%d")
    new_exp_str = (base_date + timedelta(days=duration_days)).strftime("%Y-%m-%d")
    if is_trial_plan:
        action = "trial_started"

    if cur_sub:
        db.execute(
            """
            UPDATE subscriptions
            SET plan_id=?, status=?, is_trial=?, start_date=COALESCE(start_date, ?),
                expiry_date=?, last_reminder_days=NULL, updated_at=?
            WHERE id=?
            """,
            (plan_id, new_sub_status, 1 if is_trial_plan else 0, start_str, new_exp_str, now_str, cur_sub["id"]),
        )
        sub_id = cur_sub["id"]
    else:
        sub_cur = db.execute(
            """
            INSERT INTO subscriptions (company_id, plan_id, status, is_trial, start_date, expiry_date)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (company_id, plan_id, new_sub_status, 1 if is_trial_plan else 0, start_str, new_exp_str),
        )
        sub_id = sub_cur.lastrowid

    db.execute(
        "UPDATE companies SET status=?, updated_at=? WHERE id=?",
        (new_comp_status, now_str, company_id),
    )

    db.execute(
        """
        INSERT INTO subscription_renewals (company_id, subscription_id, payment_id, action, old_expiry_date, new_expiry_date, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (company_id, sub_id, payment_row["id"], action, old_exp, new_exp_str, f"Verified via {verified_via}"),
    )

    inv_no = generate_invoice_no(db)
    inv_cur = db.execute(
        """
        INSERT INTO invoices (invoice_no, company_id, payment_id, plan_name, billing_period_start, billing_period_end, subtotal_inr, gst_inr, total_inr)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inv_no,
            company_id,
            payment_row["id"],
            plan_name,
            base_date.strftime("%Y-%m-%d"),
            new_exp_str,
            payment_row["amount_inr"],
            payment_row["gst_amount_inr"],
            payment_row["total_amount_inr"],
        ),
    )
    inv_id = inv_cur.lastrowid

    db.execute(
        """
        INSERT INTO notifications (company_id, target_role, title, message, kind, link_url)
        VALUES (?, 'company_admin', 'Subscription Activated', ?, 'ok', '/subscription/renew')
        """,
        (company_id, f"{plan_name} active until {new_exp_str}. Invoice {inv_no} generated."),
    )
    db.commit()
    inv_row = db.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
    return {"already_paid": False, "invoice": dict(inv_row), "expiry_date": new_exp_str}


def run_subscription_reminders(db) -> dict:
    """Auto-expire past-due subscriptions and send 30, 15, 7, and 1 day expiry reminders."""
    today_d = date.today()
    today_str = today_d.strftime("%Y-%m-%d")
    expired_count = 0
    reminded_count = 0

    subs = db.execute(
        """
        SELECT s.*, c.name AS company_name, c.email AS company_email, p.name AS plan_name
        FROM subscriptions s
        JOIN companies c ON c.id = s.company_id
        JOIN subscription_plans p ON p.id = s.plan_id
        WHERE s.status IN ('trial', 'active') AND s.expiry_date IS NOT NULL
        """
    ).fetchall()

    for s in subs:
        try:
            exp_d = datetime.strptime(s["expiry_date"][:10], "%Y-%m-%d").date()
        except Exception:
            continue
        days_left = (exp_d - today_d).days
        if days_left < 0:
            db.execute("UPDATE subscriptions SET status='expired', updated_at=? WHERE id=?", (today_str, s["id"]))
            db.execute("UPDATE companies SET status='expired', updated_at=? WHERE id=? AND status IN ('trial','active')", (today_str, s["company_id"]))
            db.execute(
                "INSERT INTO subscription_renewals (company_id, subscription_id, action, old_expiry_date, new_expiry_date, notes) VALUES (?, ?, 'expired', ?, ?, 'Auto-expired')",
                (s["company_id"], s["id"], s["expiry_date"], s["expiry_date"]),
            )
            db.execute(
                "INSERT INTO notifications (company_id, target_role, title, message, kind, link_url) VALUES (?, 'company_admin', 'Subscription Expired', ?, 'err', '/subscription/renew')",
                (s["company_id"], f"Your {s['plan_name']} expired on {s['expiry_date']}. Renew now to restore access. Your employee & attendance data is safely preserved."),
            )
            expired_count += 1
            continue

        for milestone in (30, 15, 7, 1):
            if days_left <= milestone and (s["last_reminder_days"] is None or int(s["last_reminder_days"]) > milestone):
                db.execute("UPDATE subscriptions SET last_reminder_days=? WHERE id=?", (milestone, s["id"]))
                db.execute(
                    "INSERT INTO notifications (company_id, target_role, title, message, kind, link_url) VALUES (?, 'company_admin', ?, ?, 'warn', '/subscription/renew')",
                    (
                        s["company_id"],
                        f"Subscription Expiring in {days_left} Day(s)",
                        f"Your {s['plan_name']} for {s['company_name']} expires on {s['expiry_date']}. Renew before expiry to avoid interruption.",
                    ),
                )
                reminded_count += 1
                break

    db.commit()
    return {"expired": expired_count, "reminded": reminded_count}


def generate_invoice_pdf(invoice, company, payment) -> bytes:
    """Generate a clean downloadable GST Invoice PDF using ReportLab."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4

    c.setFillColor(colors.HexColor("#0f3d4f"))
    c.rect(0, h - 90, w, 90, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(40, h - 45, "SMART ATTENDANCE")
    c.setFont("Helvetica", 10)
    c.drawString(40, h - 65, "Tax Invoice / Annual Subscription Receipt")
    c.setFont("Helvetica-Bold", 12)
    c.drawRightString(w - 40, h - 48, f"Invoice: {invoice['invoice_no']}")

    c.setFillColor(colors.black)
    y = h - 125
    c.setFont("Helvetica-Bold", 11)
    c.drawString(40, y, "Billed To:")
    c.setFont("Helvetica", 10)
    c.drawString(40, y - 16, company["name"])
    c.drawString(40, y - 31, f"Company ID: {company['company_code']}")
    c.drawString(40, y - 46, f"Email: {company['email']} | Phone: {company.get('phone') or '-'}")
    c.drawString(40, y - 61, f"Address: {(company.get('address') or '-')[:70]}")

    c.setFont("Helvetica", 10)
    c.drawRightString(w - 40, y - 16, f"Date: {str(invoice['created_at'])[:10]}")
    c.drawRightString(w - 40, y - 31, f"Txn ID: {payment['txn_id'] if payment else '-'}")
    c.drawRightString(w - 40, y - 46, f"Method: {(payment.get('payment_method') or 'online').upper() if payment else '-'}")
    c.drawRightString(w - 40, y - 61, f"Status: PAID")

    y -= 105
    c.setFillColor(colors.HexColor("#f1f5f9"))
    c.rect(40, y - 22, w - 80, 24, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(48, y - 14, "Description")
    c.drawString(280, y - 14, "Billing Period")
    c.drawRightString(w - 48, y - 14, "Amount (INR)")

    y -= 44
    c.setFont("Helvetica", 10)
    c.drawString(48, y, f"{invoice['plan_name']} (Annual Subscription)")
    c.drawString(280, y, f"{invoice.get('billing_period_start') or '-'} to {invoice.get('billing_period_end') or '-'}")
    c.drawRightString(w - 48, y, f"Rs. {float(invoice['subtotal_inr']):,.2f}")

    y -= 28
    c.line(40, y + 10, w - 40, y + 10)
    c.drawString(330, y - 8, "Subtotal:")
    c.drawRightString(w - 48, y - 8, f"Rs. {float(invoice['subtotal_inr']):,.2f}")
    c.drawString(330, y - 26, "GST (18%):")
    c.drawRightString(w - 48, y - 26, f"Rs. {float(invoice['gst_inr']):,.2f}")
    c.setFont("Helvetica-Bold", 11)
    c.drawString(330, y - 48, "Total Paid:")
    c.drawRightString(w - 48, y - 48, f"Rs. {float(invoice['total_inr']):,.2f}")

    c.setFont("Helvetica", 8)
    c.setFillColor(colors.grey)
    c.drawString(40, 45, "This is a computer-generated invoice from Smart Attendance.")
    c.showPage()
    c.save()
    return buf.getvalue()


def cancel_trial_and_request_refund(db, company_id: int, actor_id: int, reason: str = ""):
    """Allow a company to cancel anytime within its 7-day trial and request a full Rs. 1,000 refund."""
    sub = db.execute(
        """
        SELECT s.*, p.code AS plan_code, p.name AS plan_name
        FROM subscriptions s
        JOIN subscription_plans p ON p.id = s.plan_id
        WHERE s.company_id=?
        ORDER BY s.id DESC LIMIT 1
        """,
        (company_id,),
    ).fetchone()
    if not sub or not sub["is_trial"] or sub["status"] != "trial":
        raise ValueError("Trial cancellation refund is only available during an active 7-day trial.")

    today_str = date.today().strftime("%Y-%m-%d")
    if sub["expiry_date"] and sub["expiry_date"] < today_str:
        raise ValueError("The 7-day trial period has already ended.")

    now_s = now().strftime("%Y-%m-%d %H:%M:%S")
    note = (reason or "Cancelled within 7-day trial period").strip()

    db.execute(
        "UPDATE subscriptions SET status='cancelled', updated_at=? WHERE id=?",
        (now_s, sub["id"]),
    )
    db.execute(
        "UPDATE companies SET status='deactivated', updated_at=? WHERE id=?",
        (now_s, company_id),
    )

    pay = db.execute(
        """
        SELECT p.* FROM payments p
        JOIN subscription_plans pl ON pl.id = p.plan_id
        WHERE p.company_id=? AND p.status='paid' AND pl.code='TRIAL'
        ORDER BY p.id DESC LIMIT 1
        """,
        (company_id,),
    ).fetchone()
    if pay:
        db.execute(
            "UPDATE payments SET status='refund_requested', failure_reason=? WHERE id=?",
            (f"7-day trial cancel: {note}", pay["id"]),
        )

    db.execute(
        """
        INSERT INTO subscription_renewals (company_id, subscription_id, payment_id, action, old_expiry_date, new_expiry_date, actor_id, notes)
        VALUES (?, ?, ?, 'trial_cancelled_refund', ?, ?, ?, ?)
        """,
        (company_id, sub["id"], pay["id"] if pay else None, sub["expiry_date"], today_str, actor_id, note),
    )
    db.execute(
        """
        INSERT INTO support_tickets (company_id, user_id, subject, message, category, priority, status)
        VALUES (?, ?, '7-Day Trial Cancelled - Rs. 1,000 Refund Request', ?, 'Billing & Subscription', 'High', 'open')
        """,
        (company_id, actor_id, f"Company cancelled during 7-day trial and requested Rs. 1,000 refund. Reason: {note}"),
    )
    db.commit()
    return {"ok": True, "payment_id": pay["id"] if pay else None, "refund_amount": float(pay["total_amount_inr"]) if pay else 1000.0}


def process_trial_refund(db, payment_id: int, super_admin_id: int):
    """Super Admin processes/approves a Rs. 1,000 trial cancellation refund (calls Razorpay Refund API if live)."""
    pay = db.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
    if not pay:
        raise ValueError("Payment record not found.")
    if pay["status"] not in ("paid", "refund_requested"):
        raise ValueError(f"Payment is already in '{pay['status']}' state.")

    key_id = current_app.config.get("RAZORPAY_KEY_ID", "")
    key_secret = current_app.config.get("RAZORPAY_KEY_SECRET", "")
    gw_pid = pay["gateway_payment_id"] or ""
    if key_id and key_secret and gw_pid.startswith("pay_") and not gw_pid.startswith("pay_test"):
        resp = requests.post(
            f"https://api.razorpay.com/v1/payments/{gw_pid}/refund",
            auth=(key_id, key_secret),
            json={"notes": {"reason": "7-day trial cancellation refund"}},
            timeout=15,
        )
        if resp.status_code not in (200, 201):
            logger.warning("Razorpay refund API notice: %s %s", resp.status_code, resp.text)

    now_s = now().strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE payments SET status='refunded' WHERE id=?", (payment_id,))
    db.execute(
        "UPDATE support_tickets SET status='resolved', owner_reply='Rs. 1,000 trial refund processed by Super Admin.', replied_at=?, updated_at=? "
        "WHERE company_id=? AND status='open' AND subject LIKE '%Refund Request%'",
        (now_s, now_s, pay["company_id"]),
    )
    db.execute(
        "INSERT INTO subscription_renewals (company_id, payment_id, action, actor_id, notes) VALUES (?, ?, 'refunded', ?, 'Trial refund processed by Super Admin')",
        (pay["company_id"], payment_id, super_admin_id),
    )
    db.commit()
    return True

