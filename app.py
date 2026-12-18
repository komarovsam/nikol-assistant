import base64
import csv
import io
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# ==============================================================================
# Конфигурация через переменные окружения (Render / локально)
# ==============================================================================
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_ALLOWED_USER_ID = (os.getenv("TELEGRAM_ALLOWED_USER_ID") or "").strip()
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = (os.getenv("OPENAI_MODEL") or "gpt-4.1").strip()
OPENAI_IMAGE_MODEL = (os.getenv("OPENAI_IMAGE_MODEL") or "gpt-image-1").strip()
OPENAI_TTS_MODEL = (os.getenv("OPENAI_TTS_MODEL") or "gpt-4o-mini-tts").strip()
OPENAI_TTS_VOICE = (os.getenv("OPENAI_TTS_VOICE") or "nova").strip()

GREEN_API_ID_INSTANCE = (os.getenv("GREEN_API_ID_INSTANCE") or "").strip()
GREEN_API_TOKEN_INSTANCE = (os.getenv("GREEN_API_TOKEN_INSTANCE") or "").strip()
GREEN_API_BASE_URL = (os.getenv("GREEN_API_BASE_URL") or "https://api.green-api.com").rstrip("/")

LOCAL_POLLING = (os.getenv("LOCAL_POLLING") or "0").strip() == "1"
DB_PATH = (os.getenv("DB_PATH") or "nikol_assistant.db").strip()

# ==============================================================================
# База данных SQLite
# ==============================================================================
def init_db():
    """Инициализирует таблицы БД и значения настроек по умолчанию."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT DEFAULT '',
            chat_id TEXT DEFAULT '',
            tg_username TEXT DEFAULT '',
            tg_user_id TEXT DEFAULT '',
            role_note TEXT DEFAULT '',
            source TEXT DEFAULT 'manual',
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            sender_name TEXT DEFAULT '',
            direction TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS finances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            amount REAL NOT NULL,
            currency TEXT DEFAULT 'KZT',
            category TEXT DEFAULT 'общее',
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )

    defaults = {
        "user_name": "Семён Викторович",
        "assistant_name": "Николь",
        "wa_style": "вежливый, деловой, живой",
        "tg_style": "живой, естественный, без канцелярита и без 'распознано'",
        "wa_delegated_chats": "[]",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    conn.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def get_setting(key, default=""):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cur.fetchone()
        conn.close()
        return row[0] if row else default
    except Exception:
        return default


def set_setting(key, value):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def normalize_phone(raw_phone):
    """Нормализует номер: убирает лишние символы, для 87XXXXXXXXX -> 77XXXXXXXXX."""
    digits = re.sub(r"\D", "", raw_phone or "")
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits.startswith("7"):
        digits = "7" + digits
    return digits


def normalize_wa_chat_id(raw_id):
    """Приводит номер или chatId к формату 7XXXXXXXXXX@c.us (не трогая группы @g.us)."""
    s = (raw_id or "").strip()
    if not s:
        return ""
    if "@g.us" in s:
        return s
    phone = normalize_phone(s.split("@")[0])
    if not phone:
        return ""
    return f"{phone}@c.us"


def get_wa_delegated_chats():
    """Возвращает список разрешённых для авто-диалога чатов WA (7XXXXXXXXXX@c.us)."""
    raw = get_setting("wa_delegated_chats", "[]")
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            return [normalize_wa_chat_id(x) for x in items if normalize_wa_chat_id(x)]
    except Exception:
        pass
    return []


def set_wa_chat_delegated(chat_id, enabled=True):
    """Включает или выключает режим делегированного диалога для конкретного чата WA."""
    norm = normalize_wa_chat_id(chat_id)
    if not norm or "@g.us" in norm:
        return False
    chats = set(get_wa_delegated_chats())
    if enabled:
        chats.add(norm)
    else:
        chats.discard(norm)
    set_setting("wa_delegated_chats", json.dumps(sorted(chats), ensure_ascii=False))
    return True


def add_knowledge(fact):
    fact = (fact or "").strip()
    if not fact:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id FROM knowledge WHERE lower(fact) = lower(?)", (fact,))
    if not cur.fetchone():
        cur.execute("INSERT INTO knowledge (fact, created_at) VALUES (?, ?)", (fact, now_iso()))
        conn.commit()
    conn.close()


def remove_knowledge_by_query(query):
    """Удаляет правило из памяти по ID или ключевым словам."""
    q = (query or "").strip()
    if not q:
        return 0
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    deleted = 0
    if q.isdigit():
        cur.execute("DELETE FROM knowledge WHERE id = ?", (int(q),))
        deleted = cur.rowcount
    else:
        cur.execute("DELETE FROM knowledge WHERE lower(fact) LIKE ?", (f"%{q.lower()}%",))
        deleted = cur.rowcount
    conn.commit()
    conn.close()
    return deleted


def get_all_knowledge():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, fact, created_at FROM knowledge ORDER BY id DESC")
    rows = cur.fetchall()
    conn.close()
    return rows


def upsert_contact(name, phone="", chat_id="", tg_username="", tg_user_id="", role_note="", source="manual"):
    """Добавляет или обновляет контакт в единой базе."""
    clean_name = (name or "").strip()
    clean_phone = normalize_phone(phone)
    clean_chat_id = normalize_wa_chat_id(chat_id or clean_phone)
    clean_tg_user = (tg_username or "").strip().lstrip("@")
    clean_tg_id = (str(tg_user_id or "")).strip()
    clean_role = (role_note or "").strip()

    if not clean_name and not clean_phone and not clean_tg_id:
        return

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    existing = None
    if clean_phone:
        cur.execute("SELECT id, name, role_note, tg_username, tg_user_id, chat_id FROM contacts WHERE phone = ?", (clean_phone,))
        existing = cur.fetchone()
    if not existing and clean_tg_id:
        cur.execute("SELECT id, name, role_note, tg_username, tg_user_id, chat_id FROM contacts WHERE tg_user_id = ?", (clean_tg_id,))
        existing = cur.fetchone()
    if not existing and clean_name:
        cur.execute("SELECT id, name, role_note, tg_username, tg_user_id, chat_id FROM contacts WHERE lower(name) = lower(?)", (clean_name,))
        existing = cur.fetchone()

    if existing:
        cid, old_name, old_role, old_tg_u, old_tg_id, old_chat = existing
        new_name = clean_name if (clean_name and not clean_name.isdigit()) else old_name
        new_role = clean_role or old_role
        new_tg_u = clean_tg_user or old_tg_u
        new_tg_id = clean_tg_id or old_tg_id
        new_chat = clean_chat_id or old_chat
        cur.execute(
            """
            UPDATE contacts
            SET name = ?, phone = COALESCE(NULLIF(?, ''), phone), chat_id = ?,
                tg_username = ?, tg_user_id = ?, role_note = ?, source = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_name, clean_phone, new_chat, new_tg_u, new_tg_id, new_role, source, now_iso(), cid),
        )
    else:
        cur.execute(
            """
            INSERT INTO contacts (name, phone, chat_id, tg_username, tg_user_id, role_note, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_name or clean_phone or clean_tg_id, clean_phone, clean_chat_id, clean_tg_user, clean_tg_id, clean_role, source, now_iso()),
        )
    conn.commit()
    conn.close()


def delete_contact_by_query(query):
    q = (query or "").strip()
    if not q:
        return 0
    phone = normalize_phone(q)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if phone:
        cur.execute("DELETE FROM contacts WHERE phone = ?", (phone,))
    else:
        cur.execute("DELETE FROM contacts WHERE lower(name) LIKE ?", (f"%{q.lower()}%",))
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    return deleted


def find_contact_by_phone_or_chat(phone="", chat_id=""):
    p = normalize_phone(phone or (chat_id.split("@")[0] if chat_id else ""))
    cid = normalize_wa_chat_id(chat_id or p)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    row = None
    if p:
        cur.execute("SELECT name, role_note, phone, chat_id FROM contacts WHERE phone = ? LIMIT 1", (p,))
        row = cur.fetchone()
    if not row and cid:
        cur.execute("SELECT name, role_note, phone, chat_id FROM contacts WHERE chat_id = ? LIMIT 1", (cid,))
        row = cur.fetchone()
    conn.close()
    return row


def format_contact_label(phone="", chat_id="", fallback_name=""):
    row = find_contact_by_phone_or_chat(phone=phone, chat_id=chat_id)
    if row:
        name, role, p, _ = row
        role_part = f" ({role})" if role else ""
        return f"{name}{role_part}"
    return (fallback_name or normalize_phone(phone) or chat_id or "Контакт").strip()


def get_contacts_count():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM contacts")
    cnt = cur.fetchone()[0]
    conn.close()
    return cnt


def get_contacts_sample(limit=30):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, phone, tg_username, role_note FROM contacts ORDER BY updated_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    return rows


def build_contacts_and_roles_context(limit=80):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, phone, tg_username, role_note FROM contacts ORDER BY updated_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    if not rows:
        return "Контакты пока не загружены."
    lines = []
    for name, phone, tg_u, role in rows:
        parts = [name]
        if role:
            parts.append(f"[{role}]")
        if phone:
            parts.append(f"тел: {phone}")
        if tg_u:
            parts.append(f"tg: @{tg_u}")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines)


def log_message(platform, chat_id, sender_name, direction, text):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO messages (platform, chat_id, sender_name, direction, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (platform, chat_id, sender_name or "", direction, text or "", now_iso()),
    )
    conn.commit()
    conn.close()


def get_recent_messages(platform=None, limit=15):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if platform:
        cur.execute(
            "SELECT platform, chat_id, sender_name, direction, text, created_at FROM messages WHERE platform = ? ORDER BY id DESC LIMIT ?",
            (platform, limit),
        )
    else:
        cur.execute(
            "SELECT platform, chat_id, sender_name, direction, text, created_at FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    rows = cur.fetchall()
    conn.close()
    return list(reversed(rows))


def add_finance(kind, amount, currency="KZT", category="общее", note=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO finances (kind, amount, currency, category, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (kind, float(amount), currency or "KZT", category or "общее", note or "", now_iso()),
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


# ==============================================================================
# Парсинг .vcf (vCard)
# ==============================================================================
def parse_vcf_contacts(vcf_text):
    contacts = []
    cards = re.split(r"END:VCARD", vcf_text, flags=re.IGNORECASE)
    for card in cards:
        if "BEGIN:VCARD" not in card.upper():
            continue
        fn = ""
        phones = []
        note = ""
        for raw_line in card.splitlines():
            line = raw_line.strip()
            upper = line.upper()
            if upper.startswith("FN:") or upper.startswith("FN;"):
                fn = line.split(":", 1)[1].strip()
            elif upper.startswith("TEL:") or upper.startswith("TEL;"):
                p = normalize_phone(line.split(":", 1)[1].strip())
                if p:
                    phones.append(p)
            elif upper.startswith("NOTE:") or upper.startswith("NOTE;"):
                note = line.split(":", 1)[1].strip()
        if fn or phones:
            contacts.append({"name": fn or (phones[0] if phones else "Контакт"), "phones": phones or [""], "note": note})
    return contacts


# ==============================================================================
# Telegram API
# ==============================================================================
def tg_api(method, payload=None, files=None, data=None, timeout=60):
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = requests.post(url, data=data or {}, files=files, timeout=timeout)
        else:
            r = requests.post(url, json=payload or {}, timeout=timeout)
        return r.json()
    except Exception as e:
        print(f"[TG API error] {method}: {e}")
        return None


def tg_send_text(chat_id, text):
    if not text:
        return
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)]
    for ch in chunks:
        tg_api("sendMessage", {"chat_id": chat_id, "text": ch})


def tg_send_photo(chat_id, image_bytes, caption=""):
    files = {"photo": ("image.png", image_bytes, "image/png")}
    data = {"chat_id": str(chat_id), "caption": caption[:1000]}
    tg_api("sendPhoto", files=files, data=data, timeout=90)


def tg_send_document(chat_id, doc_bytes, filename, caption=""):
    files = {"document": (filename, doc_bytes, "application/octet-stream")}
    data = {"chat_id": str(chat_id), "caption": caption[:1000]}
    tg_api("sendDocument", files=files, data=data, timeout=90)


def tg_send_voice(chat_id, audio_bytes, filename="reply.ogg"):
    files = {"voice": (filename, audio_bytes, "audio/ogg")}
    data = {"chat_id": str(chat_id)}
    tg_api("sendVoice", files=files, data=data, timeout=90)


def tg_download_file(file_id):
    info = tg_api("getFile", {"file_id": file_id})
    if not info or not info.get("ok"):
        return b"", ""
    file_path = info["result"].get("file_path", "")
    if not file_path:
        return b"", ""
    url = f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}"
    try:
        r = requests.get(url, timeout=60)
        if r.status_code == 200:
            return r.content, os.path.basename(file_path)
    except Exception as e:
        print(f"[TG download error] {e}")
    return b"", ""


def tg_main_keyboard():
    return {
        "keyboard": [
            [{"text": "📊 Сводка"}, {"text": "💬 Последние WA"}],
            [{"text": "📒 Контакты"}, {"text": "🧠 Память"}],
            [{"text": "⚙️ Настройки и Статус"}],
        ],
        "resize_keyboard": True,
    }


# ==============================================================================
# Green-API (WhatsApp)
# ==============================================================================
def wa_is_configured():
    return bool(GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE)


def green_url(method):
    return f"{GREEN_API_BASE_URL}/waInstance{GREEN_API_ID_INSTANCE}/{method}/{GREEN_API_TOKEN_INSTANCE}"


def wa_send_message(chat_id, text, allow_group=False):
    if not wa_is_configured():
        return False, "Green-API не настроен."
    raw_chat_id = (chat_id or "").strip()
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


def wa_send_base64_file(chat_id, file_bytes, file_name, caption="", allow_group=False):
    """Отправляет файл/картинку в WhatsApp через Green-API sendFileByUpload."""
    if not wa_is_configured():
        return False, "Green-API не настроен."
    raw_chat_id = (chat_id or "").strip()
    if "@g.us" in raw_chat_id and not allow_group:
        return False, "Отправка в группы WhatsApp жёстко запрещена."
    normalized_id = normalize_wa_chat_id(raw_chat_id)
    if not normalized_id or not file_bytes:
        return False, "Некорректный получатель или пустой файл."
    try:
        files = {"file": (file_name, file_bytes, "application/octet-stream")}
        data = {"chatId": normalized_id, "fileName": file_name, "caption": caption or ""}
        r = requests.post(green_url("sendFileByUpload"), data=data, files=files, timeout=60)
        if r.status_code == 200:
            return True, "ok"
        return False, f"Ошибка Green-API (upload): {r.status_code} {r.text}"
    except Exception as e:
        return False, f"Ошибка загрузки файла WA: {e}"


def wa_get_contact_info(chat_id):
    if not wa_is_configured():
        return {}
    norm = normalize_wa_chat_id(chat_id)
    if not norm or "@g.us" in norm:
        return {}
    try:
        r = requests.post(green_url("getContactInfo"), json={"chatId": norm}, timeout=15)
        if r.status_code == 200:
            return r.json() or {}
    except Exception:
        pass
    return {}


def wa_fetch_recent_chats(limit=15):
    if not wa_is_configured():
        return []
    try:
        r = requests.get(green_url("lastIncomingMessages"), params={"minutes": 1440}, timeout=20)
        if r.status_code == 200 and isinstance(r.json(), list):
            items = r.json()[:limit]
            out = []
            for m in items:
                sender = m.get("senderData") or {}
                cid = sender.get("chatId") or ""
                if "@g.us" in cid:
                    continue
                sname = sender.get("senderName") or sender.get("senderContactName") or cid
                mdata = m.get("messageData") or {}
                txt = (
                    (mdata.get("textMessageData") or {}).get("textMessage")
                    or (mdata.get("extendedTextMessageData") or {}).get("text")
                    or f"[{mdata.get('typeMessage', 'медиа')}]"
                )
                out.append((cid, sname, txt))
            return out
    except Exception:
        pass
    return []


# ==============================================================================
# OpenAI: LLM, STT, TTS, Images, Docs
# ==============================================================================
def extract_json_tags(text, tag_name, callback):
    """Надёжно извлекает и удаляет теги вида [TAG: {...}] с помощью raw_decode."""
    pattern = re.compile(rf"\[{re.escape(tag_name)}:\s*", flags=re.IGNORECASE)
    decoder = json.JSONDecoder()
    out = []
    pos = 0
    while pos < len(text):
        m = pattern.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        json_start = m.end()
        try:
            obj, end_idx = decoder.raw_decode(text[json_start:])
            close_pos = json_start + end_idx
            close_bracket = text.find("]", close_pos)
            if close_bracket != -1:
                callback(obj)
                pos = close_bracket + 1
                continue
        except Exception:
            pass
        out.append(text[m.start() : json_start])
        pos = json_start
    return "".join(out).strip()


def build_system_instruction():
    user_name = get_setting("user_name", "Семён Викторович")
    assistant_name = get_setting("assistant_name", "Николь")
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    tg_style = get_setting("tg_style", "живой, естественный, без канцелярита и без 'распознано'")
    delegated = get_wa_delegated_chats()
    delegated_text = ", ".join(delegated) if delegated else "нет разрешённых чатов"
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
        f"- Если {user_name} сообщает новые факты/правила — используй [LEARN: ...].\n"
        f"- Если {user_name} разрешает тебе самой отвечать и выполнять задачи в конкретном чате WA — используй [WA_DELEGATE: {{\"chat_id\": \"7XXXXXXXXXX@c.us\", \"enabled\": true}}].\n"
        f"- Если {user_name} отменяет авто-диалог в чате WA — используй [WA_DELEGATE: {{\"chat_id\": \"7XXXXXXXXXX@c.us\", \"enabled\": false}}].\n\n"
        "ЖЁСТКИЕ ПРАВИЛА WHATSAPP:\n"
        "1. СТРОГО ЗАПРЕЩЕНО отправлять сообщения в группы WhatsApp (@g.us).\n"
        f"2. В обычных чатах WA НЕ отвечай сама — только краткое резюме в Telegram.\n"
        f"3. В чатах из списка делегированных ({delegated_text}) ты можешь анализировать входящие (в т.ч. голосовые), отвечать и выполнять запросы (картинки/документы) от имени {assistant_name}.\n"
        "4. Номера РФ/РК приводи к формату 7XXXXXXXXXX@c.us.\n\n"
        f"Стиль в WhatsApp: {wa_style}.\n"
        f"Память и правила:\n{facts_text}\n\n"
        f"Единая база контактов:\n{contacts_text}\n\n"
        "Специальные теги в конце ответа:\n"
        '- [SEND_WA: {"chat_id": "77058882509@c.us", "text": "текст"}]\n'
        '- [WA_DELEGATE: {"chat_id": "77058882509@c.us", "enabled": true}]\n'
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


def openai_chat(user_text, image_b64=""):
    if not OPENAI_API_KEY:
        return "OPENAI_API_KEY не задан в настройках Render."
    history = get_recent_messages(limit=16)
    messages = [{"role": "system", "content": build_system_instruction()}]
    for platform, chat_id, sender, direction, text, _ in history:
        role = "assistant" if direction == "out" else "user"
        prefix = f"[{platform.upper()}] " if platform == "whatsapp" else ""
        messages.append({"role": role, "content": f"{prefix}{text}"})

    if image_b64:
        user_content = [
            {"type": "text", "text": user_text or "Проанализируй изображение."},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
        ]
        messages.append({"role": "user", "content": user_content})
    else:
        messages.append({"role": "user", "content": user_text})

    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": OPENAI_MODEL, "messages": messages, "temperature": 0.65}
    try:
        r = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=90)
        if r.status_code != 200:
            return f"Ошибка OpenAI ({r.status_code}): {r.text[:300]}"
        return (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:
        return f"Ошибка обращения к OpenAI: {e}"


def openai_transcribe_audio(audio_bytes, filename="voice.ogg"):
    if not OPENAI_API_KEY or not audio_bytes:
        return "", "Нет аудио или ключа OpenAI."
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    files = {"file": (filename, audio_bytes)}
    data = {"model": "gpt-4o-mini-transcribe"}
    try:
        r = requests.post("https://api.openai.com/v1/audio/transcriptions", headers=headers, files=files, data=data, timeout=90)
        if r.status_code == 200:
            return (r.json().get("text") or "").strip(), ""
        return "", f"STT {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return "", str(e)


def openai_synthesize_speech(text):
    if not OPENAI_API_KEY or not text:
        return b""
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": OPENAI_TTS_MODEL, "voice": OPENAI_TTS_VOICE, "input": text[:3500], "response_format": "opus"}
    try:
        r = requests.post("https://api.openai.com/v1/audio/speech", headers=headers, json=payload, timeout=90)
        if r.status_code == 200:
            return r.content
    except Exception as e:
        print(f"[TTS error] {e}")
    return b""


def openai_generate_image(prompt):
    if not OPENAI_API_KEY or not prompt:
        return None
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": OPENAI_IMAGE_MODEL, "prompt": prompt, "size": "1024x1024"}
    try:
        r = requests.post("https://api.openai.com/v1/images/generations", headers=headers, json=payload, timeout=120)
        if r.status_code == 200:
            b64 = (r.json().get("data") or [{}])[0].get("b64_json", "")
            if b64:
                return base64.b64decode(b64)
    except Exception as e:
        print(f"[Image gen error] {e}")
    return None


def openai_generate_document_bytes(title, content, fmt="txt"):
    fmt_clean = (fmt or "txt").lower().strip(".")
    safe_title = re.sub(r"[^\w\-]+", "_", (title or "document").strip())[:50] or "document"
    if fmt_clean == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        for line in (content or "").splitlines():
            writer.writerow([col.strip() for col in line.split(";")])
        return buf.getvalue().encode("utf-8-sig"), f"{safe_title}.csv", "text/csv"
    if fmt_clean == "md":
        body = f"# {title}\n\n{content}".encode("utf-8")
        return body, f"{safe_title}.md", "text/markdown"
    body = f"{title}\n{'=' * len(title)}\n\n{content}".encode("utf-8")
    return body, f"{safe_title}.txt", "text/plain"


def summarize_wa_incoming(contact_label, text_msg):
    """Краткое резюме входящего сообщения WA без дублирования полного текста."""
    if not OPENAI_API_KEY:
        return f"💬 WA ({contact_label}): {text_msg[:140]}"
    prompt = (
        f"Входящее сообщение в WhatsApp от {contact_label}: {text_msg}\n"
        "Напиши в Telegram ОЧЕНЬ кратко (1–2 предложения): кто пишет и что от пользователя хотят. "
        "В конце добавь короткую строку: «Ответить? (скажи, что написать)»."
    )
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": OPENAI_MODEL, "messages": [{"role": "user", "content": prompt}], "temperature": 0.4}
    try:
        r = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=45)
        if r.status_code == 200:
            return (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        pass
    return f"💬 WA ({contact_label}): {text_msg[:140]}"


def ask_wa_delegated_reply(chat_id, sender_label, user_text, image_b64=""):
    """Генерирует ответ и опциональные действия (картинка/документ) для делегированного чата WA."""
    if not OPENAI_API_KEY:
        return "", None, None
    history = get_recent_messages(platform="whatsapp", limit=12)
    chat_hist = [h for h in history if h[1] == chat_id][-8:]
    hist_lines = [f"{'Собеседник' if d == 'in' else 'Николь'}: {t}" for _, _, _, d, t, _ in chat_hist]
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    user_name = get_setting("user_name", "Семён Викторович")
    system_prompt = (
        f"Ты — Николь, помощница {user_name}. Ты ведёшь разрешённый диалог в WhatsApp с {sender_label}.\n"
        f"Стиль: {wa_style}. Отвечай коротко, по делу и по-человечески.\n"
        "Если собеседник просит создать картинку — добавь в конец [GEN_IMAGE: описание].\n"
        "Если просит документ/список файлом — добавь [GEN_DOC: {\"title\": \"...\", \"format\": \"txt\", \"content\": \"...\"}].\n"
        "Не используй служебные теги отправки WA."
    )
    prompt = (
        ("История чата:\n" + "\n".join(hist_lines) + "\n\n" if hist_lines else "")
        + f"Новое сообщение от {sender_label}:\n{user_text}"
    )
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    user_content = [{"type": "text", "text": prompt}]
    if image_b64:
        user_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}})
    payload = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content if image_b64 else prompt},
        ],
        "temperature": 0.6,
    }
    try:
        r = requests.post("https://api.openai.com/v1/chat/completions", headers=headers, json=payload, timeout=90)
        if r.status_code != 200:
            return "", None, None
        raw = (r.json()["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:
        print(f"[WA delegated AI error] {e}")
        return "", None, None

    img_bytes = None
    m_img = re.search(r"\[GEN_IMAGE:\s*(.+?)\s*\]", raw, flags=re.DOTALL)
    if m_img:
        img_bytes = openai_generate_image(m_img.group(1).strip())
        raw = re.sub(r"\[GEN_IMAGE:\s*.+?\s*\]", "", raw, flags=re.DOTALL).strip()

    doc_payload = None

    def handle_doc(obj):
        nonlocal doc_payload
        if isinstance(obj, dict):
            doc_payload = openai_generate_document_bytes(
                obj.get("title") or "Документ",
                obj.get("content") or "",
                fmt=obj.get("format") or "txt",
            )

    raw = extract_json_tags(raw, "GEN_DOC", handle_doc)
    return raw, img_bytes, doc_payload


# ==============================================================================
# Обработка тегов ответа модели
# ==============================================================================
def process_generated_tags(raw_text, tg_chat_id, force_voice=False):
    if not raw_text:
        return ""
    text = raw_text

    for m in re.finditer(r"\[LEARN:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        add_knowledge(m.group(1).strip())
    text = re.sub(r"\[LEARN:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    for m in re.finditer(r"\[FORGET:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        remove_knowledge_by_query(m.group(1).strip())
    text = re.sub(r"\[FORGET:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    for m in re.finditer(r"\[DELETE_CONTACT:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        delete_contact_by_query(m.group(1).strip())
    text = re.sub(r"\[DELETE_CONTACT:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    def handle_wa_delegate(obj):
        if isinstance(obj, dict):
            cid = obj.get("chat_id") or obj.get("phone") or ""
            enabled = bool(obj.get("enabled", True))
            if set_wa_chat_delegated(cid, enabled=enabled):
                state_txt = "включён" if enabled else "выключен"
                tg_send_text(tg_chat_id, f"🤝 Режим диалога в WA для {normalize_wa_chat_id(cid)} {state_txt}.")

    text = extract_json_tags(text, "WA_DELEGATE", handle_wa_delegate)

    def handle_style(obj):
        if isinstance(obj, dict):
            if obj.get("wa_style"):
                set_setting("wa_style", obj["wa_style"])
            if obj.get("tg_style"):
                set_setting("tg_style", obj["tg_style"])

    text = extract_json_tags(text, "SET_STYLE", handle_style)

    def handle_contact(obj):
        if isinstance(obj, dict):
            upsert_contact(
                name=obj.get("name") or "",
                phone=obj.get("phone") or "",
                tg_username=obj.get("tg_username") or "",
                tg_user_id=obj.get("tg_user_id") or "",
                role_note=obj.get("role_note") or "",
                source=obj.get("source") or "tg",
            )

    text = extract_json_tags(text, "SAVE_CONTACT", handle_contact)

    def handle_finance(obj):
        if isinstance(obj, dict) and obj.get("amount") is not None:
            add_finance(
                kind=obj.get("kind") or "expense",
                amount=obj.get("amount"),
                currency=obj.get("currency") or "KZT",
                category=obj.get("category") or "общее",
                note=obj.get("note") or "",
            )

    text = extract_json_tags(text, "FINANCE", handle_finance)

    def handle_send_wa(obj):
        if isinstance(obj, dict):
            cid = obj.get("chat_id") or obj.get("phone") or ""
            msg = obj.get("text") or ""
            if cid and msg:
                ok, err = wa_send_message(cid, msg, allow_group=False)
                if not ok:
                    tg_send_text(tg_chat_id, f"⚠️ {err}")

    text = extract_json_tags(text, "SEND_WA", handle_send_wa)

    def handle_doc(obj):
        if isinstance(obj, dict):
            doc_bytes, doc_name, _ = openai_generate_document_bytes(
                obj.get("title") or "Документ",
                obj.get("content") or "",
                fmt=obj.get("format") or "txt",
            )
            tg_send_document(tg_chat_id, doc_bytes, doc_name, caption=f"📄 {doc_name}")

    text = extract_json_tags(text, "GEN_DOC", handle_doc)

    for m in re.finditer(r"\[GEN_IMAGE:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        prompt_img = m.group(1).strip()
        img_bytes = openai_generate_image(prompt_img)
        if img_bytes:
            tg_send_photo(tg_chat_id, img_bytes, caption=prompt_img[:250])
        else:
            tg_send_text(tg_chat_id, "Не удалось сгенерировать картинку.")
    text = re.sub(r"\[GEN_IMAGE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    voice_texts = []
    for m in re.finditer(r"\[VOICE:\s*(.+?)\s*\]", text, flags=re.DOTALL):
        vt = m.group(1).strip()
        if vt:
            voice_texts.append(vt)
    text = re.sub(r"\[VOICE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()

    if voice_texts:
        audio = openai_synthesize_speech(" ".join(voice_texts))
        if audio:
            tg_send_voice(tg_chat_id, audio)
    elif force_voice and text:
        audio = openai_synthesize_speech(text)
        if audio:
            tg_send_voice(tg_chat_id, audio)

    return text


# ==============================================================================
# Обработка сообщений Telegram
# ==============================================================================
def handle_telegram_update(update):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return

    chat_id = str(msg.get("chat", {}).get("id", ""))
    from_user = msg.get("from") or {}
    user_id = str(from_user.get("id", ""))
    username = from_user.get("username") or ""
    full_name = " ".join(x for x in [from_user.get("first_name"), from_user.get("last_name")] if x).strip()

    if TELEGRAM_ALLOWED_USER_ID and user_id != TELEGRAM_ALLOWED_USER_ID:
        return

    if user_id:
        upsert_contact(name=full_name or username or user_id, tg_username=username, tg_user_id=user_id, source="tg")

    # Контакт из Telegram
    if msg.get("contact"):
        c = msg["contact"]
        cname = " ".join(x for x in [c.get("first_name"), c.get("last_name")] if x).strip() or "Контакт"
        upsert_contact(name=cname, phone=c.get("phone_number") or "", tg_user_id=str(c.get("user_id") or ""), source="tg_contact")
        tg_send_text(chat_id, f"Сохранила контакт: {cname}.")
        return

    # Документ (.vcf и др.)
    if msg.get("document"):
        doc = msg["document"]
        fname = doc.get("file_name") or "file"
        content, _ = tg_download_file(doc["file_id"])
        if fname.lower().endswith(".vcf") and content:
            text_vcf = content.decode("utf-8", errors="ignore")
            parsed = parse_vcf_contacts(text_vcf)
            saved = 0
            for item in parsed:
                for p in item["phones"]:
                    upsert_contact(name=item["name"], phone=p, role_note=item["note"], source="vcf")
                    saved += 1
            tg_send_text(chat_id, f"Импортировала из {fname}: {saved} записей.")
            return
        if content:
            preview = content[:8000].decode("utf-8", errors="ignore")
            reply = openai_chat(f"Пользователь прислал файл {fname}. Содержимое:\n{preview}")
            clean = process_generated_tags(reply, chat_id)
            if clean:
                tg_send_text(chat_id, clean)
            return

    # Голосовое / аудио
    voice_obj = msg.get("voice") or msg.get("audio")
    force_voice = False
    user_text = (msg.get("text") or msg.get("caption") or "").strip()
    image_b64 = ""

    if voice_obj:
        audio_bytes, fname = tg_download_file(voice_obj["file_id"])
        transcript, err = openai_transcribe_audio(audio_bytes, filename=fname or "voice.ogg")
        if not transcript:
            tg_send_text(chat_id, f"Не удалось разобрать голосовое: {err}")
            return
        user_text = transcript
        if re.search(r"\b(голосом|голосовым|озвучь|запиши голос)\b", user_text, flags=re.IGNORECASE):
            force_voice = True

    # Фото
    if msg.get("photo"):
        best_photo = msg["photo"][-1]
        img_bytes, _ = tg_download_file(best_photo["file_id"])
        if img_bytes:
            image_b64 = base64.b64encode(img_bytes).decode("utf-8")
        if not user_text:
            user_text = "Что на фото?"

    if not user_text and not image_b64:
        return

    # Кнопки меню
    if user_text == "📊 Сводка":
        rows = get_finance_summary()
        if not rows:
            tg_send_text(chat_id, "Финансовых записей пока нет.")
        else:
            lines = [f"{k}: {amt:.0f} {cur}" for k, cur, amt in rows]
            tg_send_text(chat_id, "📊 Сводка:\n" + "\n".join(lines))
        return

    if user_text == "💬 Последние WA":
        items = wa_fetch_recent_chats(limit=10)
        if not items:
            tg_send_text(chat_id, "Свежих входящих WA не найдено.")
        else:
            lines = [f"• {format_contact_label(chat_id=cid, fallback_name=sname)}: {txt[:120]}" for cid, sname, txt in items]
            tg_send_text(chat_id, "💬 Последние WA:\n" + "\n".join(lines))
        return

    if user_text == "📒 Контакты":
        cnt = get_contacts_count()
        sample = get_contacts_sample(limit=25)
        lines = [f"• {n} — {p or 'без номера'} {f'({r})' if r else ''}" for n, p, _, r in sample]
        tg_send_text(chat_id, f"📒 Контактов в базе: {cnt}\n" + "\n".join(lines))
        return

    if user_text == "🧠 Память":
        facts = get_all_knowledge()
        if not facts:
            tg_send_text(chat_id, "Память пока пуста.")
        else:
            lines = [f"#{i}: {f}" for i, f, _ in facts]
            tg_send_text(chat_id, "🧠 Память:\n" + "\n".join(lines))
        return

    if user_text == "⚙️ Настройки и Статус":
        delegated = get_wa_delegated_chats()
        status = (
            f"Модель: {OPENAI_MODEL}\n"
            f"Green-API: {'OK' if wa_is_configured() else 'не задан'}\n"
            f"Контактов: {get_contacts_count()}\n"
            f"Стиль WA: {get_setting('wa_style')}\n"
            f"Стиль TG: {get_setting('tg_style')}\n"
            f"Авто-диалог WA: {', '.join(delegated) if delegated else 'выключен'}"
        )
        tg_api("sendMessage", {"chat_id": chat_id, "text": status, "reply_markup": tg_main_keyboard()})
        return

    if re.search(r"\b(голосом|голосовым|озвучь|запиши голос)\b", user_text, flags=re.IGNORECASE):
        force_voice = True

    log_message("telegram", chat_id, full_name or username, "in", user_text)
    raw_reply = openai_chat(user_text, image_b64=image_b64)
    clean_reply = process_generated_tags(raw_reply, chat_id, force_voice=force_voice)
    if clean_reply:
        log_message("telegram", chat_id, "Николь", "out", clean_reply)
        tg_send_text(chat_id, clean_reply)


# ==============================================================================
# Вебхуки Flask
# ==============================================================================
@app.route("/", methods=["GET"])
def health():
    return jsonify({"status": "ok", "assistant": "Николь", "model": OPENAI_MODEL})


@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    update = request.get_json(silent=True) or {}
    try:
        handle_telegram_update(update)
    except Exception as e:
        print(f"[TG webhook error] {e}")
        msg = (update.get("message") or {}).get("chat", {}).get("id")
        if msg:
            tg_send_text(msg, f"⚠️ Ошибка при обработке запроса: {e}")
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
    wa_image_b64 = ""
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
    elif msg_type == "imageMessage":
        file_data = msg_data.get("fileMessageData") or {}
        dl_url = (file_data.get("downloadUrl") or "").strip()
        caption = (file_data.get("caption") or "").strip()
        if dl_url:
            try:
                ir = requests.get(dl_url, timeout=60)
                if ir.status_code == 200:
                    wa_image_b64 = base64.b64encode(ir.content).decode("utf-8")
            except Exception as e:
                print(f"[WA image error] {e}")
        text_msg = caption or "[изображение]"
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

        norm_chat_id = normalize_wa_chat_id(chat_id)
        delegated_chats = get_wa_delegated_chats()
        contact_label = format_contact_label(phone=phone, chat_id=chat_id, fallback_name=card_name)

        if norm_chat_id in delegated_chats:
            reply_txt, img_bytes, doc_payload = ask_wa_delegated_reply(norm_chat_id, contact_label, text_msg, image_b64=wa_image_b64)
            if reply_txt:
                wa_send_message(norm_chat_id, reply_txt, allow_group=False)
            if img_bytes:
                wa_send_base64_file(norm_chat_id, img_bytes, "image.png", caption="Готово", allow_group=False)
            if doc_payload:
                doc_bytes, doc_name, _ = doc_payload
                wa_send_base64_file(norm_chat_id, doc_bytes, doc_name, caption=f"📄 {doc_name}", allow_group=False)
            if TELEGRAM_ALLOWED_USER_ID:
                tg_send_text(TELEGRAM_ALLOWED_USER_ID, f"🤝 Ответила в WA ({contact_label}) на: {text_msg[:140]}")
            return jsonify({"status": "delegated_replied"})

        if TELEGRAM_ALLOWED_USER_ID:
            tg_send_text(TELEGRAM_ALLOWED_USER_ID, summarize_wa_incoming(contact_label, text_msg))

    return jsonify({"status": "logged_no_autoreply"})


# ==============================================================================
# Точка входа (Render / локальный polling)
# ==============================================================================
init_db()


def run_polling():
    print("[Николь] Запущен локальный polling Telegram...")
    offset = 0
    while True:
        res = tg_api("getUpdates", {"offset": offset, "timeout": 30})
        if res and res.get("ok"):
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_telegram_update(upd)
                except Exception as e:
                    print(f"[Polling error] {e}")
        else:
            time.sleep(3)


if __name__ == "__main__":
    if LOCAL_POLLING:
        run_polling()
    else:
        port = int(os.getenv("PORT", "10000"))
        app.run(host="0.0.0.0", port=port)
