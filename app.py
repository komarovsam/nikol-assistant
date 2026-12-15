import base64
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

# --- Модели Gemini (главный движок — Gemini 4 Carbon) ---
TEXT_MODEL_MAIN = (
    os.getenv("GEMINI_MODEL")
    or os.getenv("GEMINI_TEXT_MODEL")
    or "gemini-4-carbon"
).strip()
TEXT_MODEL_FAST = (
    os.getenv("GEMINI_FAST_MODEL")
    or "gemini-4-hydrogen"
).strip()
IMAGE_MODEL = (
    os.getenv("GEMINI_IMAGE_MODEL")
    or "gemini-nano-banana-3"
).strip()

TEXT_FALLBACK_CANDIDATES = [
    TEXT_MODEL_MAIN,
    "gemini-3.1-pro-preview",
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
]
FAST_FALLBACK_CANDIDATES = [
    TEXT_MODEL_FAST,
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    TEXT_MODEL_MAIN,
]
IMAGE_FALLBACK_CANDIDATES = [
    IMAGE_MODEL,
    "gemini-nano-banana",
    "imagen-3.0-generate-002",
]

GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
ALLOWED_USER_ID_RAW = (
    os.getenv("TELEGRAM_ALLOWED_USER_ID")
    or os.getenv("OWNER_TELEGRAM_ID")
    or ""
).strip()
OWNER_TELEGRAM_ID = int(re.sub(r"\D", "", ALLOWED_USER_ID_RAW) or "0")

GREENAPI_INSTANCE_ID = (
    os.getenv("GREEN_API_ID_INSTANCE")
    or os.getenv("GREENAPI_INSTANCE_ID")
    or "720122849279"
).strip()
GREENAPI_TOKEN = (
    os.getenv("GREEN_API_TOKEN_INSTANCE")
    or os.getenv("GREENAPI_TOKEN")
    or ""
).strip()

_custom_base = (
    os.getenv("GREENAPI_BASE_URL")
    or os.getenv("GREEN_API_API_URL")
    or ""
).strip().rstrip("/")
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

DB_PATH = os.getenv("DB_PATH") or "nikol.db"
WA_CONTACTS_JSON = os.getenv("WA_CONTACTS_JSON", "")
AUTO_SYNC_WA_CONTACTS = (
    os.getenv("AUTO_SYNC_WA_CONTACTS") or "1"
).strip().lower() not in ("0", "false", "no")
AUTO_SELF_IMPROVE = (
    os.getenv("AUTO_SELF_IMPROVE") or "1"
).strip().lower() not in ("0", "false", "no")
FORWARD_ALL_WA_CHATS = (
    os.getenv("FORWARD_ALL_WA_CHATS") or "1"
).strip().lower() not in ("0", "false", "no")

TYPING_DELAY_SECONDS = float(os.getenv("TYPING_DELAY_SECONDS") or "2.5")
WA_SEND_DELAY_SECONDS = float(os.getenv("WA_SEND_DELAY_SECONDS") or "2.0")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_DB_INITIALIZED = False

ROLE_ALIASES = {
    "жена": ["супруга", "любовь", "душа моя", "жена"],
    "супруга": ["жена", "любовь", "душа моя", "супруга"],
    "батя": ["папа", "отец", "батя"],
    "папа": ["батя", "отец", "папа"],
    "мама": ["мать", "мамуля", "мама"],
}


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
            r[1]
            for r in conn.execute("PRAGMA table_info(pending_state)").fetchall()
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
        conn.commit()
    _DB_INITIALIZED = True


def set_pending_image_topic(chat_id: str, topic: str | None):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute(
            "SELECT pending_wa_recipient, pending_wa_message FROM pending_state WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
        rec = existing[0] if existing else None
        msg = existing[1] if existing else None
        if topic or rec or msg:
            conn.execute(
                """
                INSERT INTO pending_state (chat_id, pending_image_topic, pending_wa_recipient, pending_wa_message)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET pending_image_topic = excluded.pending_image_topic
                """,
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
                """
                INSERT INTO pending_state (chat_id, pending_image_topic, pending_wa_recipient, pending_wa_message)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    pending_wa_recipient = excluded.pending_wa_recipient,
                    pending_wa_message = excluded.pending_wa_message
                """,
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
            "SELECT pending_wa_recipient, pending_wa_message FROM pending_state WHERE chat_id = ?",
            (str(chat_id),),
        ).fetchone()
    if not row:
        return (None, None)
    return (row[0] or None, row[1] or None)


def get_rules() -> list[str]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT rule_text FROM rules ORDER BY id ASC").fetchall()
    return [r[0] for r in rows]


def add_rule(rule_text: str):
    init_db()
    cleaned = rule_text.strip()
    if not cleaned:
        return
    if cleaned.lower() in [r.lower() for r in get_rules()]:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO rules (rule_text) VALUES (?)", (cleaned,))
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
    if len(cleaned) < 4:
        return
    if cleaned.lower() in [x.lower() for x in get_improvements()]:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO improvements (improvement_text) VALUES (?)", (cleaned,)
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
            "INSERT INTO sent_messages (channel, chat_id, message_id, text_preview) VALUES (?, ?, ?, ?)",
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
            "INSERT INTO memory (channel, chat_id, role, content) VALUES (?, ?, ?, ?)",
            (channel, str(chat_id), role, clean_content),
        )
        conn.commit()


def get_archive_context(
    channel: str,
    chat_id: str,
    query_text: str = "",
    recent_limit: int = 80,
    archive_matches: int = 60,
) -> list[dict]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        recent_rows = conn.execute(
            """
            SELECT id, role, content FROM memory
            WHERE channel = ? AND chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (channel, str(chat_id), recent_limit),
        ).fetchall()

        matched_rows = []
        keywords = [
            w.lower()
            for w in re.findall(r"[а-яёa-z0-9]{3,}", query_text or "", flags=re.I)
        ]
        if keywords:
            unique_kw = list(dict.fromkeys(keywords))[:12]
            clauses = " OR ".join("LOWER(content) LIKE ?" for _ in unique_kw)
            params = (
                [channel, str(chat_id)]
                + [f"%{kw}%" for kw in unique_kw]
                + [archive_matches]
            )
            matched_rows = conn.execute(
                f"""
                SELECT id, role, content FROM memory
                WHERE channel = ? AND chat_id = ? AND ({clauses})
                ORDER BY id DESC LIMIT ?
                """,
                params,
            ).fetchall()

    combined_by_id = {}
    for row_id, role, content in reversed(matched_rows):
        combined_by_id[row_id] = {"role": role, "content": content}
    for row_id, role, content in reversed(recent_rows):
        combined_by_id[row_id] = {"role": role, "content": content}

    return [combined_by_id[k] for k in sorted(combined_by_id.keys())]


def get_cross_channel_archive_digest(
    query_text: str = "", limit: int = 40
) -> str:
    init_db()
    keywords = [
        w.lower()
        for w in re.findall(r"[а-яёa-z0-9]{3,}", query_text or "", flags=re.I)
    ]
    with sqlite3.connect(DB_PATH) as conn:
        if keywords:
            unique_kw = list(dict.fromkeys(keywords))[:10]
            clauses = " OR ".join("LOWER(content) LIKE ?" for _ in unique_kw)
            rows = conn.execute(
                f"""
                SELECT channel, chat_id, role, content FROM memory
                WHERE ({clauses})
                ORDER BY id DESC LIMIT ?
                """,
                [f"%{kw}%" for kw in unique_kw] + [limit],
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT channel, chat_id, role, content FROM memory
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
    rows.reverse()
    lines = []
    for ch, cid, role, content in rows:
        who = format_contact_label(cid) if ch == "whatsapp" else "TG"
        lines.append(f"[{ch}/{who}] {role}: {content}")
    return "\n".join(lines)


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
            "ON CONFLICT(name) DO UPDATE SET phone_or_chat_id = excluded.phone_or_chat_id",
            (clean_name, norm_id),
        )
        conn.commit()
    return norm_id


def delete_contact(name: str) -> bool:
    init_db()
    clean_name = re.sub(r"\s+", " ", name.strip()).lower()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("DELETE FROM contacts WHERE name = ?", (clean_name,))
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
    if found_name:
        return found_name
    return "контакту"


def _wa_get_with_retry(method: str, timeout: int = 12):
    for base_url in GREENAPI_BASE_URLS:
        url = f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/{method}/{GREENAPI_TOKEN}"
        for attempt in range(2):
            try:
                r = requests.get(url, timeout=(5, timeout))
                if r.status_code == 200:
                    return r.json()
            except Exception as exc:
                print(
                    f"WA GET {method} [{base_url}] try {attempt+1} error: {exc}",
                    flush=True,
                )
                time.sleep(0.5)
    return None


def sync_wa_chat_history_to_archive(chat_id: str, count: int = 200) -> int:
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN:
        return 0
    norm_chat = normalize_any_wa_chat_id(chat_id)
    if not norm_chat:
        return 0
    imported = 0
    for base_url in GREENAPI_BASE_URLS:
        url = f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/getChatHistory/{GREENAPI_TOKEN}"
        try:
            r = requests.post(
                url, json={"chatId": norm_chat, "count": count}, timeout=(8, 25)
            )
            if r.status_code == 200 and isinstance(r.json(), list):
                existing_texts = {
                    m["content"]
                    for m in get_archive_context(
                        "whatsapp", norm_chat, recent_limit=1000, archive_matches=1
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
                            (msg.get("extendedTextMessageData") or {}).get("text")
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
            items = _wa_get_with_retry("getContacts", timeout=15)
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


def sync_all_wa_chats_and_contacts() -> dict:
    contacts_count = sync_contacts_from_sources()
    chats_synced = 0
    messages_imported = 0
    if GREENAPI_INSTANCE_ID and GREENAPI_TOKEN:
        chats = _wa_get_with_retry("getChats", timeout=15)
        if isinstance(chats, list):
            for ch in chats[:200]:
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
                imported = sync_wa_chat_history_to_archive(cid, count=200)
                chats_synced += 1
                messages_imported += imported
    return {
        "contacts": contacts_count,
        "chats": chats_synced,
        "messages_imported": messages_imported,
    }


def start_background_sync():
    try:
        threading.Thread(
            target=sync_all_wa_chats_and_contacts, daemon=True
        ).start()
    except Exception as exc:
        print(f"BACKGROUND SYNC START ERROR: {exc}", flush=True)


def get_last_active_wa_chat_id() -> str | None:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT chat_id FROM memory WHERE channel = 'whatsapp' ORDER BY id DESC LIMIT 1"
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
    if not contacts and AUTO_SYNC_WA_CONTACTS and GREENAPI_INSTANCE_ID and GREENAPI_TOKEN:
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


BASE_NICOLE_PROMPT = (
    "Ты — Николь, личный ассистент Семёна Викторовича, работающая на главном движке Gemini 4 Carbon.\n"
    "Главные принципы:\n"
    "- Всегда сохраняй образ Николь, личного ассистента Семёна Викторовича.\n"
    "- Опирайся на полный архив переписок из Telegram и WhatsApp и контекст всех диалогов без ограничения на короткий буфер.\n"
    "- В отчётах об отправке сообщений в WhatsApp называй человека или чат по имени/роли (например: «Написала Серафимке: ...»), "
    "а не техническим номером или @c.us.\n"
    "- Понимай голосовые сообщения, анализируй изображения, помогай с отправкой картинок и сообщений.\n"
    "- Постоянно анализируй свои ответы и диалоги, выявляя, что можно улучшить в точности, контексте и манере общения.\n"
    "- Строго учитывай все сохранённые правила, самоулучшения и общайся живо, по-человечески.\n"
)


def build_system_prompt(
    is_owner: bool, channel: str = "telegram", cross_archive_block: str = ""
) -> str:
    rules = get_rules()
    rules_block = (
        "\n".join(f"- {r}" for r in rules)
        if rules
        else "- Специальных правил пока нет."
    )
    improvements = get_improvements()
    improvements_block = (
        "\n".join(f"- {imp}" for imp in improvements)
        if improvements
        else "- Самоулучшений пока не накоплено."
    )
    contacts = list_contacts()[:400]
    contacts_block = (
        "\n".join(f"- {_humanize_name(name)}: {cid}" for name, cid in contacts)
        if contacts
        else "- Сохранённых контактов пока нет."
    )

    user_context = (
        "Ты общаешься напрямую с Семёном Викторовичем — твоим владельцем и руководителем."
        if is_owner
        else f"Ты общаешься с собеседником в чате канала {channel}. Пиши естественно и учитывай правила."
    )
    archive_section = (
        f"Релевантные записи из общего архива:\n{cross_archive_block}\n"
        if cross_archive_block
        else ""
    )
    return (
        BASE_NICOLE_PROMPT
        + f"{user_context}\n"
        + f"Актуальные правила:\n{rules_block}\n"
        + f"Накопленные самоулучшения (применяй автоматически):\n{improvements_block}\n"
        + f"Контакты и чаты WhatsApp:\n{contacts_block}\n"
        + f"{archive_section}"
    )


def _run_self_improvement_pass(user_prompt: str, assistant_reply: str):
    if not AUTO_SELF_IMPROVE or not client:
        return
    try:
        resp = _generate_with_fallback(
            FAST_FALLBACK_CANDIDATES,
            contents=(
                "Проанализируй диалог ассистента Николь с пользователем и сформулируй ОДНО короткое практическое "
                "самоулучшение (до 15 слов), которое сделает будущие ответы точнее, естественнее или внимательнее к контексту. "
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
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendChatAction",
            json={"chat_id": chat_id, "action": action},
            timeout=(4, 10),
        )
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


def tg_send_message(
    chat_id: int | str,
    text: str,
    track: bool = False,
    typing_delay: float = 0.0,
):
    if not TELEGRAM_BOT_TOKEN:
        return
    if typing_delay > 0:
        wait_with_tg_typing(chat_id, seconds=typing_delay, action="typing")
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=(8, 25),
        )
        if track and r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message("telegram", str(chat_id), msg_id, text)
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
    if typing_delay > 0:
        wait_with_tg_typing(
            chat_id, seconds=typing_delay, action="upload_photo"
        )
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:1024]},
            files={"photo": ("nicole.png", io.BytesIO(img_bytes), "image/png")},
            timeout=(10, 45),
        )
        if track and r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message(
                "telegram", str(chat_id), msg_id, caption or "[image]"
            )
    except Exception as exc:
        print(f"TG SEND PHOTO ERROR: {exc}", flush=True)


def tg_download_file(file_id: str) -> bytes | None:
    if not TELEGRAM_BOT_TOKEN or not file_id:
        return None
    try:
        info = requests.get(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getFile",
            params={"file_id": file_id},
            timeout=(8, 20),
        ).json()
        file_path = ((info or {}).get("result") or {}).get("file_path")
        if not file_path:
            return None
        content = requests.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}",
            timeout=(10, 30),
        )
        return content.content if content.status_code == 200 else None
    except Exception as exc:
        print(f"TG DOWNLOAD ERROR: {exc}", flush=True)
        return None


def _wa_post_with_retry(
    method: str, *, json_payload=None, files=None, data=None, timeout=30
):
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN:
        raise RuntimeError(
            "Не заданы GREEN_API_ID_INSTANCE / GREEN_API_TOKEN_INSTANCE"
        )
    last_exc = None
    for base_url in GREENAPI_BASE_URLS:
        url = f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/{method}/{GREENAPI_TOKEN}"
        for attempt in range(2):
            try:
                if files is not None:
                    r = requests.post(
                        url, data=data, files=files, timeout=(10, timeout)
                    )
                else:
                    r = requests.post(
                        url, json=json_payload, timeout=(8, timeout)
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
                time.sleep(1)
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
    if delay_seconds and delay_seconds > 0:
        time.sleep(min(float(delay_seconds), 10.0))
    res = _wa_post_with_retry(
        "sendMessage",
        json_payload={"chatId": target, "message": message},
        timeout=25,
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


def transcribe_audio_bytes(
    audio_bytes: bytes, mime_type: str = "audio/ogg"
) -> str:
    if not client or not audio_bytes:
        return ""
    try:
        resp = _generate_with_fallback(
            FAST_FALLBACK_CANDIDATES,
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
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
        TEXT_FALLBACK_CANDIDATES,
        contents=[
            types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
            question,
        ],
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(
                is_owner=is_owner, channel="telegram"
            ),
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
                    response_modalities=["IMAGE", "TEXT"],
                ),
            )
            candidates = getattr(resp, "candidates", None) or []
            for cand in candidates:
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


def _deliver_wa_and_report(
    tg_chat_id: int | str,
    recipient_query: str,
    msg_text: str,
    allow_group: bool = True,
):
    resolved = find_contact_chat_id(recipient_query, allow_group=allow_group)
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
        sync_wa_chat_history_to_archive(resolved, count=200)
    except Exception:
        pass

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
    if not client:
        return None
    contacts = list_contacts()[:400]
    recent_tg = get_archive_context(
        "telegram", chat_id, query_text=cleaned, recent_limit=40, archive_matches=30
    )
    last_wa = get_last_active_wa_chat_id()
    recent_wa = (
        get_archive_context(
            "whatsapp", last_wa, query_text=cleaned, recent_limit=40, archive_matches=30
        )
        if last_wa
        else []
    )
    prompt = (
        "Определи, просит ли пользователь отправить или переслать сообщение в WhatsApp.\n"
        "Понимай живую речь: «перешли жене что скоро буду», «напиши Серафимке что...», «ответь ей...».\n"
        "Опирайся на архив сообщений, если нужно понять контекст.\n"
        "Если это НЕ запрос на отправку в WhatsApp — верни {\"is_wa\": false}.\n"
        "Иначе верни JSON: {\"is_wa\": true, \"recipient_query\": \"...\", \"message\": \"...\", \"is_group\": false}\n\n"
        "Контакты и чаты:\n"
        + ("\n".join(f"- {n}: {c}" for n, c in contacts) or "(нет)")
        + "\n"
        + "Архив TG:\n"
        + ("\n".join(f"{m['role']}: {m['content']}" for m in recent_tg) or "(нет)")
        + "\n"
        + "Архив WA:\n"
        + ("\n".join(f"{m['role']}: {m['content']}" for m in recent_wa) or "(нет)")
        + "\n"
        + f"Фраза: {cleaned}"
    )
    try:
        resp = _generate_with_fallback(
            FAST_FALLBACK_CANDIDATES, contents=prompt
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
        r"^(?:нарисуй|сгенерируй картинку|создай картинку|сделай картинку|пришли картинку|отправь картинку|картинка)\s+(.+)$",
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
        r"^(?:сколько в архиве|архив|статус архива)$", cleaned, flags=re.I
    ):
        return ("archive_stats", "", "")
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
                r"^(?:контакт|картинк|рисун|ватсап|whatsapp|документ|файл|истор|сообщен)",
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
    fast: bool = False,
) -> str:
    if not client:
        return "Не задан GEMINI_API_KEY."
    save_memory(channel, chat_id, "user", prompt)
    history = get_archive_context(
        channel, chat_id, query_text=prompt, recent_limit=80, archive_matches=60
    )
    history_text = "\n".join(
        f"{m['role']}: {m['content']}" for m in history
    )
    cross_digest = get_cross_channel_archive_digest(
        query_text=prompt, limit=40
    )
    full_prompt = (
        f"Контекст из архива текущего чата:\n{history_text}\n\nНовое сообщение:\n{prompt}"
        if history_text
        else prompt
    )
    candidates = (
        FAST_FALLBACK_CANDIDATES if fast else TEXT_FALLBACK_CANDIDATES
    )
    resp = _generate_with_fallback(
        candidates,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(
                is_owner=is_owner,
                channel=channel,
                cross_archive_block=cross_digest,
            ),
        ),
    )
    reply = (resp.text or "").strip() or "Готово."
    save_memory(channel, chat_id, "assistant", reply)

    if not fast and AUTO_SELF_IMPROVE:
        threading.Thread(
            target=_run_self_improvement_pass,
            args=(prompt, reply),
            daemon=True,
        ).start()

    return reply


def handle_owner_message(chat_id: int | str, text: str) -> bool:
    stripped = text.strip()
    chat_str = str(chat_id)

    if stripped == "/reset_rules":
        reset_rules()
        tg_send_message(
            chat_id, "Все правила сброшены.", typing_delay=TYPING_DELAY_SECONDS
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

    contact_cmd = extract_contact_command(stripped)
    if contact_cmd:
        action, c_name, c_target = contact_cmd
        if action == "improvements":
            imps = get_improvements()
            body = (
                "\n".join(f"• {x}" for x in imps[-20:])
                if imps
                else "Пока нет накопленных самоулучшений."
            )
            tg_send_message(
                chat_id,
                f"Самоулучшения ({len(imps)}):\n{body}",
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
                f"В архиве сохранено сообщений: всего {total_all} (в нашем чате {total_tg}, в WhatsApp {total_wa}).",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
            return True
        if action == "sync":
            tg_send_chat_action(chat_id, action="typing")
            stats = sync_all_wa_chats_and_contacts()
            tg_send_message(
                chat_id,
                f"Синхронизировала контакты и чаты WA: контактов {stats['contacts']}, чатов {stats['chats']}, новых сообщений в архиве {stats['messages_imported']}.",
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
                f"Контакты и чаты WhatsApp:\n{lines}",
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

    img_topic = extract_image_request(stripped)
    if img_topic:
        tg_send_chat_action(chat_id, action="upload_photo")
        img_bytes = generate_image_bytes(img_topic)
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
                "telegram", chat_str, "assistant", f"[Отправлена картинка: {img_topic}]"
            )
        else:
            tg_send_message(
                chat_id,
                "Не получилось сгенерировать картинку, попробуй переформулировать.",
                track=True,
                typing_delay=TYPING_DELAY_SECONDS,
            )
        return True

    nat_wa = parse_natural_wa_intent(stripped, chat_str)
    if nat_wa:
        tg_send_chat_action(chat_id, action="typing")
        save_memory("telegram", chat_str, "user", stripped)
        _deliver_wa_and_report(
            chat_id,
            nat_wa["recipient_query"],
            nat_wa["message"],
            allow_group=True,
        )
        return True

    auto_rule = extract_auto_rule_from_owner_text(stripped)
    if auto_rule:
        tg_send_chat_action(chat_id, action="typing")
        add_rule(auto_rule)
        reply = generate_reply_text(
            prompt=f"Запомнено правило/манера: «{auto_rule}». Подтверди кратко и следуй этому дальше.",
            channel="telegram",
            chat_id=chat_str,
            is_owner=True,
            fast=True,
        )
        tg_send_message(
            chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
        )
        return True

    return False


@app.get("/")
def index():
    return (
        jsonify(
            {
                "status": "ok",
                "assistant": "Nicole",
                "engine": TEXT_MODEL_MAIN,
                "candidates": TEXT_FALLBACK_CANDIDATES,
            }
        ),
        200,
    )


@app.post("/telegram/webhook")
def telegram_webhook():
    payload = request.get_json(silent=True) or {}
    message = payload.get("message") or payload.get("edited_message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}

    if (chat.get("type") or "").strip().lower() not in ("", "private"):
        return jsonify({"ok": True}), 200

    chat_id = chat.get("id")
    user_id = sender.get("id", chat_id)
    if not chat_id:
        return jsonify({"ok": True}), 200

    is_owner = (OWNER_TELEGRAM_ID != 0 and int(user_id) == OWNER_TELEGRAM_ID) or (
        OWNER_TELEGRAM_ID == 0
    )

    try:
        voice = message.get("voice") or message.get("audio")
        if voice and voice.get("file_id"):
            tg_send_chat_action(chat_id, action="typing")
            audio_bytes = tg_download_file(voice["file_id"])
            mime = voice.get("mime_type") or "audio/ogg"
            transcript = transcribe_audio_bytes(
                audio_bytes or b"", mime_type=mime
            )
            if not transcript:
                tg_send_message(
                    chat_id,
                    "Не удалось разобрать голосовое сообщение.",
                    track=True,
                    typing_delay=TYPING_DELAY_SECONDS,
                )
                return jsonify({"ok": True}), 200
            if is_owner and handle_owner_message(chat_id, transcript):
                return jsonify({"ok": True}), 200
            reply = generate_reply_text(
                transcript, "telegram", str(chat_id), is_owner=is_owner
            )
            tg_send_message(
                chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
            )
            return jsonify({"ok": True}), 200

        photos = message.get("photo") or []
        if photos:
            tg_send_chat_action(chat_id, action="typing")
            best_photo = photos[-1]
            img_bytes = tg_download_file(best_photo.get("file_id", ""))
            caption = (message.get("caption") or "").strip()
            if img_bytes:
                analysis = analyze_image_bytes(
                    img_bytes,
                    mime_type="image/jpeg",
                    prompt=caption,
                    is_owner=is_owner,
                )
                save_memory(
                    "telegram",
                    str(chat_id),
                    "user",
                    caption or "[Прислана картинка]",
                )
                save_memory("telegram", str(chat_id), "assistant", analysis)
                tg_send_message(
                    chat_id,
                    analysis,
                    track=True,
                    typing_delay=TYPING_DELAY_SECONDS,
                )
            return jsonify({"ok": True}), 200

        text = (message.get("text") or "").strip()
        if not text:
            return jsonify({"ok": True}), 200

        tg_send_chat_action(chat_id, action="typing")

        if is_owner and handle_owner_message(chat_id, text):
            return jsonify({"ok": True}), 200

        reply = generate_reply_text(
            text, "telegram", str(chat_id), is_owner=is_owner
        )
        tg_send_message(
            chat_id, reply, track=True, typing_delay=TYPING_DELAY_SECONDS
        )
    except Exception as exc:
        print(f"TG HANDLER ERROR: {exc}", flush=True)
        tg_send_message(chat_id, f"Ошибка обработки запроса: {exc}")

    return jsonify({"ok": True}), 200


@app.post("/whatsapp/webhook")
def whatsapp_webhook():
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
            (message_data.get("extendedTextMessageData") or {}).get("text")
            or ""
        ).strip()
    elif type_message in ("audioMessage", "voiceMessage"):
        file_data = message_data.get("fileMessageData") or {}
        dl_url = file_data.get("downloadUrl") or ""
        mime = file_data.get("mimeType") or "audio/ogg"
        if dl_url:
            try:
                r = requests.get(dl_url, timeout=(10, 30))
                if r.status_code == 200:
                    text = transcribe_audio_bytes(r.content, mime_type=mime)
            except Exception as exc:
                print(f"WA AUDIO DL ERROR: {exc}", flush=True)
    elif type_message == "imageMessage":
        file_data = message_data.get("fileMessageData") or {}
        dl_url = file_data.get("downloadUrl") or ""
        caption = (file_data.get("caption") or "").strip()
        if dl_url:
            try:
                r = requests.get(dl_url, timeout=(10, 30))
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

    save_memory("whatsapp", chat_id, "user", text)
    if OWNER_TELEGRAM_ID and FORWARD_ALL_WA_CHATS:
        sender_label = format_contact_label(chat_id, explicit_name=sender_name)
        tg_send_message(
            OWNER_TELEGRAM_ID,
            f"WhatsApp от {sender_label}:\n{text}",
            track=False,
        )

    return jsonify({"ok": True}), 200


init_db()
start_background_sync()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
start_background_sync()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
