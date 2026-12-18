import os
import secrets

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def _load_env_file():
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception:
            pass


_load_env_file()

IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
IS_CLOUD = bool(os.environ.get("RENDER") or IS_VERCEL)
ENV = os.environ.get("APP_ENV", "production" if IS_CLOUD else "development")
PRODUCTION = (ENV == "production") or IS_CLOUD


def _resolve_secret_key():
    key = os.environ.get("SECRET_KEY")
    if key and key not in ("", "change-this-secret-in-production"):
        return key
    if PRODUCTION and os.environ.get("TESTING") != "1":
        raise RuntimeError(
            "CRITICAL PRODUCTION CONFIG ERROR: SECRET_KEY environment variable must be set in production."
        )
    key_file = os.path.join(BASE_DIR, "instance", ".secret_key")
    try:
        if os.path.exists(key_file):
            with open(key_file, "r") as f:
                k = f.read().strip()
                if k:
                    return k
        os.makedirs(os.path.dirname(key_file), exist_ok=True)
        new_key = secrets.token_hex(32)
        with open(key_file, "w") as f:
            f.write(new_key)
        return new_key
    except Exception:
        return secrets.token_hex(32)


def _resolve_turso_token():
    tok = os.environ.get("TURSO_AUTH_TOKEN")
    if tok and tok.strip():
        return tok.strip()
    token_file = os.path.join(BASE_DIR, "instance", ".turso_token")
    if os.path.exists(token_file):
        try:
            with open(token_file, "r", encoding="utf-8") as f:
                t = f.read().strip()
                if t:
                    return t
        except Exception:
            pass
    return ""


class Config:
    ENV_NAME = ENV
    PRODUCTION = PRODUCTION
    DEMO_DATA = os.environ.get("DEMO_DATA", "0" if PRODUCTION else "1") == "1"
    PERMANENT_SESSION_LIFETIME = int(os.environ.get("SESSION_MAX_AGE", 30 * 24 * 3600))
    IDLE_SESSION_TIMEOUT = int(os.environ.get("IDLE_SESSION_TIMEOUT", 7 * 24 * 3600))
    SESSION_REFRESH_EACH_REQUEST = True             # automatically slide expiration on every user request
    FIELD_ENCRYPTION_KEY = os.environ.get("FIELD_ENCRYPTION_KEY", "")
    BEHIND_PROXY = os.environ.get("BEHIND_PROXY", "1" if PRODUCTION else "0") == "1"
    _WRITABLE_DIR = "/tmp" if IS_VERCEL else os.path.join(BASE_DIR, "instance")
    LOG_FILE = os.environ.get("LOG_FILE", os.path.join(_WRITABLE_DIR, "app.log"))

    # ---- Security -------------------------------------------------------
    SECRET_KEY = _resolve_secret_key()
    SESSION_COOKIE_NAME = "session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_PATH = "/"
    # Set SESSION_COOKIE_SECURE=1 when served over HTTPS
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "1" if PRODUCTION else "0") == "1"
    MAX_CONTENT_LENGTH = 8 * 1024 * 1024  # 8 MB per request

    # ---- Storage --------------------------------------------------------
    DATABASE = os.environ.get("DATABASE", os.path.join(_WRITABLE_DIR, "attendance.db"))
    SELFIE_DIR = os.environ.get("SELFIE_DIR", os.path.join(_WRITABLE_DIR, "selfies"))

    # Permanent 24/7 Cloud Database (PostgreSQL preferred for SaaS, or Turso LibSQL)
    DATABASE_URL = os.environ.get("DATABASE_URL", "")
    USE_POSTGRES = bool(
        DATABASE_URL and (DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://"))
    ) and not (os.environ.get("TESTING") == "1")

    TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "")
    TURSO_AUTH_TOKEN = _resolve_turso_token()
    if DATABASE_URL and (DATABASE_URL.startswith("libsql://") or "turso.io" in DATABASE_URL):
        TURSO_DATABASE_URL = DATABASE_URL

    # Cloud persistence is active whenever PostgreSQL or Turso cloud credentials are configured
    USE_TURSO = bool(TURSO_DATABASE_URL and TURSO_AUTH_TOKEN) and not USE_POSTGRES and not (os.environ.get("TESTING") == "1")

    # ---- SaaS Owner & Billing (Razorpay India) ----------------------------
    APP_NAME = os.environ.get("APP_NAME", "Smart Attendance")
    SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "support@smartattendance.in")
    GST_RATE = float(os.environ.get("GST_RATE", "18.0"))
    DEFAULT_TRIAL_DAYS = int(os.environ.get("DEFAULT_TRIAL_DAYS", "7"))

    SUPER_ADMIN_CODE = os.environ.get("SUPER_ADMIN_CODE", "OWNER001")
    SUPER_ADMIN_EMAIL = os.environ.get("SUPER_ADMIN_EMAIL", "owner@smartattendance.in")
    SUPER_ADMIN_NAME = os.environ.get("SUPER_ADMIN_NAME", "Platform Owner")
    SUPER_ADMIN_PASSWORD = os.environ.get("SUPER_ADMIN_PASSWORD", "")

    RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
    RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
    RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    REDIS_URL = os.environ.get("REDIS_URL", "")



    # ---- Attendance rules -----------------------------------------------
    WEEKLY_OFF = (6,)            # Monday=0 ... Sunday=6
    MAX_GPS_ACCURACY_M = int(os.environ.get("MAX_GPS_ACCURACY_M", 100))      # realistic smartphone GPS tolerance (5m inside accepted)
    GEOFENCE_TOLERANCE_M = int(os.environ.get("GEOFENCE_TOLERANCE_M", 0))     # 0m tolerance - strictly inside 5m office radius
    CHALLENGE_TTL_S = 180        # liveness challenge validity
    MIN_PUNCH_GAP_MIN = 1        # minimum minutes between check-in and check-out
    MIN_MOTION_SCORE = 1.2       # server-side liveness: min avg frame difference (0-255)
    REQUIRE_LIVENESS_MOTION = True

    # ---- Login throttling -----------------------------------------------
    MAX_LOGIN_ATTEMPTS = 5
    LOGIN_LOCK_SECONDS = 600
