import os
import secrets
import sqlite3
from datetime import date

from flask import current_app, g
from werkzeug.security import generate_password_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    phone TEXT,
    address TEXT,
    employee_count_declared INTEGER NOT NULL DEFAULT 10,
    status TEXT NOT NULL DEFAULT 'pending_payment', -- pending_payment | trial | active | expired | suspended | deactivated
    contract_labour_punch_enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS subscription_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT,
    yearly_price_inr REAL NOT NULL DEFAULT 0.0,
    max_employees INTEGER NOT NULL DEFAULT 25,
    trial_days INTEGER NOT NULL DEFAULT 14,
    features_json TEXT DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    plan_id INTEGER NOT NULL REFERENCES subscription_plans(id),
    status TEXT NOT NULL DEFAULT 'pending', -- pending | trial | active | expired | cancelled
    is_trial INTEGER NOT NULL DEFAULT 0,
    start_date TEXT,
    expiry_date TEXT,
    auto_renew INTEGER NOT NULL DEFAULT 0,
    last_reminder_days INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_subs_company ON subscriptions(company_id, status);
CREATE INDEX IF NOT EXISTS idx_subs_expiry ON subscriptions(expiry_date, status);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    subscription_id INTEGER REFERENCES subscriptions(id),
    plan_id INTEGER REFERENCES subscription_plans(id),
    txn_id TEXT NOT NULL UNIQUE,
    gateway TEXT NOT NULL DEFAULT 'razorpay',
    gateway_order_id TEXT,
    gateway_payment_id TEXT,
    gateway_signature TEXT,
    amount_inr REAL NOT NULL DEFAULT 0.0,
    gst_amount_inr REAL NOT NULL DEFAULT 0.0,
    total_amount_inr REAL NOT NULL DEFAULT 0.0,
    currency TEXT NOT NULL DEFAULT 'INR',
    payment_method TEXT DEFAULT 'upi', -- upi | card | netbanking | manual
    status TEXT NOT NULL DEFAULT 'created', -- created | paid | failed | refunded
    failure_reason TEXT,
    verified_via TEXT, -- signature | webhook | owner_manual
    paid_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_payments_company ON payments(company_id, status);
CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(gateway_order_id);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_no TEXT NOT NULL UNIQUE,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    payment_id INTEGER REFERENCES payments(id),
    plan_name TEXT NOT NULL,
    billing_period_start TEXT,
    billing_period_end TEXT,
    subtotal_inr REAL NOT NULL DEFAULT 0.0,
    gst_inr REAL NOT NULL DEFAULT 0.0,
    total_inr REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_invoices_company ON invoices(company_id);

CREATE TABLE IF NOT EXISTS subscription_renewals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    subscription_id INTEGER REFERENCES subscriptions(id),
    payment_id INTEGER REFERENCES payments(id),
    action TEXT NOT NULL, -- activated | renewed | extended | trial_started | expired | suspended | reactivated | deactivated
    old_expiry_date TEXT,
    new_expiry_date TEXT,
    actor_id INTEGER,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS support_tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id) ON DELETE CASCADE,
    user_id INTEGER,
    contact_name TEXT,
    contact_email TEXT,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'General',
    priority TEXT NOT NULL DEFAULT 'Normal',
    status TEXT NOT NULL DEFAULT 'open', -- open | in_progress | resolved | closed
    owner_reply TEXT,
    replied_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS saas_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS super_admin_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    actor_id INTEGER,
    actor_name TEXT,
    action TEXT NOT NULL,
    target_company_id INTEGER,
    details TEXT,
    ip TEXT
);

CREATE TABLE IF NOT EXISTS company_settings (
    company_id INTEGER NOT NULL DEFAULT 1,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (company_id, key)
);

CREATE TABLE IF NOT EXISTS offices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    department TEXT,
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    radius_m INTEGER NOT NULL DEFAULT 5,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    start_time TEXT NOT NULL,          -- HH:MM
    end_time TEXT NOT NULL,            -- HH:MM
    grace_min INTEGER NOT NULL DEFAULT 10,
    full_hours REAL NOT NULL DEFAULT 8,     -- >= this  => Present
    half_hours REAL NOT NULL DEFAULT 4,     -- >= this  => Half Day, below => Absent
    ot_min_hours REAL NOT NULL DEFAULT 1,   -- worked >= full + this => OT
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS employee_categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    code TEXT NOT NULL,
    work_hours REAL NOT NULL DEFAULT 10.0,
    overtime_hours REAL NOT NULL DEFAULT 0.0,
    half_day_min_hours REAL NOT NULL DEFAULT 4.0,
    half_day_time TEXT NOT NULL DEFAULT '14:00',
    early_full_day_cutoff TEXT NOT NULL DEFAULT '16:00',
    full_day_time TEXT NOT NULL DEFAULT '20:00',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    UNIQUE(company_id, code)
);

CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id),
    emp_code TEXT NOT NULL,
    name TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    emergency_contact TEXT,
    department TEXT,
    designation TEXT,
    role TEXT NOT NULL DEFAULT 'employee' CHECK (role IN ('super_admin','company_admin','hr','staff','employee','contract_labour')),
    shift_id INTEGER REFERENCES shifts(id),
    office_id INTEGER REFERENCES offices(id),
    category_id INTEGER REFERENCES employee_categories(id),
    password_hash TEXT NOT NULL,
    must_change_pw INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    block_reason TEXT,
    blocked_at TEXT,
    device_registered INTEGER NOT NULL DEFAULT 0,
    device_name TEXT,
    device_registered_at TEXT,
    face_registered INTEGER NOT NULL DEFAULT 0,
    face_template TEXT,
    face_registered_at TEXT,
    face_registered_by INTEGER REFERENCES employees(id),
    face_image TEXT,
    joined_on TEXT NOT NULL DEFAULT (date('now')),
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    UNIQUE(company_id, emp_code)
);

CREATE TABLE IF NOT EXISTS weekly_shift_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL DEFAULT 1,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    shift_id INTEGER NOT NULL REFERENCES shifts(id),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    shift_id INTEGER REFERENCES shifts(id),
    date TEXT NOT NULL,
    check_in TEXT,
    check_out TEXT,
    in_lat REAL, in_lng REAL, in_dist REAL, in_selfie TEXT, in_geo_ok INTEGER,
    out_lat REAL, out_lng REAL, out_dist REAL, out_selfie TEXT, out_geo_ok INTEGER,
    work_hours REAL NOT NULL DEFAULT 0,
    ot_hours REAL NOT NULL DEFAULT 0,
    status TEXT,                        -- P / HD / A / OT (set at check-out)
    late INTEGER NOT NULL DEFAULT 0,
    face_verified INTEGER NOT NULL DEFAULT 0,
    face_similarity REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL DEFAULT 'app', -- app | correction
    auth_method TEXT DEFAULT 'webauthn_face_id',
    device_credential_id TEXT,
    remarks TEXT,
    mp_resolved INTEGER NOT NULL DEFAULT 0,
    mp_resolved_at TEXT,
    mp_resolved_by TEXT,
    UNIQUE (emp_id, date)
);

CREATE TABLE IF NOT EXISTS leave_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    annual_quota REAL NOT NULL DEFAULT 12
);

CREATE TABLE IF NOT EXISTS leaves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    type_id INTEGER NOT NULL REFERENCES leave_types(id),
    from_date TEXT NOT NULL,
    to_date TEXT NOT NULL,
    days REAL NOT NULL,
    half_day INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'Pending',   -- Pending / Approved / Rejected / Cancelled
    decided_by INTEGER REFERENCES employees(id),
    decided_at TEXT,
    hr_remarks TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS od_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    od_date TEXT NOT NULL,
    from_time TEXT,
    to_time TEXT,
    location TEXT NOT NULL,
    purpose TEXT,
    status TEXT NOT NULL DEFAULT 'Pending',
    decided_by INTEGER REFERENCES employees(id),
    decided_at TEXT,
    hr_remarks TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS permission_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    perm_date TEXT NOT NULL,
    perm_type TEXT NOT NULL DEFAULT 'Late Coming', -- Late Coming / Early Leaving / Official / Bank Work
    duration_hours REAL NOT NULL DEFAULT 2.0,       -- 1, 2, 3, 4 hours
    from_time TEXT,
    to_time TEXT,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Pending',        -- Pending / Approved / Rejected / Cancelled
    decided_by INTEGER REFERENCES employees(id),
    decided_at TEXT,
    hr_remarks TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS face_change_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Pending',   -- Pending / Approved / Rejected / Completed
    requested_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    decided_by INTEGER REFERENCES employees(id),
    decided_at TEXT,
    hr_remarks TEXT
);

CREATE INDEX IF NOT EXISTS idx_face_change_emp ON face_change_requests(emp_id, status);

CREATE TABLE IF NOT EXISTS holidays (
    date TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    actor_id INTEGER,
    actor_name TEXT,
    action TEXT NOT NULL,
    entity TEXT,
    entity_id TEXT,
    details TEXT,
    ip TEXT
);

CREATE TABLE IF NOT EXISTS challenges (
    token TEXT PRIMARY KEY,
    emp_id INTEGER NOT NULL,
    prompts TEXT NOT NULL,
    created_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS login_attempts (
    key TEXT PRIMARY KEY,
    count INTEGER NOT NULL,
    first_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_face_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    target_emp_id INTEGER REFERENCES employees(id),
    similarity REAL NOT NULL DEFAULT 0.0,
    selfie_path TEXT,
    target_selfie_path TEXT,
    alert_type TEXT NOT NULL DEFAULT 'BUDDY_PUNCH',
    status TEXT NOT NULL DEFAULT 'BLOCKED',
    details TEXT,
    hr_action_by INTEGER REFERENCES employees(id),
    hr_action_at TEXT,
    hr_notes TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS webauthn_credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    credential_id TEXT NOT NULL UNIQUE,
    public_key TEXT NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0,
    transports TEXT,
    device_name TEXT,
    aaguid TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_att_date ON attendance(date);
CREATE INDEX IF NOT EXISTS idx_att_emp ON attendance(emp_id, date);
CREATE INDEX IF NOT EXISTS idx_attendance_shift ON attendance(shift_id);
CREATE INDEX IF NOT EXISTS idx_leave_emp ON leaves(emp_id, status);
CREATE INDEX IF NOT EXISTS idx_leaves_dates ON leaves(emp_id, from_date, to_date);
CREATE INDEX IF NOT EXISTS idx_leaves_status ON leaves(status);
CREATE INDEX IF NOT EXISTS idx_od_emp ON od_requests(emp_id, od_date);
CREATE INDEX IF NOT EXISTS idx_od_status ON od_requests(status);
CREATE INDEX IF NOT EXISTS idx_perm_emp ON permission_requests(emp_id, perm_date);
CREATE INDEX IF NOT EXISTS idx_perm_status ON permission_requests(status);
CREATE INDEX IF NOT EXISTS idx_ai_alert_date ON ai_face_alerts(date);
CREATE INDEX IF NOT EXISTS idx_ai_alert_emp ON ai_face_alerts(emp_id);
CREATE INDEX IF NOT EXISTS idx_webauthn_emp ON webauthn_credentials(emp_id);
CREATE INDEX IF NOT EXISTS idx_webauthn_cred ON webauthn_credentials(credential_id);
CREATE INDEX IF NOT EXISTS idx_employees_active_role ON employees(active, role);
CREATE INDEX IF NOT EXISTS idx_employees_code ON employees(emp_code);
CREATE INDEX IF NOT EXISTS idx_holidays_date ON holidays(date);
CREATE INDEX IF NOT EXISTS idx_shifts_active ON shifts(active);
CREATE INDEX IF NOT EXISTS idx_face_change_emp ON face_change_requests(emp_id, status);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL DEFAULT 'attendance',
    entity_id INTEGER NOT NULL,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_comments_entity ON comments(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_comments_emp ON comments(emp_id);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES employees(id),
    target_role TEXT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    status TEXT NOT NULL DEFAULT 'unread',
    link_url TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE TABLE IF NOT EXISTS durable_photos (
    filename TEXT PRIMARY KEY,
    emp_code TEXT,
    photo_data TEXT,
    mime_type TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_durable_photos_emp ON durable_photos(emp_code);

CREATE TABLE IF NOT EXISTS sunday_working (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    sunday_date TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(id),
    duty_type TEXT NOT NULL DEFAULT 'Full Day',
    check_in TEXT,
    check_out TEXT,
    work_hours REAL NOT NULL DEFAULT 0.0,
    ot_hours REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'Scheduled',
    hr_remarks TEXT,
    approved_by INTEGER REFERENCES employees(id),
    approved_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    UNIQUE(emp_id, sunday_date)
);

CREATE INDEX IF NOT EXISTS idx_sunday_date ON sunday_working(sunday_date);
CREATE INDEX IF NOT EXISTS idx_sunday_emp ON sunday_working(emp_id, sunday_date);
CREATE INDEX IF NOT EXISTS idx_sunday_status ON sunday_working(status);

CREATE TABLE IF NOT EXISTS late_coming_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    att_id INTEGER REFERENCES attendance(id),
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    date TEXT NOT NULL,
    shift_id INTEGER REFERENCES shifts(id),
    check_in TEXT,
    late_minutes INTEGER NOT NULL DEFAULT 0,
    work_hours REAL NOT NULL DEFAULT 0.0,
    shortage_hours REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Pending',
    hr_remarks TEXT,
    decided_by INTEGER REFERENCES employees(id),
    decided_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_late_req_emp ON late_coming_requests(emp_id, date);
CREATE INDEX IF NOT EXISTS idx_late_req_status ON late_coming_requests(status);
CREATE INDEX IF NOT EXISTS idx_late_req_date ON late_coming_requests(date);

CREATE TABLE IF NOT EXISTS employee_salary_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL UNIQUE REFERENCES employees(id),
    basic_salary REAL NOT NULL DEFAULT 25000.0,
    monthly_paid_leave_quota REAL NOT NULL DEFAULT 2.0,
    calculation_days INTEGER NOT NULL DEFAULT 30,
    ot_hourly_rate REAL NOT NULL DEFAULT 0.0,
    sunday_daily_rate REAL NOT NULL DEFAULT 0.0,
    fixed_allowance REAL NOT NULL DEFAULT 0.0,
    standard_deduction REAL NOT NULL DEFAULT 0.0,
    payment_mode TEXT NOT NULL DEFAULT 'Bank Transfer',
    bank_name TEXT,
    account_no TEXT,
    ifsc_code TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_salary_profiles_emp ON employee_salary_profiles(emp_id);

CREATE TABLE IF NOT EXISTS monthly_payroll (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    month TEXT NOT NULL,
    basic_salary REAL NOT NULL DEFAULT 0.0,
    per_day_salary REAL NOT NULL DEFAULT 0.0,
    calendar_days INTEGER NOT NULL DEFAULT 30,
    working_days INTEGER NOT NULL DEFAULT 26,
    present_days REAL NOT NULL DEFAULT 0.0,
    absent_days REAL NOT NULL DEFAULT 0.0,
    paid_leave_days REAL NOT NULL DEFAULT 0.0,
    unpaid_leave_days REAL NOT NULL DEFAULT 0.0,
    remaining_leave_balance REAL NOT NULL DEFAULT 0.0,
    sunday_working_days INTEGER NOT NULL DEFAULT 0,
    sunday_working_pay REAL NOT NULL DEFAULT 0.0,
    ot_hours REAL NOT NULL DEFAULT 0.0,
    ot_pay REAL NOT NULL DEFAULT 0.0,
    late_count INTEGER NOT NULL DEFAULT 0,
    late_deduction REAL NOT NULL DEFAULT 0.0,
    unpaid_leave_deduction REAL NOT NULL DEFAULT 0.0,
    other_deductions REAL NOT NULL DEFAULT 0.0,
    bonus_allowance REAL NOT NULL DEFAULT 0.0,
    gross_salary REAL NOT NULL DEFAULT 0.0,
    net_salary REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'Draft',
    calculated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    approved_by INTEGER REFERENCES employees(id),
    approved_at TEXT,
    remarks TEXT,
    UNIQUE(emp_id, month)
);

CREATE INDEX IF NOT EXISTS idx_payroll_emp_month ON monthly_payroll(emp_id, month);
CREATE INDEX IF NOT EXISTS idx_payroll_month ON monthly_payroll(month);
CREATE INDEX IF NOT EXISTS idx_payroll_status ON monthly_payroll(status);

CREATE TABLE IF NOT EXISTS payroll_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payroll_id INTEGER NOT NULL REFERENCES monthly_payroll(id),
    emp_id INTEGER NOT NULL REFERENCES employees(id),
    action TEXT NOT NULL,
    old_values TEXT,
    new_values TEXT,
    hr_actor_id INTEGER REFERENCES employees(id),
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_payroll_audit_p ON payroll_audit_log(payroll_id);

CREATE TABLE IF NOT EXISTS user_page_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    module_key TEXT NOT NULL,
    can_view INTEGER NOT NULL DEFAULT 0,
    can_add INTEGER NOT NULL DEFAULT 0,
    can_edit INTEGER NOT NULL DEFAULT 0,
    can_delete INTEGER NOT NULL DEFAULT 0,
    can_export INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
    updated_by INTEGER REFERENCES employees(id),
    UNIQUE(user_id, module_key)
);

CREATE INDEX IF NOT EXISTS idx_user_page_perm_user ON user_page_permissions(user_id);
CREATE INDEX IF NOT EXISTS idx_user_page_perm_mod ON user_page_permissions(module_key);

CREATE TABLE IF NOT EXISTS permission_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_user_id INTEGER NOT NULL REFERENCES employees(id),
    changed_by_id INTEGER NOT NULL REFERENCES employees(id),
    action TEXT NOT NULL,
    details TEXT,
    ip_address TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_perm_audit_user ON permission_audit_log(target_user_id);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id INTEGER PRIMARY KEY REFERENCES employees(id) ON DELETE CASCADE,
    theme_name TEXT NOT NULL DEFAULT 'default_blue',
    theme_mode TEXT NOT NULL DEFAULT 'light',
    custom_colors TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
);

CREATE INDEX IF NOT EXISTS idx_user_pref_user ON user_preferences(user_id);
"""


def get_db():
    if "db" not in g:
        use_pg = current_app.config.get("USE_POSTGRES") and not current_app.config.get("TESTING")
        use_turso = current_app.config.get("USE_TURSO") and not current_app.config.get("TESTING")
        if use_pg:
            from app.pg_db import connect_postgres
            g.db = connect_postgres(current_app.config["DATABASE_URL"])
        elif use_turso:
            from app.turso_db import connect_turso
            g.db = connect_turso(
                current_app.config["TURSO_DATABASE_URL"],
                current_app.config["TURSO_AUTH_TOKEN"]
            )
        else:
            g.db = sqlite3.connect(current_app.config["DATABASE"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA busy_timeout = 8000")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()



def _seed_categories(con):
    """Seed standard employee categories if not present."""
    default_cats = [
        ("Staff", "STAFF", 10.0, 0.0, 2.0, "14:00", "16:00", "20:00"),
        ("Employees", "EMPLOYEES", 12.0, 0.0, 2.0, "14:00", "16:00", "20:00"),
        ("Contract Employees", "CONTRACT", 10.0, 2.0, 2.0, "14:00", "16:00", "20:00"),
        ("Accounts & Finance", "ACCOUNTS_FINANCE", 10.0, 0.0, 2.0, "14:00", "16:00", "18:00"),
        ("Admin", "ADMIN", 0.0, 0.0, 0.0, "00:00", "00:00", "00:00"),
        ("Late Come Permission", "LATE_PERMISSION", 10.0, 0.0, 2.0, "14:00", "16:00", "20:00"),
    ]
    for name, code, work_h, ot_h, half_h, half_t, cutoff_full, full_t in default_cats:
        con.execute(
            "INSERT OR IGNORE INTO employee_categories (name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, code, work_h, ot_h, half_h, half_t, cutoff_full, full_t),
        )


def init_db(app):
    db_file = app.config["DATABASE"]
    selfie_dir = app.config["SELFIE_DIR"]
    os.makedirs(os.path.dirname(db_file), exist_ok=True)
    os.makedirs(selfie_dir, exist_ok=True)

    # Automatically restore from latest backup if database does not exist or is empty
    from config import BASE_DIR
    import shutil
    latest_backup_db = os.path.join(BASE_DIR, "backups", "latest", "attendance.db")

    is_test_env = app.config.get("TESTING") or app.config.get("DEMO_DATA")
    use_pg = bool(app.config.get("USE_POSTGRES")) and not is_test_env
    use_turso = bool(app.config.get("USE_TURSO")) and not is_test_env and not use_pg

    # CRITICAL: In production using 24/7 Cloud Database, NEVER overwrite data with local backup files!
    should_auto_restore = ((not is_test_env) or app.config.get("FORCE_RECOVERY_TEST")) and (not use_turso) and (not use_pg)

    if (not os.path.exists(db_file) or os.path.getsize(db_file) == 0) and should_auto_restore:
        if os.path.exists(latest_backup_db) and os.path.getsize(latest_backup_db) > 0:
            try:
                shutil.copy2(latest_backup_db, db_file)
                print(f"[setup] Restored database from latest backup at {latest_backup_db}")
            except Exception as e:
                print(f"[setup] Warning: could not restore latest backup: {e}")

    # Copy backup selfies if missing in target selfie_dir
    latest_selfies = os.path.join(BASE_DIR, "backups", "latest", "selfies")
    if os.path.exists(latest_selfies):
        try:
            for fname in os.listdir(latest_selfies):
                src_f = os.path.join(latest_selfies, fname)
                dst_f = os.path.join(selfie_dir, fname)
                if os.path.isfile(src_f) and not os.path.exists(dst_f):
                    shutil.copy2(src_f, dst_f)
        except Exception as e:
            print(f"[setup] Warning: could not restore selfies from {latest_selfies}: {e}")

    if use_pg:
        from app.pg_db import connect_postgres
        con = connect_postgres(app.config["DATABASE_URL"])
        print("[setup] Active PostgreSQL Database connected.")
    elif use_turso:
        from app.turso_db import connect_turso
        con = connect_turso(app.config["TURSO_DATABASE_URL"], app.config["TURSO_AUTH_TOKEN"])
        print("[setup] Active 24/7 Turso Cloud Database connected in AWS Mumbai.")
        # Fast-path on Vercel serverless cold starts when schema is already initialized
        if (os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV")) and not os.environ.get("FORCE_DB_INIT"):
            try:
                tbls = {r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('employees','user_permissions','user_preferences','password_reset_tokens')"
                ).fetchall()}
                if len(tbls) == 4:
                    emp_cols = {c[1] for c in con.execute("PRAGMA table_info(employees)").fetchall()}
                    if "totp_secret" in emp_cols and "session_version" in emp_cols:
                        con.close()
                        return
            except Exception:
                pass
    else:
        con = sqlite3.connect(db_file)
        con.execute("PRAGMA journal_mode = WAL")          # concurrent readers while writing

    con.executescript(SCHEMA)


    # Migrations for existing DB instances
    emp_cols = [c[1] for c in con.execute("PRAGMA table_info(employees)").fetchall()]
    if "category_id" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN category_id INTEGER REFERENCES employee_categories(id)")
    if "face_registered" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN face_registered INTEGER NOT NULL DEFAULT 0")
    if "face_template" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN face_template TEXT")
    if "face_registered_at" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN face_registered_at TEXT")
    if "face_registered_by" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN face_registered_by INTEGER REFERENCES employees(id)")
    if "face_image" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN face_image TEXT")
    if "block_reason" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN block_reason TEXT")
    if "blocked_at" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN blocked_at TEXT")
    if "device_registered" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN device_registered INTEGER NOT NULL DEFAULT 0")
    if "device_name" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN device_name TEXT")
    if "device_registered_at" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN device_registered_at TEXT")
    if "emergency_contact" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN emergency_contact TEXT")
    if "session_version" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1")
    if "mfa_enabled" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN mfa_enabled INTEGER NOT NULL DEFAULT 0")
    if "totp_secret" not in emp_cols:
        con.execute("ALTER TABLE employees ADD COLUMN totp_secret TEXT")

    att_cols = [c[1] for c in con.execute("PRAGMA table_info(attendance)").fetchall()]
    if "shift_id" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN shift_id INTEGER REFERENCES shifts(id)")
    if "face_verified" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN face_verified INTEGER NOT NULL DEFAULT 0")
    if "face_similarity" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN face_similarity REAL NOT NULL DEFAULT 0.0")
    if "auth_method" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN auth_method TEXT DEFAULT 'webauthn_face_id'")
    if "device_credential_id" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN device_credential_id TEXT")
    if "mp_resolved" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN mp_resolved INTEGER NOT NULL DEFAULT 0")
    if "mp_resolved_at" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN mp_resolved_at TEXT")
    if "mp_resolved_by" not in att_cols:
        con.execute("ALTER TABLE attendance ADD COLUMN mp_resolved_by TEXT")

    office_cols = [c[1] for c in con.execute("PRAGMA table_info(offices)").fetchall()]
    if "department" not in office_cols:
        con.execute("ALTER TABLE offices ADD COLUMN department TEXT")

    # Strict 30 m location geofence policy: radius_m = 30 max, geofence_tolerance_m = 0
    con.execute("UPDATE offices SET radius_m=30 WHERE radius_m > 30 OR radius_m IS NULL OR radius_m=50")
    con.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('geofence_tolerance_m', '0')")

    # Create permission_requests table if missing in existing database
    con.execute("""
    CREATE TABLE IF NOT EXISTS permission_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        emp_id INTEGER NOT NULL REFERENCES employees(id),
        perm_date TEXT NOT NULL,
        perm_type TEXT NOT NULL DEFAULT 'Late Coming',
        duration_hours REAL NOT NULL DEFAULT 2.0,
        from_time TEXT,
        to_time TEXT,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'Pending',
        decided_by INTEGER REFERENCES employees(id),
        decided_at TEXT,
        hr_remarks TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
    )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_perm_emp ON permission_requests(emp_id, perm_date)")

    # Create user_page_permissions and permission_audit_log if missing in existing database
    con.execute("""
    CREATE TABLE IF NOT EXISTS user_page_permissions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
        module_key TEXT NOT NULL,
        can_view INTEGER NOT NULL DEFAULT 0,
        can_add INTEGER NOT NULL DEFAULT 0,
        can_edit INTEGER NOT NULL DEFAULT 0,
        can_delete INTEGER NOT NULL DEFAULT 0,
        can_export INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
        updated_by INTEGER REFERENCES employees(id),
        UNIQUE(user_id, module_key)
    )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_user_page_perm_user ON user_page_permissions(user_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_user_page_perm_mod ON user_page_permissions(module_key)")

    con.execute("""
    CREATE TABLE IF NOT EXISTS permission_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_user_id INTEGER NOT NULL REFERENCES employees(id),
        changed_by_id INTEGER NOT NULL REFERENCES employees(id),
        action TEXT NOT NULL,
        details TEXT,
        ip_address TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
    )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_perm_audit_user ON permission_audit_log(target_user_id)")

    con.execute("""
    CREATE TABLE IF NOT EXISTS user_preferences (
        user_id INTEGER PRIMARY KEY REFERENCES employees(id) ON DELETE CASCADE,
        theme_name TEXT NOT NULL DEFAULT 'default_blue',
        theme_mode TEXT NOT NULL DEFAULT 'light',
        custom_colors TEXT,
        updated_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
    )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_user_pref_user ON user_preferences(user_id)")

    con.execute("""
    CREATE TABLE IF NOT EXISTS password_reset_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        emp_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        expires_at INTEGER NOT NULL,
        used INTEGER NOT NULL DEFAULT 0,
        created_by INTEGER REFERENCES employees(id),
        created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
    )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_pw_reset_emp ON password_reset_tokens(emp_id, used)")

    # Append-only protection for security audit logs (prevent tampering or deletion)
    for trg_sql in (
        "CREATE TRIGGER IF NOT EXISTS trg_audit_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT, 'Audit log is immutable'); END;",
        "CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT, 'Audit log cannot be deleted'); END;",
        "CREATE TRIGGER IF NOT EXISTS trg_perm_audit_no_update BEFORE UPDATE ON permission_audit_log BEGIN SELECT RAISE(ABORT, 'Permission audit log is immutable'); END;",
        "CREATE TRIGGER IF NOT EXISTS trg_perm_audit_no_delete BEFORE DELETE ON permission_audit_log BEGIN SELECT RAISE(ABORT, 'Permission audit log cannot be deleted'); END;",
    ):
        try:
            con.execute(trg_sql)
        except Exception:
            pass

    _seed_categories(con)

    # Ensure Accounts & Finance and Late Come Permission exist
    con.execute("INSERT OR IGNORE INTO employee_categories (name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time) "
                "VALUES ('Accounts & Finance', 'ACCOUNTS_FINANCE', 10.0, 0.0, 2.0, '14:00', '16:00', '18:00')")
    con.execute("INSERT OR IGNORE INTO employee_categories (name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time) "
                "VALUES ('Late Come Permission', 'LATE_PERMISSION', 10.0, 0.0, 2.0, '14:00', '16:00', '20:00')")
    con.execute("INSERT OR IGNORE INTO employee_categories (name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time) "
                "VALUES ('Admin', 'ADMIN', 0.0, 0.0, 0.0, '00:00', '00:00', '00:00')")
    con.execute("UPDATE employee_categories SET code='ACCOUNTS_FINANCE' WHERE name LIKE '%Accounts%' AND (code IS NULL OR code='' OR code='ACCOUNTS')")
    con.execute("UPDATE employee_categories SET half_day_min_hours=2.0 WHERE half_day_min_hours > 2.0")

    # Clean up any leftover test dummy employees and orphaned attendance records (audit_log is immutable)
    con.execute("DELETE FROM employees WHERE emp_code IN ('AUDITEMP01', 'LOCALTEST01', 'TESTGEN01', 'TEST001', 'TEST002')")
    con.execute("DELETE FROM attendance WHERE emp_id NOT IN (SELECT id FROM employees)")

    # Ensure Permission leave type exists
    con.execute("INSERT OR IGNORE INTO leave_types (code, name, annual_quota) VALUES ('PERM', 'Permission (Late Come / Early Go)', 24)")

    # Ensure Accounts & Finance shift exists
    if con.execute("SELECT COUNT(*) FROM shifts WHERE name LIKE '%Accounts%'").fetchone()[0] == 0:
        con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours, active) "
                    "VALUES ('Accounts & Finance (09:00-18:00)', '09:00', '18:00', 15, 8.0, 4.0, 1.0, 1)")

    # Assign default category_id for legacy employee records
    staff_id = con.execute("SELECT id FROM employee_categories WHERE code='STAFF'").fetchone()[0]
    emp_cat_id = con.execute("SELECT id FROM employee_categories WHERE code='EMPLOYEES'").fetchone()[0]
    con.execute("UPDATE employees SET category_id=? WHERE role='hr' AND (category_id IS NULL OR category_id=0)", (staff_id,))
    con.execute("UPDATE employees SET category_id=? WHERE (category_id IS NULL OR category_id=0)", (emp_cat_id,))
    if con.execute("SELECT COUNT(*) FROM offices").fetchone()[0] == 0:
        _seed_base(con)

    # Seed & Ensure 4 Department-Wise Marked Location Points exist (strict 30 m radius):
    # 1. Staff (Staff, Engineering, Admin, HR)
    # 2. Employees (Production, Machine Shop, Operators)
    # 3. Contract Labour (Contract Operations, Logistics, Loading)
    # 4. Accounts & Finance
    base_off = con.execute("SELECT lat, lng FROM offices WHERE lat != 0 ORDER BY id LIMIT 1").fetchone()
    def_lat = base_off[0] if base_off else 12.9716
    def_lng = base_off[1] if base_off else 77.5946

    con.execute("UPDATE offices SET department='Staff', radius_m=30 WHERE id=1 AND (department IS NULL OR department='' OR radius_m > 30)")

    dept_points = [
        ("Staff - Engineering & Admin Office", "Staff", def_lat, def_lng),
        ("Employees - Production & Factory Floor", "Production", def_lat, def_lng),
        ("Contract Labour - Operations & Yard", "Contract Operations", def_lat, def_lng),
        ("Accounts & Finance - Finance Office", "Accounts & Finance", def_lat, def_lng),
    ]
    for name, dept, d_lat, d_lng in dept_points:
        row = con.execute("SELECT id FROM offices WHERE department=? OR name=?", (dept, name)).fetchone()
        if not row:
            con.execute(
                "INSERT INTO offices (name, department, lat, lng, radius_m, active) VALUES (?,?,?,?, 30, 1)",
                (name, dept, d_lat, d_lng)
            )
        else:
            con.execute("UPDATE offices SET department=? WHERE id=?", (dept, row[0]))

    # Link employees to their marked department location points:
    staff_off = con.execute("SELECT id FROM offices WHERE department='Staff' ORDER BY id LIMIT 1").fetchone()
    prod_off = con.execute("SELECT id FROM offices WHERE department='Production' ORDER BY id LIMIT 1").fetchone()
    contract_off = con.execute("SELECT id FROM offices WHERE department='Contract Operations' ORDER BY id LIMIT 1").fetchone()
    acc_off = con.execute("SELECT id FROM offices WHERE department='Accounts & Finance' ORDER BY id LIMIT 1").fetchone()

    if staff_off:
        con.execute("UPDATE employees SET office_id=? WHERE (office_id IS NULL OR office_id=1) AND (department IN ('Staff', 'Engineering', 'Human Resources', 'IT') OR role='hr')", (staff_off[0],))
    if prod_off:
        con.execute("UPDATE employees SET office_id=? WHERE (office_id IS NULL OR office_id=1) AND department IN ('Production', 'Employees')", (prod_off[0],))
    if contract_off:
        con.execute("UPDATE employees SET office_id=? WHERE (office_id IS NULL OR office_id=1) AND (department IN ('Contract Operations', 'Contract Labour') OR department LIKE '%Contract%')", (contract_off[0],))
    if acc_off:
        con.execute("UPDATE employees SET office_id=? WHERE (office_id IS NULL OR office_id=1) AND (department IN ('Accounts & Finance', 'Accounts') OR department LIKE '%Accounts%')", (acc_off[0],))

    # Ensure Accounts & Finance shift exists and link accounts employees
    acc_shift = con.execute("SELECT id FROM shifts WHERE (name LIKE '%Accounts%' OR name LIKE '%Finance%') AND active=1 ORDER BY id LIMIT 1").fetchone()
    if not acc_shift:
        con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours, active) "
                    "VALUES ('Accounts & Finance (09:00-18:00)', '09:00', '18:00', 15, 8.0, 4.0, 1.0, 1)")
        acc_shift = con.execute("SELECT id FROM shifts WHERE name LIKE '%Accounts%' ORDER BY id LIMIT 1").fetchone()

    acc_cat = con.execute("SELECT id FROM employee_categories WHERE code='ACCOUNTS_FINANCE'").fetchone()
    if acc_cat and acc_shift:
        con.execute("UPDATE employees SET category_id=? WHERE (department LIKE '%Accounts%' OR department LIKE '%Finance%') AND (category_id IS NULL OR category_id NOT IN (SELECT id FROM employee_categories WHERE code='ACCOUNTS_FINANCE'))", (acc_cat[0],))
        con.execute("UPDATE employees SET shift_id=? WHERE (category_id=? OR department LIKE '%Accounts%' OR department LIKE '%Finance%') AND (shift_id=1 OR shift_id IS NULL)", (acc_shift[0], acc_cat[0]))
        con.execute("UPDATE attendance SET shift_id=? WHERE emp_id IN (SELECT id FROM employees WHERE category_id=? OR department LIKE '%Accounts%' OR department LIKE '%Finance%') AND shift_id=1", (acc_shift[0], acc_cat[0]))
        if acc_off:
            con.execute("UPDATE employees SET office_id=? WHERE (category_id=? OR department LIKE '%Accounts%' OR department LIKE '%Finance%') AND (office_id=1 OR office_id IS NULL)", (acc_off[0], acc_cat[0]))

    # Propagate real coordinates if set (e.g. from office with non-default coordinates):
    real_coord_row = con.execute("SELECT lat, lng FROM offices WHERE lat != 0 AND lat != 12.9716 AND active=1 ORDER BY id LIMIT 1").fetchone()
    if real_coord_row:
        real_lat, real_lng = real_coord_row[0], real_coord_row[1]
        con.execute("UPDATE offices SET lat=?, lng=? WHERE (lat=0 OR lat=12.9716) AND active=1", (real_lat, real_lng))

    # Ensure General Shift, Morning Shift, and Evening Shift exist
    con.execute("UPDATE shifts SET name='Shift 1 (Morning Shift)', start_time='08:00', end_time='20:00' WHERE (name LIKE '%Shift 1%' OR id=1)")
    con.execute("UPDATE shifts SET name='Shift 2 (Evening Shift)', start_time='20:00', end_time='08:00' WHERE (name LIKE '%Shift 2%' OR id=2)")
    if con.execute("SELECT COUNT(*) FROM shifts WHERE name LIKE '%General%'").fetchone()[0] == 0:
        con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours) VALUES ('General Shift', '09:00', '18:00', 15, 8.0, 4.0, 1.0)")

    # Deduplicate shifts: merge any duplicate Shift 2 rows so only one Shift 2 exists
    s2_rows = con.execute("SELECT id FROM shifts WHERE name LIKE '%Shift 2%' ORDER BY id").fetchall()
    if len(s2_rows) > 1:
        keep_s2 = s2_rows[0][0]
        for dup in s2_rows[1:]:
            dup_id = dup[0]
            con.execute("UPDATE employees SET shift_id=? WHERE shift_id=?", (keep_s2, dup_id))
            con.execute("UPDATE attendance SET shift_id=? WHERE shift_id=?", (keep_s2, dup_id))
            con.execute("UPDATE weekly_shift_schedules SET shift_id=? WHERE shift_id=?", (keep_s2, dup_id))
            con.execute("DELETE FROM shifts WHERE id=?", (dup_id,))

    # Generic deduplication: keep earliest ID for any duplicate shift names
    dup_names = con.execute("SELECT name FROM shifts GROUP BY name HAVING COUNT(*) > 1").fetchall()
    for row in dup_names:
        name = row[0]
        ids = [r[0] for r in con.execute("SELECT id FROM shifts WHERE name=? ORDER BY id", (name,)).fetchall()]
        if len(ids) > 1:
            primary_id = ids[0]
            for extra_id in ids[1:]:
                con.execute("UPDATE employees SET shift_id=? WHERE shift_id=?", (primary_id, extra_id))
                con.execute("UPDATE attendance SET shift_id=? WHERE shift_id=?", (primary_id, extra_id))
                con.execute("UPDATE weekly_shift_schedules SET shift_id=? WHERE shift_id=?", (primary_id, extra_id))
                con.execute("DELETE FROM shifts WHERE id=?", (extra_id,))

    # Ensure system_settings has face recognition and AI defense defaults (calibrated for real-world phone cameras)
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('require_face_match', '1')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('face_match_threshold', '0.58')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('ai_buddy_punch_block_threshold', '0.60')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('ai_auto_block_enabled', '1')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('max_gps_accuracy_m', '100')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('geofence_tolerance_m', '0')")
    con.execute("UPDATE system_settings SET value='100' WHERE key='max_gps_accuracy_m' AND CAST(value AS INTEGER) < 50")
    con.execute("UPDATE system_settings SET value='0.58' WHERE key='face_match_threshold' AND (value='0.75' OR value='0.70')")
    con.execute("UPDATE system_settings SET value='0.60' WHERE key='ai_buddy_punch_block_threshold'")

    con.execute("""
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES employees(id),
        target_role TEXT,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'info',
        status TEXT NOT NULL DEFAULT 'unread',
        link_url TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
    );
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, status);")
    con.execute("CREATE INDEX IF NOT EXISTS idx_notif_role ON notifications(target_role, status);")

    # Seed default salary profiles for active employees if missing
    con.execute("""
        INSERT OR IGNORE INTO employee_salary_profiles (emp_id, basic_salary, monthly_paid_leave_quota, calculation_days)
        SELECT id, 25000.0, 2.0, 30 FROM employees WHERE active = 1
    """)

    if app.config["DEMO_DATA"] and con.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 0:
        _seed_demo(con)
    else:
        code = (os.environ.get("ADMIN_CODE") or "HR001").strip().upper()
        env_pw = os.environ.get("ADMIN_PASSWORD")
        if con.execute("SELECT COUNT(*) FROM employees WHERE role='hr'").fetchone()[0] == 0:
            if env_pw:
                create_admin(con, code, os.environ.get("ADMIN_NAME", "HR Admin"), env_pw)
                print(f"[setup] HR admin {code} created from environment configuration (password change required on first login).")
            elif is_test_env:
                test_admin_pw = os.environ.get("TEST_ADMIN_PASSWORD") or secrets.token_urlsafe(16)
                create_admin(con, code, os.environ.get("ADMIN_NAME", "HR Admin"), test_admin_pw)
            else:
                print("[setup] No HR admin found. Complete first-time HR setup at /setup-admin.")

    # In automated test mode ONLY, populate baseline test fixtures with ephemeral passwords
    if is_test_env:
        raw_test_pw = os.environ.get("TEST_EMP_PASSWORD") or secrets.token_urlsafe(16)
        emp_pw = generate_password_hash(raw_test_pw)
        contract_cat_id = con.execute("SELECT id FROM employee_categories WHERE code='CONTRACT'").fetchone()[0]
        if con.execute("SELECT COUNT(*) FROM employees WHERE emp_code='EMP001'").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO employees (emp_code, name, email, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw, joined_on) "
                "VALUES ('EMP001', 'Employee Staff', 'staff@example.com', 'Production', 'Operator', 'employee', "
                "(SELECT MIN(id) FROM shifts), (SELECT MIN(id) FROM offices), ?, ?, 1, date('now'))",
                (emp_cat_id, emp_pw))
        if con.execute("SELECT COUNT(*) FROM employees WHERE emp_code='E0012'").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO employees (emp_code, name, email, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw, joined_on) "
                "VALUES ('E0012', 'Damodharan M', 'engineering@example.com', 'Engineering', 'Developer', 'employee', "
                "(SELECT MIN(id) FROM shifts), (SELECT MIN(id) FROM offices), ?, ?, 1, date('now'))",
                (staff_id, emp_pw))
        if con.execute("SELECT COUNT(*) FROM employees WHERE emp_code='CL001'").fetchone()[0] == 0:
            con.execute(
                "INSERT INTO employees (emp_code, name, email, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw, joined_on) "
                "VALUES ('CL001', 'Ramesh Kumar', 'contract@example.com', 'Contract Operations', 'Contract Labour', 'employee', "
                "(SELECT MIN(id) FROM shifts), (SELECT MIN(id) FROM offices), ?, ?, 1, date('now'))",
                (contract_cat_id, emp_pw))
        accounts_cat_row = con.execute("SELECT id FROM employee_categories WHERE code='ACCOUNTS_FINANCE'").fetchone()
        if accounts_cat_row:
            acc_id = accounts_cat_row[0]
            if con.execute("SELECT COUNT(*) FROM employees WHERE emp_code='S197'").fetchone()[0] == 0:
                con.execute(
                    "INSERT INTO employees (emp_code, name, email, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw, joined_on) "
                    "VALUES ('S197', 'Accounts Executive', 'accounts@example.com', 'Accounts & Finance', 'Accountant', 'employee', "
                    "(SELECT MIN(id) FROM shifts), (SELECT MIN(id) FROM offices), ?, ?, 1, date('now'))",
                    (acc_id, emp_pw))

    _migrate_tenant_columns(con)
    _seed_saas_defaults(con, app)

    con.commit()
    con.close()

    # Automatically take an atomic startup backup so data is preserved across restarts
    if not app.config.get("TESTING"):
        try:
            from app.backup_manager import create_backup
            create_backup(reason="startup")
        except Exception:
            pass


def create_admin(con, code, name, password):
    staff_id = con.execute("SELECT id FROM employee_categories WHERE code='STAFF'").fetchone()
    cat_id = staff_id[0] if staff_id else None
    con.execute(
        "INSERT INTO employees (emp_code, name, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw) "
        "VALUES (?,?,?,?, 'hr', (SELECT MIN(id) FROM shifts), (SELECT MIN(id) FROM offices), ?, ?, 1)",
        (code.strip().upper(), name, "Human Resources", "HR", cat_id, generate_password_hash(password)))


def _seed_base(con):
    """Minimum config every install needs. HR edits these in Settings."""
    con.execute("INSERT INTO offices (name, department, lat, lng, radius_m) VALUES ('Staff - Engineering & Admin Office', 'Staff', 0, 0, 30)")  # 0,0 = NOT SET YET
    con.execute("INSERT INTO offices (name, department, lat, lng, radius_m) VALUES ('Employees - Production & Factory Floor', 'Production', 0, 0, 30)")
    con.execute("INSERT INTO offices (name, department, lat, lng, radius_m) VALUES ('Contract Labour - Operations & Yard', 'Contract Operations', 0, 0, 30)")
    con.execute("INSERT INTO offices (name, department, lat, lng, radius_m) VALUES ('Accounts & Finance - Finance Office', 'Accounts & Finance', 0, 0, 30)")
    con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours) VALUES ('General Shift', '09:00', '18:00', 15, 8.0, 4.0, 1.0)")
    con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours) VALUES ('Shift 1 (Morning Shift)', '08:00', '20:00', 10, 8.0, 4.0, 1.0)")
    con.execute("INSERT INTO shifts (name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours) VALUES ('Shift 2 (Evening Shift)', '20:00', '08:00', 10, 8.0, 4.0, 1.0)")
    for code, name, q in (("CL", "Casual Leave", 12), ("SL", "Sick Leave", 12), ("PL", "Privilege Leave", 15)):
        con.execute("INSERT INTO leave_types (code, name, annual_quota) VALUES (?,?,?)", (code, name, q))
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('max_gps_accuracy_m', '350')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('geofence_tolerance_m', '0')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('require_face_match', '1')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('face_match_threshold', '0.58')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('ai_buddy_punch_block_threshold', '0.60')")
    con.execute("INSERT OR IGNORE INTO system_settings (key, value) VALUES ('ai_auto_block_enabled', '1')")


def _seed_demo(con):
    """Demo data for development only (DEMO_DATA=1)."""
    con.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE id=1 OR department='Staff'")
    con.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE department='Production'")
    con.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE department='Contract Operations'")
    con.execute("UPDATE offices SET lat=12.9716, lng=77.5946, radius_m=30 WHERE department='Accounts & Finance'")
    for d, n in (("2026-10-02", "Gandhi Jayanti"), ("2026-12-25", "Christmas"), ("2027-01-26", "Republic Day")):
        con.execute("INSERT OR IGNORE INTO holidays (date, name) VALUES (?,?)", (d, n))
    admin_pw = os.environ.get("ADMIN_PASSWORD") or secrets.token_urlsafe(16)
    create_admin(con, "HR001", "HR Admin", admin_pw)
    con.execute("UPDATE employees SET joined_on='2024-01-01', must_change_pw=1 WHERE emp_code='HR001'")
    demo_emp_pw = os.environ.get("DEMO_EMP_PASSWORD") or secrets.token_urlsafe(16)
    emp_pw = generate_password_hash(demo_emp_pw)
    emp_cat_id = con.execute("SELECT id FROM employee_categories WHERE code='EMPLOYEES'").fetchone()[0]
    contract_cat_id = con.execute("SELECT id FROM employee_categories WHERE code='CONTRACT'").fetchone()[0]
    staff_cat_id = con.execute("SELECT id FROM employee_categories WHERE code='STAFF'").fetchone()[0]
    for code, name, dept, desig, shift, cat in (
        ("E001", "Aarav Sharma", "Engineering", "Developer", 1, staff_cat_id),
        ("E002", "Meera Iyer", "Engineering", "QA Engineer", 1, emp_cat_id),
        ("E003", "Rohan Das", "Support", "Support Executive", 2, emp_cat_id),
        ("E004", "Sana Khan", "Support", "Team Lead", 2, contract_cat_id),
    ):
        con.execute(
            "INSERT INTO employees (emp_code, name, email, department, designation, role, shift_id, office_id, category_id, password_hash, must_change_pw, joined_on) "
            "VALUES (?,?,?,?,?, 'employee', ?, 1, ?, ?, 1, '2024-01-01')",
            (code, name, f"{code.lower()}@example.com", dept, desig, shift, cat, emp_pw))


TENANT_TABLES = (
    "offices", "shifts", "employee_categories", "weekly_shift_schedules",
    "employees", "attendance", "leave_types", "leaves", "od_requests",
    "permission_requests", "face_change_requests", "holidays", "audit_log",
    "challenges", "ai_face_alerts", "webauthn_credentials", "comments",
    "notifications", "durable_photos", "sunday_working", "late_coming_requests",
    "employee_salary_profiles", "monthly_payroll", "payroll_audit_log",
    "user_page_permissions", "permission_audit_log", "user_preferences",
    "password_reset_tokens",
)


def _migrate_tenant_columns(con):
    """Ensure every tenant-owned table has a company_id column and default company #1 exists."""
    # Upgrade legacy employees table if it still has the old 2-role CHECK constraint
    try:
        emp_ddl_row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='employees'").fetchone()
        emp_ddl = emp_ddl_row[0] if emp_ddl_row else ""
        if emp_ddl and ("'super_admin'" not in emp_ddl or "UNIQUE(company_id, emp_code)" not in emp_ddl):
            con.execute("PRAGMA foreign_keys = OFF")
            cols = [c[1] for c in con.execute("PRAGMA table_info(employees)").fetchall()]
            if "company_id" not in cols:
                con.execute("ALTER TABLE employees ADD COLUMN company_id INTEGER")
                cols.append("company_id")
            con.execute("""
                CREATE TABLE employees_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_id INTEGER REFERENCES companies(id),
                    emp_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT,
                    phone TEXT,
                    emergency_contact TEXT,
                    department TEXT,
                    designation TEXT,
                    role TEXT NOT NULL DEFAULT 'employee' CHECK (role IN ('super_admin','company_admin','hr','staff','employee','contract_labour')),
                    shift_id INTEGER REFERENCES shifts(id),
                    office_id INTEGER REFERENCES offices(id),
                    category_id INTEGER REFERENCES employee_categories(id),
                    password_hash TEXT NOT NULL,
                    must_change_pw INTEGER NOT NULL DEFAULT 1,
                    active INTEGER NOT NULL DEFAULT 1,
                    block_reason TEXT,
                    blocked_at TEXT,
                    device_registered INTEGER NOT NULL DEFAULT 0,
                    device_name TEXT,
                    device_registered_at TEXT,
                    face_registered INTEGER NOT NULL DEFAULT 0,
                    face_template TEXT,
                    face_registered_at TEXT,
                    face_registered_by INTEGER REFERENCES employees(id),
                    face_image TEXT,
                    joined_on TEXT NOT NULL DEFAULT (date('now')),
                    created_at TEXT NOT NULL DEFAULT (datetime('now', '+5 hours', '+30 minutes')),
                    session_version INTEGER NOT NULL DEFAULT 1,
                    mfa_enabled INTEGER NOT NULL DEFAULT 0,
                    totp_secret TEXT,
                    UNIQUE(company_id, emp_code)
                )
            """)
            new_cols = [c[1] for c in con.execute("PRAGMA table_info(employees_new)").fetchall()]
            common = [c for c in cols if c in new_cols]
            col_list = ", ".join(common)
            con.execute(f"INSERT INTO employees_new ({col_list}) SELECT {col_list} FROM employees")
            con.execute("DROP TABLE employees")
            con.execute("ALTER TABLE employees_new RENAME TO employees")
            con.execute("PRAGMA foreign_keys = ON")
    except Exception:
        pass

    for tbl in TENANT_TABLES:
        try:
            cols = [c[1] for c in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if cols and "company_id" not in cols:
                default_val = "NULL" if tbl == "employees" else "1"
                con.execute(f"ALTER TABLE {tbl} ADD COLUMN company_id INTEGER DEFAULT {default_val}")
            if tbl == "employees":
                con.execute("UPDATE employees SET company_id=1 WHERE company_id IS NULL AND role != 'super_admin'")
            else:
                con.execute(f"UPDATE {tbl} SET company_id=1 WHERE company_id IS NULL")
        except Exception:
            pass

    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_emp_company ON employees(company_id, active, role)",
        "CREATE INDEX IF NOT EXISTS idx_att_company ON attendance(company_id, date)",
        "CREATE INDEX IF NOT EXISTS idx_off_company ON offices(company_id, active)",
        "CREATE INDEX IF NOT EXISTS idx_shift_company ON shifts(company_id, active)",
        "CREATE INDEX IF NOT EXISTS idx_leave_company ON leaves(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_od_company ON od_requests(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_perm_company ON permission_requests(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_audit_company ON audit_log(company_id, ts)",
        "CREATE INDEX IF NOT EXISTS idx_notif_company ON notifications(company_id, user_id, status)",
    ):
        try:
            con.execute(idx_sql)
        except Exception:
            pass


def _seed_saas_defaults(con, app):
    """Seed default subscription plans, global SaaS settings, default company #1, and Super Admin."""
    import json
    from datetime import timedelta

    plans = [
        ("TRIAL", "7-Day Refundable Trial", "7-day full-featured trial (Rs. 1,000 refundable anytime within 7 days)", 1000.0, 25, 7,
         json.dumps(["7 Days Full Access", "Rs. 1,000 Refundable Trial Deposit", "Cancel Anytime in 7 Days for Full Refund", "Up to 25 Employees", "Payment Prompt After 7 Days"]), 1, 0),
        ("STARTER", "Starter Annual", "Essential smart attendance for small teams", 9999.0, 50, 7,
         json.dumps(["Up to 50 Employees", "GPS Geofence & Face Verification", "Leave, OD & Permission Workflows", "Monthly Attendance & Excel Export", "Email & Ticket Support"]), 1, 1),
        ("GROWTH", "Growth Annual", "Complete workforce & payroll automation for growing companies", 24999.0, 250, 7,
         json.dumps(["Up to 250 Employees", "Multi-Office & Shift Scheduling", "AI Buddy-Punch Defense", "Payroll & Payslip Generation", "Role-Based HR Permissions", "Priority Support"]), 1, 2),
        ("ENTERPRISE", "Enterprise Annual", "Unlimited scale with dedicated support and custom policies", 59999.0, 5000, 7,
         json.dumps(["Up to 5,000 Employees", "Unlimited Offices & Shifts", "WebAuthn Biometric Passkeys", "Full Audit Trail & Compliance", "Dedicated Account Support"]), 1, 3),
    ]
    for code, name, desc, price, max_emp, t_days, feats, active, sort_ord in plans:
        con.execute(
            "INSERT OR IGNORE INTO subscription_plans (code, name, description, yearly_price_inr, max_employees, trial_days, features_json, is_active, sort_order) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (code, name, desc, price, max_emp, t_days, feats, active, sort_ord),
        )
    # Migrate legacy 0-rupee 14-day TRIAL plan to 7-Day Rs. 1,000 Refundable Trial
    con.execute(
        "UPDATE subscription_plans SET name=?, description=?, yearly_price_inr=1000.0, trial_days=7, features_json=? "
        "WHERE code='TRIAL' AND (yearly_price_inr=0 OR trial_days=14)",
        (
            "7-Day Refundable Trial",
            "7-day full-featured trial (Rs. 1,000 refundable anytime within 7 days)",
            json.dumps(["7 Days Full Access", "Rs. 1,000 Refundable Trial Deposit", "Cancel Anytime in 7 Days for Full Refund", "Up to 25 Employees", "Payment Prompt After 7 Days"]),
        ),
    )

    saas_defaults = {
        "platform_name": app.config.get("APP_NAME", "Smart Attendance"),
        "support_email": app.config.get("SUPPORT_EMAIL", "support@smartattendance.in"),
        "gst_rate": str(app.config.get("GST_RATE", 18.0)),
        "default_trial_days": str(app.config.get("DEFAULT_TRIAL_DAYS", 14)),
        "maintenance_mode": "0",
        "razorpay_mode": "test",
        "allow_public_registration": "1",
    }
    for k, v in saas_defaults.items():
        con.execute("INSERT OR IGNORE INTO saas_settings (key, value) VALUES (?, ?)", (k, v))

    # Ensure default company #1 exists for legacy/single-tenant compatibility & baseline tests
    comp1 = con.execute("SELECT id FROM companies WHERE id=1").fetchone()
    if not comp1:
        con.execute(
            "INSERT OR IGNORE INTO companies (id, company_code, name, email, phone, address, employee_count_declared, status) "
            "VALUES (1, 'SAAS001', 'Default Organization', 'admin@example.com', '9999999999', 'India', 50, 'active')"
        )
    sub1 = con.execute("SELECT id FROM subscriptions WHERE company_id=1").fetchone()
    if not sub1:
        plan_row = con.execute("SELECT id FROM subscription_plans WHERE code='ENTERPRISE'").fetchone()
        if not plan_row:
            plan_row = con.execute("SELECT id FROM subscription_plans ORDER BY id LIMIT 1").fetchone()
        if plan_row:
            start_d = date.today().strftime("%Y-%m-%d")
            exp_d = (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")
            con.execute(
                "INSERT INTO subscriptions (company_id, plan_id, status, is_trial, start_date, expiry_date) "
                "VALUES (1, ?, 'active', 0, ?, ?)",
                (plan_row[0], start_d, exp_d),
            )

    # Seed Super Admin (Application Owner) exclusively with company_id=NULL
    sa_code = (app.config.get("SUPER_ADMIN_CODE") or "OWNER001").strip().upper()
    sa_email = (app.config.get("SUPER_ADMIN_EMAIL") or "owner@smartattendance.in").strip().lower()
    sa_name = app.config.get("SUPER_ADMIN_NAME") or "Platform Owner"
    sa_pw = app.config.get("SUPER_ADMIN_PASSWORD") or ""
    existing_sa = con.execute("SELECT id FROM employees WHERE role='super_admin'").fetchone()
    if not existing_sa:
        if not sa_pw and app.config.get("TESTING"):
            sa_pw = os.environ.get("TEST_SUPER_ADMIN_PASSWORD") or "OwnerPass@123"
        elif not sa_pw:
            sa_pw = secrets.token_urlsafe(16)
        con.execute(
            "INSERT INTO employees (company_id, emp_code, name, email, department, designation, role, password_hash, must_change_pw, active, joined_on) "
            "VALUES (NULL, ?, ?, ?, 'Platform', 'Application Owner', 'super_admin', ?, 0, 1, date('now'))",
            (sa_code, sa_name, sa_email, generate_password_hash(sa_pw)),
        )


def seed_company_defaults(con, company_id: int, address: str = ""):
    """Seed isolated default offices, shifts, categories, leave types, and settings for a newly registered company."""
    cats = [
        ("Staff", "STAFF", 10.0, 0.0, 2.0, "14:00", "16:00", "20:00"),
        ("Employees", "EMPLOYEES", 12.0, 0.0, 2.0, "14:00", "16:00", "20:00"),
        ("Contract Employees", "CONTRACT", 10.0, 2.0, 2.0, "14:00", "16:00", "20:00"),
        ("Accounts & Finance", "ACCOUNTS_FINANCE", 10.0, 0.0, 2.0, "14:00", "16:00", "18:00"),
        ("Admin", "ADMIN", 0.0, 0.0, 0.0, "00:00", "00:00", "00:00"),
    ]
    for name, code, wh, oh, hh, ht, cft, ft in cats:
        con.execute(
            "INSERT OR IGNORE INTO employee_categories (company_id, name, code, work_hours, overtime_hours, half_day_min_hours, half_day_time, early_full_day_cutoff, full_day_time) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (company_id, name, code, wh, oh, hh, ht, cft, ft),
        )

    for oname, dept in (
        ("Main Office - Staff", "Staff"),
        ("Operations / Production", "Production"),
        ("Contract Yard", "Contract Operations"),
        ("Accounts & Finance", "Accounts & Finance"),
    ):
        con.execute(
            "INSERT INTO offices (company_id, name, department, lat, lng, radius_m, active) VALUES (?,?,?, 12.9716, 77.5946, 30, 1)",
            (company_id, oname, dept),
        )

    for sname, st, et, gm in (
        ("General Shift", "09:00", "18:00", 15),
        ("Shift 1 (Morning Shift)", "08:00", "20:00", 10),
        ("Shift 2 (Evening Shift)", "20:00", "08:00", 10),
    ):
        con.execute(
            "INSERT INTO shifts (company_id, name, start_time, end_time, grace_min, full_hours, half_hours, ot_min_hours, active) "
            "VALUES (?,?,?,?,?, 8.0, 4.0, 1.0, 1)",
            (company_id, sname, st, et, gm),
        )

    for lcode, lname, quota in (
        ("CL", "Casual Leave", 12),
        ("SL", "Sick Leave", 12),
        ("PL", "Privilege Leave", 15),
    ):
        con.execute(
            "INSERT OR IGNORE INTO leave_types (company_id, code, name, annual_quota) VALUES (?,?,?,?)",
            (company_id, f"{lcode}_{company_id}" if company_id != 1 else lcode, lname, quota),
        )

    c_settings = {
        "require_face_match": "1",
        "face_match_threshold": "0.58",
        "ai_buddy_punch_block_threshold": "0.60",
        "ai_auto_block_enabled": "1",
        "max_gps_accuracy_m": "100",
        "geofence_tolerance_m": "0",
    }
    for k, v in c_settings.items():
        con.execute(
            "INSERT OR IGNORE INTO company_settings (company_id, key, value) VALUES (?,?,?)",
            (company_id, k, v),
        )
