"""Cryptographic & Security Utilities for SBG Smart Attendance.

Provides:
- Authenticated symmetric encryption (Fernet AES-128-CBC + HMAC-SHA256) for
  sensitive fields at rest (bank account numbers, IFSC, biometric templates,
  and cloud backup payloads), with transparent legacy plaintext compatibility.
- Strong password policy validation.
- RFC 6238 TOTP Multi-Factor Authentication (MFA) for HR / Administrators.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import time
from typing import Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, has_app_context

ENC_PREFIX = "ENC:v1:"


def _get_fernet() -> Fernet:
    """Derives a deterministic 32-byte URL-safe Fernet key from config."""
    raw_key = os.environ.get("FIELD_ENCRYPTION_KEY") or ""
    if not raw_key and has_app_context():
        raw_key = current_app.config.get("FIELD_ENCRYPTION_KEY") or current_app.config.get("SECRET_KEY") or ""
    if not raw_key:
        raw_key = os.environ.get("SECRET_KEY") or "dev-only-ephemeral-key"
    digest = hashlib.sha256(f"sbg-field-enc-v1:{raw_key}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_value(plaintext: Optional[str]) -> Optional[str]:
    """Encrypts a string with Fernet, returning an 'ENC:v1:...' token."""
    if plaintext is None:
        return None
    s = str(plaintext)
    if s == "" or s.startswith(ENC_PREFIX):
        return s
    token = _get_fernet().encrypt(s.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def decrypt_value(value: Optional[str]) -> Optional[str]:
    """Decrypts an 'ENC:v1:...' value; returns legacy plaintext unchanged."""
    if value is None:
        return None
    s = str(value)
    if not s.startswith(ENC_PREFIX):
        return s
    try:
        raw = _get_fernet().decrypt(s[len(ENC_PREFIX):].encode("ascii"))
        return raw.decode("utf-8")
    except (InvalidToken, Exception):
        return ""


def mask_account_no(value: Optional[str]) -> str:
    """Decrypts (if needed) and masks a bank account number to last 4 digits."""
    plain = decrypt_value(value) or ""
    plain = plain.strip()
    if len(plain) <= 4:
        return plain
    return ("*" * (len(plain) - 4)) + plain[-4:]


def encrypt_bytes(data: bytes) -> bytes:
    """Encrypts raw bytes (e.g. cloud backup archives) with Fernet."""
    return b"SBGENC1:" + _get_fernet().encrypt(data)


def decrypt_bytes(data: bytes) -> bytes:
    """Decrypts 'SBGENC1:' payloads; returns legacy unencrypted bytes unchanged."""
    if not data.startswith(b"SBGENC1:"):
        return data
    return _get_fernet().decrypt(data[len(b"SBGENC1:"):])


def validate_password_strength(pw: str) -> Tuple[bool, str]:
    """Enforces strong password policy: >=8 chars, upper, lower, digit, symbol."""
    if not pw or len(pw) < 8:
        return False, "Password must be at least 8 characters long."
    if len(pw) > 128:
        return False, "Password must not exceed 128 characters."
    if not re.search(r"[A-Z]", pw):
        return False, "Password must include at least one uppercase letter (A-Z)."
    if not re.search(r"[a-z]", pw):
        return False, "Password must include at least one lowercase letter (a-z)."
    if not re.search(r"\d", pw):
        return False, "Password must include at least one digit (0-9)."
    if not re.search(r"[^A-Za-z0-9]", pw):
        return False, "Password must include at least one special character (e.g. @, #, !, $)."
    common = {"password123", "admin@123", "welcome@123", "damo12345", "123456789", "qwerty123"}
    if pw.lower() in common:
        return False, "This password is too common. Please choose a unique password."
    return True, "OK"


# ------------------------------------------------------------------ RFC 6238 TOTP MFA
def generate_totp_secret() -> str:
    """Generates a 160-bit Base32 TOTP secret."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_at(secret_b32: str, counter: int, digits: int = 6) -> str:
    padded = secret_b32.upper() + "=" * ((8 - len(secret_b32) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", counter)
    h = hmac.new(key, msg, hashlib.sha1).digest()
    offset = h[-1] & 0x0F
    code_int = (struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f"{code_int:0{digits}d}"


def verify_totp_code(secret_b32: str, code: str, window: int = 1) -> bool:
    """Verifies a 6-digit TOTP code within +/- window 30s steps."""
    if not secret_b32 or not code:
        return False
    clean = re.sub(r"\s+", "", str(code))
    if not re.fullmatch(r"\d{6}", clean):
        return False
    step = int(time.time() // 30)
    for delta in range(-window, window + 1):
        expected = _totp_at(secret_b32, step + delta)
        if hmac.compare_digest(expected, clean):
            return True
    return False


def get_totp_uri(secret_b32: str, account_name: str, issuer: str = "SBG Smart Attendance") -> str:
    from urllib.parse import quote
    return f"otpauth://totp/{quote(issuer)}:{quote(account_name)}?secret={secret_b32}&issuer={quote(issuer)}"
