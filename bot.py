import os
import re
import hmac
import hashlib
import json
import logging
import threading
import time
import unicodedata
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import requests
import psycopg2
import psycopg2.extras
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

# رابط قاعدة البيانات الدائمة (PostgreSQL)
DATABASE_URL = os.environ.get("DATABASE_URL", "")

# مفتاح ثابت لتجزئة الأسماء والأرقام. لا تغيّره بعد بدء التسجيل
DEDUP_SECRET = os.environ.get("DEDUP_SECRET", "")

API = f"https://api.telegram.org/bot{TOKEN}"
YEMEN_TZ_NAME = "Asia/Aden"
YEMEN_TZ = timezone(timedelta(hours=3))

MAX_FIELD_LEN = 200
MAX_IMAGE_SIZE = 5 * 1024 * 1024
TELEGRAM_TIMEOUT = 40

RATE_LIMIT = 5
RATE_WINDOW = 60

STATUS_LIMIT = 10
STATUS_WINDOW = 600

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
}

# أسباب الرفض الجاهزة: المفتاح يُكتب في الأمر أو يُرسل في زر تلجرام، والنص يظهر للطالب
REJECT_REASONS = {
    "photo": "الصورة الشخصية غير واضحة، يرجى رفع صورة واضحة للوجه",
    "notperson": "الصورة المرفوعة ليست لوجه إنسان، يرجى رفع صورة شخصية حقيقية للطالب",
    "ai": "الصورة الشخصية معدلة بالذكاء الاصطناعي أو بفلتر، يرجى رفع صورة حقيقية وواضحة",
    "cert": "صورة شهادة الصف التاسع غير واضحة، يرجى رفع صورة أوضح",
    "seat": "رقم الجلوس غير ظاهر في صورة الشهادة",
    "data": "البيانات المكتوبة لا تطابق المرفقات",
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
_status_hits = defaultdict(deque)
_hits_lock = threading.Lock()

# قفل يحمي فحص التكرار والتسجيل معاً
_registration_lock = threading.Lock()


class TelegramError(Exception):
    pass


# ===== قاعدة البيانات (PostgreSQL) =====

@contextmanager
def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is missing")

    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
                yield cur
    finally:
        conn.close()


def init_db():
    with db() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS registrations (
                id SERIAL PRIMARY KEY,
                pair_hash TEXT NOT NULL UNIQUE,
                name_hash TEXT NOT NULL,
                phone_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                status TEXT NOT NULL DEFAULT 'pending',
                message_id BIGINT,
                reviewed_at TIMESTAMPTZ,
                reviewed_by TEXT,
                reject_reason TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_name ON registrations(name_hash)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_phone ON registrations(phone_hash)")


def check_duplicates(name_key, phone):
    name_hash = keyed_hash("name", name_key)
    phone_hash = keyed_hash("phone", phone)
    pair_hash = keyed_hash("pair", name_key, phone)

    with db() as cur:
        cur.execute("SELECT status FROM registrations WHERE pair_hash = %s", (pair_hash,))
        row = cur.fetchone()

        cur.execute(
            "SELECT COUNT(*) AS c FROM registrations WHERE name_hash = %s AND status <> 'rejected'",
            (name_hash,),
        )
        same_name = cur.fetchone()["c"]

        cur.execute(
            "SELECT COUNT(*) AS c FROM registrations WHERE phone_hash = %s AND status <> 'rejected'",
            (phone_hash,),
        )
        same_phone = cur.fetchone()["c"]

    warnings = []
    if same_name:
        warnings.append("⚠️ يوجد تسجيل سابق بنفس الاسم برقم تواصل مختلف، يرجى المراجعة")
    if same_phone:
        warnings.append("ℹ️ هذا الرقم مسجل سابقاً لطالب آخر، وقد يكون لأخوين")

    existing_status = row["status"] if row else None
    return existing_status, warnings, (pair_hash, name_hash, phone_hash)


def delete_rejected_by_pair(pair_hash):
    with db() as cur:
        cur.execute(
            "DELETE FROM registrations WHERE pair_hash = %s AND status = 'rejected'",
            (pair_hash,),
        )


def reserve_registration(pair_hash, name_hash, phone_hash):
    with db() as cur:
        cur.execute(
            "INSERT INTO registrations (pair_hash, name_hash, phone_hash, status) "
            "VALUES (%s, %s, %s, 'pending') RETURNING id",
            (pair_hash, name_hash, phone_hash),
        )
        return cur.fetchone()["id"]


def set_message_id(reg_id, message_id):
    with db() as cur:
        cur.execute(
            "UPDATE registrations SET message_id = %s WHERE id = %s",
            (message_id, reg_id),
        )


def release_registration(reg_id):
    # نحذف السجل إذا فشل الإرسال حتى تنجح إعادة المحاولة
    try:
        with db() as cur:
            cur.execute("DELETE FROM registrations WHERE id = %s", (reg_id,))
    except psycopg2.Error as error:
        log.error("Failed to release registration: %s", error)


def get_row(reg_id):
    with db() as cur:
        cur.execute(
            "SELECT id, status, message_id, reject_reason FROM registrations WHERE id = %s",
            (reg_id,),
        )
        return cur.fetchone()


def review_registration(reg_id, decision, reviewer, reason=None):
    """يرجع True إذا تم التحديث، وFalse إذا لم يكن السجل قيد المراجعة."""
    with db() as cur:
        cur.execute(
            "UPDATE registrations SET status = %s, reviewed_at = now(), "
            "reviewed_by = %s, reject_reason = %s "
            "WHERE id = %s AND status = 'pending' RETURNING id",
            (decision, reviewer, reason, reg_id),
        )
        return cur.fetchone() is not None


def set_decision(reg_id, decision, reviewer, reason=None):
    """يغيّر القرار في أي وقت، حتى لو سبق اتخاذه."""
    with db() as cur:
        cur.execute(
            "UPDATE registrations SET status = %s, reviewed_at = now(), "
            "reviewed_by = %s, reject_reason = %s WHERE id = %s RETURNING id",
            (decision, reviewer, reason, reg_id),
        )
        return cur.fetchone() is not None


def set_reject_reason(message_id, reason):
    with db() as cur:
        cur.execute(
            "UPDATE registrations SET reject_reason = %s "
            "WHERE message_id = %s AND status = 'rejected' "
            "AND (reject_reason IS NULL OR reject_reason = '') RETURNING id",
            (reason, message_id),
        )
        return cur.fetchone() is not None


def find_status(name_key, phone):
    pair_hash = keyed_hash("pair", name_key, phone)

    with db() as cur:
        cur.execute(
            "SELECT id, status, reject_reason FROM registrations WHERE pair_hash = %s",
            (pair_hash,),
        )
        return cur.fetchone()


def get_stats():
    with db() as cur:
        cur.execute("SELECT COUNT(*) AS c FROM registrations")
        total = cur.fetchone()["c"]

        cur.execute(
            "SELECT COUNT(*) AS c FROM registrations "
            f"WHERE (created_at AT TIME ZONE '{YEMEN_TZ_NAME}')::date "
            f"= (now() AT TIME ZONE '{YEMEN_TZ_NAME}')::date"
        )
        today = cur.fetchone()["c"]

        cur.execute("SELECT status, COUNT(*) AS c FROM registrations GROUP BY status")
        counts = {row["status"]: row["c"] for row in cur.fetchall()}

    return total, today, counts


# ===== التجزئة والتطبيع =====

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


# ===== الحماية من الإساءة =====

def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.remote_addr or "unknown"


def is_rate_limited(ip, store, limit, window):
    now = time.monotonic()

    with _hits_lock:
        if len(store) > 10000:
            store.clear()

        q = store[ip]

        while q and now - q[0] > window:
            q.popleft()

        if len(q) >= limit:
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


def edit_reply_markup(chat_id, message_id, markup):
    telegram_request(
        "editMessageReplyMarkup",
        data={
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": json.dumps(markup),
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


# ===== أزرار المراجعة =====

def review_keyboard(reg_id):
    return {
        "inline_keyboard": [[
            {"text": "✅ قبول", "callback_data": f"approve:{reg_id}"},
            {"text": "❌ رفض", "callback_data": f"reject:{reg_id}"},
        ]]
    }


def reason_keyboard(reg_id):
    return {
        "inline_keyboard": [
            [{"text": "📷 الصورة الشخصية غير واضحة", "callback_data": f"rej:{reg_id}:photo"}],
            [{"text": "🚫 الصورة ليست لوجه إنسان", "callback_data": f"rej:{reg_id}:notperson"}],
            [{"text": "🪄 الصورة معدلة بفلتر أو ذكاء اصطناعي", "callback_data": f"rej:{reg_id}:ai"}],
            [{"text": "📄 شهادة التاسع غير واضحة", "callback_data": f"rej:{reg_id}:cert"}],
            [{"text": "🔢 رقم الجلوس غير ظاهر", "callback_data": f"rej:{reg_id}:seat"}],
            [{"text": "✏️ البيانات غير مطابقة", "callback_data": f"rej:{reg_id}:data"}],
            [{"text": "✍️ سبب آخر (اكتبه بالرد)", "callback_data": f"custom:{reg_id}"}],
            [{"text": "↩️ رجوع", "callback_data": f"back:{reg_id}"}],
        ]
    }


def rebuild_review_text(original, status_label, reason=None, reviewer=None):
    lines = original.split("\n")
    existing_reviewer = None

    for line in lines:
        if line.startswith("👤 المراجع:"):
            existing_reviewer = line.split(":", 1)[1].strip()

    kept = [
        line for line in lines
        if not line.startswith(("📌 الحالة:", "📝 سبب الرفض:", "👤 المراجع:"))
    ]

    while kept and not kept[-1].strip():
        kept.pop()

    kept.append(f"📌 الحالة: {status_label}")

    if reason:
        kept.append(f"📝 سبب الرفض: {reason}")

    final_reviewer = reviewer or existing_reviewer
    if final_reviewer:
        kept.append(f"👤 المراجع: {final_reviewer}")

    return "\n".join(kept)


# ===== معالجة القرارات من الأزرار =====

def apply_decision(callback_id, message, reviewer, reg_id, decision, reason, answer_text):
    if not review_registration(reg_id, decision, reviewer, reason):
        answer_callback(callback_id, "تمت مراجعة هذا التسجيل مسبقاً", alert=True)
        return

    try:
        new_text = rebuild_review_text(
            message.get("text", ""),
            STATUS_LABELS[decision],
            reason=reason,
            reviewer=reviewer,
        )
        edit_message(message["chat"]["id"], message["message_id"], new_text)
    except (TelegramError, KeyError) as error:
        log.error("Could not edit review message: %s", error)

    answer_callback(callback_id, answer_text)


def handle_callback(callback):
    callback_id = callback["id"]
    user = callback.get("from", {})
    user_id = user.get("id")
    reviewer = user.get("first_name") or str(user_id)
    message = callback.get("message", {})
    data = callback.get("data", "")

    if user_id not in ADMIN_IDS:
        answer_callback(callback_id, "هذا الإجراء للمشرفين فقط", alert=True)
        return

    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")

    approve = re.fullmatch(r"approve:(\d+)", data)
    reject = re.fullmatch(r"reject:(\d+)", data)
    back = re.fullmatch(r"back:(\d+)", data)
    reason_code = re.fullmatch(r"rej:(\d+):(\w+)", data)
    custom = re.fullmatch(r"custom:(\d+)", data)

    if approve:
        reg_id = int(approve.group(1))
    elif reject:
        reg_id = int(reject.group(1))
    elif back:
        reg_id = int(back.group(1))
    elif reason_code:
        reg_id = int(reason_code.group(1))
    elif custom:
        reg_id = int(custom.group(1))
    else:
        answer_callback(callback_id, "إجراء غير معروف", alert=True)
        return

    row = get_row(reg_id)

    if row is None:
        answer_callback(
            callback_id,
            "هذا التسجيل غير موجود في قاعدة البيانات، يرجى مراجعته يدوياً",
            alert=True,
        )
        return

    # نتأكد أن الزر يخص الرسالة نفسها التي سُجّل بها هذا الطلب
    if row["message_id"] is not None and row["message_id"] != message_id:
        answer_callback(callback_id, "هذا الزر لا يخص هذا التسجيل", alert=True)
        return

    if row["status"] != "pending":
        label = STATUS_LABELS.get(row["status"], row["status"])
        answer_callback(callback_id, f"تمت مراجعة هذا التسجيل مسبقاً: {label}", alert=True)
        return

    if approve:
        apply_decision(
            callback_id, message, reviewer, reg_id,
            "approved", None, "تم قبول التسجيل ✅",
        )

    elif reject:
        edit_reply_markup(chat_id, message_id, reason_keyboard(reg_id))
        answer_callback(callback_id, "اختر سبب الرفض")

    elif back:
        edit_reply_markup(chat_id, message_id, review_keyboard(reg_id))
        answer_callback(callback_id, "تم الرجوع")

    elif reason_code:
        code = reason_code.group(2)

        if code not in REJECT_REASONS:
            answer_callback(callback_id, "سبب غير معروف", alert=True)
            return

        apply_decision(
            callback_id, message, reviewer, reg_id,
            "rejected", REJECT_REASONS[code], "تم رفض التسجيل مع السبب",
        )

    elif custom:
        apply_decision(
            callback_id, message, reviewer, reg_id,
            "rejected", None,
            "تم الرفض. اكتب السبب بالرد على رسالة التسجيل",
        )


def handle_reason_reply(message):
    """يحفظ سبب الرفض المكتوب بالرد على رسالة تسجيل مرفوضة."""
    reply = message.get("reply_to_message")
    reason = (message.get("text") or "").strip()[:300]

    if not reply or not reason:
        return False

    reply_message_id = reply.get("message_id")
    chat_id = reply.get("chat", {}).get("id")

    if not set_reject_reason(reply_message_id, reason):
        return False

    new_text = rebuild_review_text(
        reply.get("text", ""),
        STATUS_LABELS["rejected"],
        reason=reason,
    )

    try:
        edit_message(chat_id, reply_message_id, new_text)
    except TelegramError as error:
        log.error("Could not save rejection reason: %s", error)

    return True


# ===== أوامر المشرفين =====

def handle_admin_command(chat_id, text, reviewer):
    parts = text.split()
    command = parts[0].split("@")[0].lower()
    args = parts[1:]

    if command == "/stats":
        total, today, counts = get_stats()
        send_message(
            chat_id,
            "📊 إحصائيات التسجيل\n\n"
            f"الإجمالي: {total}\n"
            f"اليوم: {today}\n\n"
            f"قيد المراجعة: {counts.get('pending', 0)}\n"
            f"مقبول: {counts.get('approved', 0)}\n"
            f"مرفوض: {counts.get('rejected', 0)}"
        )
        return True

    if command in ("/approve", "/reject"):
        if not args or not args[0].isdigit():
            send_message(
                chat_id,
                "الاستخدام:\n"
                "/approve رقم_التسجيل\n"
                "/reject رقم_التسجيل [سبب]\n\n"
                "مثال: /reject 12 notperson"
            )
            return True

        reg_id = int(args[0])

        if get_row(reg_id) is None:
            send_message(chat_id, f"لم يتم العثور على التسجيل #{reg_id}")
            return True

        if command == "/approve":
            set_decision(reg_id, "approved", reviewer)
            send_message(chat_id, f"تم قبول التسجيل #{reg_id} ✅")
            return True

        rest = args[1:]
        reason = None

        # إن كتبت مفتاح سبب جاهز نستخدم نصه، وإلا نأخذ النص الذي كتبته
        if rest and rest[0] in REJECT_REASONS:
            reason = REJECT_REASONS[rest[0]]
        elif rest:
            reason = " ".join(rest)[:300]

        set_decision(reg_id, "rejected", reviewer, reason)

        extra = f"\nالسبب: {reason}" if reason else ""
        send_message(chat_id, f"تم رفض التسجيل #{reg_id} ❌{extra}")
        return True

    if command in ("/help", "/start"):
        send_message(
            chat_id,
            "أوامر المشرفين:\n"
            "/stats: عرض الإحصائيات\n"
            "/approve رقم: قبول تسجيل\n"
            "/reject رقم [سبب]: رفض تسجيل\n\n"
            "أسباب جاهزة: photo, notperson, ai, cert, seat, data\n"
            "رقم التسجيل يظهر في الرسالة بعد علامة #"
        )
        return True

    return False


# ===== CORS =====

@app.after_request
def add_cors_headers(response):
    if request.path in ("/register", "/status"):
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


@app.errorhandler(psycopg2.Error)
def database_error(error):
    log.error("Database error: %s", error)
    return jsonify(ok=False, error="database_error"), 500


# ===== المسارات =====

@app.route("/")
@app.route("/healthz")
def home():
    return jsonify(ok=True, service="TaizEducation Bot")


@app.route("/register", methods=["POST", "OPTIONS"])
def register():
    if request.method == "OPTIONS":
        return "", 204

    if is_rate_limited(client_ip(), _hits, RATE_LIMIT, RATE_WINDOW):
        return jsonify(ok=False, error="too_many_requests"), 429

    if not TOKEN or not CHAT_ID or not DATABASE_URL:
        log.error("BOT_TOKEN, CHAT_ID or DATABASE_URL is missing")
        return jsonify(ok=False, error="server_not_configured"), 500

    form = request.form

    if not is_consent_given(form.get("consent")):
        return jsonify(ok=False, error="consent_required"), 400

    # إقرار الصورة الشخصية: إلزامي، ويُرجع الخطأ للحقل المعني في الاستمارة
    if not is_consent_given(form.get("photo_declaration")):
        return jsonify(
            ok=False,
            errors={"photoDeclaration": "يجب التأكيد أن الصورة حقيقية وغير معدلة"},
        ), 400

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
        existing_status, warnings, hashes = check_duplicates(name_key, fields["phone"])

        if existing_status and existing_status != "rejected":
            return jsonify(
                ok=False,
                error="duplicate",
                errors={
                    "name": "هذا الطالب مسجل مسبقاً بنفس الاسم والرقم",
                    "phone": "هذا الرقم مسجل مسبقاً مع هذا الاسم",
                },
            ), 409

        # الطالب المرفوض يعيد التسجيل بعد تصحيح المرفقات، فنحذف سجله القديم
        if existing_status == "rejected":
            delete_rejected_by_pair(hashes[0])

        reg_id = reserve_registration(*hashes)

        try:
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

            now = datetime_now_yemen()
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


def datetime_now_yemen():
    return datetime.now(YEMEN_TZ).strftime("%Y-%m-%d %H:%M")


@app.route("/status", methods=["POST", "OPTIONS"])
def status_lookup():
    if request.method == "OPTIONS":
        return "", 204

    if is_rate_limited(client_ip(), _status_hits, STATUS_LIMIT, STATUS_WINDOW):
        return jsonify(ok=False, error="too_many_requests"), 429

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="invalid_json"), 400

    name = clean_text(data.get("name"))
    phone = normalize_phone(data.get("phone"))

    if len(name.split()) < 3 or not PHONE_RE.fullmatch(phone):
        return jsonify(ok=False, error="invalid_input"), 400

    row = find_status(normalize_name(name), phone)

    if not row:
        return jsonify(ok=True, found=False)

    response = {"ok": True, "found": True, "status": row["status"], "reg_id": row["id"]}

    if row["status"] == "rejected" and row["reject_reason"]:
        response["reason"] = row["reject_reason"]

    return jsonify(response)


# ===== استقبال تحديثات تلجرام =====

@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")

    if not WEBHOOK_SECRET or not hmac.compare_digest(received, WEBHOOK_SECRET):
        return "forbidden", 403

    update = request.get_json(silent=True) or {}

    if "callback_query" in update:
        try:
            handle_callback(update["callback_query"])
        except (TelegramError, psycopg2.Error, KeyError) as error:
            log.error("Callback handling failed: %s", error)
        return jsonify(ok=True)

    message = update.get("message")
    if not message:
        return jsonify(ok=True)

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    user = message.get("from", {})
    user_id = user.get("id")
    reviewer = user.get("first_name") or str(user_id)
    text = (message.get("text") or "").strip()

    try:
        if user_id in ADMIN_IDS:
            if message.get("reply_to_message") and text and not text.startswith("/"):
                if handle_reason_reply(message):
                    return jsonify(ok=True)

            if text.startswith("/"):
                if handle_admin_command(chat_id, text, reviewer):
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

    except (TelegramError, psycopg2.Error) as error:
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


if not DATABASE_URL:
    log.error("DATABASE_URL is empty: registrations and statuses will not work")
else:
    try:
        init_db()
        log.info("Database ready")
    except psycopg2.Error as error:
        log.error("Database initialization failed: %s", error)

if not DEDUP_SECRET:
    log.warning("DEDUP_SECRET is empty: duplicate hashes depend on BOT_TOKEN")

if not ADMIN_IDS:
    log.warning("ADMIN_IDS is empty: review buttons and admin commands are disabled")

configure_webhook()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
