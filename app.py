import os
import re
import json
import sqlite3
import threading
from datetime import datetime
from flask import Flask, request, jsonify
import requests
from google import genai
from google.genai import types

app = Flask(__name__)

# ==========================================
# 1. НАСТРОЙКИ ОКРУЖЕНИЯ
# ==========================================
TG_TOKEN = (
    os.environ.get("TELEGRAM_BOT_TOKEN")
    or os.environ.get("TG_BOT_TOKEN")
    or os.environ.get("TG_AGENT_TOKEN")
    or ""
).strip()

ALLOWED_TG_ID = (
    os.environ.get("TELEGRAM_ALLOWED_USER_ID")
    or os.environ.get("ALLOWED_TELEGRAM_USER_ID")
    or ""
).strip()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o").strip()
OPENAI_TRANSCRIBE_MODEL = os.environ.get("OPENAI_TRANSCRIBE_MODEL", "whisper-1").strip()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TEXT_MODEL = os.environ.get("GEMINI_TEXT_MODEL", "gemini-2.5-flash").strip()
IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "imagen-3.0-generate-002").strip()

GREEN_API_HOST = (
    os.environ.get("GREEN_API_HOST")
    or os.environ.get("WHATSAPP_API_URL")
    or "https://api.green-api.com"
).strip().rstrip("/")

GREEN_API_ID_INSTANCE = (
    os.environ.get("GREEN_API_ID_INSTANCE")
    or os.environ.get("WHATSAPP_INSTANCE_ID")
    or ""
).strip()

GREEN_API_TOKEN_INSTANCE = (
    os.environ.get("GREEN_API_TOKEN_INSTANCE")
    or os.environ.get("WHATSAPP_API_TOKEN")
    or ""
).strip()

DB_PATH = os.environ.get("DB_PATH", "assistant.db").strip()

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"

# ==========================================
# 2. БАЗА ДАННЫХ (ПАМЯТЬ, КОНТАКТЫ, ФИНАНСЫ, WA)
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content TEXT UNIQUE,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            phone TEXT UNIQUE,
            chat_id TEXT,
            role_note TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS finances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT,
            amount REAL,
            currency TEXT DEFAULT 'KZT',
            category TEXT DEFAULT 'общее',
            note TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS wa_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT,
            sender_name TEXT,
            phone TEXT,
            message_text TEXT,
            is_group INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS tg_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT,
            content TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    defaults = {
        "user_name": "Семён Викторович",
        "assistant_name": "Николь",
        "wa_style": "вежливый, деловой, живой",
        "allowed_user_id": ALLOWED_TG_ID,
    }
    for k, v in defaults.items():
        if v:
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    conn.commit()
    conn.close()


def get_setting(key, default=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row and row[0] is not None else default


def set_setting(key, value):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def get_tg_token():
    return TG_TOKEN


def add_knowledge(fact):
    fact = (fact or "").strip()
    if not fact:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO knowledge (content) VALUES (?)", (fact,))
    conn.commit()
    conn.close()


def get_all_knowledge():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, content, created_at FROM knowledge ORDER BY id DESC")
    rows = cur.fetchall()
    conn.close()
    return rows


def upsert_contact(name, phone, chat_id="", role_note=""):
    clean_phone = re.sub(r"\D", "", str(phone or ""))
    clean_chat_id = str(chat_id or "").strip()
    if not clean_chat_id and clean_phone:
        clean_chat_id = f"{clean_phone}@c.us"
    if not clean_phone and "@c.us" in clean_chat_id:
        clean_phone = re.sub(r"\D", "", clean_chat_id.split("@")[0])

    if not clean_phone and not clean_chat_id:
        return False

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, name, role_note FROM contacts WHERE phone = ? OR chat_id = ?", (clean_phone, clean_chat_id))
    existing = cur.fetchone()

    if existing:
        new_name = (name or existing[1] or clean_phone).strip()
        new_role = (role_note or existing[2] or "").strip()
        cur.execute(
            "UPDATE contacts SET name = ?, phone = ?, chat_id = ?, role_note = ? WHERE id = ?",
            (new_name, clean_phone, clean_chat_id, new_role, existing[0]),
        )
    else:
        cur.execute(
            "INSERT INTO contacts (name, phone, chat_id, role_note) VALUES (?, ?, ?, ?)",
            ((name or clean_phone).strip(), clean_phone, clean_chat_id, (role_note or "").strip()),
        )
    conn.commit()
    conn.close()
    return True


def get_all_contacts(limit=100):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, name, phone, chat_id, role_note FROM contacts ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def add_finance(kind, amount, currency="KZT", category="общее", note=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO finances (kind, amount, currency, category, note) VALUES (?, ?, ?, ?, ?)",
        (kind, float(amount), currency, category, note),
    )
    conn.commit()
    conn.close()


def get_finance_summary():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT kind, currency, SUM(amount) FROM finances GROUP BY kind, currency")
    rows = cur.fetchall()
    cur.execute("SELECT id, kind, amount, currency, category, note, created_at FROM finances ORDER BY id DESC LIMIT 10")
    recent = cur.fetchall()
    conn.close()
    return rows, recent


def log_wa_event(chat_id, sender_name, phone, text, is_group=0):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO wa_events (chat_id, sender_name, phone, message_text, is_group) VALUES (?, ?, ?, ?, ?)",
        (chat_id, sender_name, phone, text, int(bool(is_group))),
    )
    conn.commit()
    conn.close()


def get_recent_wa_events(limit=20, only_groups=None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if only_groups is True:
        cur.execute(
            "SELECT chat_id, sender_name, phone, message_text, is_group, created_at FROM wa_events WHERE is_group = 1 ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    elif only_groups is False:
        cur.execute(
            "SELECT chat_id, sender_name, phone, message_text, is_group, created_at FROM wa_events WHERE is_group = 0 ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    else:
        cur.execute(
            "SELECT chat_id, sender_name, phone, message_text, is_group, created_at FROM wa_events ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    rows = cur.fetchall()
    conn.close()
    rows.reverse()
    return rows


def get_chat_wa_history(chat_id, limit=8):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT sender_name, message_text, created_at FROM wa_events WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
        (chat_id, limit),
    )
    rows = cur.fetchall()
    conn.close()
    rows.reverse()
    return rows


def save_tg_msg(role, content):
    if not content:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT INTO tg_history (role, content) VALUES (?, ?)", (role, content))
    conn.commit()
    conn.close()


def get_tg_history(limit=12):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT role, content FROM tg_history ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    rows.reverse()
    return rows


# ==========================================
# 3. TELEGRAM И WHATSAPP УТИЛИТЫ
# ==========================================
def tg_send_text(token, chat_id, text):
    if not token or not chat_id or not text:
        return
    try:
        chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)]
        for ch in chunks:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": ch},
                timeout=12,
            )
    except Exception as e:
        print(f"[TG send error] {e}")


def tg_send_photo(token, chat_id, image_bytes, caption=""):
    if not token or not chat_id or not image_bytes:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data={"chat_id": chat_id, "caption": (caption or "")[:1000]},
            files={"photo": ("image.png", image_bytes, "image/png")},
            timeout=25,
        )
    except Exception as e:
        print(f"[TG photo error] {e}")


def tg_typing(token, chat_id):
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendChatAction",
            json={"chat_id": chat_id, "action": "typing"},
            timeout=5,
        )
    except Exception:
        pass


def tg_download_voice(token, file_id):
    if not token or not file_id:
        return None
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
            timeout=12,
        ).json()
        file_path = (info.get("result") or {}).get("file_path")
        if not file_path:
            return None
        r = requests.get(
            f"https://api.telegram.org/file/bot{token}/{file_path}",
            timeout=20,
        )
        return r.content if r.ok else None
    except Exception as e:
        print(f"[TG download voice error] {e}")
        return None


def transcribe_voice_bytes(audio_bytes, mime_type="audio/ogg"):
    if not audio_bytes:
        return ""
    if OPENAI_API_KEY:
        try:
            ext = "ogg" if "ogg" in (mime_type or "") else "mp3"
            r = requests.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                files={"file": (f"voice.{ext}", audio_bytes, mime_type or "audio/ogg")},
                data={"model": OPENAI_TRANSCRIBE_MODEL, "language": "ru"},
                timeout=30,
            )
            if r.ok:
                txt = (r.json().get("text") or "").strip()
                if txt:
                    return txt
            else:
                print(f"[OpenAI Whisper error {r.status_code}] {r.text[:200]}")
        except Exception as e:
            print(f"[OpenAI Whisper error] {e}")

    if not client:
        return ""
    models_to_try = []
    for m in ["gemini-2.5-flash", TEXT_MODEL]:
        if m and m not in models_to_try:
            models_to_try.append(m)

    for m in models_to_try:
        try:
            resp = client.models.generate_content(
                model=m,
                contents=[
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    "Распознай речь из голосового сообщения точно и верни только распознанный текст без пояснений.",
                ],
            )
            txt = (resp.text or "").strip()
            if txt:
                return txt
        except Exception as e:
            print(f"[Voice transcribe error on {m}] {e}")
    return ""


def wa_base_url():
    if not (GREEN_API_HOST and GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE):
        return ""
    return f"{GREEN_API_HOST}/waInstance{GREEN_API_ID_INSTANCE}"


def wa_send_message(target_chat_id, text):
    base = wa_base_url()
    if not base:
        return False, "не заданы настройки Green-API"
    chat_id = str(target_chat_id or "").strip()
    if not chat_id:
        return False, "не указан получатель"

    # Жёсткий запрет на отправку сообщений в группы WhatsApp
    if "@g.us" in chat_id:
        return False, "отправка в группы WhatsApp строго запрещена"

    if "@" not in chat_id:
        digits = re.sub(r"\D", "", chat_id)
        if not digits:
            return False, "некорректный номер телефона"
        chat_id = f"{digits}@c.us"

    try:
        r = requests.post(
            f"{base}/sendMessage/{GREEN_API_TOKEN_INSTANCE}",
            json={"chatId": chat_id, "message": text},
            timeout=15,
        )
        if r.ok:
            return True, f"отправлено в {chat_id}"
        return False, f"ошибка Green-API ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return False, f"ошибка сети: {e}"


def sync_wa_contacts(limit=100):
    synced = 0
    base = wa_base_url()
    if base:
        try:
            r = requests.get(f"{base}/getChats/{GREEN_API_TOKEN_INSTANCE}", timeout=15)
            if r.ok and isinstance(r.json(), list):
                for ch in r.json()[:limit]:
                    cid = str(ch.get("id") or "").strip()
                    if not cid or "@g.us" in cid:
                        continue
                    cname = str(ch.get("name") or ch.get("contactName") or "").strip()
                    phone = re.sub(r"\D", "", cid.split("@")[0])
                    if upsert_contact(cname, phone, cid):
                        synced += 1
        except Exception as e:
            print(f"[WA getChats sync error] {e}")

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT DISTINCT chat_id, sender_name, phone FROM wa_events WHERE is_group = 0 ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    ev_rows = cur.fetchall()
    conn.close()

    for cid, sname, ph in ev_rows:
        if cid and "@g.us" not in str(cid):
            if upsert_contact(sname, ph, cid):
                synced += 1

    return synced


def read_wa_groups_history(limit_per_group=10):
    base = wa_base_url()
    groups_summary = []

    if base:
        try:
            r_chats = requests.get(f"{base}/getChats/{GREEN_API_TOKEN_INSTANCE}", timeout=15)
            if r_chats.ok and isinstance(r_chats.json(), list):
                group_chats = [c for c in r_chats.json() if "@g.us" in str(c.get("id", ""))]
                for g in group_chats[:10]:
                    gid = g.get("id")
                    gname = g.get("name") or gid
                    try:
                        r_hist = requests.post(
                            f"{base}/getChatHistory/{GREEN_API_TOKEN_INSTANCE}",
                            json={"chatId": gid, "count": limit_per_group},
                            timeout=15,
                        )
                        msgs = []
                        if r_hist.ok and isinstance(r_hist.json(), list):
                            for m in reversed(r_hist.json()):
                                m_type = m.get("typeMessage", "")
                                txt = (
                                    m.get("textMessage")
                                    or (m.get("extendedTextMessageData") or {}).get("text")
                                    or f"[{m_type}]"
                                )
                                author = m.get("senderName") or m.get("senderId") or "Участник"
                                msgs.append(f"{author}: {txt}")
                        groups_summary.append(f"Группа «{gname}» ({gid}):\n" + ("\n".join(msgs) if msgs else "нет сообщений"))
                    except Exception as e:
                        groups_summary.append(f"Группа «{gname}» ({gid}): ошибка чтения ({e})")
        except Exception as e:
            print(f"[WA groups read error] {e}")

    if not groups_summary:
        ev = get_recent_wa_events(limit=25, only_groups=True)
        if ev:
            lines = [f"[{r[5]}] {r[1]} ({r[0]}): {r[3]}" for r in ev]
            groups_summary.append("Сохранённые сообщения из групп:\n" + "\n".join(lines))

    return "\n\n".join(groups_summary) if groups_summary else "Данные по группам WhatsApp пока не найдены."


def generate_image_bytes(prompt):
    if not client or not prompt:
        return None
    try:
        res = client.models.generate_images(
            model=IMAGE_MODEL,
            prompt=prompt,
            config=types.GenerateImagesConfig(
                number_of_images=1,
                output_mime_type="image/png",
                aspect_ratio="1:1",
            ),
        )
        if res.generated_images:
            return res.generated_images[0].image.image_bytes
    except Exception as e:
        print(f"[Image gen error] {e}")
    return None


# ==========================================
# 4. СИСТЕМНЫЙ КОНТЕКСТ, КОНТАКТЫ И РОЛИ
# ==========================================
def build_contacts_and_roles_context():
    contacts = get_all_contacts(limit=100)
    if not contacts:
        return "Контакты пока не добавлены."
    lines = []
    for _, name, phone, chat_id, role_note in contacts:
        role_part = f" | роль/заметка: {role_note}" if role_note else ""
        lines.append(f"- {name or phone}: тел. {phone}, chat_id={chat_id}{role_part}")
    return "\n".join(lines)


def build_system_instruction():
    user_name = get_setting("user_name", "Семён Викторович")
    assistant_name = get_setting("assistant_name", "Николь")
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    facts = get_all_knowledge()
    facts_text = "\n".join(f"- {f[1]}" for f in facts) if facts else "- Особых правил пока нет"
    contacts_text = build_contacts_and_roles_context()

    return f"""Ты — {assistant_name}, персональный ИИ-ассистент и помощница пользователя по имени {user_name}.
Твоя задача: помогать {user_name} в Telegram (отвечать на вопросы, вести память и правила, вести учёт финансов, искать информацию, генерировать картинки, докладывать о входящих личных сообщениях WhatsApp и отправлять сообщения в личные чаты WhatsApp ТОЛЬКО по прямому разрешению/команде {user_name} из Telegram).

ЖЁСТКИЕ ПРАВИЛА БЕЗОПАСНОСТИ ДЛЯ WHATSAPP:
1. НИКОГДА не отвечай на входящие сообщения в WhatsApp сама и по собственной инициативе.
2. СТРОГО ЗАПРЕЩЕНО отправлять любые сообщения в группы WhatsApp (@g.us) — ни по команде, ни автоматически.
3. Отправка в WhatsApp разрешена ТОЛЬКО в личные чаты (@c.us / номер телефона) и ТОЛЬКО когда {user_name} в текущем сообщении в Telegram явно дал разрешение и указал адресата и текст (или подтвердил отправку).
4. Если получатель или текст не ясны — сначала уточни у {user_name} в Telegram, не добавляй тег отправки.

Стиль общения в WhatsApp при отправке по команде: {wa_style}.
Память, правила и инструкции {user_name}:
{facts_text}

Контакты и роли (до 100 контактов):
{contacts_text}

Специальные теги, которые можно добавлять в самом конце ответа (система обработает их автоматически):
1. Отправка личного сообщения в WhatsApp ТОЛЬКО по прямому разрешению {user_name}:
   [SEND_WA: {{"chat_id": "77001234567@c.us", "text": "текст сообщения"}}]
   Никогда не используй этот тег для групп (@g.us) и без явного разрешения {user_name}.
2. Генерация картинки:
   [GEN_IMAGE: подробное описание картинки на русском или английском]
3. Запись расхода или дохода:
   [FINANCE: {{"kind": "expense", "amount": 5000, "currency": "KZT", "category": "продукты", "note": "покупка"}}]
4. Чтение и анализ групп WhatsApp (только для отчёта в Telegram, без отправки в группы):
   [READ_WA_GROUPS]
5. Сохранение контакта или роли:
   [SAVE_CONTACT: {{"name": "Имя", "phone": "77001234567", "role_note": "роль или связь"}}]

Отвечай живо, по делу, уважительно и без лишней воды."""


def process_generated_tags(raw_text, tg_token, tg_chat_id):
    if not raw_text:
        return ""

    text = raw_text

    # 1. Контакты
    for m in re.finditer(r"\[SAVE_CONTACT:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            upsert_contact(
                obj.get("name", ""),
                obj.get("phone", ""),
                obj.get("chat_id", ""),
                obj.get("role_note", ""),
            )
        except Exception as e:
            print(f"[SAVE_CONTACT tag error] {e}")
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

    # 3. Чтение групп WA
    if "[READ_WA_GROUPS]" in text:
        text = text.replace("[READ_WA_GROUPS]", "").strip()
        groups_report = read_wa_groups_history(limit_per_group=8)
        text = f"{text}\n\n{groups_report}".strip()

    # 4. Генерация картинки
    img_match = re.search(r"\[GEN_IMAGE:\s*(.+?)\s*\]", text, flags=re.DOTALL)
    text = re.sub(r"\[GEN_IMAGE:\s*.+?\s*\]", "", text, flags=re.DOTALL).strip()
    if img_match and tg_token and tg_chat_id:
        img_prompt = img_match.group(1).strip()
        tg_typing(tg_token, tg_chat_id)
        img_bytes = generate_image_bytes(img_prompt)
        if img_bytes:
            tg_send_photo(tg_token, tg_chat_id, img_bytes, caption=img_prompt[:200])
        else:
            text = f"{text}\n[Не удалось сгенерировать изображение]".strip()

    # 5. Отправка личного сообщения в WhatsApp от имени помощницы Николь по команде из Telegram
    for m in re.finditer(r"\[SEND_WA:\s*(\{.*?\})\s*\]", text, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            target = str(obj.get("chat_id") or obj.get("phone") or "").strip()
            msg_body = str(obj.get("text") or "").strip()
            ok, status = wa_send_message(target, msg_body)
            if ok:
                clean_phone = re.sub(r"\D", "", target.split("@")[0])
                full_cid = target if "@" in target else f"{clean_phone}@c.us"
                log_wa_event(full_cid, "Николь", clean_phone, msg_body, is_group=0)
                text = f"{text}\n✅ Николь отправила в WhatsApp ({full_cid}): «{msg_body}»".strip()
            else:
                text = f"{text}\n❌ Не удалось отправить в WhatsApp: {status}".strip()
        except Exception as e:
            text = f"{text}\n❌ Ошибка отправки в WhatsApp: {e}".strip()
    text = re.sub(r"\[SEND_WA:\s*\{.*?\}\s*\]", "", text, flags=re.DOTALL).strip()

    return text


# ==========================================
# 5. ОБРАБОТКА TELEGRAM И МЕНЮ
# ==========================================
def main_menu_keyboard():
    return {
        "keyboard": [
            [{"text": "💬 WhatsApp Центр"}, {"text": "💰 Финансы"}],
            [{"text": "📒 Контакты"}, {"text": "🧠 Память и Обучение"}],
            [{"text": "⚙️ Настройки и Статус"}],
        ],
        "resize_keyboard": True,
    }


def handle_tg_message(msg):
    token = get_tg_token()
    if not token:
        return
    allowed_id = get_setting("allowed_user_id", ALLOWED_TG_ID)
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    user_id = str((msg.get("from") or {}).get("id", ""))

    if allowed_id and user_id != allowed_id and chat_id != allowed_id:
        return

    tg_typing(token, chat_id)
    user_text = ""

    if "text" in msg:
        user_text = (msg.get("text") or "").strip()
    elif "voice" in msg:
        ogg_bytes = tg_download_voice(token, (msg.get("voice") or {}).get("file_id"))
        if ogg_bytes:
            user_text = transcribe_voice_bytes(ogg_bytes, mime_type="audio/ogg")
            if user_text:
                tg_send_text(token, chat_id, f"🎙 Услышал: «{user_text}»")
                tg_typing(token, chat_id)
            else:
                tg_send_text(token, chat_id, "Не удалось распознать голосовое сообщение.")
                return
        else:
            tg_send_text(token, chat_id, "Не удалось скачать голосовое сообщение.")
            return
    elif "audio" in msg:
        aud = msg.get("audio") or {}
        aud_bytes = tg_download_voice(token, aud.get("file_id"))
        if aud_bytes:
            user_text = transcribe_voice_bytes(aud_bytes, mime_type=aud.get("mime_type") or "audio/mpeg")
            if user_text:
                tg_send_text(token, chat_id, f"🎧 Услышал: «{user_text}»")
                tg_typing(token, chat_id)

    if not user_text:
        return

    if user_text == "/start":
        welcome = (
            "Привет, Семён Викторович! На связи Николь — ваш ИИ-помощник.\n"
            "Я вижу входящие сообщения в WhatsApp, докладываю вам в Telegram, не отвечаю сама "
            "и не пишу в группы. В личные чаты WhatsApp пишу только по вашему прямому разрешению."
        )
        try:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": welcome, "reply_markup": main_menu_keyboard()},
                timeout=10,
            )
        except Exception as e:
            print(f"[Start send error] {e}")
        return

    if user_text == "💬 WhatsApp Центр":
        events = get_recent_wa_events(limit=10)
        if not events:
            tg_send_text(token, chat_id, "Входящих и исходящих сообщений WhatsApp в базе пока нет.")
        else:
            lines = [f"• [{r[5]}] {r[1]} ({r[0]}): {r[3]}" for r in events]
            tg_send_text(token, chat_id, "💬 Последние события WhatsApp:\n\n" + "\n".join(lines))
        return

    if user_text == "💰 Финансы":
        totals, recent = get_finance_summary()
        t_lines = [f"• {k} ({cur}): {amt}" for k, cur, amt in totals] or ["Пока записей нет."]
        r_lines = [f"• [{r[6]}] {r[1]} {r[2]} {r[3]} — {r[4]} ({r[5]})" for r in recent]
        tg_send_text(token, chat_id, "💰 Сводка финансов:\n" + "\n".join(t_lines) + "\n\nПоследние операции:\n" + "\n".join(r_lines))
        return

    if user_text == "📒 Контакты":
        synced = sync_wa_contacts(limit=100)
        contacts = get_all_contacts(limit=100)
        c_lines = [f"• {c[1]} — {c[2]} ({c[3]}){' [' + c[4] + ']' if c[4] else ''}" for c in contacts]
        tg_send_text(
            token,
            chat_id,
            f"📒 Контакты (синхронизировано: {synced}, всего в базе: {len(contacts)}):\n\n"
            + ("\n".join(c_lines[:40]) if c_lines else "Список пуст."),
        )
        return

    if user_text == "🧠 Память и Обучение":
        facts = get_all_knowledge()
        f_lines = [f"{idx + 1}. {f[1]}" for idx, f in enumerate(facts)]
        tg_send_text(
            token,
            chat_id,
            "🧠 Сохранённые правила и память:\n\n"
            + ("\n".join(f_lines) if f_lines else "Пока пусто. Напишите: «Запомни: ...» или «Обучи: ...»."),
        )
        return

    if user_text == "⚙️ Настройки и Статус":
        status_txt = (
            "⚙️ Статус сервиса:\n"
            f"• ChatGPT (OpenAI): {'OK (' + OPENAI_MODEL + ')' if OPENAI_API_KEY else 'нет OPENAI_API_KEY'}\n"
            f"• Gemini (резерв): {'OK' if bool(client) else 'нет ключа'}\n"
            f"• Green-API WhatsApp: {'OK' if bool(wa_base_url()) else 'не настроен'}\n"
            f"• Режим WA: строгий (без автоответов, группы запрещены)\n"
            f"• Стиль WA: {get_setting('wa_style', 'вежливый, деловой, живой')}\n"
            f"• Контактов в базе: {len(get_all_contacts(limit=100))}\n"
            f"• Правил в памяти: {len(get_all_knowledge())}"
        )
        tg_send_text(token, chat_id, status_txt)
        return

    if user_text.startswith("/add_contact"):
        parts = user_text.replace("/add_contact", "", 1).strip().split()
        if len(parts) >= 2:
            c_phone = parts[0]
            c_name = " ".join(parts[1:])
            if upsert_contact(c_name, c_phone):
                tg_send_text(token, chat_id, f"Контакт сохранён: {c_name} ({c_phone}).")
            else:
                tg_send_text(token, chat_id, "Не удалось сохранить контакт. Укажите номер и имя.")
        else:
            tg_send_text(token, chat_id, "Формат: /add_contact 77001234567 Имя")
        return

    mem_match = re.match(
        r"^(?:запомни|запомнить|правило|в дальнейшем|обучи|обучение|инструкция)[:\s]+(.+)$",
        user_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if mem_match:
        fact_txt = mem_match.group(1).strip()
        if fact_txt:
            add_knowledge(fact_txt)
            save_tg_msg("user", user_text)
            save_tg_msg("assistant", f"Принято. Запомнил правило: «{fact_txt}»")
            tg_send_text(token, chat_id, f"Принято. Запомнил правило: «{fact_txt}»")
            return

    if not OPENAI_API_KEY and not client:
        tg_send_text(token, chat_id, "Не настроен OPENAI_API_KEY.")
        return

    save_tg_msg("user", user_text)
    recent_wa = get_recent_wa_events(limit=15)
    wa_block = (
        "\n".join(f"[{r[5]}] {r[1]} ({r[2]}, {r[0]}): {r[3]}" for r in recent_wa)
        if recent_wa
        else "Сообщений WhatsApp пока нет."
    )
    tg_hist = get_tg_history(limit=10)
    hist_block = "\n".join(f"{r}: {c}" for r, c in tg_hist)

    prompt = f"""Последние события WhatsApp:
{wa_block}

История диалога в Telegram:
{hist_block}

Команда / сообщение пользователя:
{user_text}"""

    raw_reply = ""
    if OPENAI_API_KEY:
        try:
            r = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": OPENAI_MODEL,
                    "messages": [
                        {"role": "system", "content": build_system_instruction()},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.65,
                },
                timeout=45,
            )
            if r.ok:
                data = r.json()
                raw_reply = (data["choices"][0]["message"]["content"] or "").strip()
            else:
                raw_reply = f"Ошибка OpenAI ({r.status_code}): {r.text[:300]}"
        except Exception as e:
            raw_reply = f"Ошибка при обращении к ChatGPT: {e}"
    else:
        try:
            resp = client.models.generate_content(
                model=TEXT_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=build_system_instruction(),
                    temperature=0.65,
                ),
            )
            raw_reply = (resp.text or "").strip()
        except Exception as e:
            raw_reply = f"Ошибка при обращении к модели: {e}"

    final_reply = process_generated_tags(raw_reply, token, chat_id)
    if final_reply:
        save_tg_msg("assistant", final_reply)
        tg_send_text(token, chat_id, final_reply)


# ==========================================
# 6. ОБРАБОТКА WHATSAPP WEBHOOK (НИКОЛЬ)
# ==========================================
def handle_whatsapp_payload(payload):
    webhook_type = payload.get("typeWebhook", "")

    if webhook_type not in ("incomingMessageReceived", ""):
        return

    sender_data = payload.get("senderData") or {}
    msg_data = payload.get("messageData") or {}

    chat_id = str(sender_data.get("chatId") or "").strip()
    sender_name = str(sender_data.get("senderName") or sender_data.get("sender") or "Собеседник").strip()
    raw_sender = str(sender_data.get("sender") or chat_id.split("@")[0])
    phone = re.sub(r"\D", "", raw_sender)
    is_group = 1 if "@g.us" in chat_id else 0

    type_msg = msg_data.get("typeMessage", "")
    text = ""
    if type_msg == "textMessage":
        text = ((msg_data.get("textMessageData") or {}).get("textMessage") or "").strip()
    elif type_msg == "extendedTextMessage":
        text = ((msg_data.get("extendedTextMessageData") or {}).get("text") or "").strip()
    elif type_msg:
        text = f"[вложение: {type_msg}]"

    if not text or not chat_id:
        return

    if sender_name == "Николь":
        return

    # Сохраняем входящее сообщение и контакт в базу
    log_wa_event(chat_id, sender_name, phone, text, is_group=is_group)
    if not is_group:
        upsert_contact(sender_name, phone, chat_id)

    # Автоответы в WhatsApp СТРОГО ЗАПРЕЩЕНЫ:
    # Николь пишет в WhatsApp ТОЛЬКО в личные чаты по вашему прямому разрешению из Telegram.
    # В группы (@g.us) ничего не отправляем и доклад в Telegram не шлём.
    if is_group:
        return

    token = get_tg_token()
    allowed_id = get_setting("allowed_user_id", ALLOWED_TG_ID)

    if token and allowed_id:
        tg_send_text(
            token,
            allowed_id,
            f"📩 Личное сообщение WhatsApp | {sender_name} ({phone})\n"
            f"Сообщение: «{text}»\n\n"
            f"Я не отвечала сама. Если нужно ответить — напишите здесь, кому и что отправить.",
        )


# ==========================================
# 7. МАРШРУТЫ FLASK
# ==========================================
@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "status": "ok",
        "service": "nikol-assistant",
        "time": datetime.utcnow().isoformat() + "Z",
    })


@app.route("/telegram-webhook", methods=["POST"])
@app.route("/webhook", methods=["POST"])
def telegram_webhook():
    data = request.get_json(silent=True) or {}
    msg = data.get("message") or data.get("edited_message")
    if msg:
        threading.Thread(target=handle_tg_message, args=(msg,), daemon=True).start()
    return jsonify({"ok": True}), 200


@app.route("/whatsapp-webhook", methods=["POST"])
@app.route("/whatsapp/webhook", methods=["POST"])
def whatsapp_webhook():
    payload = request.get_json(silent=True) or {}
    threading.Thread(target=handle_whatsapp_payload, args=(payload,), daemon=True).start()
    return jsonify({"ok": True}), 200


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
