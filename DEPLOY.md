# Smart Attendance SaaS — Production Deployment Guide

## 1. Environment Configuration
1. Copy `.env.example` to `.env` and fill in strong secrets:
   - `SECRET_KEY`: `python -c "import secrets; print(secrets.token_hex(32))"`
   - `DATABASE_URL`: PostgreSQL connection string (`postgresql://user:pass@host:5432/smart_attendance`)
   - `SUPER_ADMIN_CODE`, `SUPER_ADMIN_EMAIL`, `SUPER_ADMIN_PASSWORD`: Application Owner credentials
   - `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`: Razorpay India keys
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## 2. Database & Migrations
The application automatically initializes and migrates the schema on startup via `init_db(app)` for both PostgreSQL and SQLite.

## 3. Running in Production (WSGI + HTTPS)
Run behind Caddy/Nginx with TLS (`HTTPS` is required for Camera, GPS, and WebAuthn):
```bash
gunicorn -c gunicorn.conf.py wsgi:app
```
Health check endpoint: `GET /healthz` -> `{"status": "ok"}`.

## 4. Razorpay Webhook Setup
In the Razorpay Dashboard -> Webhooks:
- URL: `https://your-domain.com/webhooks/razorpay`
- Secret: match `RAZORPAY_WEBHOOK_SECRET`
- Events: `payment.captured`, `order.paid`, `payment.failed`

## 5. Scheduled Subscription Expiry & Reminder Job
Run daily via cron or systemd timer:
```bash
0 8 * * * /path/to/python /path/to/scripts/run_reminders.py
```

## 6. Automated Database Backups
- PostgreSQL: `pg_dump "$DATABASE_URL" | gzip > backup_$(date +%F).sql.gz`
- SQLite: `./backup.sh`

## 7. PWA Installation (Android / iOS / Desktop)
- **Android (Chrome)**: Open site -> Tap menu -> **Install App / Add to Home Screen**.
- **iPhone (Safari)**: Open site -> Tap **Share** -> **Add to Home Screen**.
- **Desktop (Chrome / Edge)**: Click the **Install** icon in the address bar.
