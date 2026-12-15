import json
import os
import re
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

DEFAULT_BASE_PROMPT = (
    "Ты — Николь, умный личный ассистент Семёна Викторовича. "
    "Отвечай чётко, вежливо, грамотно и по делу. "
    "Если уместно и тебя спрашивают о роли или имени, говори, что ты Николь — ассистент Семёна Викторовича."
)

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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_text TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contact_rules (
                chat_id TEXT PRIMARY KEY,
                rule_text TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def normalize_wa_chat_id(raw_contact: str) -> str:
    cleaned = (raw_contact or "").strip()
    if not cleaned:
        return ""
    if "@" in cleaned:
        return cleaned
    digits = re.sub(r"\D", "", cleaned)
    return f"{digits}@c.us" if digits else ""


def add_global_rule(rule_text: str):
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT INTO global_rules (rule_text, updated_at) VALUES (?, ?)",
            (rule_text.strip(), time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def set_contact_rule(chat_id: str, rule_text: str):
    norm_id = normalize_wa_chat_id(chat_id)
    if not norm_id:
        return ""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            INSERT INTO contact_rules (chat_id, rule_text, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                rule_text = excluded.rule_text,
                updated_at = excluded.updated_at
            """,
            (norm_id, rule_text.strip(), time.time()),
        )
        conn.commit()
    finally:
        conn.close()
    return norm_id


def delete_contact_rule(chat_id: str) -> bool:
    norm_id = normalize_wa_chat_id(chat_id)
    if not norm_id:
        return False
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute("DELETE FROM contact_rules WHERE chat_id = ?", (norm_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def reset_all_rules():
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM global_rules")
        conn.execute("DELETE FROM contact_rules")
        conn.commit()
    finally:
        conn.close()


def get_global_rules() -> list[str]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT rule_text FROM global_rules ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def get_contact_rule(chat_id: str) -> str:
    norm_id = normalize_wa_chat_id(chat_id)
    if not norm_id:
        return ""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT rule_text FROM contact_rules WHERE chat_id = ?",
            (norm_id,),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else ""


def get_all_contact_rules() -> list[tuple[str, str]]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT chat_id, rule_text FROM contact_rules ORDER BY chat_id ASC"
        ).fetchall()
    finally:
        conn.close()
    return [(r[0], r[1]) for r in rows]


def format_rules_summary() -> str:
    g_rules = get_global_rules()
    c_rules = get_all_contact_rules()
    lines = [f"Базовая инструкция:\n• {DEFAULT_BASE_PROMPT}"]
    if g_rules:
        lines.append("\nОбщие правила:")
        for idx, r in enumerate(g_rules, 1):
            lines.append(f"{idx}. {r}")
    else:
        lines.append("\nОбщие правила: пока не добавлены.")

    if c_rules:
        lines.append("\nПравила для контактов:")
        for cid, r in c_rules:
            lines.append(f"• {cid}: {r}")
    else:
        lines.append("\nПравила для контактов: пока не заданы.")
    return "\n".join(lines)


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


def build_system_instructions(channel: str, chat_id: str) -> str:
    parts = [DEFAULT_BASE_PROMPT]
    g_rules = get_global_rules()
    if g_rules:
        parts.append("Дополнительные общие правила:\n" + "\n".join(f"- {r}" for r in g_rules))
    if channel == "whatsapp":
        c_rule = get_contact_rule(chat_id)
        if c_rule:
            parts.append(f"Особое правило для этого собеседника ({chat_id}):\n- {c_rule}")
    return "\n\n".join(parts)


def ask_gemini(channel: str, chat_id: str, user_text: str) -> str:
    if not gemini_client:
        return "GEMINI_API_KEY не задан."
    history = get_history(channel, chat_id, limit=12)
    system_block = build_system_instructions(channel, chat_id)
    prompt_lines = [system_block, "\nИстория переписки:"]
    for item in history:
        speaker = "Собеседник" if item["role"] == "user" else "Николь"
        prompt_lines.append(f"{speaker}: {item['content']}")
    prompt_lines.append(f"Собеседник: {user_text}")
    prompt_lines.append("Николь:")

    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents="\n".join(prompt_lines),
    )
    reply = (response.text or "").strip()
    return reply or "Не удалось сформировать ответ."


def parse_training_intent(user_text: str) -> dict:
    """
    Определяет, даёт ли владелец в Telegram настройку/правило/обучение для Николь
    (общее или для конкретного контакта), либо это обычный диалог.
    """
    if not gemini_client:
        return {"action": "chat"}

    current_summary = format_rules_summary()
    classifier_prompt = f"""
Ты — модуль настройки ассистента Николь. Владелец пишет сообщение в Telegram.
Определи, задаёт ли владелец или изменяет правило / инструкцию / стиль общения / поведение Николь
(для всех или для конкретного номера/чата WhatsApp), либо удаляет правило для контакта, либо это обычный вопрос/диалог.

Текущие правила:
{current_summary}

Сообщение владельца:
{user_text!r}

Ответь ТОЛЬКО валидным JSON без markdown-блоков в одном из форматов:
1) Обычный диалог / вопрос не про изменение правил:
{{"action": "chat"}}

2) Добавить/обновить правило для конкретного контакта (указан номер телефона или chat_id):
{{"action": "set_contact_rule", "contact": "77762356336", "rule": "сформулированное правило"}}

3) Удалить правило для конкретного контакта:
{{"action": "delete_contact_rule", "contact": "77762356336"}}

4) Добавить общее правило/указание для Николь:
{{"action": "add_global_rule", "rule": "сформулированное общее правило"}}
""".strip()

    try:
        resp = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=classifier_prompt,
        )
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("action") in {
            "chat",
            "set_contact_rule",
            "delete_contact_rule",
            "add_global_rule",
        }:
            return data
    except Exception as exc:
        print(f"Training intent parse error: {exc}", flush=True)
    return {"action": "chat"}


def send_telegram_message(chat_id: str, text: str):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=15)


def send_whatsapp_message(phone_or_chat: str, text: str):
    if not GREEN_API_ID_INSTANCE or not GREEN_API_TOKEN_INSTANCE:
        return "GREEN API не настроен."
    chat_id = normalize_wa_chat_id(phone_or_chat)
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

    if text == "/rules":
        reply = format_rules_summary()
    elif text == "/reset_rules":
        reset_all_rules()
        reply = "Дополнительные общие и контактные правила сброшены. Оставлена базовая инструкция."
    elif text.startswith("/wa "):
        parts = text.split(" ", 2)
        if len(parts) < 3:
            reply = "Формат: /wa <номер_без_+> <текст>"
        else:
            reply = send_whatsapp_message(parts[1].strip(), parts[2].strip())
    else:
        intent = parse_training_intent(text)
        action = intent.get("action")
        if action == "set_contact_rule":
            rule_text = str(intent.get("rule") or "").strip()
            norm_id = set_contact_rule(str(intent.get("contact") or ""), rule_text)
            if norm_id and rule_text:
                reply = f"Принято. Обновила правило для {norm_id}:\n• {rule_text}"
            else:
                reply = ask_gemini("telegram", chat_id, text)
        elif action == "delete_contact_rule":
            deleted = delete_contact_rule(str(intent.get("contact") or ""))
            norm_id = normalize_wa_chat_id(str(intent.get("contact") or ""))
            reply = (
                f"Правило для {norm_id} удалено."
                if deleted
                else f"Для {norm_id or 'этого контакта'} не было отдельного правила."
            )
        elif action == "add_global_rule":
            rule_text = str(intent.get("rule") or "").strip()
            if rule_text:
                add_global_rule(rule_text)
                reply = f"Принято. Добавила общее правило:\n• {rule_text}"
            else:
                reply = ask_gemini("telegram", chat_id, text)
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
    app.run(host="0.0.0.0", port=port)
