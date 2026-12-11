import os
import re
import hmac
import logging
import threading
import time
from collections import defaultdict, deque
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

API = f"https://api.telegram.org/bot{TOKEN}"
YEMEN_TZ = timezone(timedelta(hours=3))

MAX_FIELD_LEN = 200
MAX_IMAGE_SIZE = 5 * 1024 * 1024
TELEGRAM_TIMEOUT = 40

RATE_LIMIT = 5        # أقصى عدد طلبات تسجيل
RATE_WINDOW = 60      # خلال هذه المدة بالثواني

PHONE_RE = re.compile(r"^7\d{8}$")
DIGIT_RE = re.compile(r"\d")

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

session = requests.Session()
_hits = defaultdict(deque)
_hits_lock = threading.Lock()


class TelegramError(Exception):
    pass


# ===== الحماية من الإساءة =====

def client_ip():
    # Render يضيف عنوان الزائر الحقيقي في نهاية القائمة، والبداية يمكن تزويرها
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
    # الـ checkbox يرسل "on" افتراضياً، وقد نرسل "true" من الواجهة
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


def send_message(chat_id, text):
    telegram_request(
        "sendMessage",
        data={"chat_id": chat_id, "text": text[:4096]},
    )


def send_photo(chat_id, image, caption):
    telegram_request(
        "sendPhoto",
        data={"chat_id": chat_id, "caption": caption[:1024]},
        files={"photo": (image["filename"], image["data"], image["mime"])},
    )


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

    # الصورة الشخصية مطلوبة لكل الطلاب
    personal_photo, photo_error = inspect_image(
        request.files.get("personal_photo"), "الصورة الشخصية"
    )
    if photo_error:
        errors["personal_photo"] = photo_error

    # شهادة التاسع مطلوبة لطلاب الثانوية فقط
    certificate = None
    if fields.get("stage") == SECONDARY:
        certificate, certificate_error = inspect_image(
            request.files.get("certificate"), "صورة شهادة الصف التاسع"
        )
        if certificate_error:
            errors["certificate"] = certificate_error

    if errors:
        return jsonify(ok=False, errors=errors), 400

    now = datetime.now(YEMEN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [f"{label}: {fields[key]}" for key, label in FIELD_LABELS]
    summary = (
        "📚 تسجيل طالب جديد\n\n"
        + "\n".join(lines)
        + f"\n\n🕒 {now}"
        + "\n📌 الحالة: قيد المراجعة"
    )

    try:
        # نرسل البيانات أولاً ثم الصور تحتها
        send_message(CHAT_ID, summary)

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

    except TelegramError as error:
        log.error("Telegram send failed: %s", error)
        return jsonify(ok=False, error="telegram_failed"), 502

    # لا نسجل أسماء الطلاب ولا بياناتهم في السجلات
    log.info("Registration received")
    return jsonify(ok=True)


# ===== استقبال رسائل البوت =====

@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")

    if not WEBHOOK_SECRET or not hmac.compare_digest(received, WEBHOOK_SECRET):
        return "forbidden", 403

    update = request.get_json(silent=True) or {}
    message = update.get("message")

    if message and message.get("chat", {}).get("type") == "private":
        chat_id = message["chat"]["id"]
        text = (message.get("text") or "").strip()

        if text == "/start":
            reply = (
                "أهلاً بك في بوت تسجيل الطلاب 📚\n\n"
                "هذا البوت مخصص لاستقبال التسجيلات التعليمية."
            )
        else:
            reply = "وصلت رسالتك، شكراً لتواصلك معنا 📚"

        try:
            send_message(chat_id, reply)
        except TelegramError as error:
            log.error("Webhook reply failed: %s", error)

    # نرجع 200 دائماً حتى لا يعيد تيليجرام إرسال التحديث
    return jsonify(ok=True)


# ===== ضبط Webhook عند التشغيل =====

def configure_webhook():
    if not TOKEN or not PUBLIC_URL:
        log.warning("Webhook not configured: missing BOT_TOKEN or RENDER_EXTERNAL_URL")
        return

    if not WEBHOOK_SECRET:
        log.warning("WEBHOOK_SECRET is empty: webhook will reject all updates")
        return

    payload = {
        "url": PUBLIC_URL.rstrip("/") + "/telegram-webhook",
        "allowed_updates": ["message"],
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


configure_webhook()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
