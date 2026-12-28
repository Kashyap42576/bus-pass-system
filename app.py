import os
import re
import csv
import html
import hmac
import uuid
import io
import hashlib
import secrets
import threading
import traceback
import time as time_module
from collections import Counter
from functools import wraps
from urllib.parse import urlencode
from datetime import datetime, time, timezone, timedelta

import requests
from flask import (
    Flask, render_template, request, redirect, url_for,
    send_file, flash, Response, make_response, session, jsonify
)
import gspread
from gspread.utils import rowcol_to_a1
from oauth2client.service_account import ServiceAccountCredentials
from PIL import Image, ImageDraw, ImageFont, ImageOps
import cloudinary
import cloudinary.uploader

# --- OPTIONAL HEIC/HEIF SUPPORT (iPhone photos) ---
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_ENABLED = True
except Exception as _heif_err:
    print(f"WARNING: pillow-heif not loaded ({_heif_err}). Install pillow-heif for .heic support.")
    HEIF_ENABLED = False

# --- OPTIONAL FACE-CENTERED CROP (OpenCV) ---
try:
    import numpy as np
    import cv2
    _CASCADE_PATH = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
    FACE_CASCADE = cv2.CascadeClassifier(_CASCADE_PATH) if os.path.exists(_CASCADE_PATH) else None
except Exception:
    np = None
    cv2 = None
    FACE_CASCADE = None

# --- BASE DIRECTORY & FILE PATHS ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PASS_TEMPLATE_PATH = os.path.join(BASE_DIR, "temporary-bus-pass-final.png")
FONT_PATH = os.path.join(BASE_DIR, "Roboto-Bold.ttf")

_LOCAL_CREDS = os.path.join(BASE_DIR, "credentials.json")
_RENDER_SECRET_CREDS = "/etc/secrets/credentials.json"
CREDENTIALS_PATH = _LOCAL_CREDS if os.path.exists(_LOCAL_CREDS) else _RENDER_SECRET_CREDS

# --- CLOUDINARY CONFIGURATION (Render Environment Variables) ---
cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip(),
    api_key=os.environ.get("CLOUDINARY_API_KEY", "").strip(),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET", "").strip()
)

# --- FLASK & SESSION CONFIGURATION ---
app = Flask(__name__)

_session_secret = (
    os.environ.get("SESSION_SECRET", "").strip()
    or os.environ.get("SECRET_KEY", "").strip()
)
if not _session_secret:
    print("WARNING: SESSION_SECRET is not set. Using a temporary secret key; sessions will reset on restart.")
    _session_secret = secrets.token_hex(32)

app.secret_key = _session_secret

IS_PRODUCTION = bool(
    os.environ.get("RENDER")
    or os.environ.get("FLASK_ENV", "").lower() == "production"
    or os.environ.get("ENV", "").lower() == "production"
)

SESSION_LIFETIME_DAYS = 7

app.config.update(
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,  # 25 MB upload cap
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_LIFETIME_DAYS),
)

# --- ADMIN CREDENTIALS (Render Environment Variables ONLY) ---
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()

# --- LOGIN RATE LIMITING (5 failed attempts per 15 min per IP) ---
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_ATTEMPTS = {}
LOGIN_LOCK = threading.Lock()

# --- BREVO EMAIL & WEBHOOK CONFIGURATION ---
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
BREVO_SENDER_EMAIL = (
    os.environ.get("BREVO_SENDER_EMAIL", "").strip()
    or os.environ.get("SENDER_EMAIL", "").strip()
)
BREVO_WEBHOOK_SECRET = os.environ.get("BREVO_WEBHOOK_SECRET", "").strip()
SENDER_NAME = os.environ.get("SENDER_NAME", "PU Temporary Bus Pass").strip()
REPLY_TO_EMAIL = os.environ.get("REPLY_TO_EMAIL", "parultrans@paruluniversity.ac.in").strip()
PORTAL_URL = os.environ.get("PORTAL_URL", "").strip()

# --- EXACT PASS COORDINATES & SIZES ---
TEXT_X = 176
TEXT_SIZE = 23

FIELD_Y = {
    "Name": 427.5,
    "Enrollment/MIS": 545.8,
    "Contact": 663.9,
    "University Email": 782.1,
    "Institute": 900.3,
    "Department": 1018.5,
    "Date Of Travel": 1136.7,
    "From Destination": 1263.2,
    "To Destination": 1389.7,
}

PHOTO_X = 894.2
PHOTO_Y = 371.4
PHOTO_WIDTH = 279.8
PHOTO_HEIGHT = 348.8

RESAMPLE_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS

# --- IST TIMEZONE (UTC+5:30) ---
IST = timezone(timedelta(hours=5, minutes=30))

# --- DUPLICATE COOLDOWN & IN-FLIGHT UTR LOCK ---
SUBMIT_COOLDOWN_SECONDS = 300
PENDING_UTR_TTL_SECONDS = 180
RECENT_SUBMISSIONS = {}
PENDING_UTRS = {}
SUBMIT_LOCK = threading.Lock()

# --- SHORT-TERM GOOGLE SHEETS CACHE ---
CACHE_TTL_SECONDS = 5
BLOCKED_CACHE_TTL = 30
SHEET_CACHE = {"headers": [], "records": [], "fetched_at": 0.0}
BLOCKED_CACHE = {"enrollments": set(), "phones": set(), "fetched_at": 0.0}
CACHE_LOCK = threading.Lock()

# --- VALIDATION PATTERNS & OPTIONS ---
ENROLLMENT_REGEX = re.compile(r"^(?:\d{13}|26(?:UG|PG)\d{6})$")
UTR_REGEX = re.compile(r"^[A-Z0-9][A-Z0-9\-_]{5,39}$")
DATE_REGEX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

CITY_LIST = ["Nadiad", "Anand", "Bharuch", "Karjan", "Dabhoi", "Halol", "Godhra"]
ALLOWED_CITIES = set(CITY_LIST)
ALLOWED_RESIDENCE_TYPES = {"Hostelite", "Outsider"}

REJECTION_PRESETS = [
    "Blurry or unreadable payment screenshot",
    "UTR / Reference number not found or mismatched",
    "Invalid, expired, or missing Gate Pass PDF",
    "Incorrect route, city, or shift selected",
    "Duplicate payment receipt"
]

# --- SHIFT & ROUTE-BASED TIMINGS (IST) ---
SHIFT_WINDOWS = {
    "Morning Shift": {
        "from_city": {
            "range": (time(4, 30), time(8, 0)),
            "label": "4:30 AM – 8:00 AM"
        },
        "from_pu": {
            "range": (time(13, 0), time(16, 0)),
            "label": "1:00 PM – 4:00 PM"
        }
    },
    "Admin Shift": {
        "from_city": {
            "range": (time(7, 0), time(9, 30)),
            "label": "7:00 AM – 9:30 AM"
        },
        "from_pu": {
            "range": (time(16, 30), time(19, 30)),
            "label": "4:30 PM – 7:30 PM"
        }
    }
}

# --- GOOGLE SHEETS CONFIGURATION ---
SCOPE = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
try:
    CREDS = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_PATH, SCOPE)
    CLIENT = gspread.authorize(CREDS)
    SPREADSHEET = CLIENT.open("Temporary_Bus_Pass_DB")
    SHEET = SPREADSHEET.sheet1
except Exception as e:
    print(f"Google Sheets Connection Error: {e}")
    SPREADSHEET = None
    SHEET = None


# --- SECURITY HEADERS ---
@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


# --- AUTH, SESSION & RATE-LIMIT HELPERS ---
def get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def is_login_rate_limited(ip):
    now_ts = time_module.time()
    cutoff = now_ts - LOGIN_WINDOW_SECONDS
    with LOGIN_LOCK:
        attempts = [ts for ts in LOGIN_ATTEMPTS.get(ip, []) if ts > cutoff]
        if attempts:
            LOGIN_ATTEMPTS[ip] = attempts
        else:
            LOGIN_ATTEMPTS.pop(ip, None)
        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            retry_after = int(LOGIN_WINDOW_SECONDS - (now_ts - attempts[0]))
            return True, max(1, retry_after)
    return False, 0


def record_failed_login(ip):
    now_ts = time_module.time()
    cutoff = now_ts - LOGIN_WINDOW_SECONDS
    with LOGIN_LOCK:
        attempts = [ts for ts in LOGIN_ATTEMPTS.get(ip, []) if ts > cutoff]
        attempts.append(now_ts)
        LOGIN_ATTEMPTS[ip] = attempts


def clear_failed_logins(ip):
    with LOGIN_LOCK:
        LOGIN_ATTEMPTS.pop(ip, None)


def is_safe_admin_next_url(target):
    if not target:
        return False
    if "\\" in target or "\n" in target or "\r" in target:
        return False
    if not target.startswith("/admin") or target.startswith("//"):
        return False
    path_only = target.split("?", 1)[0]
    if path_only in ("/admin/login", "/admin/logout"):
        return False
    return True


def is_admin_logged_in():
    return bool(session.get("admin_authenticated") is True)


def get_or_create_csrf_token(key="admin_csrf"):
    if key not in session:
        session[key] = secrets.token_hex(16)
    return session[key]


def verify_csrf_token(key="admin_csrf"):
    expected = session.get(key, "")
    provided = request.form.get("csrf_token", "")
    return bool(expected and provided and hmac.compare_digest(expected, provided))


def admin_login_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not is_admin_logged_in():
            if request.headers.get("X-Requested-With") == "fetch":
                return {"error": "Unauthorized", "login_url": url_for("admin_login")}, 401
            next_target = request.full_path.rstrip("?") if request.method == "GET" else ""
            if is_safe_admin_next_url(next_target):
                return redirect(url_for("admin_login", next=next_target))
            return redirect(url_for("admin_login"))
        return view_func(*args, **kwargs)
    return wrapper


# --- GENERAL HELPERS ---
def get_ist_now():
    return datetime.now(IST)


def normalize_cell(val):
    if val is None:
        return ""
    s = str(val).strip()
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    return s


def digits_only(val):
    return re.sub(r"\D", "", str(val or ""))


def get_travel_date(record):
    return normalize_cell(
        record.get("Date of Travel") or record.get("From Date") or record.get("To Date") or ""
    )


def get_effective_status(record, today_ist):
    raw_status = normalize_cell(record.get("Status")) or "Pending"
    travel_date = get_travel_date(record)
    if raw_status == "Approved" and travel_date and travel_date < today_ist:
        return "Expired"
    return raw_status


def get_window_slot(shift_name, from_dest):
    shift_cfg = SHIFT_WINDOWS.get(normalize_cell(shift_name))
    if not shift_cfg:
        return None
    from_clean = normalize_cell(from_dest)
    if from_clean == "Parul University":
        return shift_cfg["from_pu"]
    if from_clean in ALLOWED_CITIES:
        return shift_cfg["from_city"]
    return None


def get_window_datetimes(travel_date_str, shift_name, from_dest):
    slot_cfg = get_window_slot(shift_name, from_dest)
    if not slot_cfg or not DATE_REGEX.fullmatch(normalize_cell(travel_date_str)):
        return None, None
    try:
        t_date = datetime.strptime(travel_date_str, "%Y-%m-%d").date()
        start_t, end_t = slot_cfg["range"]
        return datetime.combine(t_date, start_t, tzinfo=IST), datetime.combine(t_date, end_t, tzinfo=IST)
    except Exception:
        return None, None


def is_within_allowed_window(shift_name, from_dest, now_ist):
    slot_cfg = get_window_slot(shift_name, from_dest)
    if not slot_cfg:
        return False, "No valid shift or destination assigned"
    start_t, end_t = slot_cfg["range"]
    current_t = now_ist.time()
    return (start_t <= current_t <= end_t), slot_cfg["label"]


def get_timing_label_for_record(record):
    slot_cfg = get_window_slot(record.get("Shift"), record.get("From Destination"))
    return slot_cfg["label"] if slot_cfg else "As per allotted shift"


def generate_view_token(pass_id, enrollment, today_ist):
    msg = f"{pass_id}|{normalize_cell(enrollment).upper()}|{today_ist}".encode("utf-8")
    key = app.secret_key.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:24]


def csv_safe(val):
    s = normalize_cell(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def check_pdf_magic_bytes(file_storage):
    pos = file_storage.tell()
    header = file_storage.read(4)
    file_storage.seek(pos)
    return header == b"%PDF"


def build_status_magic_link(portal_url, email, enrollment_id):
    base = (portal_url or PORTAL_URL or "").rstrip("/")
    if not base:
        return ""
    params = urlencode({
        "email": normalize_cell(email),
        "enroll": normalize_cell(enrollment_id).upper(),
        "auto": "1",
    })
    return f"{base}/?{params}#status-section"


# --- PERCEPTUAL IMAGE HASH (DUPLICATE SCREENSHOT DETECTOR) ---
def compute_dhash(img_stream, hash_size=8):
    try:
        img_stream.seek(0)
        img = Image.open(img_stream).convert("L").resize((hash_size + 1, hash_size), RESAMPLE_LANCZOS)
        pixels = list(img.getdata())
        diff = []
        for row in range(hash_size):
            for col in range(hash_size):
                left = pixels[row * (hash_size + 1) + col]
                right = pixels[row * (hash_size + 1) + col + 1]
                diff.append("1" if left > right else "0")
        img_stream.seek(0)
        return hex(int("".join(diff), 2))[2:].zfill(16)
    except Exception as e:
        print(f"dhash error: {e}")
        img_stream.seek(0)
        return ""


def is_similar_hash(h1, h2, max_distance=6):
    if not h1 or not h2 or len(h1) != len(h2):
        return False
    try:
        xor_val = int(h1, 16) ^ int(h2, 16)
        return bin(xor_val).count("1") <= max_distance
    except ValueError:
        return False


# --- SHEET CACHE & BLOCKLIST HELPERS ---
def invalidate_sheet_cache():
    with CACHE_LOCK:
        SHEET_CACHE["fetched_at"] = 0.0


def get_sheet_data(force_refresh=False):
    if not SHEET:
        raise RuntimeError("Database connection error.")

    now_ts = time_module.time()
    with CACHE_LOCK:
        if not force_refresh and (now_ts - SHEET_CACHE["fetched_at"] < CACHE_TTL_SECONDS):
            return list(SHEET_CACHE["headers"]), [dict(r) for r in SHEET_CACHE["records"]]

    all_values = SHEET.get_all_values()
    if not all_values:
        headers, records = [], []
    else:
        headers = [str(h).strip() for h in all_values[0]]
        records = []
        for row_num, row in enumerate(all_values[1:], start=2):
            if not any(str(c).strip() for c in row):
                continue
            padded = list(row) + [""] * max(0, len(headers) - len(row))
            rec = {headers[i]: normalize_cell(padded[i]) for i in range(len(headers)) if headers[i]}
            rec["_row_num"] = row_num
            records.append(rec)

    with CACHE_LOCK:
        SHEET_CACHE["headers"] = headers
        SHEET_CACHE["records"] = records
        SHEET_CACHE["fetched_at"] = now_ts

    return list(headers), [dict(r) for r in records]


def get_record_by_id(pass_id):
    headers, records = get_sheet_data()
    pid = str(pass_id).strip()
    for r in records:
        if r.get("ID") == pid:
            return headers, r
    headers, records = get_sheet_data(force_refresh=True)
    for r in records:
        if r.get("ID") == pid:
            return headers, r
    return headers, None


def get_blocked_entries():
    if not SPREADSHEET:
        return set(), set()

    now_ts = time_module.time()
    with CACHE_LOCK:
        if now_ts - BLOCKED_CACHE["fetched_at"] < BLOCKED_CACHE_TTL:
            return set(BLOCKED_CACHE["enrollments"]), set(BLOCKED_CACHE["phones"])

    enrollments = set()
    phones = set()
    try:
        ws = SPREADSHEET.worksheet("Blocked")
        rows = ws.get_all_values()
        if len(rows) > 1:
            hdr = [str(h).strip().lower() for h in rows[0]]
            e_idx = next((i for i, h in enumerate(hdr) if "enroll" in h or "mis" in h), 0)
            p_idx = next((i for i, h in enumerate(hdr) if "contact" in h or "phone" in h or "mobile" in h), 1)
            for row in rows[1:]:
                if e_idx < len(row) and row[e_idx].strip():
                    enrollments.add(normalize_cell(row[e_idx]).upper())
                if p_idx < len(row) and row[p_idx].strip():
                    d = digits_only(row[p_idx])
                    if d:
                        phones.add(d[-10:] if len(d) >= 10 else d)
    except gspread.WorksheetNotFound:
        pass
    except Exception as e:
        print(f"Blocked sheet read warning: {e}")

    with CACHE_LOCK:
        BLOCKED_CACHE["enrollments"] = enrollments
        BLOCKED_CACHE["phones"] = phones
        BLOCKED_CACHE["fetched_at"] = now_ts

    return set(enrollments), set(phones)


# --- COOLDOWN & UTR UNIQUENESS HELPERS ---
def reserve_submission(email, enrollment, utr, existing_records):
    cooldown_keys = []
    if email:
        cooldown_keys.append(f"email:{email.lower()}")
    if enrollment:
        cooldown_keys.append(f"enroll:{enrollment.upper()}")

    now_ts = time_module.time()
    with SUBMIT_LOCK:
        expired_cd = [k for k, ts in RECENT_SUBMISSIONS.items() if now_ts - ts >= SUBMIT_COOLDOWN_SECONDS]
        for k in expired_cd:
            del RECENT_SUBMISSIONS[k]

        expired_utr = [u for u, ts in PENDING_UTRS.items() if now_ts - ts >= PENDING_UTR_TTL_SECONDS]
        for u in expired_utr:
            del PENDING_UTRS[u]

        for k in cooldown_keys:
            if k in RECENT_SUBMISSIONS:
                remaining = int(SUBMIT_COOLDOWN_SECONDS - (now_ts - RECENT_SUBMISSIONS[k]))
                if remaining > 0:
                    mins, secs = divmod(remaining, 60)
                    return False, f"Duplicate request blocked. You can submit again in {mins}m {secs}s."

        if utr in PENDING_UTRS:
            return False, "This UTR / Reference Number is currently being processed. Please wait."

        for r in existing_records:
            existing_utr = normalize_cell(r.get("UTR Number")).upper()
            existing_status = normalize_cell(r.get("Status")).lower()
            if existing_utr and existing_utr == utr and existing_status != "rejected":
                return False, "This Payment UTR / Reference Number has already been used for another application."

        for k in cooldown_keys:
            RECENT_SUBMISSIONS[k] = now_ts
        PENDING_UTRS[utr] = now_ts

    return True, ""


def release_submission_lock(email, enrollment, utr, release_cooldown=True):
    with SUBMIT_LOCK:
        if utr:
            PENDING_UTRS.pop(utr, None)
        if release_cooldown:
            if email:
                RECENT_SUBMISSIONS.pop(f"email:{email.lower()}", None)
            if enrollment:
                RECENT_SUBMISSIONS.pop(f"enroll:{enrollment.upper()}", None)


def _utr_near_match(a, b):
    if a == b or abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 8:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            j += 1
            if diffs > 1:
                return False
    return True


def annotate_flags(records):
    utr_counts = Counter()
    rejected_utrs = set()
    unique_utrs = set()
    hash_entries = []

    for r in records:
        u = normalize_cell(r.get("UTR Number")).upper()
        if u:
            utr_counts[u] += 1
            unique_utrs.add(u)
            if r.get("_raw_status") == "Rejected" or r.get("Status") == "Rejected":
                rejected_utrs.add(u)
        h = normalize_cell(r.get("Receipt Hash")).lower()
        if h:
            hash_entries.append((r.get("ID", ""), h))

    near_matches = set()
    if len(unique_utrs) <= 400:
        u_list = list(unique_utrs)
        for i in range(len(u_list)):
            for j in range(i + 1, len(u_list)):
                if _utr_near_match(u_list[i], u_list[j]):
                    near_matches.add(u_list[i])
                    near_matches.add(u_list[j])

    dup_img_map = {}
    if len(hash_entries) <= 500:
        for i in range(len(hash_entries)):
            id_a, h_a = hash_entries[i]
            for j in range(i + 1, len(hash_entries)):
                id_b, h_b = hash_entries[j]
                if id_a and id_b and id_a != id_b and is_similar_hash(h_a, h_b):
                    dup_img_map.setdefault(id_a, set()).add(id_b)
                    dup_img_map.setdefault(id_b, set()).add(id_a)

    for r in records:
        u = normalize_cell(r.get("UTR Number")).upper()
        flags = []
        if u:
            if utr_counts[u] > 1:
                flags.append(f"Repeated UTR ({utr_counts[u]}×)")
            if u in rejected_utrs and r.get("Status") != "Rejected":
                flags.append("Prev. Rejected UTR")
            elif u in near_matches:
                flags.append("Similar UTR Found")

        pid = r.get("ID", "")
        if pid in dup_img_map:
            matched = ", ".join(sorted(dup_img_map[pid])[:2])
            flags.append(f"Duplicate Screenshot ({matched})")

        r["utr_flag"] = " • ".join(flags)


# --- BREVO EMAIL HELPERS ---
def email_provider_configured():
    return bool(BREVO_API_KEY and BREVO_SENDER_EMAIL)


def _send_brevo_email_worker(to_email, to_name, subject, html_body, text_body, tags=None):
    payload = {
        "sender": {"name": SENDER_NAME, "email": BREVO_SENDER_EMAIL},
        "to": [{"email": to_email, "name": to_name or to_email}],
        "subject": subject,
        "htmlContent": html_body,
        "textContent": text_body,
        "tags": tags or ["bus-pass"]
    }
    if REPLY_TO_EMAIL:
        payload["replyTo"] = {"email": REPLY_TO_EMAIL, "name": SENDER_NAME}

    try:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": BREVO_API_KEY,
                "content-type": "application/json",
                "accept": "application/json"
            },
            json=payload,
            timeout=15
        )
        if resp.status_code >= 400:
            print(f"Brevo email error ({resp.status_code}): {resp.text}")
    except Exception as e:
        print(f"Brevo email exception: {e}")


def queue_received_email(record, portal_url=""):
    to_email = normalize_cell(record.get("University Email"))
    if not to_email or not email_provider_configured():
        return False

    name = normalize_cell(record.get("Name")) or "Student"
    enrollment = normalize_cell(record.get("Enrollment ID"))
    pass_id = normalize_cell(record.get("ID"))
    travel_date = get_travel_date(record)
    route = f"{record.get('From Destination', '')} → {record.get('To Destination', '')}"
    shift = normalize_cell(record.get("Shift"))
    magic_link = build_status_magic_link(portal_url or PORTAL_URL, to_email, enrollment)

    e_name, e_enroll, e_id = html.escape(name), html.escape(enrollment), html.escape(pass_id)
    e_date, e_route, e_shift = html.escape(travel_date), html.escape(route), html.escape(shift)
    e_link = html.escape(magic_link)

    subject = f"Application Received — {pass_id} ({travel_date})"
    text_body = (
        f"Hello {name},\n\n"
        f"We received your Temporary Bus Pass application.\n\n"
        f"Pass ID: {pass_id}\n"
        f"Enrollment ID: {enrollment}\n"
        f"Date of Travel: {travel_date}\n"
        f"Route: {route}\n"
        f"Shift: {shift}\n\n"
        f"Status: Pending Review. You will receive another email once it is approved or rejected.\n"
        f"Check status in one click: {magic_link}\n"
    )
    html_body = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
      <div style="background:linear-gradient(135deg,#002b5b,#004e64);color:#fff;padding:18px 22px;border-bottom:4px solid #f5a623;">
        <h2 style="margin:0;font-size:18px;">Application Received</h2>
      </div>
      <div style="padding:20px;color:#333;font-size:14px;line-height:1.5;">
        <p>Hello <strong>{e_name}</strong>,</p>
        <p>Your temporary bus pass request has been received and is <strong>Pending Review</strong>.</p>
        <table style="width:100%;border-collapse:collapse;margin:14px 0;background:#f8fafc;font-size:13px;">
          <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Pass ID</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_id}</td></tr>
          <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Enrollment ID</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_enroll}</td></tr>
          <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Date of Travel</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_date}</td></tr>
          <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Route</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_route}</td></tr>
          <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Shift</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_shift}</td></tr>
        </table>
        <p>We will notify you by email as soon as the transport team reviews your application.</p>
        {f'<p><a href="{e_link}" style="display:inline-block;background:#002b5b;color:#fff;padding:10px 16px;text-decoration:none;border-radius:6px;font-weight:bold;">Check Status (One-Click)</a></p>' if magic_link else ''}
      </div>
    </div>
    """

    threading.Thread(
        target=_send_brevo_email_worker,
        args=(to_email, name, subject, html_body, text_body, ["bus-pass", "received", f"pass:{pass_id}"]),
        daemon=True
    ).start()
    return True


def queue_status_email(record, new_status, reason="", portal_url=""):
    to_email = normalize_cell(record.get("University Email"))
    if not to_email or not email_provider_configured():
        return False

    name = normalize_cell(record.get("Name")) or "Student"
    enrollment = normalize_cell(record.get("Enrollment ID"))
    pass_id = normalize_cell(record.get("ID"))
    travel_date = get_travel_date(record)
    route = f"{record.get('From Destination', '')} → {record.get('To Destination', '')}"
    shift = normalize_cell(record.get("Shift"))
    timing = get_timing_label_for_record(record)
    magic_link = build_status_magic_link(portal_url or PORTAL_URL, to_email, enrollment)

    e_name = html.escape(name)
    e_enroll = html.escape(enrollment)
    e_id = html.escape(pass_id)
    e_date = html.escape(travel_date)
    e_route = html.escape(route)
    e_shift = html.escape(shift)
    e_timing = html.escape(timing)
    e_reason = html.escape(reason)
    e_link = html.escape(magic_link)

    if new_status == "Approved":
        subject = f"Temporary Bus Pass Approved — {pass_id} ({travel_date})"
        tag_type = "approved"
        text_body = (
            f"Hello {name},\n\n"
            f"Your Temporary Bus Pass application ({pass_id}) has been APPROVED.\n\n"
            f"Enrollment ID: {enrollment}\n"
            f"Date of Travel: {travel_date}\n"
            f"Route: {route}\n"
            f"Shift: {shift}\n"
            f"Viewing Window: {timing} IST\n\n"
            f"View your live pass directly during the allotted window: {magic_link}\n"
        )
        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
          <div style="background:linear-gradient(135deg,#002b5b,#004e64);color:#fff;padding:18px 22px;border-bottom:4px solid #f5a623;">
            <h2 style="margin:0;font-size:18px;">Temporary Bus Pass Approved</h2>
          </div>
          <div style="padding:20px;color:#333;font-size:14px;line-height:1.5;">
            <p>Hello <strong>{e_name}</strong>,</p>
            <p>Your temporary bus pass application has been <strong style="color:#16a34a;">Approved</strong>.</p>
            <table style="width:100%;border-collapse:collapse;margin:14px 0;background:#f8fafc;font-size:13px;">
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Pass ID</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_id}</td></tr>
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Enrollment ID</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_enroll}</td></tr>
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Date of Travel</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_date}</td></tr>
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Route</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_route}</td></tr>
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Shift</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_shift}</td></tr>
              <tr><td style="padding:8px;border:1px solid #e2e8f0;"><strong>Visible Window</strong></td><td style="padding:8px;border:1px solid #e2e8f0;">{e_timing} IST</td></tr>
            </table>
            <p>Tap the button below during your allotted shift timing to open your live pass automatically.</p>
            {f'<p><a href="{e_link}" style="display:inline-block;background:#002b5b;color:#fff;padding:10px 16px;text-decoration:none;border-radius:6px;font-weight:bold;">View Live Pass (One-Click)</a></p>' if magic_link else ''}
          </div>
        </div>
        """
    else:
        subject = f"Temporary Bus Pass Rejected — {pass_id} ({travel_date})"
        tag_type = "rejected"
        text_body = (
            f"Hello {name},\n\n"
            f"Your Temporary Bus Pass application ({pass_id}) has been REJECTED.\n\n"
            f"Enrollment ID: {enrollment}\n"
            f"Date of Travel: {travel_date}\n"
            f"Route: {route}\n"
            f"Reason: {reason}\n\n"
            f"View details or re-apply here: {magic_link}\n"
        )
        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;">
          <div style="background:linear-gradient(135deg,#8b1e28,#b02a37);color:#fff;padding:18px 22px;border-bottom:4px solid #f5a623;">
            <h2 style="margin:0;font-size:18px;">Temporary Bus Pass Rejected</h2>
          </div>
          <div style="padding:20px;color:#333;font-size:14px;line-height:1.5;">
            <p>Hello <strong>{e_name}</strong>,</p>
            <p>Your temporary bus pass application (<strong>{e_id}</strong>) could not be approved.</p>
            <div style="background:#fef2f2;border-left:4px solid #dc2626;padding:12px;margin:14px 0;color:#991b1b;">
              <strong>Reason:</strong> {e_reason}
            </div>
            <p><strong>Enrollment ID:</strong> {e_enroll}<br>
               <strong>Date of Travel:</strong> {e_date}<br>
               <strong>Route:</strong> {e_route}</p>
            <p>If applicable, please fix the issue and submit a fresh application on the portal.</p>
            {f'<p><a href="{e_link}" style="display:inline-block;background:#002b5b;color:#fff;padding:10px 16px;text-decoration:none;border-radius:6px;font-weight:bold;">Open Status Page</a></p>' if magic_link else ''}
          </div>
        </div>
        """

    threading.Thread(
        target=_send_brevo_email_worker,
        args=(to_email, name, subject, html_body, text_body, ["bus-pass", tag_type, f"pass:{pass_id}"]),
        daemon=True
    ).start()
    return True


def email_badge_class(status_str):
    s = (status_str or "").lower()
    if "delivered" in s:
        return "em-ok"
    if any(k in s for k in ("bounce", "block", "invalid", "error", "spam", "reject")):
        return "em-bad"
    if any(k in s for k in ("queued", "sent", "deferred")):
        return "em-wait"
    return "em-none"


# --- CLOUDINARY CLEANUP HELPERS ---
def extract_cloudinary_public_id(url, resource_type="image"):
    if not url or "cloudinary.com" not in url:
        return None
    clean_url = url.split("?", 1)[0]
    match = re.search(r"/upload/(?:v\d+/)?(.+)$", clean_url)
    if not match:
        return None
    public_part = match.group(1)
    if resource_type == "raw":
        return public_part
    return re.sub(r"\.[^./]+$", "", public_part)


# --- IMAGE ORIENTATION, HEIC SUPPORT, FACE-CENTERED CROP & WATERMARK ---
def open_oriented_rgb(img_source):
    """Opens JPG/PNG/WEBP/HEIC/HEIF safely and applies EXIF orientation."""
    img = Image.open(img_source)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")


def compress_image(upload_file, max_size=(1024, 1024), quality=72):
    """Converts any uploaded image (including .heic/.heif) to upright JPEG."""
    try:
        upload_file.seek(0)
        img = open_oriented_rgb(upload_file)
        img.thumbnail(max_size, RESAMPLE_LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        out.seek(0)
        return out
    except Exception as e:
        print(f"Compression failed: {e}")
        upload_file.seek(0)
        return upload_file


def smart_face_crop(pil_img, target_w, target_h):
    """Centers the crop on the detected face (if OpenCV is available); falls back to upper-center."""
    pil_img = ImageOps.exif_transpose(pil_img).convert("RGB")
    centering = (0.5, 0.30)

    if FACE_CASCADE is not None and cv2 is not None and np is not None:
        try:
            rgb_arr = np.array(pil_img)
            gray = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2GRAY)
            faces = FACE_CASCADE.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(40, 40))
            if len(faces) > 0:
                x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
                cx = (x + w / 2.0) / max(1.0, pil_img.width)
                cy = (y + h / 2.0) / max(1.0, pil_img.height)
                centering = (max(0.0, min(1.0, cx)), max(0.0, min(1.0, cy)))
        except Exception as e:
            print(f"Face crop fallback: {e}")

    return ImageOps.fit(pil_img, (target_w, target_h), method=RESAMPLE_LANCZOS, centering=centering)


def apply_diagonal_watermark(base_img, text):
    """Bakes a repeating semi-transparent diagonal watermark onto the pass JPEG."""
    try:
        overlay = Image.new("RGBA", base_img.size, (0, 0, 0, 0))
        wm_layer = Image.new("RGBA", (base_img.width * 2, base_img.height * 2), (0, 0, 0, 0))
        draw = ImageDraw.Draw(wm_layer)

        wm_size = max(22, int(base_img.width * 0.028))
        try:
            wm_font = ImageFont.truetype(FONT_PATH, wm_size)
        except OSError:
            wm_font = ImageFont.load_default()

        step_x = max(260, int(base_img.width * 0.45))
        step_y = max(140, int(base_img.height * 0.14))
        for y in range(0, wm_layer.height, step_y):
            for x in range(0, wm_layer.width, step_x):
                draw.text((x, y), text, fill=(0, 43, 91, 42), font=wm_font)

        rotated = wm_layer.rotate(28, resample=Image.BICUBIC)
        left = (rotated.width - base_img.width) // 2
        top = (rotated.height - base_img.height) // 2
        cropped = rotated.crop((left, top, left + base_img.width, top + base_img.height))
        overlay = Image.alpha_composite(base_img.convert("RGBA"), cropped)
        return overlay.convert("RGB")
    except Exception as e:
        print(f"Watermark skipped: {e}")
        return base_img


def generate_pass_image(record, photo_bytes=None, preview_mode=False):
    """Renders details onto temporary-bus-pass-final.png with face-crop and baked watermark."""
    if not os.path.exists(PASS_TEMPLATE_PATH):
        available = sorted(os.listdir(BASE_DIR))
        raise FileNotFoundError(
            f"Pass template missing at '{PASS_TEMPLATE_PATH}'. Files in app folder: {available}"
        )

    img = open_oriented_rgb(PASS_TEMPLATE_PATH)
    draw = ImageDraw.Draw(img)

    try:
        font_23 = ImageFont.truetype(FONT_PATH, TEXT_SIZE)
    except OSError:
        try:
            font_23 = ImageFont.load_default(size=TEXT_SIZE)
        except TypeError:
            font_23 = ImageFont.load_default()

    text_color = (0, 43, 91)
    photo_x, photo_y = round(PHOTO_X), round(PHOTO_Y)
    photo_w, photo_h = round(PHOTO_WIDTH), round(PHOTO_HEIGHT)

    passenger_img = None
    if photo_bytes:
        try:
            passenger_img = open_oriented_rgb(io.BytesIO(photo_bytes))
        except Exception as e:
            print(f"Preview photo decode error: {e}")
    else:
        photo_url = normalize_cell(record.get("Passenger Photo URL"))
        if photo_url and photo_url.startswith("http"):
            try:
                photo_response = requests.get(photo_url, timeout=15)
                if photo_response.status_code == 200:
                    passenger_img = open_oriented_rgb(io.BytesIO(photo_response.content))
            except Exception as e:
                print(f"Error fetching/pasting passenger photo: {e}")

    if passenger_img is not None:
        cropped_face = smart_face_crop(passenger_img, photo_w, photo_h)
        img.paste(cropped_face, (photo_x, photo_y))

    fields = [
        (FIELD_Y["Name"], record.get("Name", "")),
        (FIELD_Y["Enrollment/MIS"], record.get("Enrollment ID", "")),
        (FIELD_Y["Contact"], record.get("Contact Number", "")),
        (FIELD_Y["University Email"], record.get("University Email", "")),
        (FIELD_Y["Institute"], record.get("Institute", "")),
        (FIELD_Y["Department"], record.get("Department", "")),
        (FIELD_Y["Date Of Travel"], get_travel_date(record)),
        (FIELD_Y["From Destination"], record.get("From Destination", "")),
        (FIELD_Y["To Destination"], record.get("To Destination", "")),
    ]

    for y_pos, value in fields:
        clean_text = normalize_cell(value)
        try:
            draw.text((round(TEXT_X), round(y_pos)), clean_text, fill=text_color, font=font_23)
        except UnicodeEncodeError:
            ascii_text = clean_text.encode("latin-1", "replace").decode("latin-1")
            draw.text((round(TEXT_X), round(y_pos)), ascii_text, fill=text_color, font=font_23)

    if preview_mode:
        wm_text = "PREVIEW ONLY • NOT VALID FOR TRAVEL"
    else:
        wm_text = f"VERIFIED • {normalize_cell(record.get('Enrollment ID'))} • {normalize_cell(record.get('ID'))}"
    img = apply_diagonal_watermark(img, wm_text)

    img_byte_arr = io.BytesIO()
    img.save(img_byte_arr, format="JPEG", quality=92)
    img_byte_arr.seek(0)
    return img_byte_arr


# --- ADMIN FILTER & HEADCOUNT HELPERS ---
def enrich_records(records, today_ist):
    enriched = []
    for r in records:
        item = dict(r)
        raw_status = normalize_cell(item.get("Status")) or "Pending"
        item["_raw_status"] = raw_status
        item["display_travel_date"] = get_travel_date(item)
        item["Status"] = get_effective_status(item, today_ist)
        em_status = normalize_cell(item.get("Email Status")) or "Not Sent"
        item["email_status"] = em_status
        item["email_badge_class"] = email_badge_class(em_status)
        enriched.append(item)
    annotate_flags(enriched)
    enriched.reverse()
    return enriched


def apply_admin_filters(records, status_f, date_f, shift_f, city_f, search_q):
    out = []
    q = search_q.strip().lower()
    for r in records:
        if status_f and status_f != "All" and r.get("Status") != status_f:
            continue
        if date_f and r.get("display_travel_date") != date_f:
            continue
        if shift_f and shift_f != "All" and normalize_cell(r.get("Shift")) != shift_f:
            continue
        if city_f and city_f != "All":
            if normalize_cell(r.get("From Destination")) != city_f and normalize_cell(r.get("To Destination")) != city_f:
                continue
        if q:
            haystack = " ".join([
                r.get("ID", ""),
                r.get("Name", ""),
                r.get("Enrollment ID", ""),
                r.get("University Email", ""),
                r.get("UTR Number", ""),
                r.get("Contact Number", ""),
                r.get("email_status", ""),
                r.get("utr_flag", "")
            ]).lower()
            if q not in haystack:
                continue
        out.append(r)
    return out


def compute_headcount(records, target_date):
    city_counts = {c: {"city": c, "to_pu": 0, "from_pu": 0, "total": 0} for c in CITY_LIST}
    summary = {
        "date": target_date,
        "total_approved": 0,
        "total_pending": 0,
        "morning_shift": 0,
        "admin_shift": 0,
        "to_pu_total": 0,
        "from_pu_total": 0,
        "cities": []
    }

    for r in records:
        if r.get("display_travel_date") != target_date:
            continue
        raw_status = r.get("_raw_status")
        if raw_status == "Pending":
            summary["total_pending"] += 1
            continue
        if raw_status != "Approved":
            continue

        summary["total_approved"] += 1
        shift = normalize_cell(r.get("Shift"))
        if shift == "Morning Shift":
            summary["morning_shift"] += 1
        elif shift == "Admin Shift":
            summary["admin_shift"] += 1

        from_d = normalize_cell(r.get("From Destination"))
        to_d = normalize_cell(r.get("To Destination"))
        if from_d in city_counts and to_d == "Parul University":
            city_counts[from_d]["to_pu"] += 1
            city_counts[from_d]["total"] += 1
            summary["to_pu_total"] += 1
        elif from_d == "Parul University" and to_d in city_counts:
            city_counts[to_d]["from_pu"] += 1
            city_counts[to_d]["total"] += 1
            summary["from_pu_total"] += 1

    summary["cities"] = [city_counts[c] for c in CITY_LIST]
    return summary


# --- ERROR HANDLERS ---
@app.errorhandler(413)
def file_too_large(e):
    flash("Uploaded files are too large (max 25 MB total). Please upload smaller files.", "error")
    return redirect(url_for("index"))


# --- PUBLIC & UTILITY ROUTES ---
@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "heif": HEIF_ENABLED,
        "face_crop": FACE_CASCADE is not None,
        "time_ist": get_ist_now().isoformat()
    }), 200


@app.route("/robots.txt")
def robots_txt():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.route("/manifest.json")
def pwa_manifest():
    icon_url = url_for("static", filename="favicon.png")
    return jsonify({
        "name": "PU Temporary Bus Pass Portal",
        "short_name": "PU Bus Pass",
        "description": "Apply, track, and display your Parul University Temporary Bus Pass.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#001a38",
        "theme_color": "#002b5b",
        "icons": [
            {"src": icon_url, "sizes": "192x192", "type": "image/png"},
            {"src": icon_url, "sizes": "512x512", "type": "image/png"}
        ]
    })


@app.route("/preview_pass", methods=["POST"])
def preview_pass():
    """Returns a watermarked JPEG live preview of the student's bus pass before submission."""
    from_dest_type = request.form.get("from_dest_type", "").strip()
    to_dest_type = request.form.get("to_dest_type", "").strip()
    from_city = request.form.get("from_city", "").strip()
    to_city = request.form.get("to_city", "").strip()

    from_dest = "Parul University" if from_dest_type == "Parul University" else (from_city or "City")
    to_dest = "Parul University" if to_dest_type == "Parul University" else (to_city or "City")

    fake_record = {
        "ID": "PREVIEW",
        "Name": request.form.get("name", "").strip() or "Student Name",
        "Enrollment ID": request.form.get("enrollment", "").strip().upper() or "ENROLLMENT ID",
        "Contact Number": request.form.get("contact", "").strip() or "Contact",
        "University Email": request.form.get("email", "").strip() or "student@paruluniversity.ac.in",
        "Institute": request.form.get("institute", "").strip() or "Institute",
        "Department": request.form.get("department", "").strip() or "Department",
        "Date of Travel": request.form.get("travel_date", "").strip() or get_ist_now().strftime("%Y-%m-%d"),
        "From Destination": from_dest,
        "To Destination": to_dest,
    }

    photo_file = request.files.get("passenger_photo")
    photo_bytes = photo_file.read() if (photo_file and photo_file.filename) else None

    try:
        img_byte_arr = generate_pass_image(fake_record, photo_bytes=photo_bytes, preview_mode=True)
        resp = make_response(send_file(img_byte_arr, mimetype="image/jpeg", as_attachment=False))
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route("/")
def index():
    search_email = request.args.get("search_email", "").strip()
    search_enrollment = request.args.get("search_enrollment", "").strip().upper()
    lookup_attempted = bool(search_email or search_enrollment)
    lookup_error = ""
    user_passes = []

    now_ist = get_ist_now()
    today_ist = now_ist.strftime("%Y-%m-%d")
    server_time_ms = int(now_ist.timestamp() * 1000)

    if lookup_attempted:
        if not search_email or not search_enrollment:
            lookup_error = "Please enter both your University Email and Enrollment ID to check status."
        elif not ENROLLMENT_REGEX.fullmatch(search_enrollment):
            lookup_error = "Invalid Enrollment ID format. Use 13 digits, or 26UG/26PG followed by 6 digits."
        elif SHEET:
            try:
                _, all_records = get_sheet_data()
            except Exception:
                all_records = []
                lookup_error = "Unable to connect to the database right now. Please try again."

            if not lookup_error:
                pending_ids = [
                    normalize_cell(rec.get("ID"))
                    for rec in all_records
                    if (normalize_cell(rec.get("Status")) or "Pending").lower() == "pending"
                ]

                email_lc = search_email.lower()
                for r in all_records:
                    rec_email = normalize_cell(r.get("University Email")).lower()
                    rec_enroll = normalize_cell(r.get("Enrollment ID")).upper()
                    if rec_email == email_lc and rec_enroll == search_enrollment:
                        p = dict(r)
                        p["display_travel_date"] = get_travel_date(p)
                        p["Status"] = get_effective_status(p, today_ist)
                        can_view, timing_label = is_within_allowed_window(
                            p.get("Shift", ""),
                            p.get("From Destination", ""),
                            now_ist
                        )
                        p["can_view_now"] = (p["Status"] == "Approved" and can_view)
                        p["shift_timing_label"] = timing_label
                        p["view_token"] = generate_view_token(p.get("ID", ""), rec_enroll, today_ist)

                        pid = normalize_cell(p.get("ID"))
                        if p["Status"] == "Pending" and pid in pending_ids:
                            q_pos = pending_ids.index(pid) + 1
                            p["queue_position"] = q_pos
                            p["est_wait_mins"] = max(2, q_pos * 2)
                        else:
                            p["queue_position"] = None
                            p["est_wait_mins"] = None

                        win_start, win_end = get_window_datetimes(
                            p["display_travel_date"],
                            p.get("Shift", ""),
                            p.get("From Destination", "")
                        )
                        p["countdown_start_iso"] = win_start.isoformat() if win_start else ""
                        p["countdown_end_iso"] = win_end.isoformat() if win_end else ""
                        p["server_now_iso"] = now_ist.isoformat()

                        user_passes.append(p)
                user_passes.reverse()

    return render_template(
        "index.html",
        user_passes=user_passes,
        search_email=search_email,
        search_enrollment=search_enrollment,
        lookup_attempted=lookup_attempted,
        lookup_error=lookup_error,
        today_ist=today_ist,
        server_time_ms=server_time_ms
    )


@app.route("/submit", methods=["POST"])
def submit_form():
    if not SHEET:
        flash("Database connection error. Please try again later.", "error")
        return redirect(url_for("index"))

    name = request.form.get("name", "").strip()
    enrollment = request.form.get("enrollment", "").strip().upper()
    contact = request.form.get("contact", "").strip()
    email = request.form.get("email", "").strip()
    today_ist = get_ist_now().strftime("%Y-%m-%d")
    date = today_ist
    institute = request.form.get("institute", "").strip()
    department = request.form.get("department", "").strip()
    travel_date = request.form.get("travel_date", "").strip()
    shift = request.form.get("shift", "").strip()
    residence_type = request.form.get("residence_type", "").strip()
    utr_number = request.form.get("utr_number", "").strip().upper()
    travels = "1"

    if not ENROLLMENT_REGEX.fullmatch(enrollment):
        flash("Invalid Enrollment ID. Enter a 13-digit number, or 26UG/26PG followed by 6 digits.", "error")
        return redirect(url_for("index"))

    if not EMAIL_REGEX.fullmatch(email):
        flash("Please enter a valid University Email address.", "error")
        return redirect(url_for("index"))

    blocked_enrollments, blocked_phones = get_blocked_entries()
    contact_digits = digits_only(contact)
    contact_last10 = contact_digits[-10:] if len(contact_digits) >= 10 else contact_digits
    if enrollment in blocked_enrollments or (contact_last10 and contact_last10 in blocked_phones):
        flash("This Enrollment ID or contact number is restricted. Please contact the transport office.", "error")
        return redirect(url_for("index"))

    if not DATE_REGEX.fullmatch(travel_date) or travel_date < today_ist:
        flash("Please choose today or a future date for Date of Travel.", "error")
        return redirect(url_for("index"))

    if not UTR_REGEX.fullmatch(utr_number):
        flash("Please enter a valid Payment UTR / Ref Number (6–40 letters or digits).", "error")
        return redirect(url_for("index"))

    if shift not in SHIFT_WINDOWS:
        flash("Please select a valid Shift.", "error")
        return redirect(url_for("index"))

    if residence_type not in ALLOWED_RESIDENCE_TYPES:
        flash("Please select Hostelite or Outsider.", "error")
        return redirect(url_for("index"))

    from_dest_type = request.form.get("from_dest_type", "").strip()
    to_dest_type = request.form.get("to_dest_type", "").strip()
    from_city = request.form.get("from_city", "").strip()
    to_city = request.form.get("to_city", "").strip()

    if (
        from_dest_type not in ("Parul University", "City")
        or to_dest_type not in ("Parul University", "City")
        or from_dest_type == to_dest_type
    ):
        flash("Please select valid From and To destinations (Parul University and City).", "error")
        return redirect(url_for("index"))

    if from_dest_type == "Parul University":
        from_dest = "Parul University"
    else:
        if from_city not in ALLOWED_CITIES:
            flash("Please select a valid From City.", "error")
            return redirect(url_for("index"))
        from_dest = from_city

    if to_dest_type == "Parul University":
        to_dest = "Parul University"
    else:
        if to_city not in ALLOWED_CITIES:
            flash("Please select a valid To City.", "error")
            return redirect(url_for("index"))
        to_dest = to_city

    gate_pass_file = request.files.get("gate_pass") if residence_type == "Hostelite" else None
    if residence_type == "Hostelite":
        if not gate_pass_file or not gate_pass_file.filename:
            flash("Gate Pass PDF is mandatory for Hostelites.", "error")
            return redirect(url_for("index"))
        if not gate_pass_file.filename.lower().endswith(".pdf") or not check_pdf_magic_bytes(gate_pass_file):
            flash("Invalid Gate Pass file. Please upload a real PDF document.", "error")
            return redirect(url_for("index"))

    photo_file = request.files.get("passenger_photo")
    screenshot_file = request.files.get("screenshot")
    if not photo_file or not photo_file.filename:
        flash("Passenger Photo is required.", "error")
        return redirect(url_for("index"))
    if not screenshot_file or not screenshot_file.filename:
        flash("Payment Screenshot is required.", "error")
        return redirect(url_for("index"))

    try:
        headers, existing_records = get_sheet_data(force_refresh=True)
    except Exception as e:
        flash(f"Database error while verifying UTR: {str(e)}", "error")
        return redirect(url_for("index"))

    allowed, block_msg = reserve_submission(email, enrollment, utr_number, existing_records)
    if not allowed:
        flash(block_msg, "error")
        return redirect(url_for("index"))

    pass_id = str(uuid.uuid4())[:8]
    gate_pass_url = ""
    screenshot_url = ""
    photo_url = ""
    receipt_hash = ""

    if residence_type == "Hostelite":
        try:
            upload_gate_pass = cloudinary.uploader.upload(
                gate_pass_file,
                resource_type="raw",
                public_id=f"gatepass_{pass_id}.pdf"
            )
            gate_pass_url = upload_gate_pass.get("secure_url", "")
        except Exception as e:
            release_submission_lock(email, enrollment, utr_number, release_cooldown=True)
            flash(f"Gate Pass PDF Upload Failed: {str(e)}", "error")
            return redirect(url_for("index"))

    try:
        compressed_screenshot = compress_image(screenshot_file)
        receipt_hash = compute_dhash(compressed_screenshot)
        upload_result = cloudinary.uploader.upload(compressed_screenshot, format="jpg")
        screenshot_url = upload_result.get("secure_url", "")
    except Exception as e:
        release_submission_lock(email, enrollment, utr_number, release_cooldown=True)
        flash(f"Payment Screenshot Upload Failed: {str(e)}", "error")
        return redirect(url_for("index"))

    try:
        compressed_photo = compress_image(photo_file)
        upload_photo_result = cloudinary.uploader.upload(compressed_photo, format="jpg")
        photo_url = upload_photo_result.get("secure_url", "")
    except Exception as e:
        release_submission_lock(email, enrollment, utr_number, release_cooldown=True)
        flash(f"Passenger Photo Upload Failed: {str(e)}", "error")
        return redirect(url_for("index"))

    email_status_initial = "Queued" if email_provider_configured() else "Not Sent"

    form_data_map = {
        "ID": pass_id,
        "Name": name,
        "Enrollment ID": enrollment,
        "Contact Number": contact,
        "University Email": email,
        "Date": date,
        "Institute": institute,
        "Department": department,
        "Date of Travel": travel_date,
        "From Date": travel_date,
        "From Destination": from_dest,
        "To Destination": to_dest,
        "Shift": shift,
        "Number of travels": travels,
        "Residence Type": residence_type,
        "Gate Pass URL": gate_pass_url,
        "Passenger Photo URL": photo_url,
        "Screenshot URL": screenshot_url,
        "UTR Number": utr_number,
        "Receipt Hash": receipt_hash,
        "Rejection Reason": "",
        "Email Status": email_status_initial,
        "Status": "Pending"
    }

    try:
        row_data = [form_data_map.get(str(header).strip(), "") for header in headers]
        if not headers or len(headers) < 5:
            row_data = [
                pass_id, name, enrollment, contact, email, date, institute, department,
                travel_date, from_dest, to_dest, shift, travels, residence_type,
                gate_pass_url, photo_url, screenshot_url, utr_number, receipt_hash,
                "", email_status_initial, "Pending"
            ]

        SHEET.append_row(row_data, value_input_option="RAW")
        invalidate_sheet_cache()
        release_submission_lock(email, enrollment, utr_number, release_cooldown=False)
    except Exception as e:
        release_submission_lock(email, enrollment, utr_number, release_cooldown=True)
        flash(f"Failed to save application: {str(e)}", "error")
        return redirect(url_for("index"))

    portal_link = PORTAL_URL or request.url_root.rstrip("/")
    queue_received_email(form_data_map, portal_url=portal_link)

    flash(f"Application submitted! Your Pass ID is {pass_id}. Check status using your Email and Enrollment ID.", "success")
    return redirect(url_for("index"))


@app.route("/view_pass/<pass_id>")
def view_pass(pass_id):
    if not SHEET:
        return "Database error.", 500

    _, record = get_record_by_id(pass_id)
    if not record:
        return "Pass not found.", 404

    now_ist = get_ist_now()
    today_ist = now_ist.strftime("%Y-%m-%d")

    provided_token = request.args.get("t", "")
    expected_token = generate_view_token(pass_id, record.get("Enrollment ID", ""), today_ist)
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        return "Unauthorized. Please verify with your Email and Enrollment ID on the status page.", 403

    travel_date = get_travel_date(record)
    if normalize_cell(record.get("Status")) != "Approved":
        return "Unauthorized. Pass is not approved.", 403
    if travel_date and travel_date < today_ist:
        return "Unauthorized. This pass has expired.", 403

    can_view, timing_label = is_within_allowed_window(
        record.get("Shift", ""),
        record.get("From Destination", ""),
        now_ist
    )
    if not can_view:
        return f"Unauthorized. Pass is only visible during your allotted timings ({timing_label}).", 403

    try:
        img_byte_arr = generate_pass_image(record)
    except Exception:
        traceback.print_exc()
        return "Could not generate pass image right now. Please contact the transport office.", 500

    response = make_response(send_file(img_byte_arr, mimetype="image/jpeg", as_attachment=False))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


# --- BREVO TRANSACTIONAL WEBHOOK ---
@app.route("/webhooks/brevo", methods=["POST"])
def brevo_webhook():
    if BREVO_WEBHOOK_SECRET:
        provided = (request.args.get("token") or request.headers.get("X-Webhook-Token") or "").strip()
        if not provided or not hmac.compare_digest(provided, BREVO_WEBHOOK_SECRET):
            return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    events = payload if isinstance(payload, list) else [payload]

    if not SHEET:
        return jsonify({"ok": False, "error": "Database unavailable"}), 500

    event_map = {
        "delivered": "Delivered",
        "request": "Sent",
        "deferred": "Deferred",
        "soft_bounce": "Soft Bounce",
        "hard_bounce": "Hard Bounce",
        "blocked": "Blocked",
        "invalid_email": "Invalid Email",
        "spam": "Spam",
        "error": "Error"
    }

    updates = []
    try:
        headers, records = get_sheet_data(force_refresh=True)
        if "Email Status" not in headers:
            return jsonify({"ok": True, "skipped": "Add 'Email Status' column to sheet"}), 200

        status_col = headers.index("Email Status") + 1
        by_id = {r.get("ID"): r for r in records if r.get("ID")}

        for ev in events:
            raw_event = str(ev.get("event", "")).strip().lower()
            label = event_map.get(raw_event)
            if not label:
                continue

            tags = ev.get("tags") or []
            if isinstance(tags, str):
                tags = [tags]
            pass_id = next((t.split(":", 1)[1].strip() for t in tags if str(t).startswith("pass:")), None)
            if not pass_id or pass_id not in by_id:
                continue

            row_num = by_id[pass_id].get("_row_num")
            if row_num:
                updates.append({"range": rowcol_to_a1(row_num, status_col), "values": [[label]]})

        if updates:
            SHEET.batch_update(updates, value_input_option="RAW")
            invalidate_sheet_cache()
    except Exception as e:
        print(f"Brevo webhook error: {e}")
        return jsonify({"ok": False}), 500

    return jsonify({"ok": True, "updated": len(updates)}), 200


# --- ADMIN AUTH ROUTES ---
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    next_url = (request.args.get("next") or request.form.get("next") or "").strip()
    if not is_safe_admin_next_url(next_url):
        next_url = url_for("admin_dashboard")

    if is_admin_logged_in():
        return redirect(next_url)

    error = ""
    if request.method == "POST":
        if not verify_csrf_token("login_csrf"):
            error = "Session expired. Please refresh the page and try again."
        elif not ADMIN_USERNAME or not ADMIN_PASSWORD:
            error = "Admin login is not configured on the server."
        else:
            ip = get_client_ip()
            limited, retry_secs = is_login_rate_limited(ip)
            if limited:
                mins = (retry_secs + 59) // 60
                error = f"Too many failed attempts. Please try again in {mins} minute(s)."
            else:
                submitted_user = request.form.get("username", "").strip()
                submitted_pass = request.form.get("password", "")

                user_ok = hmac.compare_digest(submitted_user.encode("utf-8"), ADMIN_USERNAME.encode("utf-8"))
                pass_ok = hmac.compare_digest(submitted_pass.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8"))

                if user_ok and pass_ok:
                    clear_failed_logins(ip)
                    session.clear()
                    session.permanent = True
                    session["admin_authenticated"] = True
                    session["admin_csrf"] = secrets.token_hex(16)
                    session["admin_login_ts"] = int(time_module.time() * 1000)
                    return redirect(next_url)
                else:
                    record_failed_login(ip)
                    error = "Invalid username or password"

    csrf_token = get_or_create_csrf_token("login_csrf")
    response = make_response(
        render_template(
            "admin_login.html",
            error=error,
            next_url=next_url,
            csrf_token=csrf_token
        )
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    if is_admin_logged_in() and not verify_csrf_token("admin_csrf"):
        return "Invalid session token. Please refresh and try again.", 403
    session.clear()
    response = make_response(redirect(url_for("admin_login")))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


# --- PROTECTED ADMIN ROUTES ---
@app.route("/admin")
@admin_login_required
def admin_dashboard():
    if not SHEET:
        return "Database connection error.", 500

    force_refresh = request.args.get("refresh") == "1"
    status_f = request.args.get("status", "All").strip() or "All"
    date_f = request.args.get("date", "").strip()
    shift_f = request.args.get("shift", "All").strip() or "All"
    city_f = request.args.get("city", "All").strip() or "All"
    search_q = request.args.get("q", "").strip()

    now_ist = get_ist_now()
    today_ist = now_ist.strftime("%Y-%m-%d")

    _, raw_records = get_sheet_data(force_refresh=force_refresh)
    all_records = enrich_records(raw_records, today_ist)

    tab_counts = {"All": len(all_records), "Pending": 0, "Approved": 0, "Rejected": 0, "Expired": 0}
    for r in all_records:
        st = r.get("Status")
        if st in tab_counts:
            tab_counts[st] += 1

    filtered_records = apply_admin_filters(all_records, status_f, date_f, shift_f, city_f, search_q)
    headcount_date = date_f if DATE_REGEX.fullmatch(date_f) else today_ist
    headcount = compute_headcount(all_records, headcount_date)
    csrf_token = get_or_create_csrf_token("admin_csrf")

    login_ts = int(session.get("admin_login_ts", int(time_module.time() * 1000)))
    session_expires_ms = login_ts + (SESSION_LIFETIME_DAYS * 24 * 60 * 60 * 1000)

    response = make_response(render_template(
        "admin.html",
        requests=filtered_records,
        total_count=len(all_records),
        tab_counts=tab_counts,
        status_f=status_f,
        date_f=date_f,
        shift_f=shift_f,
        city_f=city_f,
        search_q=search_q,
        city_list=CITY_LIST,
        headcount=headcount,
        rejection_presets=REJECTION_PRESETS,
        csrf_token=csrf_token,
        today_ist=today_ist,
        email_ready=email_provider_configured(),
        session_expires_ms=session_expires_ms
    ))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/admin/action/<pass_id>/<action>", methods=["POST"])
@admin_login_required
def admin_action(pass_id, action):
    if not verify_csrf_token("admin_csrf"):
        return "Invalid or expired session token. Please refresh /admin and try again.", 403
    if not SHEET:
        return "Database error.", 500
    if action not in ("approve", "reject"):
        flash("Unknown action.", "error")
        return redirect(url_for("admin_dashboard"))

    headers, record = get_record_by_id(pass_id)
    if not record:
        flash(f"Pass {pass_id} not found.", "error")
        return redirect(url_for("admin_dashboard"))

    new_status = "Approved" if action == "approve" else "Rejected"
    reason = request.form.get("reason", "").strip()[:250] if action == "reject" else ""
    if action == "reject" and not reason:
        reason = "Application details or payment proof could not be verified."

    row_num = record.get("_row_num")
    if not row_num:
        cell = SHEET.find(str(pass_id))
        if not cell:
            flash(f"Could not locate row for pass {pass_id}.", "error")
            return redirect(url_for("admin_dashboard"))
        row_num = cell.row

    updates = []
    status_col = headers.index("Status") + 1 if "Status" in headers else len(headers)
    updates.append({"range": rowcol_to_a1(row_num, status_col), "values": [[new_status]]})

    missing_reason_col = False
    if "Rejection Reason" in headers:
        reason_col = headers.index("Rejection Reason") + 1
        updates.append({"range": rowcol_to_a1(row_num, reason_col), "values": [[reason]]})
    elif action == "reject":
        missing_reason_col = True

    if "Email Status" in headers and email_provider_configured():
        em_col = headers.index("Email Status") + 1
        updates.append({"range": rowcol_to_a1(row_num, em_col), "values": [["Queued"]]})

    try:
        SHEET.batch_update(updates, value_input_option="RAW")
        invalidate_sheet_cache()
    except Exception as e:
        flash(f"Failed to update status: {str(e)}", "error")
        return redirect(url_for("admin_dashboard"))

    portal_link = PORTAL_URL or request.url_root.rstrip("/")
    email_sent = queue_status_email(record, new_status, reason=reason, portal_url=portal_link)

    msg = f"Pass {pass_id} marked as {new_status}."
    if email_sent:
        msg += f" {new_status} email queued via Brevo to {record.get('University Email')}."
    else:
        msg += " (Email skipped: set BREVO_API_KEY and BREVO_SENDER_EMAIL in Render Env Vars.)"
    if missing_reason_col:
        msg += " Note: Add a 'Rejection Reason' column to Row 1 of your Google Sheet to save reasons."
    flash(msg, "success")

    return_url = request.form.get("return_url", "")
    if return_url.startswith("/admin") and not return_url.startswith("//"):
        return redirect(return_url)
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/edit_resend/<pass_id>", methods=["POST"])
@admin_login_required
def admin_edit_resend(pass_id):
    if not verify_csrf_token("admin_csrf"):
        return "Invalid or expired session token. Please refresh /admin and try again.", 403
    if not SHEET:
        return "Database error.", 500

    new_email = request.form.get("new_email", "").strip()
    if not EMAIL_REGEX.fullmatch(new_email):
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("admin_dashboard"))

    headers, record = get_record_by_id(pass_id)
    if not record:
        flash(f"Pass {pass_id} not found.", "error")
        return redirect(url_for("admin_dashboard"))

    row_num = record.get("_row_num")
    updates = []
    if "University Email" in headers and row_num:
        col = headers.index("University Email") + 1
        updates.append({"range": rowcol_to_a1(row_num, col), "values": [[new_email]]})
    if "Email Status" in headers and row_num and email_provider_configured():
        col = headers.index("Email Status") + 1
        updates.append({"range": rowcol_to_a1(row_num, col), "values": [["Queued"]]})

    if updates:
        try:
            SHEET.batch_update(updates, value_input_option="RAW")
            invalidate_sheet_cache()
        except Exception as e:
            flash(f"Failed to update email: {e}", "error")
            return redirect(url_for("admin_dashboard"))

    record["University Email"] = new_email
    portal_link = PORTAL_URL or request.url_root.rstrip("/")
    raw_status = normalize_cell(record.get("Status")) or "Pending"
    if raw_status == "Approved":
        sent = queue_status_email(record, "Approved", portal_url=portal_link)
    elif raw_status == "Rejected":
        sent = queue_status_email(
            record,
            "Rejected",
            reason=normalize_cell(record.get("Rejection Reason")) or "Application details could not be verified.",
            portal_url=portal_link
        )
    else:
        sent = queue_received_email(record, portal_url=portal_link)

    if sent:
        flash(f"Updated email for {pass_id} to {new_email} and re-queued the {raw_status} email.", "success")
    else:
        flash(f"Updated email to {new_email}, but Brevo is not configured.", "error")

    return_url = request.form.get("return_url", "")
    if return_url.startswith("/admin") and not return_url.startswith("//"):
        return redirect(return_url)
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/export_csv")
@admin_login_required
def admin_export_csv():
    if not SHEET:
        return "Database error.", 500

    status_f = request.args.get("status", "All").strip() or "All"
    date_f = request.args.get("date", "").strip()
    shift_f = request.args.get("shift", "All").strip() or "All"
    city_f = request.args.get("city", "All").strip() or "All"
    search_q = request.args.get("q", "").strip()

    today_ist = get_ist_now().strftime("%Y-%m-%d")
    _, raw_records = get_sheet_data()
    all_records = enrich_records(raw_records, today_ist)
    filtered = apply_admin_filters(all_records, status_f, date_f, shift_f, city_f, search_q)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "ID", "Name", "Enrollment ID", "Contact Number", "University Email",
        "App Date", "Institute", "Department", "Date of Travel",
        "From Destination", "To Destination", "Shift",
        "Residence Type", "UTR Number", "Flags", "Email Status", "Status", "Rejection Reason"
    ])
    for r in filtered:
        writer.writerow([
            csv_safe(r.get("ID")),
            csv_safe(r.get("Name")),
            csv_safe(r.get("Enrollment ID")),
            csv_safe(r.get("Contact Number")),
            csv_safe(r.get("University Email")),
            csv_safe(r.get("Date")),
            csv_safe(r.get("Institute")),
            csv_safe(r.get("Department")),
            csv_safe(r.get("display_travel_date")),
            csv_safe(r.get("From Destination")),
            csv_safe(r.get("To Destination")),
            csv_safe(r.get("Shift")),
            csv_safe(r.get("Residence Type")),
            csv_safe(r.get("UTR Number")),
            csv_safe(r.get("utr_flag")),
            csv_safe(r.get("email_status")),
            csv_safe(r.get("Status")),
            csv_safe(r.get("Rejection Reason"))
        ])

    filename_date = date_f if DATE_REGEX.fullmatch(date_f) else today_ist
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="bus_pass_manifest_{filename_date}.csv"'}
    )


@app.route("/admin/cleanup_media", methods=["POST"])
@admin_login_required
def admin_cleanup_media():
    if not verify_csrf_token("admin_csrf"):
        return "Invalid or expired session token. Please refresh /admin and try again.", 403
    if not SHEET:
        return "Database error.", 500

    try:
        days = int(request.form.get("days", "14"))
    except ValueError:
        days = 14
    days = max(7, min(365, days))

    cutoff_date = (get_ist_now().date() - timedelta(days=days)).strftime("%Y-%m-%d")
    headers, records = get_sheet_data(force_refresh=True)

    media_cols = [
        ("Passenger Photo URL", "image"),
        ("Screenshot URL", "image"),
        ("Gate Pass URL", "raw")
    ]
    col_indices = {name: headers.index(name) + 1 for name, _ in media_cols if name in headers}

    deleted_count = 0
    error_count = 0
    sheet_updates = []

    for r in records:
        travel_date = get_travel_date(r)
        if not DATE_REGEX.fullmatch(travel_date) or travel_date >= cutoff_date:
            continue
        row_num = r.get("_row_num")
        for col_name, res_type in media_cols:
            url = normalize_cell(r.get(col_name))
            if not url or "cloudinary.com" not in url:
                continue
            public_id = extract_cloudinary_public_id(url, resource_type=res_type)
            if not public_id:
                continue
            try:
                cloudinary.uploader.destroy(public_id, resource_type=res_type)
                deleted_count += 1
                if col_name in col_indices and row_num:
                    sheet_updates.append({
                        "range": rowcol_to_a1(row_num, col_indices[col_name]),
                        "values": [["Purged"]]
                    })
            except Exception as e:
                print(f"Cloudinary destroy failed for {public_id}: {e}")
                error_count += 1

    if sheet_updates:
        try:
            SHEET.batch_update(sheet_updates, value_input_option="RAW")
            invalidate_sheet_cache()
        except Exception as e:
            flash(f"Deleted {deleted_count} files, but failed to update sheet markers: {e}", "error")
            return redirect(url_for("admin_dashboard"))

    flash(
        f"Media cleanup complete for travel dates before {cutoff_date}: "
        f"{deleted_count} file(s) deleted, {error_count} error(s).",
        "success" if error_count == 0 else "error"
    )
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/download/<pass_id>")
@admin_login_required
def admin_download_pass(pass_id):
    if not SHEET:
        return "Database error.", 500

    _, record = get_record_by_id(pass_id)
    if not record:
        return "Pass not found.", 404

    try:
        img_byte_arr = generate_pass_image(record)
        safe_enroll = re.sub(r"[^A-Za-z0-9_-]", "", str(record.get("Enrollment ID", ""))) or pass_id
        return send_file(
            img_byte_arr,
            mimetype="image/jpeg",
            as_attachment=True,
            download_name=f"BusPass_{safe_enroll}.jpg"
        )
    except Exception as e:
        traceback.print_exc()
        return f"Pass generation failed ({type(e).__name__}): {e}", 500


if __name__ == "__main__":
    app.run(debug=True)
