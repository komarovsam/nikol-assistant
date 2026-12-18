import base64
import json
import os
import re
import sqlite3
import tempfile
import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# Конфигурация через переменные окружения (Render или локально)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ALLOWED_USER_ID = os.getenv("TELEGRAM_ALLOWED_USER_ID", "").strip()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1").strip()
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-1").strip()
OPENAI_TTS_MODEL = os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts").strip()
OPENAI_TTS_VOICE = os.getenv("OPENAI_TTS_VOICE", "nova").strip()

GREEN_API_ID_INSTANCE = os.getenv("GREEN_API_ID_INSTANCE", "").strip()
GREEN_API_TOKEN_INSTANCE = os.getenv("GREEN_API_TOKEN_INSTANCE", "").strip()

DB_PATH = os.getenv("DB_PATH", "nikol_assistant.db").strip()


def normalize_phone(phone):
    """Нормализует номер телефона (8705... -> 7705...)."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return digits


def normalize_wa_chat_id(chat_id):
    """Приводит chat_id WhatsApp к формату 7XXXXXXXXXX@c.us (группы @g.us сохраняет)."""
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
    """Инициализирует SQLite таблицы и безопасные миграции."""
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
        "tg_style": "живой, естественный, без канцелярита и без 'распознано'",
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


def remove_knowledge_by_query(query):
    q = (query or "").strip().lower()
    if not q:
        return 0
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if q.isdigit():
        cur.execute("DELETE FROM knowledge WHERE id = ?", (int(q),))
    else:
        cur.execute("DELETE FROM knowledge WHERE LOWER(fact) LIKE ?", (f"%{q}%",))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    return deleted


def get_all_knowledge():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, fact FROM knowledge ORDER BY id DESC LIMIT 100")
    rows = cur.fetchall()
    conn.close()
    return rows


def upsert_contact(name, phone="", chat_id="", role_note="", tg_user_id="", tg_username="", source="wa"):
    clean_phone = normalize_phone(phone)
    clean_chat = normalize_wa_chat_id(chat_id)
    if not clean_chat and clean_phone:
        clean_chat = f"{clean_phone}@c.us"
    if not clean_phone and "@c.us" in clean_chat:
        clean_phone = normalize_phone(clean_chat.split("@")[0])

    clean_tg_id = str(tg_user_id or "").strip()
    clean_tg_user = str(tg_username or "").strip().lstrip("@")
    clean_name = (name or "").strip() or clean_phone or clean_tg_user or clean_tg_id
    clean_role = (role_note or "").strip()

    if not clean_phone and not clean_tg_id and not clean_tg_user and not clean_name:
        return False

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    existing = None
    if clean_phone:
        cur.execute("SELECT id, name, chat_id, tg_user_id, tg_username, role_note FROM contacts WHERE phone = ?", (clean_phone,))
        existing = cur.fetchone()
    if not existing and clean_tg_id:
        cur.execute("SELECT id, name, chat_id, tg_user_id, tg_username, role_note FROM contacts WHERE tg_user_id = ?", (clean_tg_id,))
        existing = cur.fetchone()

    if existing:
        cid, old_name, old_chat, old_tg_id, old_tg_user, old_role = existing
        new_name = clean_name or old_name
        new_chat = clean_chat or old_chat
        new_tg_id = clean_tg_id or old_tg_id
        new_tg_user = clean_tg_user or old_tg_user
        new_role = clean_role or old_role
        cur.execute(
            """
            UPDATE contacts
            SET name = ?, chat_id = ?, tg_user_id = ?, tg_username = ?, role_note = ?, source = ?
            WHERE id = ?
            """,
            (new_name, new_chat, new_tg_id, new_tg_user, new_role, source or "wa", cid),
        )
    else:
        key_phone = clean_phone or (f"tg_{clean_tg_id}" if clean_tg_id else f"tg_{clean_tg_user}_{clean_name}")
        cur.execute(
            """
            INSERT OR IGNORE INTO contacts (name, phone, chat_id, tg_user_id, tg_username, source, role_note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_name, key_phone, clean_chat, clean_tg_id, clean_tg_user, source or "wa", clean_role),
        )
    conn.commit()
    conn.close()
    return True


def delete_contact_by_query(query):
    q = (query or "").strip()
    if not q:
        return 0
    digits = normalize_phone(q)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if digits:
        cur.execute("DELETE FROM contacts WHERE phone = ? OR chat_id LIKE ?", (digits, f"%{digits}%"))
    else:
        cur.execute("DELETE FROM contacts WHERE LOWER(name) LIKE ? OR LOWER(tg_username) LIKE ?", (f"%{q.lower()}%", f"%{q.lower()}%"))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    return deleted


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
    """Формирует краткое резюме входящего сообщения WhatsApp без дублирования текста."""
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
    tg_style = get_setting("tg_style", "живой, естественный, без канцелярита и без 'распознано'")
    facts = get_all_knowledge()
    facts_text = "\n".join(f"- #{f[0]}: {f[1]}" for f in facts) if facts else "- Особых правил пока нет"
    contacts_text = build_contacts_and_roles_context()

    return (
        f"Ты — {assistant_name}, персональный ИИ-ассистент и помощница пользователя по имени {user_name}.\n"
        f"Стиль в Telegram: {tg_style}.\n"
        "Общайся как живой, умный человек — без отчётов о распознавании речи, без технических статусов вроде "
        "«Отправлено в WhatsApp...» и без лишней воды.\n\n"
        "ПОЛНОЕ УПРАВЛЕНИЕ ЧЕРЕЗ TELEGRAM:\n"
        f"- Ты сама управляешь своими правилами, стилем общения, памятью и контактами по командам {user_name} в Telegram.\n"
        f"- Если {user_name} просит что-то отменить, удалить или забыть из правил/памяти — используй [FORGET: запрос или id].\n"
        f"- Если {user_name} просит изменить стиль общения — используй [SET_STYLE: {{\"wa_style\": \"...\", \"tg_style\": \"...\"}}].\n"
        f"- Если {user_name} просит удалить контакт — используй [DELETE_CONTACT: имя или номер].\n"
        f"- Если {user_name} сообщает новые факты/правила — используй [LEARN: ...].\n\n"
        "ЖЁСТКИЕ ПРАВИЛА WHATSAPP:\n"
        "1. НИКОГДА не отвечай на входящие сообщения в WhatsApp сама.\n"
        "2. СТРОГО ЗАПРЕЩЕНО отправлять сообщения в группы WhatsApp (@g.us).\n"
        f"3. В личные чаты WhatsApp пиши ТОЛЬКО после прямого разрешения {user_name} в Telegram.\n"
        "4. Номера РФ/РК приводи к формату 7XXXXXXXXXX@c.us.\n\n"
        f"Стиль в WhatsApp: {wa_style}.\n"
        f"Память и правила:\n{facts_text}\n\n"
        f"Единая база контактов:\n{contacts_text}\n\n"
        "Специальные теги в конце ответа:\n"
        '- [SEND_WA: {"chat_id": "77058882509@c.us", "text": "текст"}]\n'
        "- [GEN_IMAGE: описание картинки]\n"
        '- [GEN_DOC: {"title": "Название", "format": "txt|md|csv", "content": "текст"}]\n'
        "- [VOICE: текст для голосового ответа]\n"
        '- [FINANCE: {"kind": "expense", "amount": 5000, "currency": "KZT", "category": "общее", "note": ""}]\n'
        '- [SAVE_CONTACT: {"name": "Имя", "phone": "77058882509", "tg_username": "", "tg_user_id": "", "source": "tg", "role_note": ""}]\n'
        "- [DELETE_CONTACT: имя или номер]\n"
        "- [LEARN: факт или правило]\n"
        "- [FORGET: текст или id]\n"
        '- [SET_STYLE: {"wa_style": "...", "tg_style": "..."}]\n'
    )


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
            return True, "ok"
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
    for model_name in ["whisper-1", "gpt-4o-mini-transcribe"]:
        try:
            files = {"file": (safe_name, audio_bytes, mime)}
            r = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers=headers,
                files=files,
                data={"model": model_name},
                timeout=90,
            )
            if r.status_code == 200:
                text = (r.json().get("text") or "").strip()
                if text:
                    return text, ""
        except Exception as e:
            print(f"[Transcribe error] {model_name}: {e}")
    return "", "ошибка распознавания"


def openai_generate_image(prompt):
    if not OPENAI_API_KEY:
        return None
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    models_to_try = [OPENAI_IMAGE_MODEL] + (["dall-e-3"] if OPENAI_IMAGE_MODEL != "dall-e-3" else [])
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
        except Exception as e:
            print(f"[OpenAI image exception] {e}")
    return None


def openai_generate_document_bytes(title, content_text, fmt="txt"):
    fmt = (fmt or "txt").lower().strip()
    safe_title = re.sub(r"[^\w\-. ]+", "_", (title or "document").strip())[:60] or "document"
    if fmt == "md":
        return f"# {title}\n\n{content_text}\n".encode("utf-8"), f"{safe_title}.md", "text/markdown"
    if fmt == "csv":
        return (content_text or "").encode("utf-8"), f"{safe_title}.csv", "text/csv"
    return f"{title}\n{'=' * len(title)}\n\n{content_text}\n".encode("utf-8"), f"{safe_title}.txt", "text/plain"


def openai_generate_voice_mp3(text):
    clean = (text or "").strip()
    if not OPENAI_API_KEY or not clean:
        return None
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": OPENAI_TTS_MODEL,
        "voice": OPENAI_TTS_VOICE,
        "input": clean[:3500],
    }
    try:
        r = requests.post("https://api.openai.com/v1/audio/speech", headers=headers, json=payload, timeout=90)
        if r.status_code == 200 and r.content:
            return r.content
    except Exception as e:
        print(f"[OpenAI TTS error] {e}")
    return None


def tg_send_voice(chat_id, audio_bytes, filename="reply.mp3"):
    if not audio_bytes:
        return
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name
    try:
        with open(tmp_path, "rb") as f:
            tg_api("sendVoice", data={"chat_id": str(chat_id)}, files={"voice": (filename, f, "audio/mpeg")})
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def ask_ai(user_prompt, image_b64=""):
    system_instruction = build_system_instruction()
    history = get_recent_messages(platform="telegram", limit=10)
    history_lines = [f"{'Пользователь' if d == 'in' else 'Николь'}: {t}" for _, _, _, d, t, _ in history]
    full_prompt = (
        ("Недавний контекст Telegram:\n" + "\n".join(history_lines) + "\n\n" if history_lines else "")
        + f"Текущее сообщение пользователя:\n{user_prompt}"
    )
    if not OPENAI_API_KEY:
        return "Не задан OPENAI_API_KEY."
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
        return f"Ошибка ответа OpenAI ({r.status_code})."
    except Exception as e:
        return f"Не удалось связаться с OpenAI: {e}"


def auto_learn_from_telegram(user_text):
    txt = (user_text or "").strip()
    if not txt or txt.startswith("/") or len(txt) < 4:
        return

    low = txt.lower()
    forget_triggers = ("забудь ", "отмени правило", "удали правило", "не запоминай ", "больше не учитывай ")
    for trig in forget_triggers:
        if trig in low:
            idx = low.find(trig) + len(trig)
            target = txt[idx:].strip(" .!?:;")
            if target:
                remove_knowledge_by_query(target)
            return

    learn_triggers = (
        "запомни",
        "имейте в виду",
        "имей в виду",
        "всегда ",
        "никогда ",
        "мой стиль",
        "моё правило",
        "мое правило",
        "это мой ",
        "это моя ",
    )
    if any(trig in low for trig in learn_triggers) and len(txt) <= 280:
        add_knowledge(txt)


def extract_json_tags(text, tag_name, handler):
    """Безопасно извлекает и обрабатывает теги вида [TAG: {...}] с поддержкой вложенных скобок."""
    decoder = json.JSONDecoder()
    marker = f"[{tag_name}:"
    out_parts = []
    idx = 0
    n = len(text)
    while idx < n:
        pos = text.find(marker, idx)
        if pos == -1:
            out_parts.append(text[idx:])
            break
        out_parts.append(text[idx:pos])
        brace_pos = text.find("{", pos + len(marker))
        if brace_pos == -1:
            out_parts.append(text[pos : pos + len(marker)])
            idx = pos + len(marker)
            continue
        try:
            obj, end_offset = decoder.raw_decode(text[brace_pos:])
            close_bracket = text.find("]", brace_pos + end_offset)
            handler(obj)
            idx = (close_bracket + 1) if close_bracket != -1 else (brace_pos + end_offset)
        except Exception as e:
            print(f"[{tag_name} parse error] {e}")
            out_parts.append(text[pos : pos + len(marker)])
            idx = pos + len(marker)
    return "".join(out_parts).strip()


def process_generated_tags(raw_text, tg_chat_id):
    if not raw_text:
        return ""
    text = raw_text

    for m in re.finditer(r"\[LEARN:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        add_knowledge(m.group(1).strip())
    text = re.sub(r"\[LEARN:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    for m in re.finditer(r"\[FORGET:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        remove_knowledge_by_query(m.group(1).strip())
    text = re.sub(r"\[FORGET:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    def handle_style(obj):
        if isinstance(obj, dict):
            if obj.get("wa_style"):
                set_setting("wa_style", obj["wa_style"])
            if obj.get("tg_style"):
                set_setting("tg_style", obj["tg_style"])

    text = extract_json_tags(text, "SET_STYLE", handle_style)

    def handle_save_contact(obj):
        if isinstance(obj, dict):
            upsert_contact(
                obj.get("name", ""),
                obj.get("phone", ""),
                obj.get("chat_id", ""),
                obj.get("role_note", ""),
                tg_user_id=obj.get("tg_user_id", ""),
                tg_username=obj.get("tg_username", ""),
                source=obj.get("source", "tg"),
            )

    text = extract_json_tags(text, "SAVE_CONTACT", handle_save_contact)

    for m in re.finditer(r"\[DELETE_CONTACT:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        delete_contact_by_query(m.group(1).strip())
    text = re.sub(r"\[DELETE_CONTACT:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    def handle_finance(obj):
        if isinstance(obj, dict):
            add_finance(
                obj.get("kind", "expense"),
                obj.get("amount", 0),
                obj.get("currency", "KZT"),
                obj.get("category", "общее"),
                obj.get("note", ""),
            )

    text = extract_json_tags(text, "FINANCE", handle_finance)

    if "[READ_WA_GROUPS]" in text:
        text = text.replace("[READ_WA_GROUPS]", "").strip()
        chats = wa_get_chats()
        groups = [c for c in chats if "@g.us" in (c.get("id") or "")]
        report_lines = [f"👥 Групп WA: {len(groups)} (отправка запрещена)."]
        for g in groups[:10]:
            gid = g.get("id")
            gname = g.get("name") or gid
            hist = wa_get_chat_history(gid, count=5)
            last_msgs = [f"  - {h.get('senderName') or h.get('senderId') or 'участник'}: {(h.get('textMessage') or '[медиа]')[:120]}" for h in hist[:5]]
            report_lines.append(f"\n• {gname}:\n" + ("\n".join(last_msgs) if last_msgs else "  нет сообщений"))
        tg_send_text(tg_chat_id, "\n".join(report_lines))

    for m in re.finditer(r"\[GEN_IMAGE:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        img_bytes = openai_generate_image(m.group(1).strip())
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
    text = re.sub(r"\[GEN_IMAGE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    def handle_gen_doc(obj):
        if not isinstance(obj, dict):
            return
        doc_bytes, doc_filename, doc_mime = openai_generate_document_bytes(
            obj.get("title") or "Документ",
            obj.get("content") or "",
            fmt=obj.get("format") or "txt",
        )
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(doc_bytes)
            tmp_path = tmp.name
        try:
            with open(tmp_path, "rb") as f:
                tg_api("sendDocument", data={"chat_id": str(tg_chat_id), "caption": f"📄 {doc_filename}"}, files={"document": (doc_filename, f, doc_mime)})
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    text = extract_json_tags(text, "GEN_DOC", handle_gen_doc)

    for m in re.finditer(r"\[VOICE:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        voice_bytes = openai_generate_voice_mp3(m.group(1).strip())
        if voice_bytes:
            tg_send_voice(tg_chat_id, voice_bytes)
    text = re.sub(r"\[VOICE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    def handle_send_wa(obj):
        if not isinstance(obj, dict):
            return
        chat_id = (obj.get("chat_id") or "").strip()
        msg_text = (obj.get("text") or "").strip()
        if "@g.us" in chat_id:
            tg_send_text(tg_chat_id, "⛔ Отправка в группы WhatsApp заблокирована.")
            return
        ok, status = wa_send_message(chat_id, msg_text, allow_group=False)
        if not ok:
            tg_send_text(tg_chat_id, f"⚠️ {status}")

    text = extract_json_tags(text, "SEND_WA", handle_send_wa)

    return text


@app.route("/", methods=["GET"])
def index():
    return jsonify({"status": "ok", "assistant": get_setting("assistant_name", "Николь"), "mode": "cloud_webhook"})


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

    try:
        if from_user:
            full_tg_name = " ".join(p for p in [from_user.get("first_name", ""), from_user.get("last_name", "")] if p).strip()
            upsert_contact(full_tg_name or from_user.get("username", ""), "", tg_user_id=user_id, tg_username=str(from_user.get("username", "")), source="tg")

        if "contact" in msg:
            c = msg.get("contact") or {}
            c_name = " ".join(p for p in [c.get("first_name", ""), c.get("last_name", "")] if p).strip()
            c_phone = c.get("phone_number", "")
            if upsert_contact(c_name, c_phone, tg_user_id=str(c.get("user_id") or ""), source="tg_shared"):
                tg_send_text(chat_id, f"📒 Контакт сохранён: {c_name or c_phone}", reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if "document" in msg:
            doc = msg.get("document") or {}
            fname = (doc.get("file_name") or "").lower()
            if fname.endswith(".vcf") or "vcard" in (doc.get("mime_type") or "").lower():
                doc_bytes, _ = tg_download_file(doc.get("file_id"))
                if doc_bytes:
                    imported = parse_vcf_contacts(doc_bytes.decode("utf-8", errors="ignore"))
                    tg_send_text(chat_id, f"📒 Импортировано контактов: {imported}", reply_markup=main_keyboard())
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
                user_text, _ = openai_transcribe_audio(audio_bytes, filename=fname)
        elif "photo" in msg:
            photos = msg.get("photo") or []
            if photos:
                img_bytes, _ = tg_download_file(photos[-1].get("file_id"))
                if img_bytes:
                    photo_b64 = base64.b64encode(img_bytes).decode("utf-8")
            user_text = (msg.get("caption") or "Опиши это изображение.").strip()

        if not user_text and not photo_b64:
            return jsonify({"ok": True})

        log_message("telegram", chat_id, from_user.get("first_name", "Пользователь"), "in", user_text or "[фото]")

        if user_text == "/start":
            tg_send_text(chat_id, "Привет! Я Николь. Управляйте мной, памятью, стилем и WhatsApp прямо здесь.", reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if user_text == "📊 Сводка":
            rows = get_finance_summary()
            lines = [f"{k}: {v:.2f} {c}" for k, c, v in rows]
            tg_send_text(chat_id, "📊 Финансовая сводка:\n" + ("\n".join(lines) if lines else "Записей пока нет."), reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if user_text == "💬 Последние WA":
            rows = get_recent_messages(platform="whatsapp", limit=10)
            lines = [f"[{d}] {s}: {t[:140]}" for _, _, s, d, t, _ in rows]
            tg_send_text(chat_id, "💬 Последние WA:\n" + ("\n".join(lines) if lines else "Пока пусто."), reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if user_text == "📒 Контакты":
            synced = sync_wa_contacts(limit=200)
            contacts = get_all_contacts(limit=200)
            lines = [f"• {c[1]} — {c[2]} {('(' + c[7] + ')') if c[7] else ''}" for c in contacts[:40]]
            tg_send_text(chat_id, f"📒 Контакты (WA sync: {synced}, всего: {len(contacts)}):\n" + ("\n".join(lines) if lines else "Пусто."), reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if user_text == "🧠 Память":
            facts = get_all_knowledge()
            lines = [f"• #{f[0]}: {f[1]}" for f in facts[:30]]
            tg_send_text(chat_id, "🧠 Память и правила:\n" + ("\n".join(lines) if lines else "Пока пусто."), reply_markup=main_keyboard())
            return jsonify({"ok": True})

        if user_text == "⚙️ Настройки и Статус":
            status_txt = (
                f"⚙️ Николь:\n"
                f"• Модель: {OPENAI_MODEL}\n"
                f"• Стиль TG: {get_setting('tg_style')}\n"
                f"• Стиль WA: {get_setting('wa_style')}\n"
                f"• Green-API WA: {'OK' if wa_is_configured() else 'нет ключа'}\n"
                f"• Автоответ WA: ВЫКЛЮЧЕН"
            )
            tg_send_text(chat_id, status_txt, reply_markup=main_keyboard())
            return jsonify({"ok": True})

        raw_reply = ask_ai(user_text, image_b64=photo_b64)
        auto_learn_from_telegram(user_text)
        wants_voice = bool(re.search(r"\b(голосовым|голосом|озвучь|запиши голосовое|скажи голосом)\b", user_text.lower()))
        if wants_voice and "[VOICE:" not in raw_reply:
            raw_reply = f"{raw_reply}\n[VOICE: {raw_reply[:1500]}]"
        clean_reply = process_generated_tags(raw_reply, chat_id)

        if clean_reply:
            log_message("telegram", chat_id, "Николь", "out", clean_reply)
            tg_send_text(chat_id, clean_reply, reply_markup=main_keyboard())
    except Exception as e:
        print(f"[TG webhook error] {e}")
        if chat_id:
            tg_send_text(chat_id, f"⚠️ Произошла ошибка при обработке запроса: {e}", reply_markup=main_keyboard())

    return jsonify({"ok": True})


@app.route("/whatsapp-webhook", methods=["POST"])
def whatsapp_webhook():
    data = request.get_json(silent=True) or {}
    if data.get("typeWebhook") != "incomingMessageReceived":
        return jsonify({"status": "ignored"})

    sender_data = data.get("senderData") or {}
    msg_data = data.get("messageData") or {}
    chat_id = (sender_data.get("chatId") or "").strip()
    sender_name = (sender_data.get("senderName") or sender_data.get("senderContactName") or chat_id).strip()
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
                print(f"[WA audio error] {e}")
        transcript, _ = openai_transcribe_audio(audio_bytes, filename=fname) if audio_bytes else ("", "")
        text_msg = transcript if transcript else "[голосовое сообщение]"
    elif msg_type == "contactMessage":
        c_data = msg_data.get("contactMessageData") or {}
        c_name = (c_data.get("displayName") or c_data.get("name") or "Контакт").strip()
        c_phone = (c_data.get("phoneNumber") or c_data.get("waId") or "").strip()
        upsert_contact(c_name, c_phone, role_note="карточка из WA", source="wa_card")
        text_msg = f"[Карточка контакта: {c_name} {c_phone}]"
    else:
        text_msg = f"[{msg_type or 'медиа'}]"

    if not is_group and "@c.us" in chat_id:
        phone = normalize_phone(chat_id.split("@")[0])
        card_info = wa_get_contact_info(chat_id)
        card_name = (card_info.get("name") or card_info.get("contactName") or card_info.get("pushName") or sender_name or phone).strip()
        card_role = (card_info.get("businessName") or card_info.get("about") or "").strip()
        upsert_contact(card_name, phone, chat_id=chat_id, role_note=card_role, source="wa")
        log_message("whatsapp", chat_id, card_name, "in", text_msg)

        if TELEGRAM_ALLOWED_USER_ID:
            contact_label = format_contact_label(phone=phone, chat_id=chat_id, fallback_name=card_name)
            tg_send_text(TELEGRAM_ALLOWED_USER_ID, summarize_wa_incoming(contact_label, text_msg))

    return jsonify({"status": "logged_no_autoreply"})


def run_polling():
    if not TELEGRAM_BOT_TOKEN:
        print("Нет TELEGRAM_BOT_TOKEN")
        return
    offset = 0
    print("Николь запущена в локальном polling-режиме...")
    while True:
        try:
            res = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=40,
            ).json()
            if res.get("ok"):
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1
                    with app.test_request_context("/telegram-webhook", method="POST", json=upd):
                        telegram_webhook()
        except Exception as e:
            print(f"[Polling error] {e}")


if __name__ == "__main__":
    if os.getenv("LOCAL_POLLING", "0") == "1":
        run_polling()
    else:
        port = int(os.getenv("PORT", "5000"))
        app.run(host="0.0.0.0", port=port)
