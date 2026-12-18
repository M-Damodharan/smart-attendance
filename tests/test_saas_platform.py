"""Comprehensive automated tests for the Multi-Tenant Smart Attendance SaaS Platform."""
import base64
import hashlib
import hmac
import io
import json
import os
import tempfile
from datetime import date, timedelta

import pytest
from PIL import Image, ImageDraw

from app import create_app
from app.db import get_db
from app.saas_billing import run_subscription_reminders


def _make_selfie_data_url(seed_offset: int = 0) -> str:
    img = Image.new("RGB", (160, 120), (220, 220, 220))
    draw = ImageDraw.Draw(img)
    draw.ellipse((45 + seed_offset, 20, 115 + seed_offset, 100), fill=(180, 130, 100))
    draw.ellipse((62 + seed_offset, 42, 72 + seed_offset, 52), fill=(30, 30, 30))
    draw.ellipse((88 + seed_offset, 42, 98 + seed_offset, 52), fill=(30, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


@pytest.fixture
def saas_app():
    tmp = tempfile.mkdtemp()
    os.environ["TESTING"] = "1"
    app = create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "DATABASE": os.path.join(tmp, "test_saas.db"),
        "SELFIE_DIR": os.path.join(tmp, "selfies"),
        "RAZORPAY_KEY_ID": "rzp_test_key123",
        "RAZORPAY_KEY_SECRET": "rzp_test_secret_xyz",
        "RAZORPAY_WEBHOOK_SECRET": "rzp_webhook_secret_abc",
        "SUPER_ADMIN_CODE": "OWNER001",
        "SUPER_ADMIN_EMAIL": "owner@smartattendance.in",
        "SUPER_ADMIN_PASSWORD": "OwnerStrongPassword1!",
        "REQUIRE_LIVENESS_MOTION": True,
    })
    yield app


def _login(client, code_or_email, password, company_code=None):
    data = {"emp_code": code_or_email, "password": password}
    if company_code:
        data["company_code"] = company_code
    return client.post("/login", data=data, follow_redirects=True)


def _pay_trial_deposit(client, saas_app, email):
    """Complete the Rs. 1,000 7-day trial Razorpay payment verification for a newly registered company."""
    with saas_app.app_context():
        db = get_db()
        comp = db.execute("SELECT id FROM companies WHERE email=?", (email,)).fetchone()
        trial_plan = db.execute("SELECT id FROM subscription_plans WHERE code='TRIAL'").fetchone()
        order_id = f"order_trial_{comp['id']}"
        pay_id = f"pay_trial_{comp['id']}"
        db.execute(
            "INSERT INTO payments (company_id, plan_id, txn_id, gateway, gateway_order_id, amount_inr, gst_amount_inr, total_amount_inr, payment_method, status) "
            "VALUES (?, ?, ?, 'razorpay', ?, 1000.0, 180.0, 1180.0, 'upi', 'created')",
            (comp["id"], trial_plan["id"], f"TXN-TRIAL-{comp['id']}", order_id),
        )
        db.commit()
    sig = hmac.new(b"rzp_test_secret_xyz", f"{order_id}|{pay_id}".encode("utf-8"), hashlib.sha256).hexdigest()
    res = client.post("/api/billing/verify-payment", json={
        "razorpay_order_id": order_id,
        "razorpay_payment_id": pay_id,
        "razorpay_signature": sig,
        "payment_method": "upi",
    })
    assert res.status_code == 200 and res.get_json()["ok"] is True


def test_public_marketing_pages(saas_app):
    client = saas_app.test_client()
    for path in ("/", "/features", "/pricing", "/about", "/contact", "/privacy", "/terms", "/refund", "/healthz"):
        r = client.get(path)
        assert r.status_code == 200, f"{path} returned {r.status_code}"

    # Contact form submission creates support ticket
    r = client.post("/contact", data={
        "name": "Ravi Kumar",
        "email": "ravi@factory.in",
        "subject": "Enterprise Quote",
        "message": "Need quote for 300 workers.",
    }, follow_redirects=True)
    assert r.status_code == 200
    assert b"inquiry has been received" in r.data


def test_company_registration_trial_and_super_admin_isolation(saas_app):
    client = saas_app.test_client()
    with saas_app.app_context():
        trial_plan = get_db().execute("SELECT id FROM subscription_plans WHERE code='TRIAL'").fetchone()
        assert trial_plan is not None
        trial_id = trial_plan["id"]

    r = client.post("/register", data={
        "company_name": "Alpha Precision Gears",
        "company_email": "admin@alphagears.in",
        "phone": "9876543210",
        "address": "Ambattur, Chennai",
        "admin_name": "Karthik R",
        "employee_count": "30",
        "password": "AlphaPassword123",
        "plan_id": str(trial_id),
    }, follow_redirects=True)
    assert r.status_code == 200
    _pay_trial_deposit(client, saas_app, "admin@alphagears.in")
    assert client.get("/hr/dashboard").status_code == 200

    # Company Admin must NOT access Super Admin portal
    r_sa = client.get("/super-admin/dashboard")
    assert r_sa.status_code == 403

    # Company Admin / HR must NOT punch attendance
    r_punch = client.post("/api/punch", json={"kind": "in"})
    assert r_punch.status_code == 403

    # Super Admin logs in and manages companies, plans, settings, support
    client.get("/logout")
    r_owner = _login(client, "owner@smartattendance.in", "OwnerStrongPassword1!")
    assert r_owner.status_code == 200
    assert b"SaaS Owner Dashboard" in r_owner.data
    assert b"Alpha Precision Gears" in r_owner.data


def test_paid_subscription_razorpay_signature_and_webhook_and_invoice(saas_app):
    client = saas_app.test_client()
    with saas_app.app_context():
        starter = get_db().execute("SELECT id FROM subscription_plans WHERE code='STARTER'").fetchone()
        starter_id = starter["id"]

    # Register with paid annual plan -> pending_payment blocks /hr/dashboard
    r = client.post("/register", data={
        "company_name": "Beta Engineering",
        "company_email": "admin@betaeng.in",
        "phone": "9123456780",
        "address": "Peenya, Bengaluru",
        "admin_name": "Suresh M",
        "employee_count": "40",
        "password": "BetaPassword123",
        "plan_id": str(starter_id),
    }, follow_redirects=False)
    assert r.status_code == 302
    assert "/subscription/renew" in r.headers["Location"]

    # Normal HR dashboard must redirect to renewal while pending_payment
    r_dash = client.get("/hr/dashboard", follow_redirects=False)
    assert r_dash.status_code == 302
    assert "/subscription/renew" in r_dash.headers["Location"]

    # Create Razorpay order (simulate order creation in DB directly if offline, or via API)
    with saas_app.app_context():
        db = get_db()
        comp = db.execute("SELECT id FROM companies WHERE email='admin@betaeng.in'").fetchone()
        cid = comp["id"]
        db.execute(
            "INSERT INTO payments (company_id, plan_id, txn_id, gateway, gateway_order_id, amount_inr, gst_amount_inr, total_amount_inr, payment_method, status) "
            "VALUES (?, ?, 'TXN-TEST-001', 'razorpay', 'order_rzp_001', 9999.0, 1799.82, 11798.82, 'upi', 'created')",
            (cid, starter_id),
        )
        db.commit()

    # 1. Invalid signature must NOT activate subscription
    r_bad = client.post("/api/billing/verify-payment", json={
        "razorpay_order_id": "order_rzp_001",
        "razorpay_payment_id": "pay_rzp_001",
        "razorpay_signature": "tampered_signature",
        "payment_method": "upi",
    })
    assert r_bad.status_code == 400
    assert client.get("/hr/dashboard", follow_redirects=False).status_code == 302

    # 2. Valid HMAC-SHA256 signature activates subscription & generates invoice
    msg = b"order_rzp_001|pay_rzp_001"
    valid_sig = hmac.new(b"rzp_test_secret_xyz", msg, hashlib.sha256).hexdigest()
    r_ok = client.post("/api/billing/verify-payment", json={
        "razorpay_order_id": "order_rzp_001",
        "razorpay_payment_id": "pay_rzp_001",
        "razorpay_signature": valid_sig,
        "payment_method": "upi",
    })
    assert r_ok.status_code == 200
    j = r_ok.get_json()
    assert j["ok"] is True
    inv_id = j["invoice"]["id"]

    # Dashboard access is now restored!
    assert client.get("/hr/dashboard").status_code == 200

    # Downloadable PDF invoice works
    r_pdf = client.get(f"/subscription/invoices/{inv_id}/pdf")
    assert r_pdf.status_code == 200
    assert r_pdf.data.startswith(b"%PDF")

    # 3. Webhook verification test
    wh_payload = json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"id": "pay_wh_001", "order_id": "order_rzp_001", "method": "upi"}}},
    }).encode("utf-8")
    r_wh_bad = client.post("/webhooks/razorpay", data=wh_payload, headers={"X-Razorpay-Signature": "bad"}, content_type="application/json")
    assert r_wh_bad.status_code == 400
    wh_sig = hmac.new(b"rzp_webhook_secret_abc", wh_payload, hashlib.sha256).hexdigest()
    r_wh_ok = client.post("/webhooks/razorpay", data=wh_payload, headers={"X-Razorpay-Signature": wh_sig}, content_type="application/json")
    assert r_wh_ok.status_code == 200


def test_subscription_expiry_and_data_preservation(saas_app):
    client = saas_app.test_client()
    with saas_app.app_context():
        trial_id = get_db().execute("SELECT id FROM subscription_plans WHERE code='TRIAL'").fetchone()["id"]

    client.post("/register", data={
        "company_name": "Gamma Motors",
        "company_email": "admin@gammamotors.in",
        "phone": "9988776655",
        "address": "Pune",
        "admin_name": "Vikram S",
        "employee_count": "20",
        "password": "GammaPassword123",
        "plan_id": str(trial_id),
    }, follow_redirects=True)
    _pay_trial_deposit(client, saas_app, "admin@gammamotors.in")

    # Create an employee while active
    client.post("/hr/employees/new", data={
        "emp_code": "GM001",
        "name": "Arjun Mehta",
        "email": "arjun@gammamotors.in",
        "role": "employee",
        "password": "ArjunPassword123",
        "active": "1",
    }, follow_redirects=True)

    # Force expiry in DB and run reminder/expiry job
    with saas_app.app_context():
        db = get_db()
        comp = db.execute("SELECT id FROM companies WHERE email='admin@gammamotors.in'").fetchone()
        cid = comp["id"]
        past = (date.today() - timedelta(days=2)).strftime("%Y-%m-%d")
        db.execute("UPDATE subscriptions SET expiry_date=? WHERE company_id=?", (past, cid))
        db.commit()
        res = run_subscription_reminders(db)
        assert res["expired"] >= 1
        # Employee data MUST NOT be deleted
        assert db.execute("SELECT COUNT(*) FROM employees WHERE company_id=? AND emp_code='GM001'", (cid,)).fetchone()[0] == 1

    # Expired company is blocked from /hr/dashboard and redirected to /subscription/renew
    r_blk = client.get("/hr/dashboard", follow_redirects=False)
    assert r_blk.status_code == 302
    assert "/subscription/renew" in r_blk.headers["Location"]

    # Super Admin extends subscription -> access restored immediately
    client.get("/logout")
    _login(client, "owner@smartattendance.in", "OwnerStrongPassword1!")
    client.post(f"/super-admin/companies/{cid}/extend", data={"days": "365"}, follow_redirects=True)
    client.get("/logout")

    _login(client, "admin@gammamotors.in", "GammaPassword123")
    assert client.get("/hr/dashboard").status_code == 200
    assert b"GM001" in client.get("/hr/employees").data


def test_multi_company_tenant_isolation_and_employee_attendance(saas_app):
    client = saas_app.test_client()
    with saas_app.app_context():
        trial_id = get_db().execute("SELECT id FROM subscription_plans WHERE code='TRIAL'").fetchone()["id"]

    # Register Company A
    client.post("/register", data={
        "company_name": "Tenant One",
        "company_email": "admin@tenant1.in",
        "phone": "9000000001",
        "address": "Chennai",
        "admin_name": "Admin One",
        "employee_count": "15",
        "password": "Tenant1Password!",
        "plan_id": str(trial_id),
    }, follow_redirects=True)
    _pay_trial_deposit(client, saas_app, "admin@tenant1.in")
    client.post("/hr/employees/new", data={
        "emp_code": "T1EMP",
        "name": "Tenant One Worker",
        "email": "worker1@tenant1.in",
        "role": "staff",
        "password": "Worker1Password!",
        "active": "1",
    }, follow_redirects=True)
    client.get("/logout")

    # Register Company B
    client.post("/register", data={
        "company_name": "Tenant Two",
        "company_email": "admin@tenant2.in",
        "phone": "9000000002",
        "address": "Coimbatore",
        "admin_name": "Admin Two",
        "employee_count": "15",
        "password": "Tenant2Password!",
        "plan_id": str(trial_id),
    }, follow_redirects=True)
    _pay_trial_deposit(client, saas_app, "admin@tenant2.in")
    client.post("/hr/employees/new", data={
        "emp_code": "T2EMP",
        "name": "Tenant Two Worker",
        "email": "worker2@tenant2.in",
        "role": "employee",
        "password": "Worker2Password!",
        "active": "1",
    }, follow_redirects=True)

    with saas_app.app_context():
        db = get_db()
        t1_emp = db.execute("SELECT id FROM employees WHERE emp_code='T1EMP'").fetchone()
        t2_emp = db.execute("SELECT id, company_id FROM employees WHERE emp_code='T2EMP'").fetchone()
        t1_id = t1_emp["id"]
        t2_cid = t2_emp["company_id"]

    # Company B HR cannot see Company A employee or edit them
    emp_list_html = client.get("/hr/employees").data
    assert b"T2EMP" in emp_list_html
    assert b"T1EMP" not in emp_list_html
    assert client.get(f"/hr/employees/{t1_id}").status_code == 404

    # Test eligible employee punch in Company B (GPS + Liveness + Selfie)
    client.get("/logout")
    _login(client, "worker2@tenant2.in", "Worker2Password!")
    # Change temporary password first
    client.post("/change-password", data={"current": "Worker2Password!", "new": "NewWorker2Password!1", "confirm": "NewWorker2Password!1"}, follow_redirects=True)
    # Register face template for worker2
    with saas_app.app_context():
        db = get_db()
        from app.face_engine import register_face_for_employee
        from app.auth import clear_user_cache
        from PIL import Image
        f1 = _make_selfie_data_url(0).split(",", 1)[1]
        img = Image.open(io.BytesIO(base64.b64decode(f1))).convert("RGB")
        register_face_for_employee(db, t2_emp["id"], img, registered_by_id=t2_emp["id"])
        db.commit()
        clear_user_cache(t2_emp["id"])

    ch = client.post("/api/challenge").get_json()
    assert ch["ok"] is True

    r_punch = client.post("/api/punch", json={
        "kind": "in",
        "lat": 12.9716,
        "lng": 77.5946,
        "accuracy": 10,
        "token": ch["token"],
        "selfie": _make_selfie_data_url(0),
        "frames": [_make_selfie_data_url(0), _make_selfie_data_url(12), _make_selfie_data_url(24)],
    })
    assert r_punch.status_code == 200, r_punch.get_json()
    assert r_punch.get_json()["ok"] is True

    # Verify attendance record has Company B's company_id
    with saas_app.app_context():
        att = get_db().execute("SELECT company_id FROM attendance WHERE emp_id=?", (t2_emp["id"],)).fetchone()
        assert att["company_id"] == t2_cid


def test_seven_day_trial_cancel_refund_and_expiry_popup(saas_app):
    client = saas_app.test_client()
    with saas_app.app_context():
        trial_id = get_db().execute("SELECT id FROM subscription_plans WHERE code='TRIAL'").fetchone()["id"]

    # Register & pay Rs. 1,000 for 7-day trial
    client.post("/register", data={
        "company_name": "Delta Works",
        "company_email": "admin@deltaworks.in",
        "phone": "9000000099",
        "address": "Hosur",
        "admin_name": "Delta Admin",
        "employee_count": "20",
        "password": "DeltaPassword123!",
        "plan_id": str(trial_id),
    }, follow_redirects=True)
    _pay_trial_deposit(client, saas_app, "admin@deltaworks.in")

    # Cancel anytime within 7 days -> requests Rs. 1,000 refund
    r_cancel = client.post("/subscription/cancel-trial", data={"reason": "Testing cancel"}, follow_redirects=True)
    assert r_cancel.status_code == 200
    assert b"full refund request has been submitted" in r_cancel.data

    with saas_app.app_context():
        db = get_db()
        pay = db.execute("SELECT id, status FROM payments WHERE txn_id LIKE 'TXN-TRIAL-%' ORDER BY id DESC LIMIT 1").fetchone()
        assert pay["status"] == "refund_requested"
        pid = pay["id"]

    # Company Admin CANNOT approve/process their own refund (Super Admin only -> 403)
    assert client.post(f"/super-admin/payments/{pid}/refund").status_code == 403

    # Super Admin logs in and processes the Rs. 1,000 refund
    client.get("/logout")
    _login(client, "owner@smartattendance.in", "OwnerStrongPassword1!")
    r_ref = client.post(f"/super-admin/payments/{pid}/refund", follow_redirects=True)
    assert r_ref.status_code == 200
    assert b"Refund processed" in r_ref.data
    with saas_app.app_context():
        assert get_db().execute("SELECT status FROM payments WHERE id=?", (pid,)).fetchone()["status"] == "refunded"

