port base64
import json
import os
import re
import sqlite3
import tempfile
import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# Конфигурация через переменные окружения (Render)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ALLOWED_USER_ID = os.getenv("TELEGRAM_ALLOWED_USER_ID", "").strip()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1").strip()
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1").strip()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()

GREEN_API_ID_INSTANCE = os.getenv("GREEN_API_ID_INSTANCE", "").strip()
GREEN_API_TOKEN_INSTANCE = os.getenv("GREEN_API_TOKEN_INSTANCE", "").strip()

DB_PATH = os.getenv("DB_PATH", "nikol_assistant.db").strip()


def normalize_phone(phone):
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return digits


def normalize_wa_chat_id(chat_id):
    raw = str(chat_id or "").strip()
    if not raw:
        return ""
    if "@g.us" in raw:
        return raw
    if "@c.us" in raw:
        phone = normalize_phone(raw.split("@")[0])
        return f"{phone}@c.us" if phone else ""
    phone = normalize_phone(raw)
    return f"{phone}@c.us" if phone else ""


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            phone TEXT UNIQUE,
            chat_id TEXT,
            tg_user_id TEXT DEFAULT '',
            tg_username TEXT DEFAULT '',
            source TEXT DEFAULT 'wa',
            role_note TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Мягкая миграция для существующей таблицы contacts
    cur.execute("PRAGMA table_info(contacts)")
    existing_cols = {row[1] for row in cur.fetchall()}
    if "tg_user_id" not in existing_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN tg_user_id TEXT DEFAULT ''")
    if "tg_username" not in existing_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN tg_username TEXT DEFAULT ''")
    if "source" not in existing_cols:
        cur.execute("ALTER TABLE contacts ADD COLUMN source TEXT DEFAULT 'wa'")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS finances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT DEFAULT 'KZT',
            category TEXT DEFAULT 'общее',
            note TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            sender TEXT NOT NULL,
            direction TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    defaults = {
        "user_name": "Семён Викторович",
        "assistant_name": "Николь",
        "wa_style": "вежливый, деловой, живой",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    conn.close()


init_db()


def get_setting(key, default=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else default


def set_setting(key, value):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def add_knowledge(fact):
    fact = (fact or "").strip()
    if not fact:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM knowledge WHERE LOWER(fact) = LOWER(?)", (fact,))
    if not cur.fetchone():
        cur.execute("INSERT INTO knowledge (fact) VALUES (?)", (fact,))
        conn.commit()
    conn.close()


def get_all_knowledge():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, fact FROM knowledge ORDER BY id DESC LIMIT 100")
    rows = cur.fetchall()
    conn.close()
    return rows


def get_contact_by_phone_or_chat(phone="", chat_id=""):
    clean_phone = normalize_phone(phone)
    clean_chat = normalize_wa_chat_id(chat_id)
    if not clean_phone and "@c.us" in clean_chat:
        clean_phone = normalize_phone(clean_chat.split("@")[0])
    if not clean_chat and clean_phone:
        clean_chat = f"{clean_phone}@c.us"
    if not clean_phone and not clean_chat:
        return None
    alt_phone = ("8" + clean_phone[1:]) if (len(clean_phone) == 11 and clean_phone.startswith("7")) else clean_phone
    alt_chat = f"{alt_phone}@c.us" if alt_phone else ""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT name, phone, chat_id, role_note
        FROM contacts
        WHERE (phone != '' AND (phone = ? OR phone = ?))
           OR (chat_id != '' AND (chat_id = ? OR chat_id = ?))
        LIMIT 1
        """,
        (clean_phone, alt_phone, clean_chat, alt_chat),
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {"name": row[0], "phone": row[1], "chat_id": row[2], "role_note": row[3]}


def format_contact_label(phone="", chat_id="", fallback_name=""):
    info = get_contact_by_phone_or_chat(phone=phone, chat_id=chat_id)
    clean_phone = normalize_phone(phone) or (normalize_phone(chat_id.split("@")[0]) if "@c.us" in str(chat_id) else "")
    name = (info["name"] if info and info.get("name") else "") or (fallback_name or "").strip()
    role = (info["role_note"] if info and info.get("role_note") else "").strip()
    if name and clean_phone:
        return f"{name} ({role}, +{clean_phone})" if role else f"{name} (+{clean_phone})"
    if name:
        return f"{name} ({role})" if role else name
    return f"+{clean_phone}" if clean_phone else str(chat_id or "контакт")


def summarize_wa_incoming(label, text_msg):
    if not OPENAI_API_KEY:
        return f"💬 {label}: {text_msg[:220]}"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    prompt = (
        f"В WhatsApp пришло сообщение от {label}:\n«{text_msg[:2500]}»\n\n"
        "Напиши ОЧЕНЬ кратко (1-2 предложения), кто пишет и что от Семёна Викторовича хотят. "
        "НЕ дублируй сообщение целиком. В конце добавь короткий вопрос, нужно ли ответить."
    )
    payload = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": "Ты кратко резюмируешь входящие сообщения WhatsApp на русском языке."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
    }
    try:
        r = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=45)
        if r.status_code == 200:
            summary = (r.json()["choices"][0]["message"].get("content") or "").strip()
            if summary:
                return f"💬 {summary}"
    except Exception as e:
        print(f"[WA summary error] {e}")
    return f"💬 {label} хочет связаться по поводу: {text_msg[:180]}"


def get_all_contacts(limit=200):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, name, phone, chat_id, tg_user_id, tg_username, source, role_note
        FROM contacts
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def parse_vcf_contacts(vcf_text):
    imported = 0
    if not vcf_text:
        return 0
    cards = re.split(r"END:VCARD", vcf_text, flags=re.IGNORECASE)
    for card in cards:
        if "BEGIN:VCARD" not in card.upper():
            continue
        fn_match = re.search(r"^FN[^:]*:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
        name = (fn_match.group(1).strip() if fn_match else "").replace("\\,", ",")
        phones = re.findall(r"^TEL[^:]*:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
        note_match = re.search(r"^NOTE[^:]*:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
        role_note = (note_match.group(1).strip() if note_match else "").replace("\\n", " ")
        if phones:
            for p in phones:
                if upsert_contact(name, p.strip(), role_note=role_note, source="vcf"):
                    imported += 1
        elif name:
            if upsert_contact(name, "", role_note=role_note, source="vcf"):
                imported += 1
    return imported


def add_finance(kind, amount, currency="KZT", category="общее", note=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO finances (kind, amount, currency, category, note) VALUES (?, ?, ?, ?, ?)",
        (kind, float(amount), currency or "KZT", category or "общее", note or ""),
    )
    conn.commit()
    conn.close()


def get_finance_summary():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT kind, currency, SUM(amount) FROM finances GROUP BY kind, currency")
    rows = cur.fetchall()
    conn.close()
    return rows


def log_message(platform, chat_id, sender, direction, text):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO messages_log (platform, chat_id, sender, direction, text) VALUES (?, ?, ?, ?, ?)",
        (platform, chat_id, sender, direction, text[:4000]),
    )
    conn.commit()
    conn.close()


def get_recent_messages(platform=None, limit=12):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if platform:
        cur.execute(
            "SELECT platform, chat_id, sender, direction, text, created_at FROM messages_log WHERE platform = ? ORDER BY id DESC LIMIT ?",
            (platform, limit),
        )
    else:
        cur.execute(
            "SELECT platform, chat_id, sender, direction, text, created_at FROM messages_log ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    rows = cur.fetchall()
    conn.close()
    return list(reversed(rows))


def build_contacts_and_roles_context():
    contacts = get_all_contacts(limit=200)
    if not contacts:
        return "Контакты пока не добавлены."
    lines = []
    for _, name, phone, chat_id, tg_user_id, tg_username, source, role_note in contacts:
        parts = []
        if phone:
            parts.append(f"тел. {phone}")
        if chat_id:
            parts.append(f"WA={chat_id}")
        if tg_username:
            parts.append(f"TG=@{tg_username}")
        if tg_user_id:
            parts.append(f"TG_ID={tg_user_id}")
        if source:
            parts.append(f"источник={source}")
        if role_note:
            parts.append(f"роль/заметка: {role_note}")
        lines.append(f"- {name or phone or tg_username or tg_user_id}: " + ", ".join(parts))
    return "\n".join(lines)


def build_system_instruction():
    user_name = get_setting("user_name", "Семён Викторович")
    assistant_name = get_setting("assistant_name", "Николь")
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    facts = get_all_knowledge()
    facts_text = "\n".join(f"- {f[1]}" for f in facts) if facts else "- Особых правил пока нет"
    contacts_text = build_contacts_and_roles_context()

    return f"""Ты — {assistant_name}, персональный ИИ-ассистент и помощница пользователя по имени {user_name}.
Общайся как живой, умный, естественный человек — без канцелярита, без отчётов о том, как ты услышала голосовое, и без фраз «Распознано» или «Технический сбой». Просто сразу отвечай по делу и выполняй задачи.

САМООБУЧЕНИЕ И КОНТАКТЫ:
- Ты умеешь самообучаться в каждом диалоге: если {user_name} сообщает новые факты о себе, привычки, предпочтения, правила работы, договоренности, роли людей или контакты (в WhatsApp и Telegram) — обязательно сохраняй их через теги [LEARN: ...] и [SAVE_CONTACT: ...].
- Не упоминай вслух теги или процесс «записи в базу», если тебя прямо не спросили.
- У тебя есть доступ к единой базе контактов WhatsApp и Telegram. Всегда сверяйся с ней, когда {user_name} просит найти человека или отправить сообщение.
- В номерах WhatsApp для РФ/РК всегда используй формат 7XXXXXXXXXX@c.us (не 8XXXXXXXXXX).

ЖЁСТКИЕ ПРАВИЛА БЕЗОПАСНОСТИ ДЛЯ WHATSAPP:
1. НИКОГДА не отвечай на входящие сообщения в WhatsApp сама и по собственной инициативе.
2. СТРОГО ЗАПРЕЩЕНО отправлять любые сообщения в группы WhatsApp (@g.us) — ни по команде, ни автоматически.
3. Отправка в WhatsApp разрешена ТОЛЬКО в личные чаты (@c.us / номер телефона) и ТОЛЬКО когда {user_name} в текущем сообщении в Telegram явно дал разрешение и указал адресата и текст (или подтвердил отправку).
4. Если получатель или текст не ясны — сначала уточни у {user_name} в Telegram, не добавляй тег отправки.

Стиль общения в WhatsApp при отправке по команде: {wa_style}.
Память, правила и инструкции {user_name}:
{facts_text}

Единая база контактов WhatsApp и Telegram (до 200 контактов):
{contacts_text}

Специальные теги, которые можно добавлять в самом конце ответа (система обработает их автоматически):
1. Отправка личного сообщения в WhatsApp ТОЛЬКО по прямому разрешению {user_name}:
   [SEND_WA: {{"chat_id": "77058882509@c.us", "text": "текст сообщения"}}]
   Никогда не используй этот тег для групп (@g.us) и без явного разрешения {user_name}.
2. Генерация картинки:
   [GEN_IMAGE: подробное описание картинки на русском или английском]
3. Запись расхода или дохода:
   [FINANCE: {{"kind": "expense", "amount": 5000, "currency": "KZT", "category": "продукты", "note": "покупка"}}]
4. Чтение и анализ групп WhatsApp (только для отчёта в Telegram, без отправки в группы):
   [READ_WA_GROUPS]
5. Сохранение/обновление контакта (WhatsApp и/или Telegram):
   [SAVE_CONTACT: {{"name": "Имя", "phone": "77058882509", "tg_username": "username", "tg_user_id": "", "source": "tg", "role_note": "роль или связь"}}]
6. Самообучение (сохранение нового факта, правила или предпочтения в долгую память):
   [LEARN: краткий чёткий факт или правило]

Отвечай живо, по делу, уважительно и без лишней воды."""


# ---------------- TELEGRAM API ----------------
def tg_api(method, payload=None, files=None, data=None):
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = requests.post(url, data=data or {}, files=files, timeout=90)
        else:
            r = requests.post(url, json=payload or {}, timeout=45)
        return r.json()
    except Exception as e:
        print(f"[TG API error] {method}: {e}")
        return None


def tg_send_text(chat_id, text, reply_markup=None):
    text = (text or "").strip()
    if not text:
        return
    for i in range(0, len(text), 4000):
        chunk = text[i : i + 4000]
        payload = {"chat_id": chat_id, "text": chunk}
        if reply_markup and i == 0:
            payload["reply_markup"] = reply_markup
        tg_api("sendMessage", payload=payload)


def tg_typing(chat_id):
    tg_api("sendChatAction", payload={"chat_id": chat_id, "action": "typing"})


def tg_download_file(file_id):
    info = tg_api("getFile", payload={"file_id": file_id})
    if not info or not info.get("ok"):
        return None, ""
    file_path = (info["result"].get("file_path") or "").strip()
    if not file_path:
        return None, ""
    url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
    try:
        r = requests.get(url, timeout=60)
        if r.status_code == 200:
            return r.content, os.path.basename(file_path)
    except Exception as e:
        print(f"[TG download error] {e}")
    return None, ""


def main_keyboard():
    return {
        "keyboard": [
            [{"text": "📊 Сводка"}, {"text": "💬 Последние WA"}],
            [{"text": "📒 Контакты"}, {"text": "🧠 Память"}],
            [{"text": "⚙️ Настройки и Статус"}],
        ],
        "resize_keyboard": True,
    }


# ---------------- GREEN-API (WHATSAPP) ----------------
def green_url(method):
    return f"https://api.green-api.com/waInstance{GREEN_API_ID_INSTANCE}/{method}/{GREEN_API_TOKEN_INSTANCE}"


def wa_is_configured():
    return bool(GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE)


def wa_send_message(chat_id, text, allow_group=False):
    if not wa_is_configured():
        return False, "Green-API не настроен."
    raw_chat_id = (chat_id or "").strip()
    if not raw_chat_id:
        return False, "Не указан chat_id."
    if "@g.us" in raw_chat_id and not allow_group:
        return False, "Отправка в группы WhatsApp жёстко запрещена."

    normalized_id = normalize_wa_chat_id(raw_chat_id)
    if not normalized_id:
        return False, "Некорректный номер получателя."

    try:
        r = requests.post(green_url("sendMessage"), json={"chatId": normalized_id, "message": text}, timeout=30)
        if r.status_code == 200:
            log_message("whatsapp", normalized_id, "Николь", "out", text)
            return True, f"Отправлено в WhatsApp ({normalized_id})."
        return False, f"Ошибка Green-API: {r.status_code} {r.text}"
    except Exception as e:
        return False, f"Ошибка отправки WA: {e}"


def wa_get_chats():
    if not wa_is_configured():
        return []
    try:
        r = requests.get(green_url("getChats"), timeout=30)
        if r.status_code == 200 and isinstance(r.json(), list):
            return r.json()
    except Exception as e:
        print(f"[WA getChats error] {e}")
    return []


def wa_get_chat_history(chat_id, count=15):
    if not wa_is_configured():
        return []
    try:
        r = requests.post(green_url("getChatHistory"), json={"chatId": chat_id, "count": count}, timeout=30)
        if r.status_code == 200 and isinstance(r.json(), list):
            return r.json()
    except Exception as e:
        print(f"[WA getChatHistory error] {e}")
    return []


def wa_get_contact_info(chat_id):
    normalized_id = normalize_wa_chat_id(chat_id)
    if not wa_is_configured() or not normalized_id:
        return {}
    try:
        r = requests.post(green_url("getContactInfo"), json={"chatId": normalized_id}, timeout=20)
        if r.status_code == 200 and isinstance(r.json(), dict):
            return r.json()
    except Exception as e:
        print(f"[WA getContactInfo error] {e}")
    return {}


def sync_wa_contacts(limit=200):
    chats = wa_get_chats()
    synced = 0
    for ch in chats[:limit]:
        chat_id = ch.get("id", "")
        if "@c.us" not in chat_id:
            continue
        name = ch.get("name") or ch.get("contactName") or chat_id.split("@")[0]
        phone = chat_id.split("@")[0]
        if upsert_contact(name, phone, chat_id=chat_id, source="wa"):
            synced += 1
    return synced


# ---------------- AI ENGINE: OPENAI (PRIMARY) + GEMINI (FALLBACK) ----------------
def openai_transcribe_audio(audio_bytes, filename="voice.ogg"):
    if not OPENAI_API_KEY or not audio_bytes:
        return "", "нет OPENAI_API_KEY или пустое аудио"

    ext = os.path.splitext((filename or "voice.ogg").lower())[1]
    mime_map = {
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".wav": "audio/wav",
        ".webm": "audio/webm",
    }
    mime = mime_map.get(ext, "audio/ogg")
    safe_name = filename if ext in mime_map else "voice.ogg"

    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    models_to_try = ["whisper-1", "gpt-4o-mini-transcribe"]
    last_err = ""

    for model_name in models_to_try:
        try:
            files = {"file": (safe_name, audio_bytes, mime)}
            data = {"model": model_name}
            r = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers=headers,
                files=files,
                data=data,
                timeout=90,
            )
            if r.status_code == 200:
                text = (r.json().get("text") or "").strip()
                if text:
                    return text, ""
                last_err = f"{model_name}: пустой текст"
            else:
                last_err = f"{model_name} [{r.status_code}]: {r.text[:250]}"
                print(f"[Transcribe status] {last_err}")
        except Exception as e:
            last_err = f"{model_name} exception: {e}"
            print(f"[Transcribe error] {last_err}")

    return "", last_err


def openai_generate_image(prompt):
    if not OPENAI_API_KEY:
        return None
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    models_to_try = [OPENAI_IMAGE_MODEL]
    if OPENAI_IMAGE_MODEL != "dall-e-3":
        models_to_try.append("dall-e-3")

    for model_name in models_to_try:
        payload = {"model": model_name, "prompt": prompt, "size": "1024x1024"}
        if model_name == "gpt-image-1":
            payload["response_format"] = "b64_json"
        try:
            r = requests.post("https://api.openai.com/v1/images/generations", headers=headers, json=payload, timeout=120)
            if r.status_code == 200:
                data = r.json().get("data") or []
                if data:
                    if data[0].get("b64_json"):
                        return base64.b64decode(data[0]["b64_json"])
                    if data[0].get("url"):
                        img_r = requests.get(data[0]["url"], timeout=60)
                        if img_r.status_code == 200:
                            return img_r.content
            else:
                print(f"[OpenAI image error {model_name}] {r.status_code}: {r.text}")
        except Exception as e:
            print(f"[OpenAI image exception {model_name}] {e}")
    return None


def openai_generate_document_bytes(title, content_text, fmt="txt"):
    fmt = (fmt or "txt").lower().strip()
    safe_title = re.sub(r"[^\w\-. ]+", "_", (title or "document").strip())[:60] or "document"
    if fmt == "md":
        return f"# {title}\n\n{content_text}\n".encode("utf-8"), f"{safe_title}.md", "text/markdown"
    if fmt == "csv":
        return (content_text or "").encode("utf-8"), f"{safe_title}.csv", "text/csv"
    return f"{title}\n{'=' * len(title)}\n\n{content_text}\n".encode("utf-8"), f"{safe_title}.txt", "text/plain"


def ask_ai(user_prompt, image_b64=""):
    system_instruction = build_system_instruction()
    history = get_recent_messages(platform="telegram", limit=10)
    history_lines = [f"{'Пользователь' if d == 'in' else 'Николь'}: {t}" for _, _, _, d, t, _ in history]
    full_prompt = (
        ("Недавний контекст Telegram:\n" + "\n".join(history_lines) + "\n\n" if history_lines else "")
        + f"Текущее сообщение пользователя:\n{user_prompt}"
    )

    if not OPENAI_API_KEY:
        return "Не задан OPENAI_API_KEY в переменных окружения Render. Добавьте ключ OpenAI и перезапустите сервис."

    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    user_content = [{"type": "text", "text": full_prompt}]
    if image_b64:
        user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}})
    payload = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_content if image_b64 else full_prompt},
        ],
        "temperature": 0.6,
    }
    try:
        r = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=90)
        if r.status_code == 200:
            content = (r.json()["choices"][0]["message"].get("content") or "").strip()
            if content:
                return content
        print(f"[OpenAI error] {r.status_code}: {r.text}")
        return f"Ошибка ответа ChatGPT ({r.status_code}). Проверьте баланс OpenAI и модель {OPENAI_MODEL}."
    except Exception as e:
        print(f"[OpenAI exception] {e}")
        return f"Не удалось связаться с OpenAI: {e}"


def process_generated_tags(raw_text, tg_chat_id):
    if not raw_text:
        return ""
    text = raw_text

    # 0. Самообучение (долгая память)
    for m in re.finditer(r"\[LEARN:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        fact = m.group(1).strip()
        if fact:
            add_knowledge(fact)
    text = re.sub(r"\[LEARN:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    # 1. Сохранение/обновление контакта (WA и/или TG)
    for m in re.finditer(r"\[SAVE_CONTACT:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            upsert_contact(
                obj.get("name", ""),
                obj.get("phone", ""),
                obj.get("chat_id", ""),
                obj.get("role_note", ""),
                tg_user_id=obj.get("tg_user_id", ""),
                tg_username=obj.get("tg_username", ""),
                source=obj.get("source", "tg"),
            )
        except Exception as e:
            print(f"[SAVE_CONTACT error] {e}")
    text = re.sub(r"\[SAVE_CONTACT:\s*\{.*?\}\s*\]", "", text, flags=re.DOTALL).strip()

    # 2. Финансы
    for m in re.finditer(r"\[FINANCE:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            add_finance(
                obj.get("kind", "expense"),
                obj.get("amount", 0),
                obj.get("currency", "KZT"),
                obj.get("category", "общее"),
                obj.get("note", ""),
            )
        except Exception as e:
            print(f"[FINANCE tag error] {e}")
    text = re.sub(r"\[FINANCE:\s*\{.*?\}\s*\]", "", text, flags=re.DOTALL).strip()

    # 3. Чтение групп WhatsApp (только отчёт в TG, без отправки в группы)
    if "[READ_WA_GROUPS]" in text:
        text = text.replace("[READ_WA_GROUPS]", "").strip()
        chats = wa_get_chats()
        groups = [c for c in chats if "@g.us" in (c.get("id") or "")]
        report_lines = [f"👥 Найдено групп WA: {len(groups)} (отправка в группы запрещена)."]
        for g in groups[:10]:
            gid = g.get("id")
            gname = g.get("name") or gid
            hist = wa_get_chat_history(gid, count=5)
            last_msgs = [
                f"  - {h.get('senderName') or h.get('senderId') or 'участник'}: {(h.get('textMessage') or '[медиа]')[:120]}"
                for h in hist[:5]
            ]
            report_lines.append(f"\n• {gname} ({gid}):\n" + ("\n".join(last_msgs) if last_msgs else "  нет сообщений"))
        tg_send_text(tg_chat_id, "\n".join(report_lines))

    # 4. Генерация картинки
    for m in re.finditer(r"\[GEN_IMAGE:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        img_prompt = m.group(1).strip()
        img_bytes = openai_generate_image(img_prompt)
        if img_bytes:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                tmp.write(img_bytes)
                tmp_path = tmp.name
            try:
                with open(tmp_path, "rb") as f:
                    tg_api("sendPhoto", data={"chat_id": str(tg_chat_id)}, files={"photo": ("image.png", f, "image/png")})
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
        else:
            tg_send_text(tg_chat_id, "Не удалось сгенерировать картинку.")
    text = re.sub(r"\[GEN_IMAGE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    # 4.1 Генерация и отправка документа в Telegram
    for m in re.finditer(r"\[GEN_DOC:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            doc_title = (obj.get("title") or "Документ").strip()
            doc_fmt = (obj.get("format") or "txt").strip()
            doc_body = (obj.get("content") or "").strip()
            doc_bytes, doc_filename, doc_mime = openai_generate_document_bytes(doc_title, doc_body, fmt=doc_fmt)
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                tmp.write(doc_bytes)
                tmp_path = tmp.name
            try:
                with open(tmp_path, "rb") as f:
                    tg_api(
                        "sendDocument",
                        data={"chat_id": str(tg_chat_id), "caption": f"📄 {doc_filename}"},
                        files={"document": (doc_filename, f, doc_mime)},
                    )
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
        except Exception as e:
            tg_send_text(tg_chat_id, f"⚠️ Ошибка создания документа: {e}")
    text = re.sub(r"\[GEN_DOC:\s*\{.*?\}\s*\]", "", text, flags=re.DOTALL).strip()

    # 5. Отправка личного сообщения в WhatsApp ТОЛЬКО по команде из TG
    for m in re.finditer(r"\[SEND_WA:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            chat_id = (obj.get("chat_id") or "").strip()
            msg_text = (obj.get("text") or "").strip()
            if "@g.us" in chat_id:
                tg_send_text(tg_chat_id, "⛔ Отправка в группы WhatsApp заблокирована.")
                continue
            ok, status = wa_send_message(chat_id, msg_text, allow_group=False)
            if not ok:
                tg_send_text(tg_chat_id, f"⚠️ {status}")
        except Exception as e:
            tg_send_text(tg_chat_id, f"⚠️ Ошибка тега SEND_WA: {e}")
    text = re.sub(r"\[SEND_WA:\s*\{.*?\}\s*\]", "", text, flags=re.DOTALL).strip()

    return text


# ---------------- ROUTES ----------------
@app.route("/", methods=["GET"])
def index():
    return jsonify({"status": "ok", "assistant": get_setting("assistant_name", "Николь"), "engine": "openai+gemini"})


@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    data = request.get_json(silent=True) or {}
    msg = data.get("message") or data.get("edited_message")
    if not msg:
        return jsonify({"ok": True})

    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    from_user = msg.get("from") or {}
    user_id = str(from_user.get("id", ""))

    if TELEGRAM_ALLOWED_USER_ID and user_id != TELEGRAM_ALLOWED_USER_ID:
        return jsonify({"ok": True})

    # Автоматически фиксируем пользователя TG в единой базе контактов
    if from_user:
        full_tg_name = " ".join(p for p in [from_user.get("first_name", ""), from_user.get("last_name", "")] if p).strip()
        upsert_contact(
            full_tg_name or from_user.get("username", ""),
            "",
            tg_user_id=user_id,
            tg_username=str(from_user.get("username", "")),
            source="tg",
        )

    # Пересланный контакт из Telegram
    if "contact" in msg:
        c = msg.get("contact") or {}
        c_name = " ".join(p for p in [c.get("first_name", ""), c.get("last_name", "")] if p).strip()
        c_phone = c.get("phone_number", "")
        c_tg_id = str(c.get("user_id") or "")
        if upsert_contact(c_name, c_phone, tg_user_id=c_tg_id, source="tg_shared"):
            tg_send_text(chat_id, f"📒 Контакт сохранён в общую базу: {c_name or c_phone} ({c_phone})", reply_markup=main_keyboard())
        return jsonify({"ok": True})

    # Импорт .vcf файла контактов
    if "document" in msg:
        doc = msg.get("document") or {}
        fname = (doc.get("file_name") or "").lower()
        if fname.endswith(".vcf") or "vcard" in (doc.get("mime_type") or "").lower():
            doc_bytes, _ = tg_download_file(doc.get("file_id"))
            if doc_bytes:
                imported = parse_vcf_contacts(doc_bytes.decode("utf-8", errors="ignore"))
                tg_send_text(chat_id, f"📒 Импортировано контактов из файла: {imported}", reply_markup=main_keyboard())
            return jsonify({"ok": True})

    tg_typing(chat_id)
    user_text = ""
    photo_b64 = ""

    if "text" in msg:
        user_text = (msg.get("text") or "").strip()
    elif "voice" in msg or "audio" in msg:
        media = msg.get("voice") or msg.get("audio")
        audio_bytes, dl_name = tg_download_file(media.get("file_id"))
        if audio_bytes:
            fname = media.get("file_name") or dl_name or ("voice.ogg" if "voice" in msg else "audio.mp3")
            user_text, tr_err = openai_transcribe_audio(audio_bytes, filename=fname)
            if not user_text:
                tg_send_text(chat_id, f"⚠️ Не удалось распознать голосовое: {tr_err}")
        else:
            tg_send_text(chat_id, "⚠️ Не удалось скачать аудиофайл из Telegram.")
    elif "photo" in msg:
        photos = msg.get("photo") or []
        if photos:
            img_bytes, _ = tg_download_file(photos[-1].get("file_id"))
            if img_bytes:
                photo_b64 = base64.b64encode(img_bytes).decode("utf-8")
        user_text = (msg.get("caption") or "Опиши это изображение и выполни задачу, если она есть.").strip()

    if not user_text and not photo_b64:
        return jsonify({"ok": True})

    log_message("telegram", chat_id, from_user.get("first_name", "Пользователь"), "in", user_text or "[фото]")

    # Кнопки и команды
    if user_text == "/start":
        tg_send_text(
            chat_id,
            "Привет! Я Николь — ваш ассистент на ChatGPT.\n"
            "• В WhatsApp я НИКОГДА не отвечаю сама и не пишу в группы.\n"
            "• Пишу в личные чаты WhatsApp только по вашей команде здесь.\n"
            "• Умею самообучаться и веду единую базу контактов WA + TG.",
            reply_markup=main_keyboard(),
        )
        return jsonify({"ok": True})

    if user_text == "📊 Сводка":
        rows = get_finance_summary()
        lines = [f"{k}: {v:.2f} {c}" for k, c, v in rows]
        tg_send_text(chat_id, "📊 Финансовая сводка:\n" + ("\n".join(lines) if lines else "Записей пока нет."), reply_markup=main_keyboard())
        return jsonify({"ok": True})

    if user_text == "💬 Последние WA":
        rows = get_recent_messages(platform="whatsapp", limit=10)
        lines = [f"[{d}] {s} ({cid}): {t[:140]}" for _, cid, s, d, t, _ in rows]
        tg_send_text(chat_id, "💬 Последние сообщения WA:\n" + ("\n".join(lines) if lines else "Пока пусто."), reply_markup=main_keyboard())
        return jsonify({"ok": True})

    if user_text == "📒 Контакты":
        synced = sync_wa_contacts(limit=200)
        contacts = get_all_contacts(limit=200)
        lines = []
        for c in contacts[:40]:
            meta = []
            if c[2]:
                meta.append(c[2])
            if c[5]:
                meta.append(f"@{c[5]}")
            if c[6]:
                meta.append(f"[{c[6]}]")
            if c[7]:
                meta.append(f"({c[7]})")
            lines.append(f"• {c[1]} — " + " ".join(meta))
        tg_send_text(
            chat_id,
            f"📒 Единая база WA + TG (синхронизировано WA: {synced}, всего: {len(contacts)}):\n\n"
            + ("\n".join(lines) if lines else "Список пуст. Перешлите контакт или отправьте .vcf файл."),
            reply_markup=main_keyboard(),
        )
        return jsonify({"ok": True})

    if user_text == "🧠 Память":
        facts = get_all_knowledge()
        lines = [f"• {f[1]}" for f in facts[:30]]
        tg_send_text(chat_id, "🧠 Память и правила:\n" + ("\n".join(lines) if lines else "Пока пусто."), reply_markup=main_keyboard())
        return jsonify({"ok": True})

    if user_text == "⚙️ Настройки и Статус":
        status_txt = (
            f"⚙️ Статус Николь:\n"
            f"• Движок: ChatGPT / OpenAI ({OPENAI_MODEL})\n"
            f"• Gemini: отключён\n"
            f"• Green-API WA: {'OK' if wa_is_configured() else 'нет ключа'}\n"
            f"• Автоответ в WA: ВЫКЛЮЧЕН\n"
            f"• Группы WA: ЗАПРЕЩЕНЫ"
        )
        tg_send_text(chat_id, status_txt, reply_markup=main_keyboard())
        return jsonify({"ok": True})

    if user_text.startswith("/add_contact"):
        parts = user_text.replace("/add_contact", "", 1).strip().split()
        if len(parts) >= 2:
            c_phone, c_name = parts[0], " ".join(parts[1:])
            upsert_contact(c_name, c_phone, source="tg_manual")
            tg_send_text(chat_id, f"📒 Контакт сохранён: {c_name} ({c_phone})", reply_markup=main_keyboard())
        else:
            tg_send_text(chat_id, "Формат: /add_contact 77001234567 Имя", reply_markup=main_keyboard())
        return jsonify({"ok": True})

    if user_text.startswith("/learn "):
        fact_txt = user_text.replace("/learn ", "", 1).strip()
        if fact_txt:
            add_knowledge(fact_txt)
            tg_send_text(chat_id, f"🧠 Записал в самообучение: «{fact_txt}»", reply_markup=main_keyboard())
        return jsonify({"ok": True})

    raw_reply = ask_ai(user_text, image_b64=photo_b64)
    clean_reply = process_generated_tags(raw_reply, chat_id)

    # Лёгкое авто-самообучение для явных формулировок пользователя, если модель не поставила [LEARN: ...]
    if user_text and re.search(r"\b(запомни|учти|имейте в виду|мой график|я люблю|я не люблю|правило|всегда)\b", user_text, flags=re.IGNORECASE):
        if len(user_text) <= 300 and not user_text.startswith("/"):
            add_knowledge(user_text)

    if clean_reply:
        log_message("telegram", chat_id, "Николь", "out", clean_reply)
        tg_send_text(chat_id, clean_reply, reply_markup=main_keyboard())

    return jsonify({"ok": True})


@app.route("/whatsapp-webhook", methods=["POST"])
def whatsapp_webhook():
    data = request.get_json(silent=True) or {}
    webhook_type = data.get("typeWebhook")
    if webhook_type != "incomingMessageReceived":
        return jsonify({"status": "ignored"})

    sender_data = data.get("senderData") or {}
    msg_data = data.get("messageData") or {}
    chat_id = (sender_data.get("chatId") or "").strip()
    sender_name = (
        sender_data.get("senderName")
        or sender_data.get("senderContactName")
        or sender_data.get("sender")
        or chat_id
    ).strip()
    is_group = "@g.us" in chat_id

    text_msg = ""
    msg_type = msg_data.get("typeMessage")
    if msg_type == "textMessage":
        text_msg = (msg_data.get("textMessageData") or {}).get("textMessage", "")
    elif msg_type == "extendedTextMessage":
        text_msg = (msg_data.get("extendedTextMessageData") or {}).get("text", "")
    elif msg_type in ("voiceMessage", "audioMessage"):
        file_data = msg_data.get("fileMessageData") or {}
        dl_url = (file_data.get("downloadUrl") or "").strip()
        fname = file_data.get("fileName") or ("voice.ogg" if msg_type == "voiceMessage" else "audio.mp3")
        audio_bytes = b""
        if dl_url:
            try:
                ar = requests.get(dl_url, timeout=60)
                if ar.status_code == 200:
                    audio_bytes = ar.content
            except Exception as e:
                print(f"[WA audio download error] {e}")
        transcript, _ = openai_transcribe_audio(audio_bytes, filename=fname) if audio_bytes else ("", "")
        text_msg = transcript if transcript else "[голосовое сообщение]"
    elif msg_type == "contactMessage":
        c_data = msg_data.get("contactMessageData") or {}
        c_name = (c_data.get("displayName") or c_data.get("name") or "Контакт").strip()
        c_phone = (c_data.get("phoneNumber") or c_data.get("waId") or "").strip()
        if c_phone or c_name:
            upsert_contact(c_name, c_phone, role_note="карточка из WA", source="wa_card")
        text_msg = f"[Карточка контакта: {c_name} {c_phone}]"
    else:
        text_msg = f"[{msg_type or 'медиа'}]"

    if not is_group and "@c.us" in chat_id:
        phone = normalize_phone(chat_id.split("@")[0])
        card_info = wa_get_contact_info(chat_id)
        card_name = (
            card_info.get("name")
            or card_info.get("contactName")
            or card_info.get("pushName")
            or sender_name
            or phone
        ).strip()
        card_role = (card_info.get("businessName") or card_info.get("about") or "").strip()
        upsert_contact(card_name, phone, chat_id=chat_id, role_note=card_role, source="wa")
        log_message("whatsapp", chat_id, card_name, "in", text_msg)

        # Краткое резюме в Telegram без дублирования текста (автоответ выключен)
        if TELEGRAM_ALLOWED_USER_ID:
            contact_label = format_contact_label(phone=phone, chat_id=chat_id, fallback_name=card_name)
            summary_msg = summarize_wa_incoming(contact_label, text_msg)
            tg_send_text(TELEGRAM_ALLOWED_USER_ID, summary_msg)

    return jsonify({"status": "logged_no_autoreply"})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
