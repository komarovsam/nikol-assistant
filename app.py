import os
import re
from flask import Flask, jsonify, request
import requests

app = Flask(__name__)

TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
OWNER_CHAT_ID = (
    os.getenv("TELEGRAM_ALLOWED_USER_ID")
    or os.getenv("OWNER_TELEGRAM_ID")
    or ""
).strip()

GREENAPI_ID = (
    os.getenv("GREEN_API_ID_INSTANCE")
    or os.getenv("GREENAPI_INSTANCE_ID")
    or ""
).strip()
GREENAPI_TOKEN = (
    os.getenv("GREEN_API_TOKEN_INSTANCE")
    or os.getenv("GREENAPI_TOKEN")
    or ""
).strip()


def normalize_wa_chat_id(phone_or_chat: str) -> str:
    raw = (phone_or_chat or "").strip()
    if "@g.us" in raw:
        return ""
    if "@c.us" in raw:
        digits = re.sub(r"\D", "", raw.split("@", 1)[0])
    else:
        digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return f"{digits}@c.us" if digits else ""


def tg_send(chat_id: str | int, text: str):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=(5, 20),
    )
    print(f"TG SEND: {r.status_code} {r.text}", flush=True)


def wa_send(chat_id: str, text: str) -> tuple[int, str]:
    if not GREENAPI_ID or not GREENAPI_TOKEN:
        return (0, "Не заданы GREEN_API_ID_INSTANCE / GREEN_API_TOKEN_INSTANCE")
    prefix = GREENAPI_ID[:4]
    base_url = f"https://{prefix}.api.green-api.com" if prefix else "https://api.green-api.com"
    url = f"{base_url}/waInstance{GREENAPI_ID}/sendMessage/{GREENAPI_TOKEN}"
    r = requests.post(
        url,
        json={"chatId": chat_id, "message": text},
        timeout=(5, 20),
    )
    print(f"WA SEND RESULT: {r.status_code} {r.text}", flush=True)
    return (r.status_code, r.text)


@app.get("/")
def home():
    return jsonify({"status": "ok", "bridge": "tg-wa"}), 200


@app.post("/telegram/webhook")
def telegram_webhook():
    data = request.get_json(silent=True) or {}
    msg = data.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return jsonify({"ok": True}), 200

    # Формат: wa 77768882509: текст сообщения
    m = re.match(r"^(?:wa|ватсап|whatsapp)\s+([+\d\s()-]+)\s*[:\-]\s*(.+)$", text, flags=re.I | re.S)
    if m:
        wa_id = normalize_wa_chat_id(m.group(1))
        body = m.group(2).strip()
        if not wa_id:
            tg_send(chat_id, "Неверный номер получателя для WhatsApp.")
            return jsonify({"ok": True}), 200
        status, resp_text = wa_send(wa_id, body)
        if status == 200:
            tg_send(chat_id, f"Отправлено в WhatsApp ({wa_id}): {body}")
        else:
            tg_send(chat_id, f"Ошибка отправки в WhatsApp ({status}): {resp_text}")
        return jsonify({"ok": True}), 200

    tg_send(chat_id, "Для отправки в WhatsApp напиши: wa 77768882509: текст")
    return jsonify({"ok": True}), 200


@app.post("/whatsapp/webhook")
def whatsapp_webhook():
    data = request.get_json(silent=True) or {}
    if data.get("typeWebhook") != "incomingMessageReceived":
        return jsonify({"ok": True}), 200

    sender_data = data.get("senderData") or {}
    msg_data = data.get("messageData") or {}
    chat_id = (sender_data.get("chatId") or "").strip()
    if "@g.us" in chat_id:
        return jsonify({"ok": True}), 200

    text = ((msg_data.get("textMessageData") or {}).get("textMessage") or "").strip()
    if not text:
        text = ((msg_data.get("extendedTextMessageData") or {}).get("text") or "").strip()

    if text and OWNER_CHAT_ID:
        tg_send(OWNER_CHAT_ID, f"WhatsApp от {chat_id}:\n{text}")
    return jsonify({"ok": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
