import os
from datetime import datetime

from flask import Flask, g, render_template, request, session

from config import Config


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400
    if test_config:
        app.config.update(test_config)
    if not app.config.get("SECRET_KEY") or app.config["SECRET_KEY"] in ("", "change-this-secret-in-production"):
        import secrets
        app.config["SECRET_KEY"] = secrets.token_hex(32)
    # Always apply ProxyFix to accurately handle reverse proxy / tunnel headers
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)

    # Dynamic session interface: automatically applies Secure flag on HTTPS (Cloudflare tunnel / mobile)
    from flask.sessions import SecureCookieSessionInterface
    class DynamicSessionInterface(SecureCookieSessionInterface):
        def get_cookie_secure(self, app):
            from flask import request
            try:
                return request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"
            except Exception:
                return False
    app.session_interface = DynamicSessionInterface()
    _setup_logging(app)

    from . import ai_assistant, api, auth, db, employee, hr, safety, security_shield, permissions
    from .i18n import SUPPORTED_LANGUAGES, SUPPORTED_LANG_MAP, get_current_lang, get_phrases, get_translations, t
    from .services import STATUS_LABELS, today

    db.init_db(app)
    app.teardown_appcontext(db.close_db)
    app.before_request(auth.load_user)
    app.before_request(auth.check_csrf)
    app.before_request(security_shield.waf_request_interceptor)

    for m in (auth, employee, hr, api, ai_assistant, safety):
        app.register_blueprint(m.bp)

    @app.context_processor
    def inject():
        lang_code = get_current_lang()
        return {
            "csrf_token": auth.csrf_token,
            "STATUS_LABELS": STATUS_LABELS,
            "today": today(),
            "has_permission": permissions.has_permission,
            "is_admin_user": permissions.is_admin_user,
            "MODULE_GROUPS": permissions.MODULE_GROUPS,
            "t": t,
            "current_lang": lang_code,
            "SUPPORTED_LANGUAGES": SUPPORTED_LANGUAGES,
            "SUPPORTED_LANG_MAP": SUPPORTED_LANG_MAP,
        }

    @app.template_filter("hm")
    def hm(v):  # "2026-10-14 14:21:00" -> "02:21 PM"
        if not v:
            return "—"
        try:
            if isinstance(v, str) and len(v) >= 16:
                dt = datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S") if len(v) >= 19 else datetime.strptime(v[:16], "%Y-%m-%d %H:%M")
                return dt.strftime("%I:%M %p")
            if isinstance(v, str) and ":" in v:
                parts = v.strip().split(":")
                h, m = int(parts[0]), int(parts[1])
                sfx = "PM" if h >= 12 else "AM"
                h12 = h % 12 or 12
                return f"{h12:02d}:{m:02d} {sfx}"
            return v
        except Exception:
            return v[11:16] if len(v) >= 16 else v

    @app.template_filter("hm24")
    def hm24(v):  # "2026-10-14 14:21:00" -> "14:21"
        return v[11:16] if (v and len(v) >= 16) else (v or "—")

    @app.template_filter("dmy")
    def dmy(v):
        try:
            d = v if hasattr(v, "strftime") else datetime.strptime(v[:10], "%Y-%m-%d")
            return d.strftime("%d %b %Y")
        except Exception:
            return v or ""

    @app.template_filter("hrs")
    def hrs(v):
        if v is None or v == "":
            return "—"
        try:
            from .services import format_duration
            return format_duration(float(v))
        except Exception:
            return "—"

    @app.context_processor
    def inject_asset_version():
        import os
        try:
            css_path = os.path.join(app.static_folder, "css", "style.css")
            mtime = int(os.path.getmtime(css_path))
            return dict(asset_v=f"20261215_{mtime}", web_version="3.0.0", app_version="3.1.0")
        except Exception:
            return dict(asset_v="20261215_300", web_version="3.0.0", app_version="3.1.0")

    @app.route("/sw.js")
    def service_worker():
        from flask import send_from_directory, make_response
        resp = make_response(send_from_directory(app.static_folder + "/js", "sw.js", mimetype="application/javascript"))
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route("/download/apk")
    @app.route("/download/SBG.apk")
    def download_apk():
        import os
        from flask import redirect, send_from_directory
        dl_dir = os.path.join(app.static_folder, "downloads")
        apk_path = os.path.join(dl_dir, "SBG.apk")
        if os.path.exists(apk_path):
            return send_from_directory(dl_dir, "SBG.apk", as_attachment=True, download_name="SBG.apk", mimetype="application/vnd.android.package-archive")
        return redirect("https://github.com/M-Damodharan/smart-attendance/raw/main/app/static/downloads/SBG.apk")

    import gzip

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-XSS-Protection"] = "1; mode=block"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Permissions-Policy"] = "camera=(self), geolocation=(self)"
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        resp.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: blob: https://i.ytimg.com; "
            "media-src 'self' blob: data:; "
            "frame-src 'self' https://www.youtube.com https://www.youtube-nocookie.com; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self';"
        )
        if request.path.startswith("/api/i18n-bundle/") and "v" in request.args:
            resp.headers["Cache-Control"] = "public, max-age=86400"
        elif request.path.startswith("/api/") or request.path.startswith("/hr/"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            resp.headers["Pragma"] = "no-cache"
        elif (request.path.startswith("/static/js/") or request.path.startswith("/static/css/")) and "v" in request.args:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif (request.path.startswith("/static/js/") or request.path.startswith("/static/css/")) and "v" not in request.args:
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif request.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"

        # Multi-user concurrency optimization: Gzip compression for HTML, JSON, JS, CSS, and SVG
        accept_encoding = request.headers.get("Accept-Encoding", "")
        if (
            "gzip" in accept_encoding.lower()
            and 200 <= resp.status_code < 300
            and "Content-Encoding" not in resp.headers
            and not getattr(resp, "direct_passthrough", False)
        ):
            ctype = resp.headers.get("Content-Type", "").lower()
            if any(t in ctype for t in ("text/", "application/json", "application/javascript", "image/svg+xml")):
                try:
                    data = resp.get_data()
                    if len(data) >= 500:
                        compressed = gzip.compress(data, compresslevel=6)
                        resp.set_data(compressed)
                        resp.headers["Content-Encoding"] = "gzip"
                        resp.headers["Content-Length"] = len(compressed)
                        resp.headers["Vary"] = "Accept-Encoding"
                except Exception:
                    pass

        return resp

    @app.route("/healthz")
    def healthz():
        db.get_db().execute("SELECT 1")
        return {"status": "ok"}

    @app.errorhandler(500)
    def server_error(e):
        app.logger.exception("Unhandled error")
        return render_template("error.html", e=type("E", (), {"code": 500, "description": "Something went wrong. Please try again."})()), 500

    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(413)
    @app.errorhandler(400)
    def err(e):
        code = getattr(e, "code", 400)
        desc = getattr(e, "description", str(e))
        if request.path.startswith("/api/") or request.is_json:
            from flask import jsonify
            return jsonify(ok=False, error=desc, code=code), code
        return render_template("error.html", e=e), code

    if not app.config.get("TESTING") and not os.environ.get("VERCEL") and (os.environ.get("APP_ENV") == "production" or os.environ.get("RENDER")):
        _start_keep_alive(app)

    return app


def _start_keep_alive(app):
    """Periodically pings cloud health endpoint when running on a stateful container."""
    import os
    import threading
    import time
    import urllib.request

    if os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"):
        return

    vercel_url = f"https://{os.environ['VERCEL_URL']}" if os.environ.get("VERCEL_URL") else "https://smart-attendance-one-omega.vercel.app"
    ext_url = os.environ.get("RENDER_EXTERNAL_URL") or vercel_url
    target = f"{ext_url.rstrip('/')}/healthz"

    def _loop():
        time.sleep(15)
        while True:
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "SBG-Warmup/1.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    if r.getcode() == 200:
                        app.logger.info("Render keepalive ping successful: 200 OK")
                # Ping every 4 minutes (240s) so Render 15-minute inactivity timer never triggers
                time.sleep(240)
            except Exception as e:
                app.logger.debug("Render keepalive ping notice: %s", e)
                time.sleep(30)

    t = threading.Thread(target=_loop, daemon=True, name="sbg-render-warmup")
    t.start()


def _setup_logging(app):
    import logging
    from logging.handlers import RotatingFileHandler
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    h = logging.StreamHandler()
    h.setFormatter(fmt)
    app.logger.addHandler(h)
    try:
        fh = RotatingFileHandler(app.config["LOG_FILE"], maxBytes=2_000_000, backupCount=5)
        fh.setFormatter(fmt)
        app.logger.addHandler(fh)
    except OSError:
        pass
    app.logger.setLevel(logging.INFO)
