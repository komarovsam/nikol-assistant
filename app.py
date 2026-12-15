import base64
from datetime import datetime, timedelta, timezone
import io
import json
import os
import re
import sqlite3
import threading
import time
from flask import Flask, jsonify, request
from google import genai
from google.genai import types
import requests

app = Flask(__name__)

# --- Промпт для генерации/обновления app.py без прошлых ошибок ---
NICOLE_APP_PROMPT = """
Напиши полный, готовый к запуску на Render однофайловый скрипт app.py на Python (Flask + gunicorn) для личного AI-ассистента Николь (Telegram + WhatsApp через GreenAPI + Google Gemini API).

Строгие требования к коду, чтобы исключить все прошлые ошибки:
1. Никаких лишних скобок, кавычек, пробелов или переносов строк внутри URL: все ссылки к Telegram API должны начинаться строго с "https://api.telegram.org/bot..." и "https://api.telegram.org/file/bot...".
2. Все переменные окружения (TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, GREEN_API_ID_INSTANCE / GREENAPI_INSTANCE_ID, GREEN_API_TOKEN_INSTANCE / GREENAPI_TOKEN, имена моделей и базовые URL) очищай от любых пробельных символов через re.sub(r"\s+", "", val or "").
3. Никогда не выводи полный токен бота или секретные ключи в print/логи; при ошибках запросов к Telegram API логируй статус и текст ответа.
4. Добавь статус "печатает..." в обоих каналах:
   - в Telegram — через sendChatAction (typing / upload_photo / upload_document / find_location), включая фоновое удержание статуса во время долгих операций (run_with_tg_typing) и паузу перед отправкой;
   - в WhatsApp через GreenAPI — через sendChatState (chatPresence: "typing") перед отправкой сообщения/файла/локации и при входящем обращении, в безопасном блоке try/except, чтобы возможные ограничения аккаунта не мешали доставке.
5. Сохрани SQLite-хранилище (инициализация при старте и создание директории БД), маршруты GET /, POST /telegram/webhook, POST /whatsapp/webhook, работу с памятью диалогов, контактами, генерацией и разбором картинок, голосом, документами, поиском в интернете, местами/геолокацией и эскалацией вопросов из WhatsApp владельцу в Telegram.
6. Проверь синтаксис всего файла: корректные комментарии с #, корректное __name__, отсутствие незакрытых скобок/кавычек и обрезанных строк. Верни только готовый код app.py без лишних пояснений.
"""

# --- Модели и настройки ---
STRONG_MODEL = re.sub(
    r"\s+",
    "",
    os.getenv("GEMINI_STRONG_MODEL")
    or os.getenv("GEMINI_MODEL")
    or "gemini-4-carbon",
)
LIGHT_MODEL = re.sub(
    r"\s+",
    "",
    os.getenv("GEMINI_LIGHT_MODEL")
    or os.getenv("GEMINI_FAST_MODEL")
    or "gemini-4-hydrogen",
)
IMAGE_MODEL = re.sub(
    r"\s+",
    "",
    os.getenv("GEMINI_IMAGE_MODEL") or "gemini-nano-banana-3",
)

STRONG_FALLBACK_CANDIDATES = [
    STRONG_MODEL,
    "gemini-3.1-pro-preview",
    "gemini-2.5-pro",
    LIGHT_MODEL,
    "gemini-2.5-flash",
]
LIGHT_FALLBACK_CANDIDATES = [
    LIGHT_MODEL,
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    STRONG_MODEL,
]
IMAGE_FALLBACK_CANDIDATES = [
    IMAGE_MODEL,
    "gemini-nano-banana",
    "imagen-3.0-generate-002",
]

GEMINI_API_KEY = re.sub(r"\s+", "", os.getenv("GEMINI_API_KEY") or "")
TELEGRAM_BOT_TOKEN = re.sub(
    r"\s+", "", os.getenv("TELEGRAM_BOT_TOKEN") or ""
)
ALLOWED_USER_ID_RAW = (
    os.getenv("TELEGRAM_ALLOWED_USER_ID")
    or os.getenv("OWNER_TELEGRAM_ID")
    or ""
).strip()
OWNER_TELEGRAM_ID = int(re.sub(r"\D", "", ALLOWED_USER_ID_RAW) or "0")

GREENAPI_INSTANCE_ID = re.sub(
    r"\s+",
    "",
    os.getenv("GREEN_API_ID_INSTANCE")
    or os.getenv("GREENAPI_INSTANCE_ID")
    or "720122849279",
)
GREENAPI_TOKEN = re.sub(
    r"\s+",
    "",
    os.getenv("GREEN_API_TOKEN_INSTANCE")
    or os.getenv("GREENAPI_TOKEN")
    or "",
)

_custom_base = re.sub(
    r"\s+",
    "",
    os.getenv("GREENAPI_BASE_URL") or os.getenv("GREEN_API_API_URL") or "",
).rstrip("/")
_prefix = GREENAPI_INSTANCE_ID[:4] if len(GREENAPI_INSTANCE_ID) >= 4 else ""
GREENAPI_BASE_URLS = (
    [_custom_base]
    if _custom_base
    else [
        u
        for u in [
            f"https://{_prefix}.api.green-api.com" if _prefix else "",
            "https://api.green-api.com",
        ]
        if u
    ]
)

DB_PATH = (os.getenv("DB_PATH") or "nikol.db").strip()
WA_CONTACTS_JSON = os.getenv("WA_CONTACTS_JSON", "")
AUTO_SYNC_WA_CONTACTS = (
    os.getenv("AUTO_SYNC_WA_CONTACTS") or "1"
).strip().lower() not in ("0", "false", "no")
AUTO_SELF_IMPROVE = (
    os.getenv("AUTO_SELF_IMPROVE") or "1"
).strip().lower() not in ("0", "false", "no")
AUTO_REPLY_WA = (
    os.getenv("AUTO_REPLY_WA") or "1"
).strip().lower() not in ("0", "false", "no")

TZ_OFFSET_HOURS = float(os.getenv("TZ_OFFSET_HOURS") or "5")
DEFAULT_CITY_CONTEXT = (
    os.getenv("DEFAULT_CITY_CONTEXT") or "Текели / Талдыкорган, Казахстан"
).strip()
DAILY_CONTEXT_LIMIT = int(os.getenv("DAILY_CONTEXT_LIMIT") or "25")
RECENT_CHATS_FULL_LIMIT = int(os.getenv("RECENT_CHATS_FULL_LIMIT") or "10")
RECENT_CHAT_MESSAGES_PER_CHAT = int(
    os.getenv("RECENT_CHAT_MESSAGES_PER_CHAT") or "30"
)
WEEKLY_SYNC_HOURS = float(os.getenv("WEEKLY_SYNC_HOURS") or "168")
TYPING_DELAY_SECONDS = float(os.getenv("TYPING_DELAY_SECONDS") or "1.0")
WA_SEND_DELAY_SECONDS = float(os.getenv("WA_SEND_DELAY_SECONDS") or "1.4")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_DB_INITIALIZED = False
_STARTUP_CHATS_CONTEXT = ""

ROLE_ALIASES = {
    "жена": ["супруга", "любовь", "душа моя", "жена"],
    "супруга": ["жена", "любовь", "душа моя", "супруга"],
    "батя": ["папа", "отец", "батя"],
    "папа": ["батя", "отец", "папа"],
    "мама": ["мать", "мамуля", "мама"],
}

DAYS_RU = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]


def get_local_datetime_str() -> str:
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    now = datetime.now(tz)
    day_name = DAYS_RU[now.weekday()]
    return (
        f"{now.strftime('%d.%m.%Y')} ({day_name}), "
        f"время: {now.strftime('%H:%M:%S')} (UTC{TZ_OFFSET_HOURS:+.0f}, Казахстан)"
    )


def is_wa_group_chat(target: str | None) -> bool:
    if not target:
        return False
    t = str(target).strip().lower()
    return "@g.us" in t or "-group" in t


def normalize_kz_or_intl_phone(digits_raw: str) -> str:
    digits = re.sub(r"\D", "", digits_raw or "")
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    return digits


def normalize_private_phone_or_chat_id(target: str) -> str:
    if not target:
        return ""
    t = str(target).strip()
    if is_wa_group_chat(t):
        return ""
    if "@c.us" in t:
        digits = normalize_kz_or_intl_phone(t.split("@", 1)[0])
        return f"{digits}@c.us" if digits else ""
    digits = normalize_kz_or_intl_phone(t)
    return f"{digits}@c.us" if digits else ""


def normalize_any_wa_chat_id(target: str) -> str:
    if not target:
        return ""
    t = str(target).strip()
    if "@g.us" in t:
        return t
    if "@c.us" in t:
        digits = normalize_kz_or_intl_phone(t.split("@", 1)[0])
        return f"{digits}@c.us" if digits else ""
    digits = normalize_kz_or_intl_phone(t)
    return f"{digits}@c.us" if digits else ""


def _humanize_name(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", (raw or "").strip())
    if not cleaned:
        return ""
    if cleaned.lower() in ROLE_ALIASES:
        return cleaned.capitalize()
    return " ".join(
        part.capitalize() if not part.isupper() else part
        for part in cleaned.split(" ")
    )


def _generate_with_fallback(candidates: list[str], contents, config=None):
    if not client:
        raise RuntimeError("Не задан GEMINI_API_KEY")
    seen = set()
    ordered = [m for m in candidates if m and not (m in seen or seen.add(m))]
    last_exc = None
    for model_name in ordered:
        try:
            if config is not None:
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            return client.models.generate_content(
                model=model_name,
                contents=contents,
            )
        except Exception as exc:
            last_exc = exc
            print(f"GEMINI MODEL [{model_name}] FALLBACK: {exc}", flush=True)
    raise last_exc


def init_db(force: bool = False):
    global _DB_INITIALIZED
    if _DB_INITIALIZED and not force:
        return
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rules ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, rule_text TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS improvements ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, improvement_text TEXT NOT NULL)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        mem_cols = [
            r[1] for r in conn.execute("PRAGMA table_info(memory)").fetchall()
        ]
        if "created_at" not in mem_cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_state (
                chat_id TEXT PRIMARY KEY,
                pending_image_topic TEXT,
                pending_wa_recipient TEXT,
                pending_wa_message TEXT
            )
            """
        )
        cols = [
            r[1] for r in conn.execute("PRAGMA table_info(pending_state)").fetchall()
        ]
        if "pending_wa_recipient" not in cols:
            conn.execute(
                "ALTER TABLE pending_state ADD COLUMN pending_wa_recipient TEXT"
            )
        if "pending_wa_message" not in cols:
            conn.execute(
                "ALTER TABLE pending_state ADD COLUMN pending_wa_message TEXT"
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                phone_or_chat_id TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                text_preview TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta_state ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS wa_escalations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wa_chat_id TEXT NOT NULL,
                sender_label TEXT NOT NULL,
                question_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()
    _DB_INITIALIZED = True


def get_meta_value(key: str) -> str | None:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT value FROM meta_state WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else None


def set_meta_value(key: str, value: str):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO meta_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        conn.commit()


def is_weekly_sync_due() -> bool:
    last_raw = get_meta_value("last_weekly_sync_ts")
    if not last_raw:
        return True
    try:
        return (time.time() - float(last_raw)) >= max(
            1.0, WEEKLY_SYNC_HOURS
        ) * 3600.0
    except Exception:
        return True


def create_wa_escalation(
    wa_chat_id: str, sender_label: str, question_text: str
):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE wa_escalations SET status = 'superseded' "
            "WHERE wa_chat_id = ? AND status = 'open'",
            (str(wa_chat_id),),
        )
        conn.execute(
            "INSERT INTO wa_escalations "
            "(wa_chat_id, sender_label, question_text, status) "
            "VALUES (?, ?, ?, 'open')",
            (str(wa_chat_id), sender_label, question_text),
        )
        conn.commit()


def get_latest_open_wa_escalation() -> dict | None:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, wa_chat_id, sender_label, question_text "
            "FROM wa_escalations WHERE status = 'open' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "wa_chat_id": row[1],
        "sender_label": row[2],
        "question_text": row[3],
    }


def close_wa_escalation(escalation_id: int):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE wa_escalations SET status = 'answered' WHERE id = ?",
            (int(escalation_id),),
        )
        conn.commit()


def set_pending_image_topic(chat_id: str, topic: str | None):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute(
            "SELECT pending_wa_recipient, pending_wa_message "
            "FROM pending_state WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
        rec = existing[0] if existing else None
        msg = existing[1] if existing else None
        if topic or rec or msg:
            conn.execute(
                "INSERT INTO pending_state "
                "(chat_id, pending_image_topic, pending_wa_recipient, pending_wa_message) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                "pending_image_topic = excluded.pending_image_topic",
                (str(chat_id), topic, rec, msg),
            )
        else:
            conn.execute(
                "DELETE FROM pending_state WHERE chat_id = ?", (str(chat_id),)
            )
        conn.commit()


def set_pending_wa_send(
    chat_id: str, recipient_label: str | None, message_text: str | None
):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute(
            "SELECT pending_image_topic FROM pending_state WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
        img_topic = existing[0] if existing else None
        if recipient_label or message_text or img_topic:
            conn.execute(
                "INSERT INTO pending_state "
                "(chat_id, pending_image_topic, pending_wa_recipient, pending_wa_message) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                "pending_wa_recipient = excluded.pending_wa_recipient, "
                "pending_wa_message = excluded.pending_wa_message",
                (str(chat_id), img_topic, recipient_label, message_text),
            )
        else:
            conn.execute(
                "DELETE FROM pending_state WHERE chat_id = ?", (str(chat_id),)
            )
        conn.commit()


def get_pending_wa_send(chat_id: str) -> tuple[str | None, str | None]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT pending_wa_recipient, pending_wa_message "
            "FROM pending_state WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
    return (row[0] or None, row[1] or None) if row else (None, None)


def get_rules() -> list[str]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT rule_text FROM rules ORDER BY id ASC"
        ).fetchall()
    return [r[0] for r in rows]


def add_rule(rule_text: str):
    init_db()
    cleaned = rule_text.strip()
    if not cleaned or cleaned.lower() in [r.lower() for r in get_rules()]:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO rules (rule_text) VALUES (?)", (cleaned,)
        )
        conn.commit()


def reset_rules():
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM rules")
        conn.commit()


def get_improvements() -> list[str]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT improvement_text FROM improvements ORDER BY id ASC"
        ).fetchall()
    return [r[0] for r in rows]


def add_improvement(text_item: str):
    init_db()
    cleaned = re.sub(r"\s+", " ", (text_item or "").strip())
    if len(cleaned) < 4 or cleaned.lower() in [
        x.lower() for x in get_improvements()
    ]:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO improvements (improvement_text) VALUES (?)",
            (cleaned,),
        )
        conn.commit()


def record_sent_message(
    channel: str, chat_id: str, message_id: str | None, text_preview: str = ""
):
    if not message_id:
        return
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO sent_messages "
            "(channel, chat_id, message_id, text_preview) VALUES (?, ?, ?, ?)",
            (channel, str(chat_id), str(message_id), text_preview[:200]),
        )
        conn.commit()


def save_memory(channel: str, chat_id: str, role: str, content: str):
    init_db()
    clean_content = (content or "").strip()
    if not clean_content:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO memory (channel, chat_id, role, content) "
            "VALUES (?, ?, ?, ?)",
            (channel, str(chat_id), role, clean_content),
        )
        conn.commit()


def get_recent_messages(
    channel: str, chat_id: str, limit: int = DAILY_CONTEXT_LIMIT
) -> list[dict]:
    init_db()
    safe_limit = max(1, min(int(limit or DAILY_CONTEXT_LIMIT), 60))
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT role, content FROM memory "
            "WHERE channel = ? AND chat_id = ? ORDER BY id DESC LIMIT ?",
            (channel, str(chat_id), safe_limit),
        ).fetchall()
    rows.reverse()
    return [{"role": r, "content": c} for r, c in rows]


def has_wa_assistant_replied(chat_id: str) -> bool:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM memory WHERE channel = 'whatsapp' "
            "AND chat_id = ? AND role = 'assistant' LIMIT 1",
            (str(chat_id),),
        ).fetchone()
    return bool(row)


def get_total_archive_count(
    channel: str | None = None, chat_id: str | None = None
) -> int:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        if channel and chat_id:
            row = conn.execute(
                "SELECT COUNT(*) FROM memory WHERE channel = ? AND chat_id = ?",
                (channel, str(chat_id)),
            ).fetchone()
        elif channel:
            row = conn.execute(
                "SELECT COUNT(*) FROM memory WHERE channel = ?", (channel,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM memory").fetchone()
    return int(row[0] if row else 0)


def upsert_contact(name: str, raw_target: str) -> str:
    init_db()
    clean_name = re.sub(r"\s+", " ", (name or "").strip()).lower()
    norm_id = normalize_any_wa_chat_id(raw_target)
    if not clean_name or not norm_id:
        raise ValueError("Некорректное имя контакта или номер телефона")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO contacts (name, phone_or_chat_id) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "phone_or_chat_id = excluded.phone_or_chat_id",
            (clean_name, norm_id),
        )
        conn.commit()
    return norm_id


def delete_contact(name: str) -> bool:
    init_db()
    clean_name = re.sub(r"\s+", " ", name.strip()).lower()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "DELETE FROM contacts WHERE name = ?", (clean_name,)
        )
        conn.commit()
        return cur.rowcount > 0


def list_contacts() -> list[tuple[str, str]]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT name, phone_or_chat_id FROM contacts ORDER BY id DESC"
        ).fetchall()


def find_contact_name_by_chat_id(chat_id: str) -> str | None:
    norm = normalize_any_wa_chat_id(chat_id)
    if not norm:
        return None
    for name, cid in list_contacts():
        if normalize_any_wa_chat_id(cid) == norm:
            return _humanize_name(name)
    return None


def format_contact_label(chat_id: str, explicit_name: str = "") -> str:
    if explicit_name and not re.fullmatch(
        r"[+\d\s()-@c.usg]+", explicit_name.strip()
    ):
        return _humanize_name(explicit_name)
    found_name = find_contact_name_by_chat_id(chat_id)
    return found_name or "контакту"


def build_frequent_contacts_digest(top_n: int = 8) -> str:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT channel, chat_id, COUNT(*) AS cnt "
            "FROM memory GROUP BY channel, chat_id ORDER BY cnt DESC LIMIT ?",
            (max(1, min(int(top_n), 20)),),
        ).fetchall()
    if not rows:
        return ""
    lines = []
    for ch, cid, cnt in rows:
        label = (
            format_contact_label(cid) if ch == "whatsapp" else "Telegram"
        )
        recent = get_recent_messages(ch, cid, limit=2)
        last_line = recent[-1]["content"][:80] if recent else ""
        suffix = f" (последнее: {last_line})" if last_line else ""
        lines.append(f"- {label} [{ch}, сообщений: {cnt}]{suffix}")
    return "\n".join(lines)


def _wa_get_with_retry(method: str, timeout: int = 10):
    for base_url in GREENAPI_BASE_URLS:
        url = (
            f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/"
            f"{method}/{GREENAPI_TOKEN}"
        )
        for attempt in range(2):
            try:
                r = requests.get(url, timeout=(4, timeout))
                if r.status_code == 200:
                    return r.json()
            except Exception as exc:
                print(
                    f"WA GET {method} [{base_url}] try {attempt+1} error: {exc}",
                    flush=True,
                )
                time.sleep(0.4)
    return None


def sync_wa_chat_history_to_archive(
    chat_id: str, count: int = 30
) -> int:
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN:
        return 0
    norm_chat = normalize_any_wa_chat_id(chat_id)
    if not norm_chat:
        return 0
    imported = 0
    for base_url in GREENAPI_BASE_URLS:
        url = (
            f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/"
            f"getChatHistory/{GREENAPI_TOKEN}"
        )
        try:
            r = requests.post(
                url,
                json={"chatId": norm_chat, "count": count},
                timeout=(6, 15),
            )
            if r.status_code == 200 and isinstance(r.json(), list):
                existing_texts = {
                    m["content"]
                    for m in get_recent_messages(
                        "whatsapp", norm_chat, limit=60
                    )
                }
                for msg in reversed(r.json()):
                    if not isinstance(msg, dict):
                        continue
                    msg_type = msg.get("typeMessage") or ""
                    body = ""
                    if msg_type == "textMessage":
                        body = (msg.get("textMessage") or "").strip()
                    elif msg_type == "extendedTextMessage":
                        body = (
                            (msg.get("extendedTextMessageData") or {}).get(
                                "text"
                            )
                            or ""
                        ).strip()
                    if body and body not in existing_texts:
                        role = (
                            "assistant"
                            if msg.get("type") == "outgoing"
                            else "user"
                        )
                        save_memory("whatsapp", norm_chat, role, body)
                        existing_texts.add(body)
                        imported += 1
                break
        except Exception as exc:
            print(
                f"WA CHAT HISTORY SYNC ERROR [{norm_chat}]: {exc}", flush=True
            )
    return imported


def load_last_10_chats_context(
    max_chats: int = RECENT_CHATS_FULL_LIMIT,
    per_chat: int = RECENT_CHAT_MESSAGES_PER_CHAT,
) -> str:
    init_db()
    if GREENAPI_INSTANCE_ID and GREENAPI_TOKEN:
        chats = _wa_get_with_retry("getChats", timeout=10)
        if isinstance(chats, list):
            taken = 0
            for ch in chats:
                if not isinstance(ch, dict):
                    continue
                cid = (ch.get("id") or "").strip()
                if not cid:
                    continue
                title = (ch.get("name") or "").strip()
                if title and not is_wa_group_chat(cid):
                    try:
                        upsert_contact(title, cid)
                    except Exception:
                        pass
                try:
                    sync_wa_chat_history_to_archive(cid, count=per_chat)
                except Exception as exc:
                    print(
                        f"LAST10 CHAT SYNC ERROR [{cid}]: {exc}", flush=True
                    )
                taken += 1
                if taken >= max_chats:
                    break

    blocks = []
    with sqlite3.connect(DB_PATH) as conn:
        recent_chat_rows = conn.execute(
            "SELECT channel, chat_id, MAX(id) AS last_id "
            "FROM memory GROUP BY channel, chat_id ORDER BY last_id DESC LIMIT ?",
            (max_chats,),
        ).fetchall()
        for ch, cid, _ in recent_chat_rows:
            msgs = get_recent_messages(ch, cid, limit=per_chat)
            if not msgs:
                continue
            label = (
                format_contact_label(cid)
                if ch == "whatsapp"
                else f"Telegram ({cid})"
            )
            lines = "\n".join(f"  {m['role']}: {m['content']}" for m in msgs)
            blocks.append(f"[{ch} | {label}]\n{lines}")
    return "\n\n".join(blocks)


def _warm_last_10_chats_once():
    global _STARTUP_CHATS_CONTEXT
    try:
        _STARTUP_CHATS_CONTEXT = load_last_10_chats_context(
            max_chats=RECENT_CHATS_FULL_LIMIT,
            per_chat=RECENT_CHAT_MESSAGES_PER_CHAT,
        )
    except Exception as exc:
        print(f"WARM LAST10 CHATS ERROR: {exc}", flush=True)


def start_last_10_chats_loader():
    try:
        threading.Thread(
            target=_warm_last_10_chats_once, daemon=True
        ).start()
    except Exception as exc:
        print(f"START LAST10 LOADER ERROR: {exc}", flush=True)


def sync_contacts_from_sources() -> int:
    init_db()
    loaded = 0
    if WA_CONTACTS_JSON.strip():
        try:
            data = json.loads(WA_CONTACTS_JSON)
            if isinstance(data, dict):
                for k, v in data.items():
                    if k and v:
                        try:
                            upsert_contact(str(k), str(v))
                            loaded += 1
                        except Exception:
                            pass
        except Exception as exc:
            print(f"WA_CONTACTS_JSON PARSE ERROR: {exc}", flush=True)

    if AUTO_SYNC_WA_CONTACTS and GREENAPI_INSTANCE_ID and GREENAPI_TOKEN:
        try:
            items = _wa_get_with_retry("getContacts", timeout=12)
            if isinstance(items, list):
                for item in items[:5000]:
                    if not isinstance(item, dict):
                        continue
                    chat_id = (item.get("id") or "").strip()
                    if not chat_id:
                        continue
                    norm_cid = normalize_any_wa_chat_id(chat_id) or chat_id
                    for field_name in (
                        "name",
                        "contactName",
                        "pushname",
                        "shortName",
                    ):
                        val = (item.get(field_name) or "").strip()
                        if val:
                            try:
                                upsert_contact(val, norm_cid)
                                loaded += 1
                            except Exception:
                                pass
        except Exception as exc:
            print(f"WA GET CONTACTS ERROR: {exc}", flush=True)
    return loaded


def sync_all_wa_chats_and_contacts(force: bool = False) -> dict:
    global _STARTUP_CHATS_CONTEXT
    if not force and not is_weekly_sync_due():
        return {
            "contacts": len(list_contacts()),
            "chats": 0,
            "messages_imported": 0,
            "skipped": True,
        }
    contacts_count = sync_contacts_from_sources()
    chats_synced = 0
    messages_imported = 0
    if GREENAPI_INSTANCE_ID and GREENAPI_TOKEN:
        chats = _wa_get_with_retry("getChats", timeout=12)
        if isinstance(chats, list):
            for ch in chats[:100]:
                if not isinstance(ch, dict):
                    continue
                cid = (ch.get("id") or "").strip()
                if not cid:
                    continue
                chat_title = (ch.get("name") or "").strip()
                if chat_title and not is_wa_group_chat(cid):
                    try:
                        upsert_contact(chat_title, cid)
                    except Exception:
                        pass
                imported = sync_wa_chat_history_to_archive(cid, count=50)
                chats_synced += 1
                messages_imported += imported
    _STARTUP_CHATS_CONTEXT = load_last_10_chats_context(
        max_chats=RECENT_CHATS_FULL_LIMIT,
        per_chat=RECENT_CHAT_MESSAGES_PER_CHAT,
    )
    set_meta_value("last_weekly_sync_ts", str(time.time()))
    return {
        "contacts": contacts_count,
        "chats": chats_synced,
        "messages_imported": messages_imported,
        "skipped": False,
    }


def _weekly_sync_worker():
    while True:
        try:
            sync_all_wa_chats_and_contacts(force=False)
        except Exception as exc:
            print(f"WEEKLY SYNC LOOP ERROR: {exc}", flush=True)
        time.sleep(
            min(max(1.0, WEEKLY_SYNC_HOURS) * 3600.0, 24.0 * 3600.0)
        )


def start_background_sync():
    try:
        threading.Thread(target=_weekly_sync_worker, daemon=True).start()
    except Exception as exc:
        print(f"BACKGROUND SYNC START ERROR: {exc}", flush=True)


def get_last_active_wa_chat_id() -> str | None:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT chat_id FROM memory WHERE channel = 'whatsapp' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return row[0] if row and row[0] else None


def find_contact_chat_id(
    name_query: str, allow_group: bool = True
) -> str | None:
    q = re.sub(r"\s+", " ", (name_query or "").strip()).lower()
    if not q:
        return None
    if (
        re.fullmatch(r"[+\d\s()-]{7,20}", q)
        or "@c.us" in q
        or "@g.us" in q
    ):
        norm = (
            normalize_any_wa_chat_id(q)
            if allow_group
            else normalize_private_phone_or_chat_id(q)
        )
        return norm or None

    if q in (
        "ей",
        "ему",
        "её",
        "ее",
        "нему",
        "ней",
        "ней же",
        "ему же",
        "последнему собеседнику",
        "собеседнику",
    ):
        last_wa = get_last_active_wa_chat_id()
        if last_wa:
            return last_wa

    contacts = list_contacts()
    if (
        not contacts
        and AUTO_SYNC_WA_CONTACTS
        and GREENAPI_INSTANCE_ID
        and GREENAPI_TOKEN
    ):
        try:
            sync_contacts_from_sources()
            contacts = list_contacts()
        except Exception:
            pass

    candidates = ROLE_ALIASES.get(q, [q])
    for cand in candidates:
        for name, chat_id in contacts:
            if not allow_group and is_wa_group_chat(chat_id):
                continue
            if name == cand:
                return chat_id
    for cand in candidates:
        for name, chat_id in contacts:
            if not allow_group and is_wa_group_chat(chat_id):
                continue
            if cand in name or name in cand:
                return chat_id
    for cand in candidates:
        stem = (
            cand[:-2]
            if len(cand) >= 5
            else (cand[:-1] if len(cand) >= 4 else cand)
        )
        for name, chat_id in contacts:
            if not allow_group and is_wa_group_chat(chat_id):
                continue
            name_stem = (
                name[:-2]
                if len(name) >= 5
                else (name[:-1] if len(name) >= 4 else name)
            )
            if name.startswith(stem) or cand.startswith(name_stem):
                return chat_id
    return None


def web_search_summary(query: str) -> str:
    if not client or not (query or "").strip():
        return ""
    q = query.strip()
    search_candidates = [STRONG_MODEL, "gemini-2.5-flash", LIGHT_MODEL]
    seen = set()
    ordered = [
        m for m in search_candidates if m and not (m in seen or seen.add(m))
    ]
    for model_name in ordered:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=(
                    "Найди и кратко, точно изложи актуальную информацию по запросу из интернета. "
                    "Укажи ключевые факты, даты и цифры, без воды:\n\n"
                    f"{q}"
                ),
                config=types.GenerateContentConfig(
                    tools=[{"google_search": {}}]
                ),
            )
            txt = (resp.text or "").strip()
            if txt:
                return txt
        except Exception as exc:
            print(f"WEB SEARCH [{model_name}] FALLBACK: {exc}", flush=True)
    return ""


def needs_web_search(text: str) -> bool:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    triggers = (
        "в интернете",
        "на просторах интернета",
        "погугли",
        "найди в сети",
        "актуальн",
        "сегодня",
        "сейчас",
        "свеж",
        "новост",
        "курс",
        "погод",
        "расписан",
        "афиш",
        "цены",
        "сколько стоит",
        "когда выходит",
        "релиз",
        "что нового",
        "последние события",
        "информация о",
        "справка о",
    )
    return any(t in cleaned for t in triggers)


def is_place_or_leisure_query(text: str) -> bool:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    triggers = (
        "ресторан",
        "кафе",
        "кофейн",
        "бар",
        "паб",
        "столов",
        "закусочн",
        "где поесть",
        "где поужинать",
        "где позавтракать",
        "где пообедать",
        "где отдохнуть",
        "куда сходить",
        "куда пойти",
        "отдохнуть",
        "развлеч",
        "парк",
        "кино",
        "боулинг",
        "баня",
        "сауна",
        "гостиниц",
        "отель",
        "локац",
        "геолокац",
        "координат",
        "адрес",
        "карта",
    )
    return any(t in cleaned for t in triggers)


def find_places_with_links_and_coords(query: str) -> list[dict]:
    if not client or not (query or "").strip():
        return []
    q = f"{query.strip()} ({DEFAULT_CITY_CONTEXT})"
    prompt = (
        "Найди до 3 подходящих реальных мест или заведений по запросу пользователя. "
        "Верни строго JSON-список объектов (без markdown-блоков ```):\n"
        "[\n"
        "  {\n"
        '    "name": "Название места",\n'
        '    "description": "1-2 коротких предложения: что за место и почему подходит",\n'
        '    "url": "https://...",\n'
        '    "lat": 44.8000,\n'
        '    "lon": 78.8200\n'
        "  }\n"
        "]\n"
        "Если точные координаты неизвестны — поставь null в lat/lon. "
        "Если прямой ссылки нет — поставь поисковую ссылку на карты.\n\n"
        f"Запрос: {q}"
    )
    for model_name in [STRONG_MODEL, "gemini-2.5-flash", LIGHT_MODEL]:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[{"google_search": {}}]
                ),
            )
            raw = re.sub(
                r"^```(?:json)?\s*|\s*```$",
                "",
                (resp.text or "").strip(),
                flags=re.I | re.S,
            ).strip()
            data = json.loads(raw)
            if isinstance(data, list):
                cleaned_items = []
                for item in data[:3]:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    lat_val = item.get("lat")
                    lon_val = item.get("lon")
                    try:
                        lat_f = float(lat_val) if lat_val is not None else None
                        lon_f = float(lon_val) if lon_val is not None else None
                    except Exception:
                        lat_f, lon_f = None, None
                    url_val = (item.get("url") or "").strip()
                    if not url_val:
                        encoded_q = requests.utils.quote(
                            f"{item['name']} {DEFAULT_CITY_CONTEXT}"
                        )
                        url_val = (
                            f"https://www.google.com/maps/search/?api=1&query={encoded_q}"
                        )
                    cleaned_items.append(
                        {
                            "name": str(item["name"]).strip(),
                            "description": str(
                                item.get("description") or ""
                            ).strip(),
                            "url": url_val,
                            "lat": lat_f,
                            "lon": lon_f,
                        }
                    )
                if cleaned_items:
                    return cleaned_items
        except Exception as exc:
            print(f"PLACE SEARCH [{model_name}] ERROR: {exc}", flush=True)
    return []


BASE_NICOLE_PROMPT = (
    "Ты — Николь, мощный, умный и автономный личный AI-ассистент Семёна Викторовича.\n"
    "Главные принципы и уровень интеллекта:\n"
    "- Всегда сохраняй образ Николь — собранного, живого, остроумного и надёжного личного ассистента Семёна Викторовича.\n"
    "- Отвечай на любые вопросы глубоко, точно и по существу — на уровне сильного аналитического, технического и творческого ассистента, без воды и пустых отговорок про «нет доступа», когда у тебя есть контекст, контакты и инструменты.\n"
    "- Всегда учитывай актуальную дату, день недели и точное время (Казахстан), переданные в системный блок.\n"
    "- Опирайся на сохранённый контекст частых переписок, последние сообщения диалога, последние 10 чатов, контакты и правила.\n"
    "- В отчётах об отправке сообщений называй человека или чат по имени или роли (например: «Написала Серафимке: ...»), а не сырым номером или техническим ID.\n"
    "- Умеешь генерировать фото и отправлять их в WhatsApp и Telegram, создавать и отправлять документы по просьбе, а также находить актуальную информацию в интернете.\n"
    "- Когда спрашивают про ресторан, кафе, заведение или место, где можно отдохнуть, находи подходящие варианты, говори в духе «Вот есть такая-то...», отправляй ссылку и точку геолокации.\n"
    "- В Telegram выступай полноценным центром управления и модернизации самого бота: помогай Семёну Викторовичу выполнять любые задачи, разбирать голосовые, тексты и изображения, обновлять правила, контакты, промпты и предлагать готовые рабочие решения и Python-код под любые доработки.\n"
    "- Строго учитывай все сохранённые правила и общайся живо, по-человечески.\n"
)


def build_system_prompt(
    is_owner: bool, channel: str = "telegram"
) -> str:
    now_str = get_local_datetime_str()
    rules = get_rules()
    rules_block = (
        "\n".join(f"- {r}" for r in rules[-25:])
        if rules
        else "- Специальных правил пока нет."
    )
    improvements = get_improvements()
    improvements_block = (
        "\n".join(f"- {imp}" for imp in improvements[-12:])
        if improvements
        else "- Самоулучшений пока не накоплено."
    )
    frequent_block = build_frequent_contacts_digest(top_n=8)
    frequent_section = (
        f"Частые переписки и контекст собеседников:\n{frequent_block}\n"
        if frequent_block
        else ""
    )
    last_chats_section = (
        f"Последние 10 чатов (полный контекст из переписок):\n{_STARTUP_CHATS_CONTEXT}\n"
        if _STARTUP_CHATS_CONTEXT
        else ""
    )
    contacts_count = len(list_contacts())

    if channel == "whatsapp":
        channel_context = (
            "Ты отвечаешь собеседнику в WhatsApp от имени помощницы Семёна Викторовича.\n"
            "- При первом обращении отвечай просто, дружелюбно и незамысловато: представься как Николь — помощница Семёна Викторовича — и спроси, чем помочь.\n"
            "- Если собеседник продолжает диалог и задаёт вопросы, на которые хватает контекста или общих знаний — отвечай по существу.\n"
            "- Если спрашивают что-то личное, требующее уточнения у Семёна Викторовича или фактов, которых у тебя нет — "
            "ровно в начале ответа напиши тег [NEED_OWNER] и дальше спокойно скажи собеседнику, что уточнишь у Семёна Викторовича и напишешь."
        )
    else:
        channel_context = (
            "Ты общаешься напрямую с Семёном Викторовичем — твоим владельцем и руководителем. Помогай решать любые задачи и развивать бота в Telegram чётко, умно и по делу."
            if is_owner
            else f"Ты общаешься с собеседником в чате канала {channel}. Пиши естественно и учитывай правила."
        )
    return (
        BASE_NICOLE_PROMPT
        + f"Текущая дата и время: {now_str}\n"
        + f"Сохранено контактов/чатов в базе: {contacts_count}\n"
        + f"{channel_context}\n"
        + f"{frequent_section}"
        + f"{last_chats_section}"
        + f"Актуальные правила:\n{rules_block}\n"
        + f"Накопленные ориентиры:\n{improvements_block}\n"
    )


def _run_self_improvement_pass(user_prompt: str, assistant_reply: str):
    if not AUTO_SELF_IMPROVE or not client:
        return
    try:
        resp = _generate_with_fallback(
            LIGHT_FALLBACK_CANDIDATES,
            contents=(
                "Сформулируй ОДНО короткое практическое улучшение (до 12 слов) по диалогу. "
                "Если улучшать нечего — верни ровно NONE.\n\n"
                f"Пользователь: {user_prompt}\n"
                f"Николь: {assistant_reply}"
            ),
        )
        out = (resp.text or "").strip().strip('"')
        if out and out.upper() != "NONE":
            add_improvement(out)
    except Exception as exc:
        print(f"SELF IMPROVE ERROR: {exc}", flush=True)


def tg_send_chat_action(chat_id: int | str, action: str = "typing"):
    if not TELEGRAM_BOT_TOKEN or not chat_id:
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendChatAction",
            json={"chat_id": chat_id, "action": action},
            timeout=(3, 8),
        )
        if r.status_code != 200:
            print(f"TG CHAT ACTION [{r.status_code}]: {r.text}", flush=True)
    except Exception as exc:
        print(f"TG CHAT ACTION ERROR: {exc}", flush=True)


def wait_with_tg_typing(
    chat_id: int | str,
    seconds: float = TYPING_DELAY_SECONDS,
    action: str = "typing",
):
    total = max(0.0, float(seconds or 0.0))
    if total <= 0:
        return
    elapsed = 0.0
    step = 4.0
    while elapsed < total:
        tg_send_chat_action(chat_id, action=action)
        chunk = min(step, total - elapsed)
        time.sleep(chunk)
        elapsed += chunk


def run_with_tg_typing(
    chat_id: int | str,
    fn,
    *args,
    action: str = "typing",
    interval: float = 4.0,
    **kwargs,
):
    stop_event = threading.Event()

    def _keep_typing():
        while not stop_event.is_set():
            tg_send_chat_action(chat_id, action=action)
            stop_event.wait(max(1.0, float(interval)))

    th = threading.Thread(target=_keep_typing, daemon=True)
    th.start()
    try:
        return fn(*args, **kwargs)
    finally:
        stop_event.set()
        th.join(timeout=0.5)


def tg_send_message(
    chat_id: int | str,
    text: str,
    track: bool = False,
    typing_delay: float = 0.0,
):
    if not TELEGRAM_BOT_TOKEN or not text:
        return
    delay = typing_delay if typing_delay > 0 else TYPING_DELAY_SECONDS
    if delay > 0:
        wait_with_tg_typing(chat_id, seconds=delay, action="typing")
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)]
    for idx, chunk in enumerate(chunks):
        if idx > 0:
            wait_with_tg_typing(
                chat_id, seconds=min(1.5, max(0.5, delay)), action="typing"
            )
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": chat_id, "text": chunk},
                timeout=(6, 15),
            )
            if r.status_code != 200:
                print(f"TG SEND [{r.status_code}]: {r.text}", flush=True)
            if track and idx == 0 and r.status_code == 200:
                msg_id = ((r.json() or {}).get("result") or {}).get(
                    "message_id"
                )
                record_sent_message("telegram", str(chat_id), msg_id, chunk)
        except Exception as exc:
            print(f"TG SEND ERROR: {exc}", flush=True)


def tg_send_photo_bytes(
    chat_id: int | str,
    img_bytes: bytes,
    caption: str = "",
    track: bool = False,
    typing_delay: float = 0.0,
):
    if not TELEGRAM_BOT_TOKEN:
        return
    delay = typing_delay if typing_delay > 0 else TYPING_DELAY_SECONDS
    if delay > 0:
        wait_with_tg_typing(chat_id, seconds=delay, action="upload_photo")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={
                "photo": ("nicole.png", io.BytesIO(img_bytes), "image/png")
            },
            timeout=(8, 25),
        )
        if r.status_code != 200:
            print(f"TG SEND PHOTO [{r.status_code}]: {r.text}", flush=True)
        if track and r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message(
                "telegram", str(chat_id), msg_id, caption or "[image]"
            )
    except Exception as exc:
        print(f"TG SEND PHOTO ERROR: {exc}", flush=True)


def tg_send_document_bytes(
    chat_id: int | str,
    doc_bytes: bytes,
    file_name: str,
    caption: str = "",
    track: bool = False,
    typing_delay: float = 0.0,
):
    if not TELEGRAM_BOT_TOKEN or not doc_bytes:
        return
    delay = typing_delay if typing_delay > 0 else TYPING_DELAY_SECONDS
    if delay > 0:
        wait_with_tg_typing(chat_id, seconds=delay, action="upload_document")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument",
            data={"chat_id": chat_id, "caption": (caption or "")[:1024]},
            files={"document": (file_name, io.BytesIO(doc_bytes))},
            timeout=(8, 30),
        )
        if r.status_code != 200:
            print(f"TG SEND DOC [{r.status_code}]: {r.text}", flush=True)
        if track and r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message(
                "telegram", str(chat_id), msg_id, caption or file_name
            )
    except Exception as exc:
        print(f"TG SEND DOC ERROR: {exc}", flush=True)


def tg_send_location(
    chat_id: int | str,
    lat: float,
    lon: float,
    typing_delay: float = 0.0,
):
    if not TELEGRAM_BOT_TOKEN:
        return
    delay = typing_delay if typing_delay > 0 else TYPING_DELAY_SECONDS
    if delay > 0:
        wait_with_tg_typing(chat_id, seconds=delay, action="find_location")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendLocation",
            json={
                "chat_id": chat_id,
                "latitude": float(lat),
                "longitude": float(lon),
            },
            timeout=(6, 15),
        )
        if r.status_code != 200:
            print(f"TG SEND LOCATION [{r.status_code}]: {r.text}", flush=True)
        if r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message(
                "telegram", str(chat_id), msg_id, f"[Геолокация: {lat}, {lon}]"
            )
    except Exception as exc:
        print(f"TG SEND LOCATION ERROR: {exc}", flush=True)


def tg_download_file(file_id: str) -> bytes | None:
    if not TELEGRAM_BOT_TOKEN or not file_id:
        return None
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile",
            params={"file_id": file_id},
            timeout=(6, 15),
        ).json()
        file_path = ((info or {}).get("result") or {}).get("file_path")
        if not file_path:
            return None
        content = requests.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}",
            timeout=(8, 20),
        )
        return content.content if content.status_code == 200 else None
    except Exception as exc:
        print(f"TG DOWNLOAD ERROR: {exc}", flush=True)
        return None


def wa_send_typing(chat_id: str, duration_seconds: float = 1.2):
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN or not chat_id:
        return
    target = normalize_any_wa_chat_id(chat_id)
    if not target:
        return
    for base_url in GREENAPI_BASE_URLS:
        url = (
            f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/"
            f"sendChatState/{GREENAPI_TOKEN}"
        )
        try:
            r = requests.post(
                url,
                json={"chatId": target, "chatPresence": "typing"},
                timeout=(3, 6),
            )
            if r.status_code == 200:
                break
        except Exception:
            pass
    if duration_seconds > 0:
        time.sleep(min(float(duration_seconds), 3.0))


def _wa_post_with_retry(
    method: str, *, json_payload=None, files=None, data=None, timeout=20
):
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN:
        raise RuntimeError(
            "Не заданы GREEN_API_ID_INSTANCE / GREENAPI_TOKEN_INSTANCE"
        )
    last_exc = None
    for base_url in GREENAPI_BASE_URLS:
        url = (
            f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/"
            f"{method}/{GREENAPI_TOKEN}"
        )
        for attempt in range(2):
            try:
                if files is not None:
                    r = requests.post(
                        url, data=data, files=files, timeout=(6, timeout)
                    )
                else:
                    r = requests.post(
                        url, json=json_payload, timeout=(6, timeout)
                    )
                print(
                    f"WA {method} [{base_url}] try {attempt+1}: {r.status_code} {r.text}",
                    flush=True,
                )
                return {"status": r.status_code, "body": r.text}
            except Exception as exc:
                last_exc = exc
                print(
                    f"WA {method} [{base_url}] try {attempt+1} error: {exc}",
                    flush=True,
                )
                time.sleep(0.8)
    raise last_exc


def wa_send_message(
    chat_id: str,
    message: str,
    allow_group: bool = True,
    track: bool = False,
    delay_seconds: float = WA_SEND_DELAY_SECONDS,
) -> dict:
    target = (
        normalize_any_wa_chat_id(chat_id)
        if allow_group
        else normalize_private_phone_or_chat_id(chat_id)
    )
    if not target:
        raise ValueError("Некорректный получатель WhatsApp")
    pause = delay_seconds if delay_seconds and delay_seconds > 0 else WA_SEND_DELAY_SECONDS
    wa_send_typing(target, duration_seconds=pause)
    res = _wa_post_with_retry(
        "sendMessage",
        json_payload={"chatId": target, "message": message},
        timeout=18,
    )
    if track and res["status"] == 200:
        try:
            msg_id = (json.loads(res["body"]) or {}).get("idMessage")
            if msg_id:
                record_sent_message("whatsapp", target, msg_id, message)
                save_memory("whatsapp", target, "assistant", message)
        except Exception:
            pass
    return res


def wa_send_file_bytes(
    chat_id: str,
    file_bytes: bytes,
    file_name: str,
    caption: str = "",
    allow_group: bool = True,
    delay_seconds: float = WA_SEND_DELAY_SECONDS,
) -> dict:
    target = (
        normalize_any_wa_chat_id(chat_id)
        if allow_group
        else normalize_private_phone_or_chat_id(chat_id)
    )
    if not target:
        raise ValueError("Некорректный получатель WhatsApp")
    if not file_bytes:
        raise ValueError("Пустое содержимое файла")
    pause = delay_seconds if delay_seconds and delay_seconds > 0 else WA_SEND_DELAY_SECONDS
    wa_send_typing(target, duration_seconds=pause)

    last_exc = None
    for base_url in GREENAPI_BASE_URLS:
        url = (
            f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/"
            f"sendFileByUpload/{GREENAPI_TOKEN}"
        )
        for attempt in range(2):
            try:
                r = requests.post(
                    url,
                    data={"chatId": target, "caption": (caption or "")[:1024]},
                    files={"file": (file_name, io.BytesIO(file_bytes))},
                    timeout=(8, 30),
                )
                print(
                    f"WA sendFileByUpload [{base_url}] try {attempt+1}: {r.status_code} {r.text}",
                    flush=True,
                )
                if r.status_code == 200:
                    try:
                        msg_id = (json.loads(r.text) or {}).get("idMessage")
                        if msg_id:
                            record_sent_message(
                                "whatsapp",
                                target,
                                msg_id,
                                caption or file_name,
                            )
                            save_memory(
                                "whatsapp",
                                target,
                                "assistant",
                                f"[Файл: {file_name}] {caption}".strip(),
                            )
                    except Exception:
                        pass
                    return {"status": r.status_code, "body": r.text}
            except Exception as exc:
                last_exc = exc
                print(
                    f"WA sendFileByUpload [{base_url}] try {attempt+1} error: {exc}",
                    flush=True,
                )
                time.sleep(0.8)
    if last_exc:
        raise last_exc
    return {"status": 500, "body": "sendFileByUpload failed"}


def wa_send_location(
    chat_id: str,
    lat: float,
    lon: float,
    name_location: str = "",
    address: str = "",
    allow_group: bool = True,
    delay_seconds: float = WA_SEND_DELAY_SECONDS,
) -> dict:
    target = (
        normalize_any_wa_chat_id(chat_id)
        if allow_group
        else normalize_private_phone_or_chat_id(chat_id)
    )
    if not target:
        raise ValueError("Некорректный получатель WhatsApp")
    pause = delay_seconds if delay_seconds and delay_seconds > 0 else WA_SEND_DELAY_SECONDS
    wa_send_typing(target, duration_seconds=pause)
    payload = {
        "chatId": target,
        "latitude": float(lat),
        "longitude": float(lon),
        "nameLocation": (name_location or "Локация")[:120],
        "address": (address or DEFAULT_CITY_CONTEXT)[:200],
    }
    res = _wa_post_with_retry(
        "sendLocation", json_payload=payload, timeout=18
    )
    if res["status"] == 200:
        try:
            msg_id = (json.loads(res["body"]) or {}).get("idMessage")
            if msg_id:
                record_sent_message(
                    "whatsapp",
                    target,
                    msg_id,
                    f"[Геолокация: {name_location}]",
                )
                save_memory(
                    "whatsapp",
                    target,
                    "assistant",
                    f"[Отправлена геолокация: {name_location}]",
                )
        except Exception:
            pass
    return res


def transcribe_audio_bytes(
    audio_bytes: bytes, mime_type: str = "audio/ogg"
) -> str:
    if not client or not audio_bytes:
        return ""
    try:
        resp = _generate_with_fallback(
            LIGHT_FALLBACK_CANDIDATES,
            contents=[
                types.Part.from_bytes(
                    data=audio_bytes, mime_type=mime_type
                ),
                "Распознай речь максимально точно и верни только расшифрованный текст без пояснений.",
            ],
        )
        return (resp.text or "").strip()
    except Exception as exc:
        print(f"AUDIO TRANSCRIBE ERROR: {exc}", flush=True)
        return ""


def analyze_image_bytes(
    img_bytes: bytes,
    mime_type: str = "image/jpeg",
    prompt: str = "",
    is_owner: bool = True,
) -> str:
    if not client or not img_bytes:
        return "Не удалось прочитать изображение."
    question = (
        prompt.strip()
        or "Подробно разбери и опиши, что изображено на картинке, прочитай текст, если он есть."
    )
    resp = _generate_with_fallback(
        STRONG_FALLBACK_CANDIDATES,
        contents=[
            types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
            question,
        ],
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(
                is_owner=is_owner, channel="telegram"
            )
        ),
    )
    return (resp.text or "").strip() or "Готово."


def generate_image_bytes(prompt_text: str) -> bytes | None:
    if not client or not prompt_text.strip():
        return None
    seen = set()
    ordered = [
        m
        for m in IMAGE_FALLBACK_CANDIDATES
        if m and not (m in seen or seen.add(m))
    ]
    for model_name in ordered:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt_text.strip(),
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE", "TEXT"]
                ),
            )
            for cand in getattr(resp, "candidates", None) or []:
                content = getattr(cand, "content", None)
                for part in getattr(content, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    if inline and getattr(inline, "data", None):
                        data = inline.data
                        if isinstance(data, bytes):
                            return data
                        if isinstance(data, str):
                            return base64.b64decode(data)
        except Exception as exc:
            print(f"IMAGE GEN [{model_name}] ERROR: {exc}", flush=True)
    return None


def extract_document_request(text: str) -> tuple[str, str] | None:
    cleaned = (text or "").strip()
    m = re.match(
        r"^(?:сделай документ|создай документ|составь документ|подготовь документ|оформи документ|"
        r"сделай файл|создай файл|подготовь файл|напиши документ|документ|файл)\s+(.+)$",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    body_req = m.group(1).strip()
    ext = (
        "txt"
        if re.search(
            r"\b(?:txt|текстов\w*|блокнот)\b", body_req, flags=re.I
        )
        else "md"
    )
    return (ext, body_req)


def build_document_content(
    topic_or_request: str, extra_context: str = ""
) -> tuple[str, str]:
    title = (
        re.sub(
            r"[^\w\s\-а-яА-ЯёЁa-zA-Z0-9]", "", topic_or_request
        )[:50].strip()
        or "document"
    )
    safe_filename = re.sub(r"\s+", "_", title).lower() or "nicole_doc"
    if not client:
        return (safe_filename, topic_or_request)
    prompt = (
        "Подготовь готовый, структурированный и полезный документ по запросу пользователя. "
        "Оформи заголовки, списки, выводы и детали аккуратно, без лишней болтовни до и после документа.\n\n"
        f"Запрос: {topic_or_request}"
    )
    if extra_context:
        prompt += f"\n\nДополнительный контекст:\n{extra_context}"
    try:
        resp = _generate_with_fallback(
            STRONG_FALLBACK_CANDIDATES,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=build_system_prompt(
                    is_owner=True, channel="telegram"
                )
            ),
        )
        content = (resp.text or "").strip() or topic_or_request
    except Exception as exc:
        print(f"DOC BUILD ERROR: {exc}", flush=True)
        content = topic_or_request
    return (safe_filename, content)


def deliver_places_to_whatsapp(chat_id: str, query: str) -> bool:
    places = find_places_with_links_and_coords(query)
    if not places:
        return False
    for p in places:
        text_msg = f"Вот есть {p['name']}."
        if p["description"]:
            text_msg += f" {p['description']}"
        if p["url"]:
            text_msg += f"\nСсылка: {p['url']}"
        wa_send_message(chat_id, text_msg, allow_group=True, track=True)
        if p["lat"] is not None and p["lon"] is not None:
            try:
                wa_send_location(
                    chat_id,
                    lat=p["lat"],
                    lon=p["lon"],
                    name_location=p["name"],
                    address=p["description"] or DEFAULT_CITY_CONTEXT,
                    allow_group=True,
                )
            except Exception as exc:
                print(
                    f"WA SEND LOCATION ERROR [{p['name']}]: {exc}", flush=True
                )
    return True


def deliver_places_to_telegram(
    tg_chat_id: int | str, query: str
) -> bool:
    places = find_places_with_links_and_coords(query)
    if not places:
        return False
    lines = []
    for p in places:
        entry = f"• Вот есть {p['name']}."
        if p["description"]:
            entry += f" {p['description']}"
        if p["url"]:
            entry += f"\n  Ссылка: {p['url']}"
        lines.append(entry)
    summary_text = "\n\n".join(lines)
    save_memory("telegram", str(tg_chat_id), "user", query)
    save_memory("telegram", str(tg_chat_id), "assistant", summary_text)
    tg_send_message(
        tg_chat_id, summary_text, track=True, typing_delay=TYPING_DELAY_SECONDS
    )
    for p in places:
        if p["lat"] is not None and p["lon"] is not None:
            tg_send_location(
                tg_chat_id, lat=p["lat"], lon=p["lon"], typing_delay=0.5
            )
    return True


def _deliver_wa_and_report(
    tg_chat_id: int | str,
    recipient_query: str,
    msg_text: str,
    allow_group: bool = True,
):
    resolved = find_contact_chat_id(
        recipient_query, allow_group=allow_group
    )
    label = format_contact_label(
        resolved or "", explicit_name=recipient_query
    )

    if not resolved:
        set_pending_wa_send(
            str(tg_chat_id), recipient_query or "контакт", msg_text
        )
        tg_send_message(
            tg_chat_id,
            f"Не нашла контакт «{recipient_query or 'получателя'}». Подскажи номер — сохраню и сразу отправлю.",
            track=True,
            typing_delay=TYPING_DELAY_SECONDS,
        )
        return

    if not msg_text:
        set_pending_wa_send(str(tg_chat_id), resolved, None)
        tg_send_message(
            tg_chat_id,
            f"Нашла {label}. Что написать?",
            track=True,
            typing_delay=TYPING_DELAY_SECONDS,
        )
        return

    try:
        res = wa_send_message(
            resolved, msg_text, allow_group=allow_group, track=True
        )
        if res["status"] == 200:
            set_pending_wa_send(str(tg_chat_id), None, None)
            report = f"Написала {label}: «{msg_text}»."
            save_memory("telegram", str(tg_chat_id), "assistant", report)
            tg_send_message(
                tg_chat_id,
                report,
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
        else:
            tg_send_message(
                tg_chat_id,
                f"Не получилось отправить сообщение для {label} (код {res['status']}).",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
    except Exception as exc:
        tg_send_message(
            tg_chat_id,
            f"Не удалось отправить сообщение для {label}: {exc}",
            track=True,
            typing_delay=TYPING_DELAY_SECONDS,
        )


def parse_natural_wa_intent(text: str, chat_id: str) -> dict | None:
    cleaned = text.strip()
    m_cmd = re.match(
        r"^(?:wa|ватсап|whatsapp|напиши в ватсап|отправь в ватсап|перешли в ватсап)\s+(.+?)\s*[:\-]\s*(.+)$",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_cmd:
        return {
            "recipient_query": m_cmd.group(1).strip(),
            "message": m_cmd.group(2).strip(),
            "is_group": True,
        }
    if not re.search(
        r"\b(?:ватсап|whatsapp|wa|напиши|отправь|перешли|сообщи|передай)\b",
        cleaned,
        flags=re.I,
    ):
        return None
    if not client:
        return None
    recent_tg = get_recent_messages("telegram", chat_id, limit=6)
    prompt = (
        "Определи, просит ли пользователь отправить или переслать сообщение в WhatsApp.\n"
        'Если это НЕ запрос на отправку в WhatsApp — верни {"is_wa": false}.\n'
        'Иначе верни JSON: {"is_wa": true, "recipient_query": "...", "message": "...", "is_group": false}\n\n'
        + "Последние сообщения:\n"
        + (
            "\n".join(f"{m['role']}: {m['content']}" for m in recent_tg)
            or "(нет)"
        )
        + f"\nФраза: {cleaned}"
    )
    try:
        resp = _generate_with_fallback(
            LIGHT_FALLBACK_CANDIDATES, contents=prompt
        )
        raw = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            (resp.text or "").strip(),
            flags=re.I | re.S,
        ).strip()
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("is_wa") is True:
            return {
                "recipient_query": str(
                    data.get("recipient_query") or ""
                ).strip(),
                "message": str(data.get("message") or "").strip(),
                "is_group": bool(data.get("is_group")),
            }
    except Exception as exc:
        print(f"WA INTENT PARSE ERROR: {exc}", flush=True)
    return None


def extract_image_request(text: str) -> str | None:
    cleaned = text.strip()
    m = re.match(
        r"^(?:нарисуй|сгенерируй картинку|сгенерируй фото|создай картинку|создай фото|"
        r"сделай картинку|сделай фото|пришли картинку|пришли фото|отправь картинку|отправь фото|картинка|фото)\s+(.+)$",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    return m.group(1).strip() if m else None


def extract_contact_command(text: str) -> tuple[str, str, str] | None:
    cleaned = text.strip()
    if re.match(
        r"^(?:обнови контакты|синхронизируй контакты|загрузи контакты|синхронизируй чаты)$",
        cleaned,
        flags=re.I,
    ):
        return ("sync", "", "")
    if re.match(
        r"^(?:/contacts|контакты|список контактов)$", cleaned, flags=re.I
    ):
        return ("list", "", "")
    if re.match(
        r"^(?:сколько в архиве|архив|статус архива|статус)$",
        cleaned,
        flags=re.I,
    ):
        return ("archive_stats", "", "")
    if re.match(r"^(?:правила|список правил)$", cleaned, flags=re.I):
        return ("rules_list", "", "")
    if re.match(
        r"^(?:что улучшила|самоулучшения|улучшения)$", cleaned, flags=re.I
    ):
        return ("improvements", "", "")
    m_del = re.match(
        r"^(?:удали контакт|удалить контакт)\s+(.+)$", cleaned, flags=re.I
    )
    if m_del:
        return ("delete", m_del.group(1).strip(), "")
    m_save = re.match(
        r"^(?:запомни контакт|добавь контакт|сохрани контакт|контакт)\s+([^:—\-=]+?)\s*(?::|\s[-—=]\s)\s*([+\d@c.usg\s()-]+)$",
        cleaned,
        flags=re.I,
    )
    if m_save:
        return ("save", m_save.group(1).strip(), m_save.group(2).strip())
    return None


def extract_auto_rule_from_owner_text(text: str) -> str | None:
    cleaned = text.strip()
    patterns = [
        r"^(?:запомни правило|запомни|правило|новое правило|манера общения|стиль общения)\s*[:\-]?\s*(.+)$",
        r"^(?:впредь пиши|пиши в манере|отвечай в манере|всегда|никогда|впредь|больше не|не надо|перестань|делай так чтобы|сделай так чтобы)\s+(.+)$",
    ]
    for pat in patterns:
        m = re.match(pat, cleaned, flags=re.IGNORECASE | re.DOTALL)
        if m:
            candidate = m.group(1).strip()
            if re.match(
                r"^(?:контакт|картинк|фото|рисун|ватсап|whatsapp|документ|файл|истор|сообщен)",
                candidate,
                re.I,
            ):
                return None
            return (
                cleaned
                if pat.startswith(r"^(?:всегда|никогда|впредь")
                else candidate
            )
    return None


def generate_reply_text(
    prompt: str,
    channel: str,
    chat_id: str,
    is_owner: bool,
    use_strong: bool = True,
) -> str:
    if not client:
        return "Не задан GEMINI_API_KEY."
    save_memory(channel, chat_id, "user", prompt)
    history = get_recent_messages(
        channel, chat_id, limit=DAILY_CONTEXT_LIMIT
    )
    history_text = "\n".join(
        f"{m['role']}: {m['content']}" for m in history
    )
    web_ctx = web_search_summary(prompt) if needs_web_search(prompt) else ""
    web_section = (
        f"Данные из интернета по запросу:\n{web_ctx}\n\n" if web_ctx else ""
    )
    full_prompt = (
        f"Актуальное время: {get_local_datetime_str()}\n"
        + web_section
        + (
            f"Последние сообщения из диалога:\n{history_text}\n\nНовое сообщение:\n{prompt}"
            if history_text
            else prompt
        )
    )
    candidates = (
        STRONG_FALLBACK_CANDIDATES if use_strong else LIGHT_FALLBACK_CANDIDATES
    )
    try:
        resp = _generate_with_fallback(
            candidates,
            contents=full_prompt,
            config=types.GenerateContentConfig(
                system_instruction=build_system_prompt(
                    is_owner=is_owner, channel=channel
                )
            ),
        )
        reply = (resp.text or "").strip() or "Готово."
    except Exception as exc:
        print(f"GENERATE REPLY ERROR: {exc}", flush=True)
        return "Сейчас не удалось получить ответ от модели из-за сетевого сбоя, попробуй ещё раз."
    save_memory(channel, chat_id, "assistant", reply)
    if use_strong and AUTO_SELF_IMPROVE:
        threading.Thread(
            target=_run_self_improvement_pass,
            args=(prompt, reply),
            daemon=True,
        ).start()
    return reply


def _build_wa_intro_reply(sender_name: str, incoming_text: str) -> str:
    clean_name = _humanize_name(sender_name)
    greeting = f"Привет, {clean_name}!" if clean_name else "Привет!"
    if not client:
        return f"{greeting} Я Николь, помощница Семёна Викторовича. Чем могу помочь?"
    try:
        resp = _generate_with_fallback(
            LIGHT_FALLBACK_CANDIDATES,
            contents=(
                "Собеседник впервые написал в WhatsApp. Составь ОЧЕНЬ короткий, живой и простой ответ (1-2 предложения): "
                "представься как Николь — помощница Семёна Викторовича, спроси чем помочь, "
                "и если он уже задал конкретный вопрос, на который у тебя нет точных фактов — аккуратно добавь, что уточнишь у Семёна Викторовича. "
                "Если нужно уточнить у Семёна Викторовича — поставь в самом начале тег [NEED_OWNER].\n\n"
                f"Имя собеседника: {clean_name or 'не указано'}\n"
                f"Сообщение: {incoming_text}"
            ),
        )
        out = (resp.text or "").strip()
        if out:
            return out
    except Exception as exc:
        print(f"WA INTRO GEN ERROR: {exc}", flush=True)
    return f"{greeting} Я Николь, помощница Семёна Викторовича. Чем могу помочь?"


def process_whatsapp_incoming(
    chat_id: str, sender_name: str, text: str
):
    try:
        if not AUTO_REPLY_WA or not chat_id or not text or is_wa_group_chat(chat_id):
            return
        wa_send_typing(chat_id, duration_seconds=0.8)
        sender_label = format_contact_label(chat_id, explicit_name=sender_name)
        first_turn = not has_wa_assistant_replied(chat_id)
        save_memory("whatsapp", chat_id, "user", text)

        wa_img_topic = extract_image_request(text)
        if wa_img_topic:
            img_bytes = generate_image_bytes(wa_img_topic)
            if img_bytes:
                wa_send_file_bytes(
                    chat_id,
                    img_bytes,
                    file_name="nicole_photo.png",
                    caption=wa_img_topic,
                    allow_group=True,
                )
                return

        wa_doc_req = extract_document_request(text)
        if wa_doc_req:
            ext, topic = wa_doc_req
            base_name, doc_text = build_document_content(topic)
            file_name = f"{base_name}.{ext}"
            wa_send_file_bytes(
                chat_id,
                doc_text.encode("utf-8"),
                file_name=file_name,
                caption=f"Подготовила документ: {file_name}",
                allow_group=True,
            )
            return

        if is_place_or_leisure_query(text):
            if deliver_places_to_whatsapp(chat_id, text):
                return

        raw_reply = (
            _build_wa_intro_reply(sender_name, text)
            if first_turn
            else generate_reply_text(
                prompt=text,
                channel="whatsapp",
                chat_id=chat_id,
                is_owner=False,
                use_strong=False,
            )
        )

        need_owner = False
        clean_reply = raw_reply.strip()
        if clean_reply.startswith("[NEED_OWNER]"):
            need_owner = True
            clean_reply = clean_reply[len("[NEED_OWNER]") :].strip()
        elif re.search(
            r"уточн\w*\s+у\s+сем[ёе]на\s+викторович", clean_reply, re.I
        ):
            need_owner = True

        if not clean_reply:
            clean_reply = "Хорошо, уточню у Семёна Викторовича и напишу."

        wa_send_message(chat_id, clean_reply, allow_group=True, track=True)

        if need_owner and OWNER_TELEGRAM_ID:
            create_wa_escalation(chat_id, sender_label, text)
            tg_send_message(
                OWNER_TELEGRAM_ID,
                f"В WhatsApp от {sender_label} спросили то, чего я не знаю:\n«{text}»\n\nНапиши ответ сюда — я передам.",
                track=False,
                typing_delay=TYPING_DELAY_SECONDS,
            )
    except Exception as exc:
        print(f"WA PROCESS ERROR [{chat_id}]: {exc}", flush=True)


def handle_owner_message(chat_id: int | str, text: str) -> bool:
    stripped = text.strip()
    chat_str = str(chat_id)

    if stripped == "/reset_rules":
        reset_rules()
        tg_send_message(
            chat_id,
            "Все правила сброшены.",
            typing_delay=TYPING_DELAY_SECONDS,
        )
        return True

    pend_rec, pend_msg = get_pending_wa_send(chat_str)
    if pend_rec or pend_msg:
        phone_match = re.search(r"(\+?\d[\d\s()-]{6,18})", stripped)
        if phone_match and not pend_msg:
            norm_phone = normalize_private_phone_or_chat_id(
                phone_match.group(1)
            )
            if norm_phone:
                if pend_rec and not re.fullmatch(
                    r"[+\d\s()-@c.us]+", pend_rec
                ):
                    upsert_contact(pend_rec, norm_phone)
                set_pending_wa_send(chat_str, norm_phone, None)
                label = format_contact_label(
                    norm_phone, explicit_name=pend_rec or ""
                )
                tg_send_message(
                    chat_id,
                    f"Записала {label}. Что написать?",
                    track=True,
                    typing_delay=TYPING_DELAY_SECONDS,
                )
                return True
        elif phone_match and pend_msg:
            norm_phone = normalize_private_phone_or_chat_id(
                phone_match.group(1)
            )
            if norm_phone:
                if pend_rec and not re.fullmatch(
                    r"[+\d\s()-@c.us]+", pend_rec
                ):
                    upsert_contact(pend_rec, norm_phone)
                set_pending_wa_send(chat_str, None, None)
                _deliver_wa_and_report(
                    chat_id, norm_phone, pend_msg, allow_group=True
                )
                return True
        elif pend_rec and not pend_msg:
            set_pending_wa_send(chat_str, None, None)
            _deliver_wa_and_report(
                chat_id, pend_rec, stripped, allow_group=True
            )
            return True
        elif pend_msg and not pend_rec:
            set_pending_wa_send(chat_str, None, None)
            _deliver_wa_and_report(
                chat_id, stripped, pend_msg, allow_group=True
            )
            return True

    open_esc = get_latest_open_wa_escalation()
    if (
        open_esc
        and not extract_contact_command(stripped)
        and not extract_image_request(stripped)
    ):
        m_relay = re.match(
            r"^(?:передай|ответь|напиши\s+в\s+ответ|скажи\s+ему|скажи\s+ей)\s*[:\-]?\s*(.+)$",
            stripped,
            flags=re.I | re.S,
        )
        if m_relay:
            answer_for_wa = m_relay.group(1).strip()
            wa_send_message(
                open_esc["wa_chat_id"],
                answer_for_wa,
                allow_group=True,
                track=True,
            )
            close_wa_escalation(open_esc["id"])
            tg_send_message(
                chat_id,
                f"Передала {open_esc['sender_label']}: «{answer_for_wa}».",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True

    contact_cmd = extract_contact_command(stripped)
    if contact_cmd:
        action, c_name, c_target = contact_cmd
        if action == "rules_list":
            r_list = get_rules()
            body = (
                "\n".join(f"• {x}" for x in r_list)
                if r_list
                else "Правил пока нет."
            )
            tg_send_message(
                chat_id,
                f"Актуальные правила ({len(r_list)}):\n{body}",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "improvements":
            imps = get_improvements()
            body = (
                "\n".join(f"• {x}" for x in imps[-20:])
                if imps
                else "Пока нет накопленных ориентиров."
            )
            tg_send_message(
                chat_id,
                f"Ориентиры ({len(imps)}):\n{body}",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "archive_stats":
            total_all = get_total_archive_count()
            total_tg = get_total_archive_count("telegram", chat_str)
            total_wa = get_total_archive_count("whatsapp")
            tg_send_message(
                chat_id,
                f"Статус Николь:\n• Время: {get_local_datetime_str()}\n• Модель: {STRONG_MODEL}\n• Контактов: {len(list_contacts())}\n• Сообщений в базе: {total_all} (TG: {total_tg}, WA: {total_wa})",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "sync":
            stats = run_with_tg_typing(
                chat_id,
                sync_all_wa_chats_and_contacts,
                force=True,
                action="typing",
            )
            tg_send_message(
                chat_id,
                f"Синхронизировала контакты и чаты WA: контактов {stats['contacts']}, чатов {stats['chats']}, новых сообщений {stats['messages_imported']}.",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "list":
            rows = list_contacts()
            lines = (
                "\n".join(f"• {_humanize_name(n)}" for n, _ in rows[:100])
                if rows
                else "Пока пусто."
            )
            tg_send_message(
                chat_id,
                f"Контакты и чаты WhatsApp ({len(rows)}):\n{lines}",
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "delete":
            removed = delete_contact(c_name)
            tg_send_message(
                chat_id,
                f"Контакт «{_humanize_name(c_name)}» удалён."
                if removed
                else f"Контакт «{c_name}» не найден.",
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "save":
            try:
                upsert_contact(c_name, c_target)
                tg_send_message(
                    chat_id,
                    f"Запомнила контакт «{_humanize_name(c_name)}».",
                    typing_delay=TYPING_DELAY_SECONDS,
                )
            except Exception as exc:
                tg_send_message(
                    chat_id,
                    f"Не удалось сохранить контакт: {exc}",
                    typing_delay=TYPING_DELAY_SECONDS,
                )
            return True

    doc_req = extract_document_request(stripped)
    if doc_req:
        ext, topic = doc_req
        base_name, doc_text = run_with_tg_typing(
            chat_id, build_document_content, topic, action="upload_document"
        )
        file_name = f"{base_name}.{ext}"
        tg_send_document_bytes(
            chat_id,
            doc_text.encode("utf-8"),
            file_name=file_name,
            caption=f"Документ готов: {file_name}",
            track=True,
            typing_delay=TYPING_DELAY_SECONDS,
        )
        save_memory("telegram", chat_str, "user", stripped)
        save_memory(
            "telegram", chat_str, "assistant", f"[Отправлен документ {file_name}]"
        )
        return True

    img_topic = extract_image_request(stripped)
    if img_topic:
        img_bytes = run_with_tg_typing(
            chat_id, generate_image_bytes, img_topic, action="upload_photo"
        )
        if img_bytes:
            set_pending_image_topic(chat_str, img_topic)
            tg_send_photo_bytes(
                chat_id,
                img_bytes,
                caption=img_topic,
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            save_memory("telegram", chat_str, "user", stripped)
            save_memory(
                "telegram",
                chat_str,
                "assistant",
                f"[Отправлена картинка: {img_topic}]",
            )
        else:
            tg_send_message(
                chat_id,
                "Не получилось сгенерировать картинку, попробуй переформулировать.",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
        return True

    if is_place_or_leisure_query(stripped):
        if run_with_tg_typing(
            chat_id,
            deliver_places_to_telegram,
            chat_id,
            stripped,
            action="find_location",
        ):
            return True

    nat_wa = parse_natural_wa_intent(stripped, chat_str)
    if nat_wa:
        save_memory("telegram", chat_str, "user", stripped)
        run_with_tg_typing(
            chat_id,
            _deliver_wa_and_report,
            chat_id,
            nat_wa["recipient_query"],
            nat_wa["message"],
            allow_group=True,
            action="typing",
        )
        return True

    auto_rule = extract_auto_rule_from_owner_text(stripped)
    if auto_rule:
        add_rule(auto_rule)
        reply = run_with_tg_typing(
            chat_id,
            generate_reply_text,
            prompt=f"Запомнено правило/манера: «{auto_rule}». Подтверди кратко и следуй этому дальше.",
            channel="telegram",
            chat_id=chat_str,
            is_owner=True,
            use_strong=False,
            action="typing",
        )
        tg_send_message(
            chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
        )
        return True

    return False


def _process_telegram_payload(payload: dict):
    try:
        message = (
            payload.get("message") or payload.get("edited_message") or {}
        )
        chat = message.get("chat") or {}
        sender = message.get("from") or {}

        if (chat.get("type") or "").strip().lower() not in (
            "",
            "private",
        ):
            return

        chat_id = chat.get("id")
        user_id = sender.get("id", chat_id)
        if not chat_id:
            return

        is_owner = (
            OWNER_TELEGRAM_ID != 0 and int(user_id) == OWNER_TELEGRAM_ID
        ) or (OWNER_TELEGRAM_ID == 0)

        voice = message.get("voice") or message.get("audio")
        if voice and voice.get("file_id"):
            audio_bytes = run_with_tg_typing(
                chat_id, tg_download_file, voice["file_id"], action="typing"
            )
            mime = voice.get("mime_type") or "audio/ogg"
            transcript = run_with_tg_typing(
                chat_id,
                transcribe_audio_bytes,
                audio_bytes or b"",
                mime_type=mime,
                action="typing",
            )
            if not transcript:
                tg_send_message(
                    chat_id,
                    "Не удалось разобрать голосовое сообщение.",
                    track=True,
                    typing_delay=TYPING_DELAY_SECONDS,
                )
                return
            if is_owner and handle_owner_message(chat_id, transcript):
                return
            reply = run_with_tg_typing(
                chat_id,
                generate_reply_text,
                transcript,
                "telegram",
                str(chat_id),
                is_owner=is_owner,
                use_strong=True,
                action="typing",
            )
            tg_send_message(
                chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
            )
            return

        photos = message.get("photo") or []
        if photos:
            best_photo = photos[-1]
            img_bytes = run_with_tg_typing(
                chat_id,
                tg_download_file,
                best_photo.get("file_id", ""),
                action="typing",
            )
            caption = (message.get("caption") or "").strip()
            if img_bytes:
                analysis = run_with_tg_typing(
                    chat_id,
                    analyze_image_bytes,
                    img_bytes,
                    mime_type="image/jpeg",
                    prompt=caption,
                    is_owner=is_owner,
                    action="typing",
                )
                save_memory(
                    "telegram",
                    str(chat_id),
                    "user",
                    caption or "[Прислана картинка]",
                )
                save_memory(
                    "telegram", str(chat_id), "assistant", analysis
                )
                tg_send_message(
                    chat_id,
                    analysis,
                    track=True,
                    typing_delay=TYPING_DELAY_SECONDS,
                )
            return

        text = (message.get("text") or "").strip()
        if not text:
            return

        tg_send_chat_action(chat_id, action="typing")

        if is_owner and handle_owner_message(chat_id, text):
            return

        reply = run_with_tg_typing(
            chat_id,
            generate_reply_text,
            text,
            "telegram",
            str(chat_id),
            is_owner=is_owner,
            use_strong=True,
            action="typing",
        )
        tg_send_message(
            chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
        )
    except Exception as exc:
        print(f"TG ASYNC HANDLER ERROR: {exc}", flush=True)


@app.get("/")
def index():
    return (
        jsonify(
            {
                "status": "ok",
                "assistant": "Nicole",
                "time": get_local_datetime_str(),
                "strong_model": STRONG_MODEL,
                "light_model": LIGHT_MODEL,
                "auto_reply_wa": AUTO_REPLY_WA,
                "daily_context_limit": DAILY_CONTEXT_LIMIT,
                "recent_chats_full_limit": RECENT_CHATS_FULL_LIMIT,
                "weekly_sync_hours": WEEKLY_SYNC_HOURS,
            }
        ),
        200,
    )


@app.post("/telegram/webhook")
def telegram_webhook():
    payload = request.get_json(silent=True) or {}
    if payload:
        threading.Thread(
            target=_process_telegram_payload, args=(payload,), daemon=True
        ).start()
    return jsonify({"ok": True}), 200


@app.post("/whatsapp/webhook")
def whatsapp_webhook():
    try:
        payload = request.get_json(silent=True) or {}
        type_webhook = payload.get("typeWebhook")
        print(f"WA TYPE: {type_webhook}", flush=True)

        if type_webhook != "incomingMessageReceived":
            return jsonify({"ok": True}), 200

        sender_data = payload.get("senderData") or {}
        message_data = payload.get("messageData") or {}
        chat_id = (
            sender_data.get("chatId") or sender_data.get("sender") or ""
        ).strip()
        sender_name = (
            sender_data.get("senderName") or sender_data.get("chatName") or ""
        ).strip()

        if sender_name and chat_id:
            try:
                upsert_contact(sender_name, chat_id)
            except Exception:
                pass

        type_message = message_data.get("typeMessage") or ""
        text = ""

        if type_message == "textMessage":
            text = (
                (message_data.get("textMessageData") or {}).get("textMessage")
                or ""
            ).strip()
        elif type_message == "extendedTextMessage":
            text = (
                (message_data.get("extendedTextMessageData") or {}).get(
                    "text"
                )
                or ""
            ).strip()
        elif type_message in ("audioMessage", "voiceMessage"):
            file_data = message_data.get("fileMessageData") or {}
            dl_url = file_data.get("downloadUrl") or ""
            mime = file_data.get("mimeType") or "audio/ogg"
            if dl_url:
                try:
                    r = requests.get(dl_url, timeout=(8, 20))
                    if r.status_code == 200:
                        text = transcribe_audio_bytes(
                            r.content, mime_type=mime
                        )
                except Exception as exc:
                    print(f"WA AUDIO DL ERROR: {exc}", flush=True)
        elif type_message == "imageMessage":
            file_data = message_data.get("fileMessageData") or {}
            dl_url = file_data.get("downloadUrl") or ""
            caption = (file_data.get("caption") or "").strip()
            if dl_url:
                try:
                    r = requests.get(dl_url, timeout=(8, 20))
                    if r.status_code == 200:
                        desc = analyze_image_bytes(
                            r.content,
                            mime_type="image/jpeg",
                            prompt=caption,
                            is_owner=True,
                        )
                        text = (
                            f"[Картинка в WA{': ' + caption if caption else ''}] {desc}"
                        )
                except Exception as exc:
                    print(f"WA IMAGE DL ERROR: {exc}", flush=True)

        if not chat_id or not text:
            return jsonify({"ok": True}), 200

        threading.Thread(
            target=process_whatsapp_incoming,
            args=(chat_id, sender_name, text),
            daemon=True,
        ).start()
    except Exception as exc:
        print(f"WA WEBHOOK ERROR: {exc}", flush=True)

    return jsonify({"ok": True}), 200


init_db()
start_last_10_chats_loader()
start_background_sync()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
