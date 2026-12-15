import os
import sqlite3
import threading
import time
from flask import Flask, jsonify, request
import requests
from google import genai

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-4-carbon").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ALLOWED_USER_ID = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
GREEN_API_ID_INSTANCE = os.environ.get("GREEN_API_ID_INSTANCE", "").strip()
GREEN_API_TOKEN_INSTANCE = os.environ.get("GREEN_API_TOKEN_INSTANCE", "").strip()
DB_PATH = os.environ.get("DB_PATH", "/data/nikol.db").strip()

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                sender TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def save_message(channel: str, sender: str, role: str, content: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (channel, sender, role, content) VALUES (?, ?, ?, ?)",
            (channel, sender, role, content),
        )
        conn.commit()


def ask_gemini(prompt: str) -> str:
    if not gemini_client:
        return "GEMINI_API_KEY не задан."
    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
    )
    return (response.text or "").strip() or "Пустой ответ от модели."


def send_telegram_message(chat_id: str | int, text: str):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=20)


def send_whatsapp_message(chat_id: str, text: str):
    if not GREEN_API_ID_INSTANCE or not GREEN_API_TOKEN_INSTANCE:
        return
    url = (
        f"https://api.green-api.com/waInstance{GREEN_API_ID_INSTANCE}"
        f"/sendMessage/{GREEN_API_TOKEN_INSTANCE}"
    )
    requests.post(url, json={"chatId": chat_id, "message": text}, timeout=20)


def handle_telegram_update(update: dict):
    message = update.get("message") or update.get("edited_message")
    if not message:
        return
    from_user = message.get("from") or {}
    user_id = str(from_user.get("id", ""))
    chat_id = (message.get("chat") or {}).get("id")
    text = (message.get("text") or "").strip()

    if not text or chat_id is None:
        return

    if TELEGRAM_ALLOWED_USER_ID and user_id != TELEGRAM_ALLOWED_USER_ID:
        send_telegram_message(chat_id, "Доступ ограничен.")
        return

    save_message("telegram", user_id, "user", text)

    # Команда пересылки в WhatsApp: /wa 77001234567 текст сообщения
    if text.startswith("/wa "):
        parts = text.split(" ", 2)
        if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
            send_telegram_message(chat_id, "Формат: /wa <номер_без_+> <текст>")
            return
        phone = "".join(ch for ch in parts[1] if ch.isdigit())
        wa_text = parts[2].strip()
        wa_chat_id = f"{phone}@c.us"
        send_whatsapp_message(wa_chat_id, wa_text)
        save_message("whatsapp", wa_chat_id, "assistant", wa_text)
        send_telegram_message(chat_id, f"Отправлено в WhatsApp ({phone}).")
        return

    reply = ask_gemini(text)
    save_message("telegram", user_id, "assistant", reply)
    send_telegram_message(chat_id, reply)


def telegram_polling_loop():
    if not TELEGRAM_BOT_TOKEN:
        return
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            resp = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                params=params,
                timeout=40,
            )
            data = resp.json()
            if data.get("ok"):
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    handle_telegram_update(upd)
        except Exception as exc:
            print(f"[Telegram polling error] {exc}", flush=True)
            time.sleep(5)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "model": GEMINI_MODEL, "db_path": DB_PATH})


@app.route("/whatsapp/webhook", methods=["POST"])
def whatsapp_webhook():
    payload = request.get_json(silent=True) or {}
    if payload.get("typeWebhook") == "incomingMessageReceived":
        sender_data = payload.get("senderData") or {}
        msg_data = payload.get("messageData") or {}
        sender = sender_data.get("sender", "")
        text_data = msg_data.get("textMessageData") or {}
        text = (text_data.get("textMessage") or "").strip()
        if text:
            save_message("whatsapp", sender, "user", text)
            reply = ask_gemini(text)
            save_message("whatsapp", sender, "assistant", reply)
            if sender:
                send_whatsapp_message(sender, reply)
    return jsonify({"status": "ok"})


init_db()
if TELEGRAM_BOT_TOKEN:
    threading.Thread(target=telegram_polling_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
