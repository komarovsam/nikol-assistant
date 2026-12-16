import os
import re
import json
import time
import base64
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify
import requests
from google import genai
from google.genai import types

app = Flask(__name__)

# ==========================================
# 1. НАСТРОЙКИ И ОКРУЖЕНИЕ
# ==========================================
DEFAULT_NEW_TOKEN = "9105804705:AAFLNy78kzhg4DIc7x20oT1mE05x-gsb1RI"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TEXT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-pro").strip()
IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").strip()
TIMEZONE_NAME = os.environ.get("TIMEZONE", "Asia/Almaty").strip()

GREEN_API_ID_INSTANCE = os.environ.get("GREEN_API_ID_INSTANCE", "").strip()
GREEN_API_TOKEN_INSTANCE = os.environ.get("GREEN_API_TOKEN_INSTANCE", "").strip()
GREEN_API_HOST = os.environ.get("GREEN_API_HOST", "https://api.green-api.com").strip().rstrip("/")
if GREEN_API_HOST and not GREEN_API_HOST.startswith("http"):
    GREEN_API_HOST = f"https://{GREEN_API_HOST}"

ESC_TG_TOKEN = os.environ.get("TG_AGENT_TOKEN", "").strip()
ESC_TG_USER_ID = os.environ.get("ALLOWED_TELEGRAM_USER_ID", "").strip()

DB_PATH = os.environ.get("DB_PATH", "assistant.db").strip()

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def get_current_dt_str():
    try:
        tz = ZoneInfo(TIMEZONE_NAME)
        now = datetime.now(tz)
    except Exception:
        now = datetime.now()
    weekdays_ru = [
        "понедельник",
        "вторник",
        "среда",
        "четверг",
        "пятница",
        "суббота",
        "воскресенье",
    ]
    wd = weekdays_ru[now.weekday()]
    return f"{now.strftime('%d.%m.%Y')} ({wd}), время: {now.strftime('%H:%M')} ({TIMEZONE_NAME})"


# ==========================================
# 2. БАЗА ДАННЫХ SQLITE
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
            fact TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            chat_id TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS finances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_type TEXT NOT NULL,
            amount REAL NOT NULL,
            comment TEXT DEFAULT '',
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
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS main_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_states (
            user_id TEXT PRIMARY KEY,
            mode TEXT DEFAULT '',
            payload TEXT DEFAULT ''
        )
    """)

    env_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    active_token = env_token or DEFAULT_NEW_TOKEN
    cur.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('bot_token', ?)",
        (active_token,),
    )
    if env_token:
        cur.execute(
            "UPDATE settings SET value = ? WHERE key = 'bot_token'",
            (env_token,),
        )

    allowed_env = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    if allowed_env:
        cur.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('allowed_user_id', ?)",
            (allowed_env,),
        )

    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('wa_mode', 'approve')")
    cur.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('wa_style', 'вежливый, деловой, живой')"
    )
    cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('wa_read_groups', 'off')")

    conn.commit()
    conn.close()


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
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()
    conn.close()


def get_tg_token():
    env_t = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if env_t:
        return env_t
    db_t = get_setting("bot_token", "").strip()
    return db_t or DEFAULT_NEW_TOKEN


def is_allowed_user(user_id):
    allowed = get_setting("allowed_user_id", os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip())
    if not allowed:
        return True
    allowed_ids = [x.strip() for x in allowed.replace(";", ",").split(",") if x.strip()]
    return str(user_id) in allowed_ids


def set_user_state(user_id, mode="", payload=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO user_states (user_id, mode, payload) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET mode = excluded.mode, payload = excluded.payload",
        (str(user_id), mode, payload),
    )
    conn.commit()
    conn.close()


def get_user_state(user_id):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT mode, payload FROM user_states WHERE user_id = ?", (str(user_id),))
    row = cur.fetchone()
    conn.close()
    return (row[0], row[1]) if row else ("", "")


def add_knowledge(fact):
    fact_clean = (fact or "").strip()
    if not fact_clean:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT INTO knowledge (fact) VALUES (?)", (fact_clean,))
    conn.commit()
    conn.close()


def get_all_knowledge():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, fact, created_at FROM knowledge ORDER BY id ASC")
    rows = cur.fetchall()
    conn.close()
    return rows


def delete_knowledge_by_id(rule_id):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM knowledge WHERE id = ?", (int(rule_id),))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def upsert_contact(name, phone, chat_id=""):
    name_clean = (name or "").strip() or "Без имени"
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 7:
        return False
    cid = (chat_id or "").strip() or f"{digits}@c.us"
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id FROM contacts WHERE phone = ?", (digits,))
    existing = cur.fetchone()
    if existing:
        cur.execute(
            "UPDATE contacts SET name = ?, chat_id = ? WHERE id = ?",
            (name_clean, cid, existing[0]),
        )
    else:
        cur.execute(
            "INSERT INTO contacts (name, phone, chat_id) VALUES (?, ?, ?)",
            (name_clean, digits, cid),
        )
    conn.commit()
    conn.close()
    return True


def parse_and_import_contacts(raw_text):
    if not raw_text:
        return 0
    imported = 0

    if "BEGIN:VCARD" in raw_text.upper():
        cards = re.split(r"BEGIN:VCARD", raw_text, flags=re.IGNORECASE)
        for card in cards:
            if not card.strip():
                continue
            fn_match = re.search(r"^FN[^:]*:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
            tel_match = re.search(r"^TEL[^:]*:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
            if tel_match:
                cname = (fn_match.group(1) if fn_match else "Контакт").strip()
                cphone = re.sub(r"\D", "", tel_match.group(1))
                if upsert_contact(cname, cphone):
                    imported += 1
        return imported

    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        phones = re.findall(r"(?:\+?\d[\d\-\s\(\)]{6,}\d)", s)
        if not phones:
            continue
        raw_phone = phones[-1]
        digits = re.sub(r"\D", "", raw_phone)
        if len(digits) < 7:
            continue
        name_part = s.replace(raw_phone, " ")
        name_part = re.sub(r"[\|\-;:,]+", " ", name_part)
        name_part = re.sub(r"\s+", " ", name_part).strip() or "Контакт"
        if upsert_contact(name_part, digits):
            imported += 1

    return imported


def get_contacts_list(limit=100):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, name, phone, chat_id FROM contacts ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    if len(rows) < limit:
        cur.execute(
            "SELECT DISTINCT sender_name, phone, chat_id FROM wa_events "
            "WHERE chat_id NOT LIKE '%@g.us' AND COALESCE(phone, '') != '' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        known_phones = {re.sub(r"\D", "", str(r[2])) for r in rows}
        idx_start = len(rows) + 1000
        for s_name, s_phone, s_cid in cur.fetchall():
            digits = re.sub(r"\D", "", str(s_phone or s_cid or ""))
            if len(digits) >= 7 and digits not in known_phones:
                known_phones.add(digits)
                rows.append((idx_start, s_name or digits, digits, s_cid or f"{digits}@c.us"))
                idx_start += 1
                if len(rows) >= limit:
                    break
    conn.close()
    return rows[:limit]


def sync_recent_wa_contacts(limit=100):
    synced = 0
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT sender_name, phone, chat_id FROM wa_events "
            "WHERE chat_id NOT LIKE '%@g.us' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        ev_rows = cur.fetchall()
        conn.close()
        for s_name, s_phone, s_cid in ev_rows:
            digits = re.sub(r"\D", "", str(s_phone or str(s_cid or "").split("@")[0]))
            if len(digits) >= 7 and upsert_contact(s_name or digits, digits, s_cid or f"{digits}@c.us"):
                synced += 1
    except Exception as e:
        print(f"[WA events contact sync error] {e}")

    if not wa_is_configured():
        return synced
    base = f"{GREEN_API_HOST}/waInstance{GREEN_API_ID_INSTANCE}"
    try:
        r = requests.get(f"{base}/getChats/{GREEN_API_TOKEN_INSTANCE}", timeout=12)
        if r.ok and isinstance(r.json(), list):
            for chat in r.json()[:limit]:
                cid = str(chat.get("id") or chat.get("chatId") or "").strip()
                if not cid or cid.endswith("@g.us"):
                    continue
                cname = str(chat.get("name") or chat.get("contactName") or cid.split("@")[0]).strip()
                digits = re.sub(r"\D", "", cid.split("@")[0])
                if len(digits) >= 7 and upsert_contact(cname, digits, cid):
                    synced += 1
    except Exception as e:
        print(f"[WA getChats sync error] {e}")
    return synced


def add_finance_tx(tx_type, amount, comment=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO finances (tx_type, amount, comment) VALUES (?, ?, ?)",
        (tx_type, float(amount), (comment or "").strip()),
    )
    conn.commit()
    conn.close()


def get_finance_summary():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(SUM(amount), 0) FROM finances WHERE tx_type = 'income'")
    income = float(cur.fetchone()[0] or 0)
    cur.execute("SELECT COALESCE(SUM(amount), 0) FROM finances WHERE tx_type = 'expense'")
    expense = float(cur.fetchone()[0] or 0)
    cur.execute(
        "SELECT tx_type, amount, comment, created_at FROM finances ORDER BY id DESC LIMIT 8"
    )
    recent = cur.fetchall()
    conn.close()
    return income, expense, income - expense, recent


def log_wa_event(chat_id, sender_name, phone, text):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO wa_events (chat_id, sender_name, phone, message_text) VALUES (?, ?, ?, ?)",
        (chat_id, sender_name, phone, text),
    )
    conn.commit()
    conn.close()


def get_recent_wa_events(limit=12, groups_only=False):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if groups_only:
        cur.execute(
            "SELECT chat_id, sender_name, phone, message_text, created_at FROM wa_events "
            "WHERE chat_id LIKE '%@g.us' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    else:
        cur.execute(
            "SELECT chat_id, sender_name, phone, message_text, created_at FROM wa_events ORDER BY id DESC LIMIT ?",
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
        "SELECT sender_name, message_text, created_at FROM wa_events "
        "WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
        (str(chat_id), limit),
    )
    rows = cur.fetchall()
    conn.close()
    rows.reverse()
    return rows


def save_main_msg(user_id, role, content):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO main_history (user_id, role, content) VALUES (?, ?, ?)",
        (str(user_id), role, content),
    )
    conn.commit()
    conn.close()


def get_main_history(user_id, limit=12):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT role, content FROM main_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (str(user_id), limit),
    )
    rows = cur.fetchall()
    conn.close()
    rows.reverse()
    return rows


# ==========================================
# 3. УТИЛИТЫ TELEGRAM И WHATSAPP
# ==========================================
def main_keyboard():
    return {
        "keyboard": [
            [{"text": "💬 WhatsApp Центр"}, {"text": "💰 Финансы"}],
            [{"text": "📒 Контакты"}, {"text": "🧠 Память и Обучение"}],
            [{"text": "⚙️ Настройки и Статус"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def tg_send_text(token, chat_id, text, reply_markup=None):
    if not token or not chat_id or not text:
        return
    try:
        payload = {
            "chat_id": chat_id,
            "text": str(text)[:4000],
            "reply_markup": reply_markup if reply_markup is not None else main_keyboard(),
        }
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15,
        )
    except Exception as e:
        print(f"[TG sendMessage error] {e}")


def tg_send_typing(token, chat_id):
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


def notify_owner_escalation(main_token, main_user_id, text):
    target_token = ESC_TG_TOKEN or main_token
    target_chat = ESC_TG_USER_ID or main_user_id
    if target_token and target_chat and text:
        try:
            requests.post(
                f"https://api.telegram.org/bot{target_token}/sendMessage",
                json={"chat_id": target_chat, "text": str(text)[:4000]},
                timeout=15,
            )
        except Exception as e:
            print(f"[Escalation TG send error] {e}")


def tg_send_photo_bytes(token, chat_id, img_bytes, caption=""):
    if not token or not chat_id or not img_bytes:
        return False
    try:
        files = {"photo": ("image.png", img_bytes, "image/png")}
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = str(caption)[:1024]
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data=data,
            files=files,
            timeout=30,
        )
        return r.ok
    except Exception as e:
        print(f"[TG sendPhoto error] {e}")
        return False


def tg_download_file_bytes(token, file_id):
    if not token or not file_id:
        return None
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
            timeout=10,
        ).json()
        file_path = (info.get("result") or {}).get("file_path")
        if not file_path:
            return None
        r = requests.get(
            f"https://api.telegram.org/file/bot{token}/{file_path}",
            timeout=25,
        )
        return r.content if r.ok else None
    except Exception as e:
        print(f"[TG download file error] {e}")
        return None


def wa_is_configured():
    return bool(GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE)


def wa_send_message(target_chat_id, text):
    if not wa_is_configured():
        return False, "не заданы GREEN_API_ID_INSTANCE / GREEN_API_TOKEN_INSTANCE"
    if not target_chat_id:
        return False, "не указан получатель в WhatsApp"

    cid = str(target_chat_id).strip()
    if "@" not in cid:
        digits = re.sub(r"\D", "", cid)
        if not digits:
            return False, "некорректный номер телефона"
        cid = f"{digits}@c.us"

    base = f"{GREEN_API_HOST}/waInstance{GREEN_API_ID_INSTANCE}"
    typing_ms = int(min(max(len(text) * 25, 800), 2500))

    try:
        requests.post(
            f"{base}/sendTyping/{GREEN_API_TOKEN_INSTANCE}",
            json={"chatId": cid, "typingTime": typing_ms, "typingType": "text"},
            timeout=4,
        )
    except Exception:
        pass

    time.sleep(min(typing_ms / 1000.0, 1.0))

    try:
        r = requests.post(
            f"{base}/sendMessage/{GREEN_API_TOKEN_INSTANCE}",
            json={"chatId": cid, "message": text},
            timeout=12,
        )
        if r.ok:
            return True, f"отправлено в {cid}"
        return False, f"ошибка Green-API ({r.status_code}): {r.text[:200]}"
    except Exception as e:
        return False, f"ошибка сети при отправке в WA: {e}"


# ==========================================
# 4. РАСПОЗНАВАНИЕ ГОЛОСА, КАРТИНКИ И ФИНАНСОВ
# ==========================================
def transcribe_voice_bytes(audio_bytes, mime_type="audio/ogg"):
    if not client or not audio_bytes:
        return ""
    clean_mime = (mime_type or "audio/ogg").split(";")[0].strip() or "audio/ogg"
    models_to_try = []
    for m in ("gemini-2.5-flash", TEXT_MODEL):
        if m and m not in models_to_try:
            models_to_try.append(m)

    for m_name in models_to_try:
        try:
            resp = client.models.generate_content(
                model=m_name,
                contents=[
                    types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime),
                    "Распознай голосовое сообщение на русском языке. Верни только чистый распознанный текст без лишних комментариев.",
                ],
            )
            txt = (resp.text or "").strip()
            if txt:
                return txt
        except Exception as e:
            print(f"[Voice transcribe error on {m_name}] {e}")
    return ""


def generate_image_bytes(prompt_text):
    if not client or not prompt_text:
        return None, "Не задан GEMINI_API_KEY или пустой запрос на генерацию картинки."

    try:
        resp = client.models.generate_content(
            model=IMAGE_MODEL,
            contents=prompt_text,
            config=types.GenerateContentConfig(
                response_modalities=["IMAGE", "TEXT"],
            ),
        )
        candidates = getattr(resp, "candidates", None) or []
        for cand in candidates:
            content = getattr(cand, "content", None)
            for part in getattr(content, "parts", None) or []:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    raw = inline.data
                    if isinstance(raw, bytes):
                        return raw, ""
                    if isinstance(raw, str):
                        return base64.b64decode(raw), ""
    except Exception as e:
        err_msg = str(e)
    else:
        err_msg = "Модель не вернула картинку."

    try:
        img_resp = client.models.generate_images(
            model="imagen-3.0-generate-002",
            prompt=prompt_text,
            config=types.GenerateImagesConfig(
                number_of_images=1,
                output_mime_type="image/png",
            ),
        )
        generated = getattr(img_resp, "generated_images", None) or []
        if generated:
            img_obj = getattr(generated[0], "image", None)
            img_bytes = getattr(img_obj, "image_bytes", None)
            if img_bytes:
                return img_bytes, ""
    except Exception as e2:
        err_msg = f"{err_msg}; запасной генератор: {e2}"

    return None, f"Не удалось сгенерировать картинку ({err_msg})"


def parse_finance_in_context(text, forced_type=None):
    if not text:
        return None

    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(к|k|тыс|тысяч)?", text, flags=re.IGNORECASE)
    if not m:
        return None

    num_str = m.group(1).replace(",", ".")
    try:
        amount = float(num_str)
    except ValueError:
        return None

    suffix = (m.group(2) or "").lower()
    if suffix in ("к", "k", "тыс", "тысяч"):
        amount *= 1000.0

    if amount <= 0:
        return None

    tx_type = forced_type
    if not tx_type:
        low = text.lower()
        income_markers = (
            "доход",
            "пришло",
            "прилетело",
            "получил",
            "получила",
            "оплатили",
            "заплатили",
            "зарплата",
            "аванс",
            "выручка",
            "поступление",
            "плюс",
            "+",
        )
        expense_markers = (
            "расход",
            "потратил",
            "потратила",
            "ушло",
            "купил",
            "купила",
            "оплатил",
            "оплатила",
            "списали",
            "вышел",
            "вышло",
            "обошлось",
            "обед",
            "ужин",
            "такси",
            "кофе",
            "продукты",
            "минус",
            "-",
        )
        if any(w in low for w in income_markers) and not any(w in low for w in expense_markers):
            tx_type = "income"
        elif any(w in low for w in expense_markers):
            tx_type = "expense"
        else:
            return None

    comment = text[: m.start()] + text[m.end() :]
    comment = re.sub(
        r"\b(на|за|по|в|около|примерно|вышел|вышло|потратил|потратила|пришло|прилетело|доход|расход)\b",
        " ",
        comment,
        flags=re.IGNORECASE,
    )
    comment = re.sub(r"\s+", " ", comment).strip(" ,.-—:;")
    return tx_type, amount, comment


# ==========================================
# 5. ИИ-МОЗГ АССИСТЕНТА СЭМ
# ==========================================
def build_system_instruction():
    wa_mode = get_setting("wa_mode", "approve")
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    facts = get_all_knowledge()
    facts_block = "\n".join(f"- {f[1]}" for f in facts) if facts else "- Специальных правил пока нет"
    contacts = get_contacts_list(limit=100)
    contacts_block = (
        "\n".join(f"- {c[1]}: {c[2]} ({c[3]})" for c in contacts)
        if contacts
        else "- База контактов пока пуста"
    )
    current_dt = get_current_dt_str()

    return f"""Ты — Сэм, умный, сильный и универсальный ИИ-ассистент уровня ChatGPT / Gemini для Семёна Викторовича и главный командный центр в Telegram.
Текущая дата и время: {current_dt}.

Твои возможности и задачи:
1. Отвечать на любые вопросы, рассуждать, писать тексты и код, считать, планировать и разбираться в сложных задачах.
2. На вопросы о текущей/завтрашней дате или дне недели отвечать точно исходя из {current_dt}, а для актуальных фактов, новостей и любой информации из сети использовать встроенный поиск Google.
3. Понимать контекст связей и ролей контактов (например, если в памяти или переписке указано, кто жена, коллега, друг или клиент — учитывать это при запросах вроде «напиши моей жене»).
4. Если просят нарисовать, сгенерировать или сделать картинку/изображение — добавлять в конец ответа тег:
   [GEN_IMAGE: подробное описание картинки]
5. Если Семён просит отправить сообщение кому-то в WhatsApp (по имени, роли из контекста или по номеру), генерировать живой текст в текущем стиле общения ({wa_style}) и добавлять в конец ответа тег:
   [SEND_WA: {{"chat_id": "77001234567@c.us", "text": "текст сообщения"}}]

Обучаемая память и правила Сэма:
{facts_block}

Известные контакты (до 100 последних):
{contacts_block}

Текущий режим WhatsApp-агента: {wa_mode} (approve = предлагать/спрашивать одобрение, auto = отвечать автоматически).
Стиль общения в WhatsApp: {wa_style}."""


def build_main_prompt(user_id, user_text):
    history = get_main_history(user_id, limit=10)
    hist_lines = [f"{r}: {c}" for r, c in history]
    recent_wa = get_recent_wa_events(limit=6)
    wa_lines = [f"[{e[4]}] {e[1]} ({e[2]}): {e[3]}" for e in recent_wa]

    return f"""Недавние события в WhatsApp:
{chr(10).join(wa_lines) if wa_lines else "нет свежих сообщений"}

История диалога:
{chr(10).join(hist_lines) if hist_lines else "начало диалога"}

Запрос пользователя: {user_text}"""


def process_generated_tags(token, chat_id, raw_text):
    text_out = raw_text or ""

    send_matches = re.findall(r"\[SEND_WA:\s*(\{.*?\})\s*\]", text_out, flags=re.DOTALL)
    img_matches = re.findall(r"\[GEN_IMAGE:\s*(.*?)\s*\]", text_out, flags=re.DOTALL)

    clean_text = re.sub(r"\[SEND_WA:\s*\{.*?\}\s*\]", "", text_out, flags=re.DOTALL)
    clean_text = re.sub(r"\[GEN_IMAGE:\s*.*?\s*\]", "", clean_text, flags=re.DOTALL).strip()

    wa_statuses = []
    for raw_json in send_matches:
        try:
            cmd = json.loads(raw_json)
            target = str(cmd.get("chat_id", "")).strip()
            msg_to_send = str(cmd.get("text", "")).strip()
            ok, status = wa_send_message(target, msg_to_send)
            if ok and msg_to_send:
                cid_log = target if "@" in target else f"{re.sub(r'\\D', '', target)}@c.us"
                phone_log = re.sub(r"\D", "", cid_log.split("@")[0])
                log_wa_event(cid_log, "Николь", phone_log, msg_to_send)
            wa_statuses.append(f"Николь (WhatsApp): {status}")
        except Exception as e:
            wa_statuses.append(f"Николь (WhatsApp) ошибка команды: {e}")

    final_msg = clean_text
    if wa_statuses:
        final_msg = f"{final_msg}\n\n" + "\n".join(wa_statuses) if final_msg else "\n".join(wa_statuses)

    if final_msg.strip():
        tg_send_text(token, chat_id, final_msg.strip())

    for img_prompt in img_matches:
        p = img_prompt.strip()
        if not p:
            continue
        img_bytes, err = generate_image_bytes(p)
        if img_bytes:
            tg_send_photo_bytes(token, chat_id, img_bytes, caption=f"🖼 {p[:900]}")
        else:
            tg_send_text(token, chat_id, f"⚠️ {err}")


# ==========================================
# 6. ОБРАБОТЧИКИ МЕНЮ И КОМАНД TELEGRAM
# ==========================================
def show_wa_center(token, chat_id):
    mode = get_setting("wa_mode", "approve")
    style = get_setting("wa_style", "вежливый, деловой, живой")
    recent = get_recent_wa_events(limit=5)
    ev_lines = (
        "\n".join(f"• {e[1]} ({e[2]}): {e[3]}" for e in recent)
        if recent
        else "• Входящих сообщений пока нет"
    )
    mode_label = "🔒 Одобрение перед отправкой" if mode == "approve" else "⚡ Авто-ответ"
    msg = (
        f"💬 *WhatsApp Центр*\n\n"
        f"• Шлюз Green-API: {'активен' if wa_is_configured() else 'не задан'}\n"
        f"• Режим: {mode_label}\n"
        f"• Стиль: {style}\n\n"
        f"*Последние сообщения:*\n{ev_lines}\n\n"
        f"Команды управления:\n"
        f"• `/wa_approve` — отвечать только после вашего одобрения\n"
        f"• `/wa_auto` — включить авто-ответы\n"
        f"• `/wa_style <текст>` — задать стиль ответов\n"
        f"• Или просто напишите: *«Напиши Алексею, что буду через 20 минут»*"
    )
    tg_send_text(token, chat_id, msg)


def show_finances(token, chat_id):
    income, expense, balance, recent = get_finance_summary()
    lines = []
    for tx_type, amount, comment, dt in recent:
        sign = "+" if tx_type == "income" else "-"
        lbl = "Доход" if tx_type == "income" else "Расход"
        lines.append(f"• {sign}{amount:g} ({lbl}) — {comment or 'без комментария'} [{dt}]")
    recent_block = "\n".join(lines) if lines else "• Записей пока нет"

    msg = (
        f"💰 *Финансовый кабинет*\n\n"
        f"• Поступления: +{income:g}\n"
        f"• Расходы: -{expense:g}\n"
        f"• Баланс: {balance:g}\n\n"
        f"*Последние операции:*\n{recent_block}\n\n"
        f"Вы можете просто написать в свободной форме, например:\n"
        f"• *«Обед вышел на 1500»*\n"
        f"• *«Прилетело 50к за проект»*\n"
        f"Или использовать команды `/income 15000 заказ` и `/expense 2500 такси`."
    )
    tg_send_text(token, chat_id, msg)


def show_contacts(token, chat_id):
    synced = sync_recent_wa_contacts(limit=100)
    contacts = get_contacts_list(limit=100)
    lines = [f"{idx}. {c[1]} — `{c[2]}`" for idx, c in enumerate(contacts, 1)]
    block = "\n".join(lines[:40]) if lines else "Пока контактов нет."
    extra = f"\n…и ещё {len(lines) - 40} контактов" if len(lines) > 40 else ""
    sync_note = f"\n🔄 Синхронизировано из WhatsApp: {synced}" if synced else ""
    msg = (
        f"📒 *Контакты ({len(contacts)})*{sync_note}\n\n"
        f"{block}{extra}\n\n"
        f"Чтобы добавить контакты, отправьте список (по одному на строку, например `Алексей 77001234567`) "
        f"или `.vcf`-файл, либо напишите:\n"
        f"`/add_contact Имя 77001234567`"
    )
    tg_send_text(token, chat_id, msg)


def show_memory(token, chat_id):
    facts = get_all_knowledge()
    lines = [f"{f[0]}. {f[1]}" for f in facts]
    block = "\n".join(lines) if lines else "Правил пока нет."
    msg = (
        f"🧠 *Память и Обучение Сэма*\n\n"
        f"{block}\n\n"
        f"Чтобы обучить новому правилу, просто напишите:\n"
        f"• *«Запомни: ...»* или *«Правило: ...»*\n"
        f"• Или используйте `/learn <правило>` и `/forget <№>`."
    )
    tg_send_text(token, chat_id, msg)


def show_settings(token, chat_id):
    msg = (
        f"⚙️ *Настройки и Статус*\n\n"
        f"• Модель текста: `{TEXT_MODEL}`\n"
        f"• Модель картинок: `{IMAGE_MODEL}`\n"
        f"• Часовой пояс: `{TIMEZONE_NAME}`\n"
        f"• Текущее время: `{get_current_dt_str()}`\n"
        f"• Gemini API: `{'активен' if client else 'не задан'}`\n"
        f"• Green-API: `{'активен' if wa_is_configured() else 'не задан'}`\n"
        f"• Режим WhatsApp: `{get_setting('wa_mode', 'approve')}`\n"
        f"• Стиль WhatsApp: `{get_setting('wa_style', 'вежливый, деловой, живой')}`"
    )
    tg_send_text(token, chat_id, msg)


def handle_tg_update(token, update):
    msg = update.get("message")
    if not msg:
        return

    chat_id = msg["chat"]["id"]
    user_id = msg["from"]["id"]
    if not is_allowed_user(user_id):
        return

    user_text = ""
    if "text" in msg:
        user_text = msg["text"].strip()
    elif "voice" in msg:
        voice_info = msg["voice"]
        audio_bytes = tg_download_file_bytes(token, voice_info.get("file_id"))
        mime = voice_info.get("mime_type") or "audio/ogg"
        user_text = transcribe_voice_bytes(audio_bytes, mime_type=mime)
        if user_text:
            tg_send_text(token, chat_id, f"🎙 Распознал: «{user_text}»")
        else:
            tg_send_text(token, chat_id, "Не удалось распознать голосовое сообщение.")
            return
    elif "audio" in msg:
        audio_info = msg["audio"]
        audio_bytes = tg_download_file_bytes(token, audio_info.get("file_id"))
        mime = audio_info.get("mime_type") or "audio/mpeg"
        user_text = transcribe_voice_bytes(audio_bytes, mime_type=mime)
        if user_text:
            tg_send_text(token, chat_id, f"🎵 Распознал аудио: «{user_text}»")
        else:
            tg_send_text(token, chat_id, "Не удалось распознать аудиофайл.")
            return
    elif "document" in msg:
        doc = msg["document"]
        fname = (doc.get("file_name") or "").lower()
        doc_bytes = tg_download_file_bytes(token, doc.get("file_id"))
        if doc_bytes and fname.endswith(".vcf"):
            text_vcf = doc_bytes.decode("utf-8", errors="ignore")
            cnt = parse_and_import_contacts(text_vcf)
            tg_send_text(token, chat_id, f"📒 Импортировано контактов из .vcf: {cnt}")
            return

    if not user_text:
        return

    tg_send_typing(token, chat_id)
    low = user_text.lower().strip()

    # Управление чтением групп WhatsApp по фразам и командам
    if low in ("читай группы", "включи группы", "/wa_groups_on"):
        set_setting("wa_read_groups", "on")
        tg_send_text(
            token,
            chat_id,
            "👥 Включил чтение и анализ групп WhatsApp. Теперь буду следить за группами и присылать краткие сводки.",
        )
        return
    if low in ("не читай группы", "выключи группы", "хватит читать группы", "/wa_groups_off"):
        set_setting("wa_read_groups", "off")
        tg_send_text(
            token,
            chat_id,
            "🔇 Выключил чтение групп WhatsApp. Сообщения из групп больше не анализирую и не присылаю.",
        )
        return
    if low in ("сводка по группам", "что в группах", "анализ групп"):
        grp_events = get_recent_wa_events(limit=25, groups_only=True)
        if not grp_events:
            tg_send_text(token, chat_id, "👥 В базе пока нет сохранённых сообщений из групп WhatsApp.")
            return
        if client:
            grp_text = "\n".join(
                f"[{e[4]}] ({e[0]}) {e[1]}: {e[3]}" for e in grp_events
            )
            try:
                s_resp = client.models.generate_content(
                    model=TEXT_MODEL,
                    contents=(
                        "Проанализируй сообщения из групп WhatsApp и дай краткую, понятную сводку для Семёна Викторовича "
                        "(основные темы, важные договорённости, вопросы или задачи):\n\n" + grp_text
                    ),
                    config=types.GenerateContentConfig(
                        system_instruction=build_system_instruction(),
                        temperature=0.5,
                    ),
                )
                tg_send_text(token, chat_id, f"👥 *Краткий анализ групп WhatsApp:*\n\n{(s_resp.text or '').strip()}")
            except Exception as e:
                tg_send_text(token, chat_id, f"⚠️ Не удалось сделать анализ групп: {e}")
        return

    # Быстрые кнопки кабинета
    if low in ("/start", "/menu", "меню"):
        set_user_state(user_id, "", "")
        tg_send_text(
            token,
            chat_id,
            "Привет, Семён Викторович! Сэм на связи — готов решать задачи, искать в Google, "
            "генерировать картинки, слушать голосовые, вести финансы и управлять WhatsApp.",
        )
        return
    if "whatsapp центр" in low:
        show_wa_center(token, chat_id)
        return
    if "финансы" in low:
        show_finances(token, chat_id)
        return
    if "контакты" in low:
        show_contacts(token, chat_id)
        return
    if "память и обучение" in low:
        show_memory(token, chat_id)
        return
    if "настройки и статус" in low:
        show_settings(token, chat_id)
        return

    # Команды управления
    if low == "/wa_approve":
        set_setting("wa_mode", "approve")
        tg_send_text(token, chat_id, "🔒 Режим WhatsApp: одобрение перед отправкой.")
        return
    if low == "/wa_auto":
        set_setting("wa_mode", "auto")
        tg_send_text(token, chat_id, "⚡ Режим WhatsApp: авто-ответы включены.")
        return
    if low.startswith("/wa_style "):
        style_val = user_text[9:].strip()
        if style_val:
            set_setting("wa_style", style_val)
            tg_send_text(token, chat_id, f"✍️ Стиль ответов в WhatsApp обновлён: {style_val}")
        return
    if low.startswith("/learn "):
        rule = user_text[7:].strip()
        if rule:
            add_knowledge(rule)
            tg_send_text(token, chat_id, f"🧠 Запомнил правило: «{rule}»")
        return
    if low.startswith("/forget "):
        num_str = re.sub(r"\D", "", user_text[8:])
        if num_str and delete_knowledge_by_id(int(num_str)):
            tg_send_text(token, chat_id, f"🗑 Удалил правило №{num_str}.")
        else:
            tg_send_text(token, chat_id, "Не нашёл правило с таким номером.")
        return
    if low.startswith("/add_contact "):
        raw_c = user_text[13:].strip()
        if raw_c:
            cnt = parse_and_import_contacts(raw_c)
            if cnt:
                tg_send_text(token, chat_id, f"📒 Добавлено/обновлено контактов: {cnt}")
            else:
                tg_send_text(token, chat_id, "Не удалось разобрать контакт. Пример: /add_contact Алексей 77001234567")
        return
    # Авто-запоминание фраз "Запомни: ..." / "Правило: ..." / указаний поведения
    mem_match = re.match(
        r"^(?:запомни|запомнить|правило|в дальнейшем)[:\s]+(.+)$",
        user_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if mem_match:
        fact_txt = mem_match.group(1).strip()
        if fact_txt:
            add_knowledge(fact_txt)
            tg_send_text(token, chat_id, "Принято.")
            return

    # Контекстное распознавание финансов при явных финансовых фразах / командах
    forced_tx = None
    if low.startswith("/income ") or low.startswith("+доход "):
        forced_tx = "income"
    elif low.startswith("/expense ") or low.startswith("-расход "):
        forced_tx = "expense"

    fin_parsed = parse_finance_in_context(user_text, forced_type=forced_tx)
    if fin_parsed and (
        forced_tx
        or re.search(
            r"\b(доход|расход|потратил|потратила|пришло|прилетело|купил|купила|оплатил|оплатила|вышел|вышло|обед|ужин|такси|зарплата|аванс)\b",
            low,
        )
    ):
        tx_type, amount, comment = fin_parsed
        add_finance_tx(tx_type, amount, comment)
        lbl = "Доход" if tx_type == "income" else "Расход"
        sign = "+" if tx_type == "income" else "-"
        tg_send_text(
            token,
            chat_id,
            f"💰 Записал {lbl.lower()}: {sign}{amount:g}" + (f" ({comment})" if comment else ""),
        )
        return

    # Состояния пользователя (например, ввод контактов или финансов)
    mode, _ = get_user_state(user_id)
    if mode == "awaiting_contact":
        cnt = parse_and_import_contacts(user_text)
        set_user_state(user_id, "", "")
        tg_send_text(token, chat_id, f"📒 Добавлено/обновлено контактов: {cnt}")
        return
    if mode in ("awaiting_income", "awaiting_expense"):
        f_type = "income" if mode == "awaiting_income" else "expense"
        parsed = parse_finance_in_context(user_text, forced_type=f_type)
        set_user_state(user_id, "", "")
        if parsed:
            tx_type, amount, comment = parsed
            add_finance_tx(tx_type, amount, comment)
            lbl = "доход" if tx_type == "income" else "расход"
            sign = "+" if tx_type == "income" else "-"
            tg_send_text(
                token,
                chat_id,
                f"💰 Записал {lbl}: {sign}{amount:g}" + (f" ({comment})" if comment else ""),
            )
        else:
            tg_send_text(token, chat_id, "Не удалось распознать сумму. Пример: 15000 заказ")
        return

    # Основной ответ ИИ с Google Search, генерацией картинок и командами WhatsApp
    if not client:
        tg_send_text(token, chat_id, "⚠️ Не задан GEMINI_API_KEY в переменных окружения.")
        return

    save_main_msg(user_id, "user", user_text)
    tg_send_typing(token, chat_id)
    try:
        resp = client.models.generate_content(
            model=TEXT_MODEL,
            contents=build_main_prompt(user_id, user_text),
            config=types.GenerateContentConfig(
                system_instruction=build_system_instruction(),
                tools=[{"google_search": {}}],
                temperature=0.7,
            ),
        )
        ai_text = (resp.text or "").strip()
    except Exception as e:
        tg_send_text(token, chat_id, f"⚠️ Ошибка обращения к модели: {e}")
        return

    save_main_msg(user_id, "assistant", ai_text)
    tg_send_typing(token, chat_id)
    process_generated_tags(token, chat_id, ai_text)


# ==========================================
# 7. МАРШРУТЫ (WEBHOOKS)
# ==========================================
@app.route("/", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "assistant": "Sam & Nicole",
        "text_model": TEXT_MODEL,
        "image_model": IMAGE_MODEL,
        "timezone": TIMEZONE_NAME,
        "gemini_ready": bool(client),
        "wa_ready": wa_is_configured(),
        "wa_read_groups": get_setting("wa_read_groups", "off"),
    })


@app.route("/telegram-webhook", methods=["POST"])
def telegram_webhook():
    update = request.get_json(silent=True) or {}
    token = get_tg_token()
    try:
        handle_tg_update(token, update)
    except Exception as e:
        print(f"[TG webhook error] {e}")
    return "OK", 200


@app.route("/whatsapp-webhook", methods=["POST"])
@app.route("/whatsapp/webhook", methods=["POST"])
def whatsapp_webhook():
    payload = request.get_json(silent=True) or {}
    webhook_type = payload.get("typeWebhook", "")
    if webhook_type != "incomingMessageReceived":
        return "OK", 200

    sender_data = payload.get("senderData") or {}
    msg_data = payload.get("messageData") or {}

    if sender_data.get("fromMe") is True:
        return "OK", 200

    chat_id = str(sender_data.get("chatId", "")).strip()
    sender_name = str(sender_data.get("senderName") or sender_data.get("sender") or "Неизвестный").strip()
    phone = re.sub(r"\D", "", str(sender_data.get("sender", "")))

    # Защита от зацикливания, если вебхук вернул собственное сообщение от Николь
    if sender_name.lower() in ("николь", "nicole"):
        return "OK", 200

    type_msg = msg_data.get("typeMessage", "")
    text = ""
    if type_msg == "textMessage":
        text = ((msg_data.get("textMessageData") or {}).get("textMessage") or "").strip()
    elif type_msg == "extendedTextMessage":
        text = ((msg_data.get("extendedTextMessageData") or {}).get("text") or "").strip()
    else:
        text = f"[вложение: {type_msg}]"

    if not text or not chat_id:
        return "OK", 200

    # Защита от дубликата одного и того же входящего сообщения
    recent_same = get_chat_wa_history(chat_id, limit=1)
    if recent_same and recent_same[-1][0] == sender_name and recent_same[-1][1] == text:
        return "OK", 200

    is_group = chat_id.endswith("@g.us")
    read_groups = get_setting("wa_read_groups", "off") == "on"

    if is_group and not read_groups:
        return "OK", 200

    upsert_contact(sender_name, phone, chat_id)
    log_wa_event(chat_id, sender_name, phone, text)

    token = get_tg_token()
    allowed_id = get_setting("allowed_user_id", os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip())
    wa_style = get_setting("wa_style", "вежливый, деловой, живой")
    facts = get_all_knowledge()
    facts_block = "\n".join(f"- {f[1]}" for f in facts) if facts else "- Специальных правил пока нет"
    chat_hist = get_chat_wa_history(chat_id, limit=8)
    chat_hist_block = (
        "\n".join(f"[{h[2]}] {h[0]}: {h[1]}" for h in chat_hist)
        if chat_hist
        else "История этого чата пуста"
    )

    if is_group and read_groups:
        if client and token and allowed_id:
            grp_prompt = (
                f"В группе WhatsApp ({chat_id}) новое сообщение от {sender_name} ({phone}):\n"
                f"«{text}»\n\n"
                f"Недавний контекст группы:\n{chat_hist_block}\n\n"
                f"Дай краткий анализ того, что происходит в группе, выдели суть и важное для Семёна Викторовича."
            )
            try:
                g_resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=grp_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=build_system_instruction(),
                        temperature=0.5,
                    ),
                )
                grp_summary = (g_resp.text or "").strip()
            except Exception as e:
                grp_summary = f"Новое в группе ({chat_id}) от {sender_name}: {text}\n(ошибка анализа: {e})"

            tg_send_text(
                token,
                allowed_id,
                f"👥 Группа WA ({chat_id}) | {sender_name}\nСообщение: {text}\n\n{grp_summary}",
            )
        return "OK", 200

    ai_summary = ""
    nicole_reply = ""
    needs_owner_help = False
    raw_ai = ""
    fast_model = "gemini-2.5-flash"

    if client:
        nicole_prompt = (
            f"Ты — Николь, помощница Семёна Викторовича в WhatsApp.\n"
            f"Стиль общения: {wa_style}.\n"
            f"База знаний и правил от Семёна:\n{facts_block}\n\n"
            f"История переписки с {sender_name} ({chat_id}):\n{chat_hist_block}\n\n"
            f"Новое входящее сообщение от {sender_name} ({phone}): «{text}».\n\n"
            f"Правила работы:\n"
            f"1. Если это первое/новое обращение в диалоге, вежливо представься как Николь, помощница Семёна Викторовича, а в продолжении диалога общайся живо и естественно в контексте.\n"
            f"2. Если в сообщении есть задача (например, сделать картинку или найти информацию через Google), выполни её.\n"
            f"3. На обычные живые реплики, вопросы общего характера и светскую переписку отвечай сама в рамках контекста и правил — ставь тег [NEED_OWNER_HELP] ТОЛЬКО если собеседник задаёт конкретный закрытый вопрос по делам/решениям/договоренностям Семёна, которого нет в базе знаний и контексте.\n"
            f"4. Если нужна картинка, добавь в конец тег [GEN_IMAGE: подробное описание картинки].\n\n"
            f"Сформируй ответ ровно в таком формате:\n"
            f"ОТВЕТ_НИКОЛЬ: <текст ответа для собеседника в WhatsApp>\n"
            f"ВЫЖИМКА_ДЛЯ_СЭМА: <короткая выжимка для Семёна>"
        )
        try:
            ai_resp = client.models.generate_content(
                model=fast_model,
                contents=nicole_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=build_system_instruction(),
                    tools=[{"google_search": {}}],
                    temperature=0.65,
                ),
            )
            raw_ai = (ai_resp.text or "").strip()
        except Exception as e:
            raw_ai = (
                f"ОТВЕТ_НИКОЛЬ: Здравствуйте! Я Николь, помощница Семёна Викторовича, "
                f"уточню этот вопрос у него и вернусь с ответом.\n"
                f"ВЫЖИМКА_ДЛЯ_СЭМА: Ошибка генерации ({e})"
            )

        needs_owner_help = "[NEED_OWNER_HELP]" in raw_ai
        raw_clean = raw_ai.replace("[NEED_OWNER_HELP]", "").strip()

        m_nicole = re.search(
            r"ОТВЕТ_НИКОЛЬ:\s*(.*?)(?=\nВЫЖИМКА_ДЛЯ_СЭМА:|$)",
            raw_clean,
            flags=re.DOTALL,
        )
        m_sum = re.search(
            r"ВЫЖИМКА_ДЛЯ_СЭМА:\s*(.*)",
            raw_clean,
            flags=re.DOTALL,
        )
        nicole_reply = m_nicole.group(1).strip() if m_nicole else ""
        ai_summary = (m_sum.group(1) if m_sum else raw_clean).strip()
    else:
        nicole_reply = ""
        ai_summary = f"Новое сообщение в WhatsApp от {sender_name}: {text}"
        needs_owner_help = True

    clean_for_tg = re.sub(r"\[GEN_IMAGE:.*?\]", "", ai_summary, flags=re.DOTALL).strip()
    clean_wa_reply = re.sub(r"\[GEN_IMAGE:.*?\]", "", nicole_reply, flags=re.DOTALL).strip()
    wa_ok = False
    wa_status = "ответ не сформирован"
    if clean_wa_reply:
        wa_ok, wa_status = wa_send_message(chat_id, clean_wa_reply[:1500])
        if wa_ok:
            log_wa_event(chat_id, "Николь", phone, clean_wa_reply[:1500])

    if token and allowed_id:
        if not wa_ok:
            tg_send_text(
                token,
                allowed_id,
                f"📩 WhatsApp | {sender_name} ({phone})\n"
                f"Текст: {text}\n"
                f"❌ Не удалось отправить ответ в WhatsApp ({wa_status})\n"
                f"{clean_for_tg}",
            )
        else:
            tg_send_text(
                token,
                allowed_id,
                f"📩 WhatsApp | {sender_name} ({phone})\n"
                f"Текст: {text}\n"
                f"{clean_for_tg}",
            )
        if "[GEN_IMAGE:" in raw_ai:
            process_generated_tags(token, allowed_id, raw_ai)

    if needs_owner_help:
        notify_owner_escalation(
            token,
            allowed_id,
            f"❓ Николь нужна подсказка по WhatsApp!\n"
            f"От кого: {sender_name} ({phone}, {chat_id})\n"
            f"Сообщение: «{text}»\n\n"
            f"Напишите здесь, что ответить или какое правило запомнить — и передайте через бота Сэму.",
        )

    return "OK", 200


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
