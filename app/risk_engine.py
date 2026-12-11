"""SBG AI Attendance Risk Engine & GPS/Location Fraud Detection.

Evaluates each attendance attempt using:
1. Face recognition & liveness confidence
2. Hardware device authentication & credential binding
3. GPS validity, mock-location heuristics, and impossible-travel detection
4. Time-series statistical anomaly detection (Z-score on historical punch times)
5. Recent security failure velocity from audit_log

Outputs explainable risk scores (0-100) classified as NORMAL, SUSPICIOUS, or HIGH_RISK.
Mandatory security checks (identity, liveness, device, geofence) are NEVER overridden by AI scores.
"""
import json
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional


def ensure_security_events_table(db) -> None:
    """Creates ai_security_events table if it does not exist."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS ai_security_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            emp_id INTEGER REFERENCES employees(id),
            event_date TEXT NOT NULL,
            event_time TEXT NOT NULL,
            punch_kind TEXT,
            auth_method TEXT,
            face_similarity REAL DEFAULT 0.0,
            gps_distance_m REAL DEFAULT 0.0,
            gps_accuracy_m REAL DEFAULT 0.0,
            risk_score REAL NOT NULL DEFAULT 0.0,
            risk_level TEXT NOT NULL DEFAULT 'NORMAL',
            outcome TEXT NOT NULL DEFAULT 'ALLOWED',
            reasons_json TEXT,
            created_at TEXT DEFAULT (datetime('now', '+5 hours', '+30 minutes'))
        )
    """)


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def evaluate_location_fraud(
    db,
    emp_id: int,
    lat: Optional[float],
    lng: Optional[float],
    accuracy: Optional[float],
    now_dt: datetime,
    is_mock_flag: bool = False,
) -> Dict[str, Any]:
    """Detects GPS anomalies: mock location indicators, zero/extreme accuracy, and impossible travel."""
    anomalies: List[str] = []
    score_add = 0.0

    if lat is None or lng is None:
        return {"anomalies": ["Missing GPS coordinates"], "score_add": 40.0, "impossible_travel": False}

    if abs(lat) < 1e-6 and abs(lng) < 1e-6:
        anomalies.append("Null-island (0,0) GPS coordinates detected")
        score_add += 50.0

    if is_mock_flag:
        anomalies.append("Mock location provider indicator active")
        score_add += 45.0

    if accuracy is not None:
        try:
            acc_f = float(accuracy)
            if acc_f <= 0.0:
                anomalies.append("Suspicious zero-meter synthetic GPS accuracy")
                score_add += 20.0
            elif acc_f > 80.0:
                anomalies.append(f"Low GPS signal accuracy (±{acc_f:.0f}m)")
                score_add += 15.0
        except (TypeError, ValueError):
            pass

    impossible_travel = False
    # Check impossible travel against last punch today
    today_s = now_dt.strftime("%Y-%m-%d")
    last_att = db.execute(
        "SELECT check_in, in_lat, in_lng, check_out, out_lat, out_lng "
        "FROM attendance WHERE emp_id=? AND date=? ORDER BY id DESC LIMIT 1",
        (emp_id, today_s),
    ).fetchone()

    if last_att:
        prev_ts = last_att["check_out"] or last_att["check_in"]
        prev_lat = last_att["out_lat"] if last_att["check_out"] else last_att["in_lat"]
        prev_lng = last_att["out_lng"] if last_att["check_out"] else last_att["in_lng"]
        if prev_ts and prev_lat is not None and prev_lng is not None:
            try:
                prev_dt = datetime.strptime(str(prev_ts)[:19], "%Y-%m-%d %H:%M:%S")
                elapsed_h = max(1e-4, abs((now_dt - prev_dt).total_seconds()) / 3600.0)
                dist_m = _haversine_m(float(prev_lat), float(prev_lng), float(lat), float(lng))
                speed_kmh = (dist_m / 1000.0) / elapsed_h
                if dist_m > 500.0 and speed_kmh > 120.0:
                    impossible_travel = True
                    anomalies.append(
                        f"Impossible travel detected: {dist_m/1000.0:.1f} km in {elapsed_h*60.0:.1f} min ({speed_kmh:.0f} km/h)"
                    )
                    score_add += 45.0
            except Exception:
                pass

    return {
        "anomalies": anomalies,
        "score_add": score_add,
        "impossible_travel": impossible_travel,
    }


def evaluate_timing_anomaly(db, emp_id: int, kind: str, now_dt: datetime) -> Dict[str, Any]:
    """Statistical Z-score anomaly detection on employee's historical punch-in/out times."""
    col = "check_in" if kind == "in" else "check_out"
    rows = db.execute(
        f"SELECT {col} FROM attendance WHERE emp_id=? AND {col} IS NOT NULL ORDER BY id DESC LIMIT 30",
        (emp_id,),
    ).fetchall()
    if len(rows) < 5:
        return {"anomaly": False, "z_score": 0.0, "reason": None}

    mins: List[float] = []
    for r in rows:
        try:
            dt = datetime.strptime(str(r[col])[:19], "%Y-%m-%d %H:%M:%S")
            mins.append(dt.hour * 60.0 + dt.minute)
        except Exception:
            continue

    if len(mins) < 5:
        return {"anomaly": False, "z_score": 0.0, "reason": None}

    mean_m = sum(mins) / len(mins)
    var_m = sum((m - mean_m) ** 2 for m in mins) / len(mins)
    std_m = max(15.0, math.sqrt(var_m))  # floor at 15 min to avoid tiny-variance false alarms
    cur_m = now_dt.hour * 60.0 + now_dt.minute
    z = abs(cur_m - mean_m) / std_m
    if z >= 3.0:
        return {
            "anomaly": True,
            "z_score": round(z, 2),
            "reason": f"Unusual punch-{kind} time (Z={z:.1f} vs historical pattern)",
        }
    return {"anomaly": False, "z_score": round(z, 2), "reason": None}


def evaluate_attendance_risk(
    db,
    emp_id: int,
    kind: str,
    now_dt: datetime,
    face_sim: float = 1.0,
    auth_method: str = "android_biometric",
    geo: Optional[Dict[str, Any]] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    accuracy: Optional[float] = None,
    is_mock_gps: bool = False,
) -> Dict[str, Any]:
    """Computes explainable AI attendance risk score (0-100) and classification."""
    score = 0.0
    reasons: List[str] = []

    # 1. Face confidence contribution
    if face_sim < 0.72:
        delta = (0.75 - max(0.0, face_sim)) * 40.0
        score += min(20.0, max(0.0, delta))
        reasons.append(f"Borderline face similarity ({face_sim*100:.1f}%)")

    # 2. Device authentication method
    if auth_method not in ("android_biometric", "webauthn_face_id"):
        score += 25.0
        reasons.append("Non-hardware biometric authentication path")

    # 3. GPS & Location fraud
    loc_res = evaluate_location_fraud(db, emp_id, lat, lng, accuracy, now_dt, is_mock_flag=is_mock_gps)
    score += loc_res["score_add"]
    reasons.extend(loc_res["anomalies"])

    if geo and not geo.get("inside", True) and not geo.get("od", False):
        score += 35.0
        reasons.append(f"Outside geofence ({geo.get('distance', 0)}m)")

    # 4. Historical timing Z-score
    t_res = evaluate_timing_anomaly(db, emp_id, kind, now_dt)
    if t_res["anomaly"] and t_res["reason"]:
        score += 18.0
        reasons.append(t_res["reason"])

    # 5. Recent security failure velocity (last 7 days)
    since_dt = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    fail_row = db.execute(
        "SELECT COUNT(*) AS cnt FROM audit_log WHERE actor_id=? AND ts>=? "
        "AND action IN ('FACE_VERIFICATION_FAILED','AI_BUDDY_PUNCH_BLOCKED','GEOFENCE_BLOCK','BLACK_CAMERA_REJECTED','MULTIPLE_FACES_REJECTED')",
        (emp_id, since_dt),
    ).fetchone()
    fail_cnt = int(fail_row["cnt"]) if fail_row else 0
    if fail_cnt >= 3:
        score += min(25.0, fail_cnt * 5.0)
        reasons.append(f"{fail_cnt} recent security/biometric failures in 7 days")

    score = round(min(100.0, max(0.0, score)), 1)
    if score >= 65.0:
        level = "HIGH_RISK"
    elif score >= 30.0:
        level = "SUSPICIOUS"
    else:
        level = "NORMAL"

    return {
        "risk_score": score,
        "risk_level": level,
        "reasons": reasons,
        "impossible_travel": loc_res["impossible_travel"],
        "timing_z_score": t_res["z_score"],
    }


def record_security_event(
    db,
    emp_id: Optional[int],
    now_dt: datetime,
    punch_kind: str,
    auth_method: str,
    face_sim: float,
    gps_dist: float,
    gps_acc: float,
    risk_result: Dict[str, Any],
    outcome: str = "ALLOWED",
) -> None:
    """Persists an AI security telemetry event for the HR AI Security Monitoring Dashboard."""
    try:
        ensure_security_events_table(db)
        db.execute(
            "INSERT INTO ai_security_events "
            "(emp_id, event_date, event_time, punch_kind, auth_method, face_similarity, "
            "gps_distance_m, gps_accuracy_m, risk_score, risk_level, outcome, reasons_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                emp_id,
                now_dt.strftime("%Y-%m-%d"),
                now_dt.strftime("%H:%M:%S"),
                punch_kind,
                auth_method,
                round(float(face_sim or 0.0), 4),
                round(float(gps_dist or 0.0), 2),
                round(float(gps_acc or 0.0), 2),
                float(risk_result.get("risk_score", 0.0)),
                str(risk_result.get("risk_level", "NORMAL")),
                outcome,
                json.dumps(risk_result.get("reasons") or []),
            ),
        )
    except Exception:
        pass
