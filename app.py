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
TELEGRAM_ALLOWED_USER_ID = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "957254500").strip()
GREEN_API_ID_INSTANCE = os.environ.get("GREEN_API_ID_INSTANCE", "720122849279").strip()
GREEN_API_TOKEN_INSTANCE = os.environ.get("GREEN_API_TOKEN_INSTANCE", "4d07b7443fd14d759c43941b6d1ddf2133cce41a73b94d4b3").strip()
GREEN_API_URL = os.environ.get("GREEN_API_URL", "https://7201.api.green-api.com").strip()
DB_PATH = os.environ.get("DB_PATH", "./nikol.db").strip()

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def save_message(channel: str, chat_id: str, role: str, content: str):
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT INTO messages (channel, chat_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (channel, chat_id, role, content, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def get_history(channel: str, chat_id: str, limit: int = 12):
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT role, content FROM messages WHERE channel = ? AND chat_id = ? ORDER BY id DESC LIMIT ?",
            (channel, chat_id, limit),
        ).fetchall()
    finally:
        conn.close()
    rows.reverse()
    return [{"role": r[0], "content": r[1]} for r in rows]


def ask_gemini(channel: str, chat_id: str, user_text: str) -> str:
    if not gemini_client:
        return "GEMINI_API_KEY не задан."
    history = get_history(channel, chat_id, limit=12)
    prompt_lines = [
        "Ты — Николь, полезный ИИ-ассистент. Отвечай кратко, чётко и по делу."
    ]
    for item in history:
        speaker = "Пользователь" if item["role"] == "user" else "Николь"
        prompt_lines.append(f"{speaker}: {item['content']}")
    prompt_lines.append(f"Пользователь: {user_text}")
    prompt_lines.append("Николь:")

    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents="\n".join(prompt_lines),
    )
    reply = (response.text or "").strip()
    return reply or "Не удалось сформировать ответ."


def send_telegram_message(chat_id: str, text: str):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=15)


def send_whatsapp_message(phone_or_chat: str, text: str):
    if not GREEN_API_ID_INSTANCE or not GREEN_API_TOKEN_INSTANCE:
        return "GREEN API не настроен."
    chat_id = phone_or_chat if "@" in phone_or_chat else f"{phone_or_chat}@c.us"
    base_url = GREEN_API_URL.rstrip("/") or "https://7201.api.green-api.com"
    url = (
        f"{base_url}/waInstance{GREEN_API_ID_INSTANCE}"
        f"/sendMessage/{GREEN_API_TOKEN_INSTANCE}"
    )
    resp = requests.post(url, json={"chatId": chat_id, "message": text}, timeout=15)
    print(f"WA SEND STATUS: {resp.status_code} BODY: {resp.text}", flush=True)
    if resp.ok:
        return f"Отправлено в WhatsApp ({chat_id})."
    return f"Ошибка отправки в WhatsApp: {resp.status_code} {resp.text}"


def extract_whatsapp_text(payload: dict) -> str:
    msg_data = payload.get("messageData") or {}
    msg_type = msg_data.get("typeMessage")
    if msg_type == "textMessage":
        return ((msg_data.get("textMessageData") or {}).get("textMessage") or "").strip()
    if msg_type == "extendedTextMessage":
        return ((msg_data.get("extendedTextMessageData") or {}).get("text") or "").strip()
    return ""


def process_telegram_update(payload: dict):
    message = payload.get("message") or payload.get("edited_message") or {}
    chat = message.get("chat") or {}
    from_user = message.get("from") or {}
    chat_id = str(chat.get("id", ""))
    user_id = str(from_user.get("id", ""))
    text = (message.get("text") or "").strip()

    if not chat_id or not text:
        return
    if TELEGRAM_ALLOWED_USER_ID and user_id != TELEGRAM_ALLOWED_USER_ID:
        send_telegram_message(chat_id, "Доступ запрещён.")
        return

    save_message("telegram", chat_id, "user", text)

    if text.startswith("/wa "):
        parts = text.split(" ", 2)
        if len(parts) < 3:
            reply = "Формат: /wa <номер_без_+> <текст>"
        else:
            reply = send_whatsapp_message(parts[1].strip(), parts[2].strip())
    else:
        reply = ask_gemini("telegram", chat_id, text)

    save_message("telegram", chat_id, "assistant", reply)
    send_telegram_message(chat_id, reply)


def process_whatsapp_update(payload: dict):
    try:
        webhook_type = payload.get("typeWebhook")
        if webhook_type != "incomingMessageReceived":
            print(f"WA SKIP typeWebhook={webhook_type}", flush=True)
            return
        sender_data = payload.get("senderData") or {}
        chat_id = str(sender_data.get("chatId") or "").strip()
        text = extract_whatsapp_text(payload)
        print(f"WA PARSED chat_id={chat_id!r} text={text!r}", flush=True)
        if not chat_id or not text:
            return

        save_message("whatsapp", chat_id, "user", text)
        reply = ask_gemini("whatsapp", chat_id, text)
        print(f"WA GEMINI REPLY: {reply!r}", flush=True)
        save_message("whatsapp", chat_id, "assistant", reply)
        send_whatsapp_message(chat_id, reply)
    except Exception as exc:
        print(f"WhatsApp webhook error: {exc}", flush=True)


@app.get("/")
@app.get("/health")
def health():
    return jsonify({"status": "ok", "db_path": DB_PATH})


@app.post("/telegram/webhook")
def telegram_webhook():
    payload = request.get_json(silent=True) or {}
    threading.Thread(target=process_telegram_update, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/whatsapp/webhook")
def whatsapp_webhook():
    payload = request.get_json(silent=True) or {}
    print("WA PAYLOAD:", payload, flush=True)
    if payload:
        threading.Thread(target=process_whatsapp_update, args=(payload,), daemon=True).start()
    return jsonify({"ok": True, "received": bool(payload)})


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port))
