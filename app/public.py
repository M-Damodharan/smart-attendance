"""Public SaaS Marketing Website, Company Registration, Razorpay Billing, Webhooks & Invoices."""
import json
import secrets
import time

from flask import (
    Blueprint, abort, current_app, flash, g, jsonify, redirect,
    render_template, request, send_file, session, url_for,
)
import io

from .auth import login_required, set_cached_user, validate_strong_password
from .db import get_db
from .saas_billing import (
    activate_subscription_from_payment,
    cancel_trial_and_request_refund,
    create_razorpay_order,
    generate_invoice_pdf,
    register_company_and_admin,
    verify_razorpay_signature,
    verify_razorpay_webhook_signature,
)
from .tenant import current_company_id, get_company_subscription, is_super_admin

bp = Blueprint("public", __name__)


def _active_plans(db):
    rows = db.execute("SELECT * FROM subscription_plans WHERE is_active=1 ORDER BY sort_order, id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["features_list"] = json.loads(d.get("features_json") or "[]")
        except Exception:
            d["features_list"] = []
        out.append(d)
    return out


# ------------------------------------------------------------------ Marketing Pages
@bp.route("/")
def home():
    db = get_db()
    plans = _active_plans(db)
    return render_template("public/home.html", plans=plans)


@bp.route("/features")
def features():
    return render_template("public/features.html")


@bp.route("/pricing")
def pricing():
    db = get_db()
    return render_template("public/pricing.html", plans=_active_plans(db))


@bp.route("/about")
def about():
    return render_template("public/about.html")


@bp.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip()
        subject = (request.form.get("subject") or "Sales / Support Inquiry").strip()
        message = (request.form.get("message") or "").strip()
        if not (name and email and message):
            flash("Please fill in your name, email, and message.", "err")
            return render_template("public/contact.html"), 400
        db = get_db()
        db.execute(
            "INSERT INTO support_tickets (company_id, contact_name, contact_email, subject, message, category, status) VALUES (NULL, ?, ?, ?, ?, 'Sales Inquiry', 'open')",
            (name, email, subject, message),
        )
        db.commit()
        flash("Thank you! Your inquiry has been received. Our team will contact you shortly.", "ok")
        return redirect(url_for("public.contact"))
    return render_template("public/contact.html")


@bp.route("/privacy")
def privacy():
    return render_template("public/legal.html", doc_type="privacy", title="Privacy Policy")


@bp.route("/terms")
def terms():
    return render_template("public/legal.html", doc_type="terms", title="Terms and Conditions")


@bp.route("/refund")
def refund():
    return render_template("public/legal.html", doc_type="refund", title="Refund & Cancellation Policy")


# ------------------------------------------------------------------ Company Registration
@bp.route("/register", methods=["GET", "POST"])
def register():
    db = get_db()
    plans = _active_plans(db)
    selected_plan_code = (request.args.get("plan") or "").strip().upper()

    if request.method == "POST":
        company_name = (request.form.get("company_name") or "").strip()
        company_email = (request.form.get("company_email") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        address = (request.form.get("address") or "").strip()
        admin_name = (request.form.get("admin_name") or "").strip()
        employee_count = request.form.get("employee_count") or "10"
        password = request.form.get("password") or ""
        plan_id = request.form.get("plan_id")

        if not all([company_name, company_email, phone, address, admin_name, password, plan_id]):
            flash("All fields are required to register your company.", "err")
            return render_template("public/register.html", plans=plans, selected_plan_code=selected_plan_code), 400

        pw_err = validate_strong_password(password)
        if pw_err:
            flash(pw_err, "err")
            return render_template("public/register.html", plans=plans, selected_plan_code=selected_plan_code), 400

        try:
            reg = register_company_and_admin(
                db,
                company_name=company_name,
                company_email=company_email,
                phone=phone,
                address=address,
                admin_name=admin_name,
                employee_count=int(employee_count),
                password=password,
                plan_id=int(plan_id),
            )
        except Exception as e:
            flash(str(e), "err")
            return render_template("public/register.html", plans=plans, selected_plan_code=selected_plan_code), 400

        # Sign in the newly created Company Admin
        admin_u = db.execute("SELECT * FROM employees WHERE id=?", (reg["admin_id"],)).fetchone()
        session.clear()
        session.permanent = True
        now_ts = int(time.time())
        session["uid"] = admin_u["id"]
        session["name"] = admin_u["name"]
        session["role"] = admin_u["role"]
        session["sv"] = 1
        session["login_at"] = now_ts
        session["last_seen"] = now_ts
        session["csrf"] = secrets.token_hex(16)
        set_cached_user(admin_u["id"], dict(admin_u))

        if reg["is_trial"]:
            flash(f"Welcome! Company ID {reg['company_code']} registered with a {reg['plan']['trial_days']}-day free trial.", "ok")
            return redirect(url_for("hr.dashboard"))

        # Paid plan: proceed to Razorpay Checkout page
        session["pending_checkout_plan_id"] = int(plan_id)
        return redirect(url_for("public.renew_subscription", plan_id=int(plan_id), onboarding=1))

    return render_template("public/register.html", plans=plans, selected_plan_code=selected_plan_code)


# ------------------------------------------------------------------ Subscription & Billing
@bp.route("/subscription/renew", methods=["GET"])
@login_required
def renew_subscription():
    db = get_db()
    cid = current_company_id()
    if not cid:
        return redirect(url_for("super_admin.dashboard"))

    comp, sub = get_company_subscription(db, cid)
    plans = [p for p in _active_plans(db) if float(p["yearly_price_inr"] or 0) > 0]
    selected_plan_id = request.args.get("plan_id", type=int) or (sub["plan_id"] if sub else (plans[0]["id"] if plans else None))

    payments = db.execute(
        """
        SELECT p.*, pl.name AS plan_name, i.id AS invoice_id, i.invoice_no
        FROM payments p
        LEFT JOIN subscription_plans pl ON pl.id = p.plan_id
        LEFT JOIN invoices i ON i.payment_id = p.id
        WHERE p.company_id=?
        ORDER BY p.id DESC LIMIT 30
        """,
        (cid,),
    ).fetchall()

    return render_template(
        "public/subscription_renew.html",
        company=comp,
        subscription=sub,
        plans=plans,
        selected_plan_id=selected_plan_id,
        payments=[dict(p) for p in payments],
        razorpay_key_id=current_app.config.get("RAZORPAY_KEY_ID", ""),
    )


@bp.route("/subscription/cancel-trial", methods=["POST"])
@login_required
def cancel_trial():
    cid = current_company_id()
    if not cid or g.user.get("role") not in ("company_admin", "hr"):
        abort(403)
    db = get_db()
    reason = (request.form.get("reason") or "Cancelled within 7-day trial period").strip()
    try:
        res = cancel_trial_and_request_refund(db, cid, g.user["id"], reason=reason)
        flash(f"7-day trial cancelled. Your Rs. {res['refund_amount']:,.0f} full refund request has been submitted to the Platform Owner (Super Admin).", "ok")
    except Exception as e:
        flash(str(e), "err")
    return redirect(url_for("public.renew_subscription"))


@bp.route("/api/billing/create-order", methods=["POST"])
@login_required
def api_create_order():
    cid = current_company_id()
    if not cid:
        return jsonify(ok=False, error="No company associated with this account."), 400
    if g.user.get("role") not in ("company_admin", "hr"):
        return jsonify(ok=False, error="Only Company Admin or HR can manage billing."), 403

    data = request.get_json(silent=True) or {}
    plan_id = data.get("plan_id")
    payment_method = (data.get("payment_method") or "upi").strip().lower()
    if payment_method not in ("upi", "card", "netbanking"):
        payment_method = "upi"
    if not plan_id:
        return jsonify(ok=False, error="plan_id is required."), 400

    db = get_db()
    try:
        order = create_razorpay_order(db, cid, int(plan_id), payment_method=payment_method)
        comp = db.execute("SELECT name, email, phone FROM companies WHERE id=?", (cid,)).fetchone()
        order["company"] = dict(comp) if comp else {}
        return jsonify(ok=True, **order)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400


@bp.route("/api/billing/verify-payment", methods=["POST"])
@login_required
def api_verify_payment():
    """Verify Razorpay payment signature server-side. Never activates on unverified frontend success."""
    cid = current_company_id()
    if not cid:
        return jsonify(ok=False, error="No company associated with account."), 400

    data = request.get_json(silent=True) or {}
    order_id = (data.get("razorpay_order_id") or "").strip()
    payment_id = (data.get("razorpay_payment_id") or "").strip()
    signature = (data.get("razorpay_signature") or "").strip()
    payment_method = (data.get("payment_method") or "").strip().lower() or None

    if not (order_id and payment_id and signature):
        return jsonify(ok=False, error="Missing Razorpay verification parameters."), 400

    db = get_db()
    pay_row = db.execute(
        "SELECT * FROM payments WHERE gateway_order_id=? AND company_id=?",
        (order_id, cid),
    ).fetchone()
    if not pay_row:
        return jsonify(ok=False, error="Payment order not found for this company."), 404

    secret = current_app.config.get("RAZORPAY_KEY_SECRET", "")
    if not secret:
        return jsonify(ok=False, error="Payment gateway secret not configured on server. Activation blocked."), 503

    if not verify_razorpay_signature(order_id, payment_id, signature, secret):
        db.execute(
            "UPDATE payments SET status='failed', failure_reason='Invalid signature' WHERE id=?",
            (pay_row["id"],),
        )
        db.commit()
        return jsonify(ok=False, error="Payment signature verification failed."), 400

    res = activate_subscription_from_payment(
        db,
        pay_row,
        verified_via="signature",
        gateway_payment_id=payment_id,
        gateway_signature=signature,
        payment_method=payment_method,
    )
    return jsonify(ok=True, message="Payment verified and subscription activated.", **res)


@bp.route("/api/billing/simulate-test-payment", methods=["POST"])
@login_required
def api_simulate_test_payment():
    """Local development sandbox helper ONLY when Razorpay live/test keys are not configured."""
    if current_app.config.get("PRODUCTION") or current_app.config.get("RAZORPAY_KEY_ID"):
        return jsonify(ok=False, error="Test payment simulation is disabled when Razorpay is configured or in production."), 403
    cid = current_company_id()
    if not cid or g.user.get("role") not in ("company_admin", "hr"):
        return jsonify(ok=False, error="Unauthorized."), 403

    data = request.get_json(silent=True) or {}
    order_id = (data.get("gateway_order_id") or "").strip()
    method = (data.get("payment_method") or "upi").strip().lower()
    db = get_db()
    pay_row = db.execute("SELECT * FROM payments WHERE gateway_order_id=? AND company_id=?", (order_id, cid)).fetchone()
    if not pay_row:
        return jsonify(ok=False, error="Order not found."), 404

    res = activate_subscription_from_payment(
        db,
        pay_row,
        verified_via="local_sandbox",
        gateway_payment_id=f"pay_test_{secrets.token_hex(6)}",
        gateway_signature="local_sandbox",
        payment_method=method,
    )
    return jsonify(ok=True, message="Sandbox test payment completed and subscription activated.", **res)


@bp.route("/webhooks/razorpay", methods=["POST"])
def razorpay_webhook():
    """Server-side Razorpay webhook handler (CSRF-exempt, HMAC-SHA256 verified)."""
    sig = request.headers.get("X-Razorpay-Signature", "")
    webhook_secret = current_app.config.get("RAZORPAY_WEBHOOK_SECRET", "")
    raw_body = request.get_data()

    if not verify_razorpay_webhook_signature(raw_body, sig, webhook_secret):
        return jsonify(ok=False, error="Invalid webhook signature"), 400

    payload = request.get_json(silent=True) or {}
    event = payload.get("event", "")
    entity = ((payload.get("payload") or {}).get("payment") or {}).get("entity") or {}
    order_id = entity.get("order_id", "")
    payment_id = entity.get("id", "")
    method = entity.get("method", "upi")

    db = get_db()
    if order_id:
        pay_row = db.execute("SELECT * FROM payments WHERE gateway_order_id=?", (order_id,)).fetchone()
        if pay_row:
            if event in ("payment.captured", "order.paid"):
                activate_subscription_from_payment(
                    db,
                    pay_row,
                    verified_via="webhook",
                    gateway_payment_id=payment_id,
                    gateway_signature=sig,
                    payment_method=method,
                )
            elif event == "payment.failed":
                err_desc = entity.get("error_description") or "Payment failed at gateway"
                db.execute(
                    "UPDATE payments SET status='failed', failure_reason=? WHERE id=? AND status != 'paid'",
                    (err_desc, pay_row["id"]),
                )
                db.commit()

    return jsonify(ok=True)


@bp.route("/subscription/invoices/<int:inv_id>/pdf")
@login_required
def download_invoice_pdf(inv_id):
    db = get_db()
    inv = db.execute("SELECT * FROM invoices WHERE id=?", (inv_id,)).fetchone()
    if not inv:
        abort(404)
    if not is_super_admin() and inv["company_id"] != current_company_id():
        abort(403)
    comp = db.execute("SELECT * FROM companies WHERE id=?", (inv["company_id"],)).fetchone()
    pay = db.execute("SELECT * FROM payments WHERE id=?", (inv["payment_id"],)).fetchone() if inv["payment_id"] else None
    pdf_bytes = generate_invoice_pdf(dict(inv), dict(comp), dict(pay) if pay else None)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{inv['invoice_no']}.pdf",
    )


@bp.route("/support", methods=["GET", "POST"])
@login_required
def support():
    db = get_db()
    cid = current_company_id()
    if not cid:
        return redirect(url_for("super_admin.support"))

    if request.method == "POST":
        subject = (request.form.get("subject") or "").strip()
        category = (request.form.get("category") or "General").strip()
        priority = (request.form.get("priority") or "Normal").strip()
        message = (request.form.get("message") or "").strip()
        if not (subject and message):
            flash("Please provide a subject and message.", "err")
        else:
            db.execute(
                """
                INSERT INTO support_tickets (company_id, user_id, contact_name, contact_email, subject, message, category, priority, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')
                """,
                (cid, g.user["id"], g.user["name"], g.user.get("email") or "", subject, message, category, priority),
            )
            db.commit()
            flash("Support request submitted. Our platform team will respond shortly.", "ok")
            return redirect(url_for("public.support"))

    tickets = db.execute(
        "SELECT * FROM support_tickets WHERE company_id=? ORDER BY id DESC LIMIT 50", (cid,)
    ).fetchall()
    return render_template("public/support.html", tickets=[dict(t) for t in tickets])
