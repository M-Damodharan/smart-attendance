"""Scalable Multi-Language (i18n) Engine for SBG Smart Attendance.

Supports Indian and international languages via JSON translation files in
`app/translations/<lang>.json`. Adding a new language only requires adding
its metadata to SUPPORTED_LANGUAGES and dropping `<lang>.json` in `app/translations/`.
"""
import json
import os
from functools import lru_cache
from typing import Dict, Optional

from flask import g, has_request_context, request, session

TRANSLATIONS_DIR = os.path.join(os.path.dirname(__file__), "translations")

SUPPORTED_LANGUAGES = [
    {"code": "en", "name": "English", "native_name": "English", "flag": "🇬🇧"},
    {"code": "ta", "name": "Tamil", "native_name": "தமிழ்", "flag": "🇮🇳"},
    {"code": "hi", "name": "Hindi", "native_name": "हिन्दी", "flag": "🇮🇳"},
    {"code": "te", "name": "Telugu", "native_name": "తెలుగు", "flag": "🇮🇳"},
    {"code": "kn", "name": "Kannada", "native_name": "ಕನ್ನಡ", "flag": "🇮🇳"},
    {"code": "ml", "name": "Malayalam", "native_name": "മലയാളം", "flag": "🇮🇳"},
    {"code": "mr", "name": "Marathi", "native_name": "मराठी", "flag": "🇮🇳"},
    {"code": "bn", "name": "Bengali", "native_name": "বাংলা", "flag": "🇮🇳"},
    {"code": "es", "name": "Spanish", "native_name": "Español", "flag": "🇪🇸"},
    {"code": "fr", "name": "French", "native_name": "Français", "flag": "🇫🇷"},
]

SUPPORTED_LANG_CODES = {item["code"] for item in SUPPORTED_LANGUAGES}
SUPPORTED_LANG_MAP = {item["code"]: item for item in SUPPORTED_LANGUAGES}


def normalize_lang(tag: Optional[str]) -> Optional[str]:
    """Normalize a BCP-47 language tag (e.g. 'ta-IN', 'hi_IN') to a supported code."""
    if not tag or not isinstance(tag, str):
        return None
    cleaned = tag.strip().lower().replace("_", "-")
    if not cleaned:
        return None
    if cleaned in SUPPORTED_LANG_CODES:
        return cleaned
    primary = cleaned.split("-")[0]
    if primary in SUPPORTED_LANG_CODES:
        return primary
    return None


def detect_device_language(explicit_tag: Optional[str] = None, accept_header: Optional[str] = None) -> str:
    """Detect the best supported language from device tag or HTTP Accept-Language."""
    norm = normalize_lang(explicit_tag)
    if norm:
        return norm

    header = accept_header
    if header is None and has_request_context():
        header = request.headers.get("Accept-Language", "")

    if header:
        candidates = []
        for part in header.split(","):
            seg = part.strip()
            if not seg:
                continue
            pieces = seg.split(";")
            lang_part = pieces[0].strip()
            q = 1.0
            for p in pieces[1:]:
                p = p.strip()
                if p.startswith("q="):
                    try:
                        q = float(p[2:])
                    except ValueError:
                        q = 0.0
            candidates.append((q, lang_part))
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, lang_part in candidates:
            norm = normalize_lang(lang_part)
            if norm:
                return norm

    return "en"


@lru_cache(maxsize=32)
def _load_raw_json(lang_code: str) -> Dict[str, str]:
    path = os.path.join(TRANSLATIONS_DIR, f"{lang_code}.json")
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if k != "phrases"}


@lru_cache(maxsize=32)
def get_phrases(lang_code: Optional[str] = None) -> Dict[str, str]:
    """Return UI phrase-translation map for client-side full-page localization."""
    code = normalize_lang(lang_code) or "en"
    if code == "en":
        return {}
    path = os.path.join(TRANSLATIONS_DIR, f"{code}.json")
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    phrases = data.get("phrases") if isinstance(data, dict) else None
    if not isinstance(phrases, dict):
        return {}
    return {str(k): str(v) for k, v in phrases.items()}


def get_translations(lang_code: Optional[str] = None) -> Dict[str, str]:
    """Return merged translation dictionary (selected language over English fallback)."""
    base = dict(_load_raw_json("en"))
    code = normalize_lang(lang_code) or "en"
    if code != "en":
        base.update(_load_raw_json(code))
    return base


def get_current_lang() -> str:
    """Resolve the active language for the current request/user."""
    if not has_request_context():
        return "en"
    cached = getattr(g, "current_lang", None)
    if cached and cached in SUPPORTED_LANG_CODES:
        return cached

    # 1. Explicit query param override for pre-login or testing (?lang=ta)
    q_lang = normalize_lang(request.args.get("lang"))
    if q_lang:
        g.current_lang = q_lang
        return q_lang

    # 2. Session language (set on login or language switch)
    s_lang = normalize_lang(session.get("lang"))
    if s_lang:
        g.current_lang = s_lang
        return s_lang

    # 3. Authenticated user preference from DB
    user = getattr(g, "user", None)
    if user and isinstance(user, dict):
        u_lang = normalize_lang(user.get("language"))
        if u_lang:
            session["lang"] = u_lang
            g.current_lang = u_lang
            return u_lang

    # 4. Device / browser Accept-Language fallback
    detected = detect_device_language()
    g.current_lang = detected
    return detected


def t(key: str, lang: Optional[str] = None, **kwargs) -> str:
    """Translate a key into the active (or specified) language with English fallback."""
    code = normalize_lang(lang) or get_current_lang()
    bundle = get_translations(code)
    text = bundle.get(key) or _load_raw_json("en").get(key) or key
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def clear_translation_cache():
    """Clear cached translation files (useful in tests or hot-reloads)."""
    _load_raw_json.cache_clear()
    get_phrases.cache_clear()
