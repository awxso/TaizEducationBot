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
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # أقصى حجم للطلب: 16 كيلوبايت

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
    # Render يمرر عنوان الزائر في X-Forwarded-For
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or request.remote_addr or "unknown"


def is_rate_limited(ip):
    now = time.monotonic()
    with _hits_lock:
        if len(_hits) > 10000:  # تنظيف الذاكرة إذا كبرت
            _hits.clear()

        q = _hits[ip]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()

        if len(q) >= RATE_LIMIT:
            return True

        q.append(now)
        return False


# ===== أدوات التحقق =====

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


# ===== تيليجرام =====

def send_message(chat_id, text):
    try:
        response = session.post(
            f"{API}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4096]},
            timeout=20,
        )
        result = response.json()
    except (requests.RequestException, ValueError) as error:
        raise TelegramError(str(error)) from error

    if not result.get("ok"):
        raise TelegramError(result.get("description", "unknown error"))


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

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="invalid_json"), 400

    if data.get("consent") is not True:
        return jsonify(ok=False, error="consent_required"), 400

    fields, errors = validate_registration(data)
    if errors:
        return jsonify(ok=False, errors=errors), 400

    if not TOKEN or not CHAT_ID:
        log.error("BOT_TOKEN or CHAT_ID is missing")
        return jsonify(ok=False, error="server_not_configured"), 500

    now = datetime.now(YEMEN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [f"{label}: {fields[key]}" for key, label in FIELD_LABELS]
    message = "📚 تسجيل طالب جديد\n\n" + "\n".join(lines) + f"\n\n🕒 {now}"

    try:
        send_message(CHAT_ID, message)
    except TelegramError as error:
        log.error("Failed to send registration: %s", error)
        return jsonify(ok=False, error="telegram_failed"), 502

    log.info("Registration received")  # لا نسجل بيانات الطالب
    return jsonify(ok=True)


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


# ===== ضبط الـ Webhook =====

def configure_webhook():
    if not TOKEN or not PUBLIC_URL:
        log.warning("Webhook not configured: missing BOT_TOKEN or RENDER_EXTERNAL_URL")
        return

    if not WEBHOOK_SECRET:
        log.warning("WEBHOOK_SECRET is empty: webhook will reject all updates")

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