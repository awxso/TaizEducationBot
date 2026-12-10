import os
import re
import logging
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("taiz-bot")

# ===== الإعدادات من متغيرات البيئة =====
TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://awxso.github.io")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

API = f"https://api.telegram.org/bot{TOKEN}"
YEMEN_TZ = timezone(timedelta(hours=3))
MAX_FIELD_LEN = 200
PHONE_RE = re.compile(r"^7\d{8}$")

GRADES = {
    "التعليم الأساسي": {
        "الأول الأساسي", "الثاني الأساسي", "الثالث الأساسي",
        "الرابع الأساسي", "الخامس الأساسي", "السادس الأساسي",
        "السابع الأساسي", "الثامن الأساسي", "التاسع الأساسي",
    },
    "التعليم الثانوي": {"الأول الثانوي", "الثاني الثانوي", "الثالث الثانوي"},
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


class TelegramError(Exception):
    pass


# ===== أدوات مساعدة =====
def clean_text(value):
    """يزيل المسافات الزائدة ويحدد الطول الأقصى."""
    if value is None:
        return ""
    return " ".join(str(value).split())[:MAX_FIELD_LEN]


def normalize_phone(value):
    """يحوّل 0XXX أو +967XXX إلى 9 أرقام تبدأ بـ 7."""
    digits = re.sub(r"[\s\-()+]", "", str(value or ""))
    return re.sub(r"^967", "", digits)


def validate_registration(data):
    cleaned, errors = {}, {}

    for key, label in FIELD_LABELS:
        if key == "phone":
            continue
        cleaned[key] = clean_text(data.get(key))
        if not cleaned[key]:
            errors[key] = f"{label} مطلوب"

    if "name" not in errors and len(cleaned["name"].split()) < 3:
        errors["name"] = "يرجى كتابة الاسم الرباعي كاملاً"

    cleaned["phone"] = normalize_phone(data.get("phone"))
    if not cleaned["phone"]:
        errors["phone"] = "رقم الواتساب مطلوب"
    elif not PHONE_RE.match(cleaned["phone"]):
        errors["phone"] = "رقم الواتساب غير صحيح"

    stage = cleaned.get("stage", "")
    if stage and stage not in GRADES:
        errors["stage"] = "المرحلة غير صحيحة"
    elif stage and cleaned.get("grade") not in GRADES[stage]:
        errors["grade"] = "الصف لا يتوافق مع المرحلة المختارة"

    return cleaned, errors


def send_message(chat_id, text):
    try:
        r = session.post(
            f"{API}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4096]},
            timeout=20,
        )
        result = r.json()
    except (requests.RequestException, ValueError) as e:
        raise TelegramError(f"network: {e}") from e

    if not result.get("ok"):
        raise TelegramError(result.get("description", "unknown error"))


# ===== CORS: يسمح فقط لموقعك =====
@app.after_request
def add_cors_headers(response):
    if request.path == "/register":
        response.headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGIN
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Vary"] = "Origin"
    return response


# ===== المسارات =====
@app.route("/")
@app.route("/healthz")
def home():
    return jsonify(ok=True, service="TaizEducation Bot")


@app.route("/register", methods=["POST"])
def register():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="invalid_json"), 400

    fields, errors = validate_registration(data)
    if errors:
        return jsonify(ok=False, errors=errors), 400

    if not (TOKEN and CHAT_ID):
        log.error("BOT_TOKEN or CHAT_ID is missing")
        return jsonify(ok=False, error="server_not_configured"), 500

    now = datetime.now(YEMEN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [f"{label}: {fields[key]}" for key, label in FIELD_LABELS]
    message = "📚 تسجيل طالب جديد\n\n" + "\n".join(lines) + f"\n\n🕒 {now}"

    try:
        send_message(CHAT_ID, message)
    except TelegramError as e:
        log.error("Failed to send registration: %s", e)
        return jsonify(ok=False, error="telegram_failed"), 502

    log.info("Registration received")  # لا نسجل بيانات الطالب في السجلات
    return jsonify(ok=True)


@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return "forbidden", 403

    update = request.get_json(silent=True) or {}
    message = update.get("message")

    # نرد فقط على الرسائل الخاصة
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
        except TelegramError as e:
            log.error("Webhook reply failed: %s", e)

    # نرجع 200 دائماً حتى لا يعيد تلجرام إرسال التحديث بلا نهاية
    return jsonify(ok=True)


# ===== ضبط الـ Webhook عند التشغيل =====
def configure_webhook():
    if not (TOKEN and PUBLIC_URL):
        log.warning("Webhook not configured: missing BOT_TOKEN or RENDER_EXTERNAL_URL")
        return

    payload = {
        "url": PUBLIC_URL.rstrip("/") + "/telegram-webhook",
        "allowed_updates": ["message"],
    }
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET

    try:
        r = session.post(f"{API}/setWebhook", json=payload, timeout=20)
        log.info("setWebhook: %s", r.json().get("description", "ok"))
    except (requests.RequestException, ValueError) as e:
        log.error("setWebhook failed: %s", e)


configure_webhook()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
