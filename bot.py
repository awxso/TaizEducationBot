import os
import re
import hmac
import hashlib
import json
import sqlite3
import logging
import threading
import time
import unicodedata
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

# الحد الأقصى لحجم الطلب كاملاً: صورتان بحد 5 ميغابايت لكل واحدة مع بقية الحقول
app.config["MAX_CONTENT_LENGTH"] = 11 * 1024 * 1024

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("taiz-bot")

# ===== الإعدادات =====
TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://awxso.github.io")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

# مفتاح ثابت لتجزئة الأسماء والأرقام. لا تغيّره بعد بدء التسجيل
DEDUP_SECRET = os.environ.get("DEDUP_SECRET", "")

# معرّفات المشرفين في تلجرام (أرقام المستخدمين) مفصولة بفاصلة
# احصل على رقمك من @userinfobot
DB_PATH = os.environ.get("DB_PATH", "registrations.db")

API = f"https://api.telegram.org/bot{TOKEN}"
YEMEN_TZ = timezone(timedelta(hours=3))

MAX_FIELD_LEN = 200
MAX_IMAGE_SIZE = 5 * 1024 * 1024
TELEGRAM_TIMEOUT = 40

RATE_LIMIT = 5
RATE_WINDOW = 60

PHONE_RE = re.compile(r"^7\d{8}$")
DIGIT_RE = re.compile(r"\d")
PENDING_LINE = "📌 الحالة: قيد المراجعة"

GRADES = {
    "التعليم الأساسي": {
        "الأول الأساسي", "الثاني الأساسي", "الثالث الأساسي",
        "الرابع الأساسي", "الخامس الأساسي", "السادس الأساسي",
        "السابع الأساسي", "الثامن الأساسي", "التاسع الأساسي",
    },
    "التعليم الثانوي": {
        "الأول الثانوي", "الثاني الثانوي", "الثالث الثانوي",
    },
}
SECONDARY = "التعليم الثانوي"

FIELD_LABELS = [
    ("name", "الاسم الرباعي"),
    ("phone", "رقم الواتساب"),
    ("stage", "المرحلة"),
    ("grade", "الصف"),
    ("school", "المدرسة"),
    ("governorate", "المحافظة"),
    ("district", "المديرية"),
]

STATUS_LABELS = {
    "pending": "قيد المراجعة",
    "approved": "مقبول ✅",
    "rejected": "مرفوض ❌",
    "legacy": "مسجل سابقاً",
}


def parse_admin_ids(raw):
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


ADMIN_IDS = parse_admin_ids(os.environ.get("ADMIN_IDS", ""))

session = requests.Session()
_hits = defaultdict(deque)
_hits_lock = threading.Lock()

# قفل واحد يحمي فحص التكرار والتسجيل معاً
_registration_lock = threading.Lock()


class TelegramError(Exception):
    pass


# ===== قاعدة البيانات =====

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS registrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pair_hash TEXT NOT NULL UNIQUE,
                name_hash TEXT NOT NULL,
                phone_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        # ترقية الجدول القديم بإضافة الأعمدة الجديدة إن لم تكن موجودة
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(registrations)")}
        new_columns = {
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "message_id": "INTEGER",
            "reviewed_at": "TEXT",
            "reviewed_by": "TEXT",
        }
        for column, ddl in new_columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE registrations ADD COLUMN {column} {ddl}")

        # السجلات القديمة لا تحتوي رسائل مراجعة، نصنفها كمسجلة سابقاً
        conn.execute(
            "UPDATE registrations SET status = 'legacy' "
            "WHERE message_id IS NULL AND status = 'pending' AND reviewed_at IS NULL"
        )

        conn.execute("CREATE INDEX IF NOT EXISTS idx_name ON registrations(name_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_phone ON registrations(phone_hash)")


# ===== تطبيع الاسم وتجزئته =====

def normalize_name(name):
    text = unicodedata.normalize("NFKC", name)
    text = re.sub(r"[\u064B-\u065F\u0670]", "", text)
    text = re.sub(r"[إأآ]", "ا", text)
    text = text.replace("ى", "ي").replace("ة", "ه")
    text = text.replace("ؤ", "و").replace("ئ", "ي")
    return re.sub(r"\s+", " ", text).strip()


def keyed_hash(*parts):
    key = (DEDUP_SECRET or TOKEN or "dev").encode()
    message = "|".join(parts).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def check_duplicates(name_key, phone):
    name_hash = keyed_hash("name", name_key)
    phone_hash = keyed_hash("phone", phone)
    pair_hash = keyed_hash("pair", name_key, phone)

    with db() as conn:
        exact = conn.execute(
            "SELECT 1 FROM registrations WHERE pair_hash = ?", (pair_hash,)
        ).fetchone() is not None

        if exact:
            return True, [], (pair_hash, name_hash, phone_hash)

        same_name = conn.execute(
            "SELECT COUNT(*) FROM registrations WHERE name_hash = ?", (name_hash,)
        ).fetchone()[0]

        same_phone = conn.execute(
            "SELECT COUNT(*) FROM registrations WHERE phone_hash = ?", (phone_hash,)
        ).fetchone()[0]

    warnings = []
    if same_name:
        warnings.append("⚠️ يوجد تسجيل سابق بنفس الاسم برقم تواصل مختلف، يرجى المراجعة")
    if same_phone:
        warnings.append("ℹ️ هذا الرقم مسجل سابقاً لطالب آخر، وقد يكون لأخوين")

    return False, warnings, (pair_hash, name_hash, phone_hash)


def reserve_registration(pair_hash, name_hash, phone_hash):
    with db() as conn:
        cursor = conn.execute(
            "INSERT INTO registrations (pair_hash, name_hash, phone_hash, created_at, status) "
            "VALUES (?, ?, ?, ?, 'pending')",
            (pair_hash, name_hash, phone_hash,
             datetime.now(YEMEN_TZ).isoformat(timespec="seconds")),
        )
        return cursor.lastrowid


def set_message_id(reg_id, message_id):
    with db() as conn:
        conn.execute(
            "UPDATE registrations SET message_id = ? WHERE id = ?",
            (message_id, reg_id),
        )


def release_registration(reg_id):
    # نحذف السجل إذا فشل الإرسال حتى تنجح إعادة المحاولة
    try:
        with db() as conn:
            conn.execute("DELETE FROM registrations WHERE id = ?", (reg_id,))
    except sqlite3.Error as error:
        log.error("Failed to release registration: %s", error)


def review_registration(reg_id, decision, reviewer):
    """يرجع (تم_التحديث, الحالة_الحالية)."""
    with db() as conn:
        cursor = conn.execute(
            "UPDATE registrations SET status = ?, reviewed_at = ?, reviewed_by = ? "
            "WHERE id = ? AND status = 'pending'",
            (decision, datetime.now(YEMEN_TZ).isoformat(timespec="seconds"),
             reviewer, reg_id),
        )
        if cursor.rowcount:
            return True, decision

        row = conn.execute(
            "SELECT status FROM registrations WHERE id = ?", (reg_id,)
        ).fetchone()

    return False, (row["status"] if row else None)


def get_stats():
    today = datetime.now(YEMEN_TZ).strftime("%Y-%m-%d") + "%"

    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
        today_count = conn.execute(
            "SELECT COUNT(*) FROM registrations WHERE created_at LIKE ?", (today,)
        ).fetchone()[0]
        counts = {
            row["status"]: row["c"]
            for row in conn.execute(
                "SELECT status, COUNT(*) AS c FROM registrations GROUP BY status"
            )
        }

    return total, today_count, counts


def make_backup_copy():
    backup_path = "/tmp/registrations-backup.db"

    if os.path.exists(backup_path):
        os.remove(backup_path)

    source = sqlite3.connect(DB_PATH)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()

    return backup_path


# ===== الحماية من الإساءة =====

def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.remote_addr or "unknown"


def is_rate_limited(ip):
    now = time.monotonic()

    with _hits_lock:
        if len(_hits) > 10000:
            _hits.clear()

        q = _hits[ip]

        while q and now - q[0] > RATE_WINDOW:
            q.popleft()

        if len(q) >= RATE_LIMIT:
            return True

        q.append(now)
        return False


# ===== التحقق من البيانات النصية =====

def clean_text(value):
    if value is None:
        return ""
    return " ".join(str(value).split())[:MAX_FIELD_LEN]


def normalize_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))

    if digits.startswith("967"):
        digits = digits[3:]
    if digits.startswith("0"):
        digits = digits[1:]

    return digits


def validate_registration(data):
    cleaned, errors = {}, {}

    for key, label in FIELD_LABELS:
        if key == "phone":
            continue

        cleaned[key] = clean_text(data.get(key))

        if not cleaned[key]:
            errors[key] = f"{label} مطلوب"

    name = cleaned.get("name", "")
    if name and (len(name.split()) < 3 or DIGIT_RE.search(name)):
        errors["name"] = "يرجى كتابة الاسم الرباعي كاملاً بدون أرقام"

    cleaned["phone"] = normalize_phone(data.get("phone"))

    if not cleaned["phone"]:
        errors["phone"] = "رقم الواتساب مطلوب"
    elif not PHONE_RE.fullmatch(cleaned["phone"]):
        errors["phone"] = "رقم الواتساب غير صحيح"

    stage = cleaned.get("stage", "")

    if stage and stage not in GRADES:
        errors["stage"] = "المرحلة غير صحيحة"
    elif stage and cleaned.get("grade") not in GRADES[stage]:
        errors["grade"] = "الصف لا يتوافق مع المرحلة المختارة"

    return cleaned, errors


def is_consent_given(value):
    return value in ("true", "on")


# ===== التحقق من الصور =====

def inspect_image(file, label):
    if not file or not file.filename:
        return None, f"{label} مطلوبة"

    content = file.read(MAX_IMAGE_SIZE + 1)
    file.seek(0)

    if not content:
        return None, f"{label} فارغة"

    if len(content) > MAX_IMAGE_SIZE:
        return None, f"حجم {label} أكبر من 5 ميغابايت"

    if content.startswith(b"\xff\xd8\xff"):
        mime, ext = "image/jpeg", "jpg"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, ext = "image/png", "png"
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        mime, ext = "image/webp", "webp"
    else:
        return None, "صيغة الصورة غير مدعومة. استخدم JPG أو PNG أو WEBP"

    return {"data": content, "mime": mime, "filename": f"image.{ext}"}, None


# ===== تيليجرام =====

def telegram_request(method, data=None, files=None):
    if not TOKEN:
        raise TelegramError("BOT_TOKEN missing")

    try:
        response = session.post(
            f"{API}/{method}",
            data=data,
            files=files,
            timeout=TELEGRAM_TIMEOUT,
        )
        result = response.json()
    except (requests.RequestException, ValueError) as error:
        raise TelegramError(str(error)) from error

    if not result.get("ok"):
        raise TelegramError(result.get("description", "Telegram error"))

    return result


def send_message(chat_id, text, reply_markup=None):
    data = {"chat_id": chat_id, "text": text[:4096]}

    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup)

    return telegram_request("sendMessage", data=data)["result"]


def edit_message(chat_id, message_id, text):
    telegram_request(
        "editMessageText",
        data={
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4096],
            "reply_markup": json.dumps({"inline_keyboard": []}),
        },
    )


def answer_callback(callback_id, text, alert=False):
    telegram_request(
        "answerCallbackQuery",
        data={
            "callback_query_id": callback_id,
            "text": text[:200],
            "show_alert": "true" if alert else "false",
        },
    )


def send_photo(chat_id, image, caption):
    telegram_request(
        "sendPhoto",
        data={"chat_id": chat_id, "caption": caption[:1024]},
        files={"photo": (image["filename"], image["data"], image["mime"])},
    )


def send_backup_file(chat_id):
    path = make_backup_copy()

    with open(path, "rb") as file:
        telegram_request(
            "sendDocument",
            data={"chat_id": chat_id, "caption": "نسخة احتياطية من قاعدة التسجيلات"},
            files={"document": ("registrations-backup.db", file, "application/octet-stream")},
        )


# ===== الأوامر والأزرار =====

def review_keyboard(reg_id):
    return {
        "inline_keyboard": [[
            {"text": "✅ قبول", "callback_data": f"approve:{reg_id}"},
            {"text": "❌ رفض", "callback_data": f"reject:{reg_id}"},
        ]]
    }


def handle_callback(callback):
    callback_id = callback["id"]
    user = callback.get("from", {})
    user_id = user.get("id")
    reviewer = user.get("first_name") or str(user_id)

    if user_id not in ADMIN_IDS:
        answer_callback(callback_id, "هذا الإجراء للمشرفين فقط", alert=True)
        return

    match = re.fullmatch(r"(approve|reject):(\d+)", callback.get("data", ""))
    if not match:
        answer_callback(callback_id, "إجراء غير معروف", alert=True)
        return

    decision = "approved" if match.group(1) == "approve" else "rejected"
    reg_id = int(match.group(2))

    updated, current = review_registration(reg_id, decision, reviewer)

    if not updated:
        label = STATUS_LABELS.get(current, "غير معروف")
        answer_callback(callback_id, f"تمت مراجعة هذا التسجيل مسبقاً: {label}", alert=True)
        return

    message = callback.get("message", {})
    original = message.get("text", "")
    new_text = original.replace(PENDING_LINE, f"📌 الحالة: {STATUS_LABELS[decision]}")
    new_text += f"\n👤 المراجع: {reviewer}"

    try:
        edit_message(message["chat"]["id"], message["message_id"], new_text)
    except (TelegramError, KeyError) as error:
        log.error("Could not edit review message: %s", error)

    answer_callback(callback_id, f"تم تسجيل الحالة: {STATUS_LABELS[decision]}")


def handle_admin_command(chat_id, command):
    if command == "/stats":
        total, today, counts = get_stats()
        text = (
            "📊 إحصائيات التسجيل\n\n"
            f"الإجمالي: {total}\n"
            f"اليوم: {today}\n\n"
            f"قيد المراجعة: {counts.get('pending', 0)}\n"
            f"مقبول: {counts.get('approved', 0)}\n"
            f"مرفوض: {counts.get('rejected', 0)}\n"
            f"مسجل سابقاً: {counts.get('legacy', 0)}"
        )
        send_message(chat_id, text)
        return True

    if command == "/backup":
        send_backup_file(chat_id)
        return True

    if command in ("/help", "/start"):
        send_message(
            chat_id,
            "أوامر المشرفين:\n"
            "/stats: عرض الإحصائيات\n"
            "/backup: إرسال نسخة من قاعدة البيانات\n\n"
            "كل تسجيل جديد يصل مع زري القبول والرفض."
        )
        return True

    return False


# ===== CORS =====

@app.after_request
def add_cors_headers(response):
    if request.path == "/register":
        origin = request.headers.get("Origin")

        if origin == ALLOWED_ORIGIN:
            response.headers["Access-Control-Allow-Origin"] = origin

        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Max-Age"] = "86400"
        response.headers["Vary"] = "Origin"

    return response


@app.errorhandler(413)
def payload_too_large(_error):
    return jsonify(ok=False, error="payload_too_large"), 413


# ===== المسارات =====

@app.route("/")
@app.route("/healthz")
def home():
    return jsonify(ok=True, service="TaizEducation Bot")


@app.route("/register", methods=["POST", "OPTIONS"])
def register():
    if request.method == "OPTIONS":
        return "", 204

    if is_rate_limited(client_ip()):
        return jsonify(ok=False, error="too_many_requests"), 429

    if not TOKEN or not CHAT_ID:
        log.error("BOT_TOKEN or CHAT_ID is missing")
        return jsonify(ok=False, error="server_not_configured"), 500

    form = request.form

    if not is_consent_given(form.get("consent")):
        return jsonify(ok=False, error="consent_required"), 400

    fields, errors = validate_registration(form)

    personal_photo, photo_error = inspect_image(
        request.files.get("personal_photo"), "الصورة الشخصية"
    )
    if photo_error:
        errors["personal_photo"] = photo_error

    certificate = None
    if fields.get("stage") == SECONDARY:
        certificate, certificate_error = inspect_image(
            request.files.get("certificate"), "صورة شهادة الصف التاسع"
        )
        if certificate_error:
            errors["certificate"] = certificate_error

    if errors:
        return jsonify(ok=False, errors=errors), 400

    name_key = normalize_name(fields["name"])

    with _registration_lock:
        exact, warnings, hashes = check_duplicates(name_key, fields["phone"])

        if exact:
            return jsonify(
                ok=False,
                error="duplicate",
                errors={
                    "name": "هذا الطالب مسجل مسبقاً بنفس الاسم والرقم",
                    "phone": "هذا الرقم مسجل مسبقاً مع هذا الاسم",
                },
            ), 409

        reg_id = reserve_registration(*hashes)

        try:
            # الصور أولاً، ثم رسالة البيانات بأزرار المراجعة تحتها
            send_photo(
                CHAT_ID,
                personal_photo,
                f"🖼️ الصورة الشخصية\nالطالب: {fields['name']}",
            )

            if certificate:
                send_photo(
                    CHAT_ID,
                    certificate,
                    f"📄 شهادة الصف التاسع\nالطالب: {fields['name']}",
                )

            now = datetime.now(YEMEN_TZ).strftime("%Y-%m-%d %H:%M")
            lines = [f"{label}: {fields[key]}" for key, label in FIELD_LABELS]

            summary = (
                f"📚 تسجيل طالب جديد\n🆔 رقم التسجيل: #{reg_id}\n\n"
                + "\n".join(lines)
                + f"\n\n🕒 {now}"
                + f"\n{PENDING_LINE}"
            )

            if warnings:
                summary += "\n\n" + "\n".join(warnings)

            result = send_message(CHAT_ID, summary, reply_markup=review_keyboard(reg_id))
            set_message_id(reg_id, result.get("message_id"))

        except TelegramError as error:
            log.error("Telegram send failed: %s", error)
            release_registration(reg_id)
            return jsonify(ok=False, error="telegram_failed"), 502

    log.info("Registration #%s received", reg_id)
    return jsonify(ok=True)


# ===== استقبال تحديثات تلجرام =====

@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")

    if not WEBHOOK_SECRET or not hmac.compare_digest(received, WEBHOOK_SECRET):
        return "forbidden", 403

    update = request.get_json(silent=True) or {}

    # ضغط زر القبول أو الرفض
    if "callback_query" in update:
        try:
            handle_callback(update["callback_query"])
        except (TelegramError, sqlite3.Error) as error:
            log.error("Callback handling failed: %s", error)
        return jsonify(ok=True)

    message = update.get("message")
    if not message:
        return jsonify(ok=True)

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    user_id = message.get("from", {}).get("id")
    text = (message.get("text") or "").strip()

    try:
        # الأوامر الإدارية للمشرفين فقط
        if text.startswith("/") and user_id in ADMIN_IDS:
            command = text.split()[0].split("@")[0].lower()
            if handle_admin_command(chat_id, command):
                return jsonify(ok=True)

        if chat.get("type") == "private":
            if text == "/start":
                reply = (
                    "أهلاً بك في بوت تسجيل الطلاب 📚\n\n"
                    "هذا البوت مخصص لاستقبال التسجيلات التعليمية."
                )
            else:
                reply = "وصلت رسالتك، شكراً لتواصلك معنا 📚"

            send_message(chat_id, reply)

    except (TelegramError, sqlite3.Error) as error:
        log.error("Message handling failed: %s", error)

    return jsonify(ok=True)


# ===== الإعداد عند التشغيل =====

def configure_webhook():
    if not TOKEN or not PUBLIC_URL:
        log.warning("Webhook not configured: missing BOT_TOKEN or RENDER_EXTERNAL_URL")
        return

    if not WEBHOOK_SECRET:
        log.warning("WEBHOOK_SECRET is empty: webhook will reject all updates")
        return

    payload = {
        "url": PUBLIC_URL.rstrip("/") + "/telegram-webhook",
        "allowed_updates": ["message", "callback_query"],
        "secret_token": WEBHOOK_SECRET,
    }

    try:
        response = session.post(f"{API}/setWebhook", json=payload, timeout=20)
        result = response.json()

        if result.get("ok"):
            log.info("Telegram webhook configured")
        else:
            log.error("Webhook configuration failed: %s", result.get("description"))

    except (requests.RequestException, ValueError) as error:
        log.error("Webhook setup error: %s", error)


if not DEDUP_SECRET:
    log.warning("DEDUP_SECRET is empty: duplicate hashes depend on BOT_TOKEN")

if not ADMIN_IDS:
    log.warning("ADMIN_IDS is empty: review buttons and admin commands are disabled")

init_db()
configure_webhook()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
