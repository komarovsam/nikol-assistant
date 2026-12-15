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

# --- Модели Gemini ---
TEXT_MODEL_MAIN = os.getenv("GEMINI_MODEL") or os.getenv("GEMINI_TEXT_MODEL") or "gemini-4-carbon"
TEXT_MODEL_FAST = os.getenv("GEMINI_FAST_MODEL") or "gemini-4-hydrogen"
IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL") or "gemini-nano-banana-3"

# --- Переменные окружения ---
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

_custom_base = (os.getenv("GREENAPI_BASE_URL") or os.getenv("GREEN_API_API_URL") or "").strip().rstrip("/")
_prefix = GREENAPI_INSTANCE_ID[:4] if len(GREENAPI_INSTANCE_ID) >= 4 else ""
GREENAPI_BASE_URLS = (
    [_custom_base]
    if _custom_base
    else [u for u in [f"https://{_prefix}.api.green-api.com" if _prefix else "", "https://api.green-api.com"] if u]
)

DB_PATH = os.getenv("DB_PATH") or "nikol.db"
WA_CONTACTS_JSON = os.getenv("WA_CONTACTS_JSON", "")
AUTO_SYNC_WA_CONTACTS = (os.getenv("AUTO_SYNC_WA_CONTACTS") or "1").strip().lower() not in ("0", "false", "no")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_DB_INITIALIZED = False

# Синонимы ролей/родственников для удобного поиска контактов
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


def init_db(force: bool = False):
    global _DB_INITIALIZED
    if _DB_INITIALIZED and not force:
        return
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS rules (id INTEGER PRIMARY KEY AUTOINCREMENT, rule_text TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS improvements (id INTEGER PRIMARY KEY AUTOINCREMENT, improvement_text TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS memory (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, chat_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL)")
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
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pending_state)").fetchall()]
        if "pending_wa_recipient" not in cols:
            conn.execute("ALTER TABLE pending_state ADD COLUMN pending_wa_recipient TEXT")
        if "pending_wa_message" not in cols:
            conn.execute("ALTER TABLE pending_state ADD COLUMN pending_wa_message TEXT")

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
            """
            CREATE TABLE IF NOT EXISTS tg_button_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                buttons_json TEXT NOT NULL
            )
            """
        )
        conn.commit()
    _DB_INITIALIZED = True


def set_pending_wa_send(chat_id: str, recipient_label: str | None, message_text: str | None):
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
            conn.execute("DELETE FROM pending_state WHERE chat_id = ?", (str(chat_id),))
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


def get_improvements() -> list[str]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT improvement_text FROM improvements ORDER BY id ASC").fetchall()
    return [r[0] for r in rows]


def add_improvement(text_item: str):
    init_db()
    cleaned = re.sub(r"\s+", " ", (text_item or "").strip())
    if not cleaned:
        return
    existing = [x.lower() for x in get_improvements()]
    if cleaned.lower() in existing:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO improvements (improvement_text) VALUES (?)", (cleaned,))
        conn.commit()


def record_sent_message(channel: str, chat_id: str, message_id: str | None, text_preview: str = ""):
    if not message_id:
        return
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO sent_messages (channel, chat_id, message_id, text_preview) VALUES (?, ?, ?, ?)",
            (channel, str(chat_id), str(message_id), text_preview[:200]),
        )
        conn.commit()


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
        return conn.execute("SELECT name, phone_or_chat_id FROM contacts ORDER BY name ASC").fetchall()


def _wa_get_with_retry(method: str, timeout: int = 12):
    last_exc = None
    for base_url in GREENAPI_BASE_URLS:
        url = f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/{method}/{GREENAPI_TOKEN}"
        for attempt in range(2):
            try:
                r = requests.get(url, timeout=(5, timeout))
                print(f"WA GET {method} [{base_url}] try {attempt+1}: {r.status_code}", flush=True)
                if r.status_code == 200:
                    return r.json()
            except Exception as exc:
                last_exc = exc
                print(f"WA GET {method} [{base_url}] try {attempt+1} error: {exc}", flush=True)
                time.sleep(0.5)
    if last_exc:
        raise last_exc
    return None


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
                for item in items[:1500]:
                    if not isinstance(item, dict):
                        continue
                    chat_id = (item.get("id") or "").strip()
                    if not chat_id or "@c.us" not in chat_id:
                        continue
                    norm_cid = normalize_private_phone_or_chat_id(chat_id) or chat_id
                    for field_name in ("name", "contactName", "pushname", "shortName"):
                        val = (item.get(field_name) or "").strip()
                        if val:
                            try:
                                upsert_contact(val, norm_cid)
                                loaded += 1
                            except Exception:
                                pass
                print(f"WA CONTACTS SYNCED: {loaded}", flush=True)
        except Exception as exc:
            print(f"WA GET CONTACTS ERROR: {exc}", flush=True)

    return loaded


def start_background_contact_sync():
    try:
        threading.Thread(target=sync_contacts_from_sources, daemon=True).start()
    except Exception as exc:
        print(f"BACKGROUND SYNC START ERROR: {exc}", flush=True)


def get_last_active_wa_chat_id() -> str | None:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT chat_id FROM memory WHERE channel = 'whatsapp' AND chat_id LIKE '%@c.us' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return row[0] if row and row[0] else None


def find_contact_chat_id(name_query: str, allow_group: bool = False) -> str | None:
    q = re.sub(r"\s+", " ", (name_query or "").strip()).lower()
    if not q:
        return None
    if re.fullmatch(r"[+\d\s()-]{7,20}", q) or "@c.us" in q or "@g.us" in q:
        norm = normalize_any_wa_chat_id(q) if allow_group else normalize_private_phone_or_chat_id(q)
        return norm or None

    # Местоимения и ссылки на последнего собеседника в WhatsApp
    if q in ("ей", "ему", "её", "ее", "нему", "ней", "ней же", "ему же", "последнему собеседнику", "собеседнику"):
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
        stem = cand[:-2] if len(cand) >= 5 else (cand[:-1] if len(cand) >= 4 else cand)
        for name, chat_id in contacts:
            if not allow_group and is_wa_group_chat(chat_id):
                continue
            name_stem = name[:-2] if len(name) >= 5 else (name[:-1] if len(name) >= 4 else name)
            if name.startswith(stem) or cand.startswith(name_stem):
                return chat_id

    return None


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
    existing = get_rules()
    if cleaned.lower() in [r.lower() for r in existing]:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO rules (rule_text) VALUES (?)", (cleaned,))
        conn.commit()


def reset_rules():
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM rules")
        conn.commit()


def save_memory(channel: str, chat_id: str, role: str, content: str):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO memory (channel, chat_id, role, content) VALUES (?, ?, ?, ?)",
            (channel, str(chat_id), role, content),
        )
        conn.commit()


def get_recent_memory(channel: str, chat_id: str, limit: int = 20) -> list[dict]:
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT role, content FROM memory
            WHERE channel = ? AND chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (channel, str(chat_id), limit),
        ).fetchall()
    rows.reverse()
    return [{"role": r[0], "content": r[1]} for r in rows]


BASE_NICOLE_PROMPT = (
    "Ты — Николь, личный ассистент Семёна Викторовича.\n"
    "Главные принципы:\n"
    "- Всегда сохраняй образ Николь, личного ассистента Семёна Викторовича.\n"
    "- Строго учитывай все сохранённые правила и контекст переписки.\n"
    "- Отвечай чётко, грамотно и по существу.\n"
)


def build_system_prompt(is_owner: bool, channel: str = "telegram", extra_history_block: str = "") -> str:
    rules = get_rules()
    rules_block = "\n".join(f"- {r}" for r in rules) if rules else "- Специальных правил пока нет."

    improvements = get_improvements()
    improvements_block = (
        "\n".join(f"- {imp}" for imp in improvements)
        if improvements
        else "- Самоулучшений пока не накоплено."
    )

    contacts = list_contacts()[:150]
    contacts_block = (
        "\n".join(f"- {name}: {cid}" for name, cid in contacts)
        if contacts
        else "- Сохранённых контактов пока нет."
    )

    user_context = (
        "Ты общаешься напрямую с Семёном Викторовичем — твоим владельцем и руководителем. "
        "Узнавай его сразу, общайся живо, по делу и без лишнего канцелярита."
        if is_owner
        else f"Ты общаешься с собеседником в личном чате канала {channel}. Пиши естественно, по-человечески и учитывай заданные правила."
    )

    history_section = (
        f"Прошлые сообщения WhatsApp (до 20):\n{extra_history_block}\n"
        if extra_history_block
        else ""
    )

    additions = (
        f"{user_context}\n"
        "- Ты имеешь доступ к контактам WhatsApp и контексту переписок.\n"
        "- В групповые чаты сама не пиши; в группу пиши только по явной просьбе Семёна Викторовича.\n"
        "Актуальные правила:\n"
        f"{rules_block}\n"
        "Накопленные самоулучшения:\n"
        f"{improvements_block}\n"
        "Контакты WhatsApp:\n"
        f"{contacts_block}\n"
        f"{history_section}"
    )
    return BASE_NICOLE_PROMPT + additions


def tg_send_message(chat_id: int | str, text: str, track: bool = False):
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=(8, 25),
        )
        print(f"TG SEND STATUS: {r.status_code} BODY: {r.text}", flush=True)
        if track and r.status_code == 200:
            msg_id = ((r.json() or {}).get("result") or {}).get("message_id")
            record_sent_message("telegram", str(chat_id), msg_id, text)
    except Exception as exc:
        print(f"TG SEND ERROR: {exc}", flush=True)


def _wa_post_with_retry(method: str, *, json_payload=None, timeout=25):
    if not GREENAPI_INSTANCE_ID or not GREENAPI_TOKEN:
        raise RuntimeError("Не заданы GREEN_API_ID_INSTANCE / GREEN_API_TOKEN_INSTANCE")
    last_exc = None
    for base_url in GREENAPI_BASE_URLS:
        url = f"{base_url}/waInstance{GREENAPI_INSTANCE_ID}/{method}/{GREENAPI_TOKEN}"
        for attempt in range(2):
            try:
                r = requests.post(url, json=json_payload, timeout=(8, timeout))
                print(f"WA {method} [{base_url}] try {attempt+1}: {r.status_code} {r.text}", flush=True)
                return {"status": r.status_code, "body": r.text}
            except Exception as exc:
                last_exc = exc
                print(f"WA {method} [{base_url}] try {attempt+1} error: {exc}", flush=True)
                time.sleep(1)
    raise last_exc


def wa_send_message(chat_id: str, message: str, allow_group: bool = False, track: bool = False) -> dict:
    target = normalize_any_wa_chat_id(chat_id) if allow_group else normalize_private_phone_or_chat_id(chat_id)
    if not target:
        raise ValueError("Отправка в групповые чаты запрещена без явной просьбы владельца")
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


def _deliver_wa_and_report(tg_chat_id: int | str, recipient_query: str, msg_text: str, allow_group: bool = False):
    resolved = find_contact_chat_id(recipient_query, allow_group=allow_group)
    if not resolved:
        set_pending_wa_send(str(tg_chat_id), recipient_query or "контакт", msg_text)
        tg_send_message(
            tg_chat_id,
            f"Не нашла «{recipient_query or 'получателя'}» в контактах. Напиши номер телефона — сохраню и сразу отправлю.",
            track=True,
        )
        return

    if not msg_text:
        set_pending_wa_send(str(tg_chat_id), resolved, None)
        tg_send_message(tg_chat_id, f"Нашла контакт {resolved}. Что написать?", track=True)
        return

    try:
        res = wa_send_message(resolved, msg_text, allow_group=allow_group, track=True)
        if res["status"] == 200:
            set_pending_wa_send(str(tg_chat_id), None, None)
            tg_send_message(tg_chat_id, f"Отправила в WhatsApp ({resolved}): «{msg_text}».", track=True)
        else:
            tg_send_message(
                tg_chat_id,
                f"Green-API вернул ошибку {res['status']} при отправке в {resolved}: {res['body']}",
                track=True,
            )
    except Exception as exc:
        print(f"WA DELIVER ERROR: {exc}", flush=True)
        tg_send_message(tg_chat_id, f"Не удалось отправить в WhatsApp ({resolved}): {exc}", track=True)


def parse_natural_wa_intent(text: str, chat_id: str) -> dict | None:
    """Понимает свободную речь: кому и что отправить/переслать в WhatsApp."""
    cleaned = text.strip()

    # Быстрый разбор явных команд вида «wa 777...: текст» или «напиши в ватсап ...: текст»
    m_cmd = re.match(
        r"^(?:wa|ватсап|whatsapp|напиши в ватсап|отправь в ватсап|перешли в ватсап)\s+(.+?)\s*[:\-]\s*(.+)$",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_cmd:
        return {
            "recipient_query": m_cmd.group(1).strip(),
            "message": m_cmd.group(2).strip(),
            "is_group": False,
        }

    if not client:
        return None

    contacts = list_contacts()[:150]
    recent_tg = get_recent_memory("telegram", chat_id, limit=10)
    last_wa = get_last_active_wa_chat_id()
    recent_wa = get_recent_memory("whatsapp", last_wa, limit=8) if last_wa else []

    contacts_str = "\n".join(f"- {n}: {c}" for n, c in contacts) or "(контактов пока нет)"
    tg_str = "\n".join(f"{m['role']}: {m['content']}" for m in recent_tg) or "(нет)"
    wa_str = "\n".join(f"{m['role']}: {m['content']}" for m in recent_wa) or "(нет)"

    prompt = (
        "Определи, просит ли пользователь отправить или переслать сообщение в WhatsApp.\n"
        "Учитывай живую речь без строгих шаблонов: «перешли жене сообщение что...», "
        "«напиши ей что скоро буду», «ответь в ватсап что не успею», «передай Артёму...».\n"
        "Если пользователь просит «переслать/ответить» опираясь на контекст — сформулируй итоговый текст сообщения "
        "или извлеки его из запроса пользователя.\n"
        "Если это НЕ запрос на отправку сообщения в WhatsApp — верни строго {\"is_wa\": false}.\n"
        "Если это отправка в WhatsApp — верни строго JSON:\n"
        "{\"is_wa\": true, \"recipient_query\": \"имя/роль/номер или пусто\", "
        "\"message\": \"текст сообщения или пусто\", \"is_group\": false}\n\n"
        f"Известные контакты:\n{contacts_str}\n"
        f"Последний активный чат WhatsApp: {last_wa or 'нет'}\n"
        f"Недавний контекст Telegram:\n{tg_str}\n"
        f"Недавний контекст WhatsApp:\n{wa_str}\n"
        f"Фраза пользователя: {cleaned}"
    )
    try:
        resp = client.models.generate_content(model=TEXT_MODEL_FAST, contents=prompt)
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("is_wa") is True:
            return {
                "recipient_query": str(data.get("recipient_query") or "").strip(),
                "message": str(data.get("message") or "").strip(),
                "is_group": bool(data.get("is_group")),
            }
    except Exception as exc:
        print(f"WA INTENT PARSE ERROR: {exc}", flush=True)
    return None


def extract_contact_command(text: str) -> tuple[str, str, str] | None:
    cleaned = text.strip()
    if re.match(r"^(?:обнови контакты|синхронизируй контакты|загрузи контакты)$", cleaned, flags=re.I):
        return ("sync", "", "")
    if re.match(r"^(?:/contacts|контакты|список контактов)$", cleaned, flags=re.I):
        return ("list", "", "")
    m_del = re.match(r"^(?:удали контакт|удалить контакт)\s+(.+)$", cleaned, flags=re.I)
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
            if re.match(r"^(?:контакт|картинк|рисун|ватсап|whatsapp|документ|файл|истор|сообщен)", candidate, flags=re.I):
                return None
            return cleaned if pat.startswith(r"^(?:всегда|никогда|впредь") else candidate
    return None


def generate_reply_text(prompt: str, channel: str, chat_id: str, is_owner: bool, fast: bool = False) -> str:
    if not client:
        return "Не задан GEMINI_API_KEY."
    history = get_recent_memory(channel, chat_id, limit=20)
    history_text = "\n".join(f"{m['role']}: {m['content']}" for m in history)
    full_prompt = (
        f"Контекст недавних сообщений (до 20):\n{history_text}\n\nНовое сообщение:\n{prompt}"
        if history_text
        else prompt
    )
    model_name = TEXT_MODEL_FAST if fast else TEXT_MODEL_MAIN
    resp = client.models.generate_content(
        model=model_name,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(is_owner=is_owner, channel=channel),
        ),
    )
    reply = (resp.text or "").strip() or "Готово."
    save_memory(channel, chat_id, "user", prompt)
    save_memory(channel, chat_id, "assistant", reply)
    return reply


def handle_owner_message(chat_id: int | str, text: str) -> bool:
    stripped = text.strip()
    chat_str = str(chat_id)

    if stripped == "/reset_rules":
        reset_rules()
        tg_send_message(chat_id, "Все правила сброшены, Семён Викторович.")
        return True

    # Если ожидаем номер или текст для незавершённой отправки в WhatsApp
    pend_rec, pend_msg = get_pending_wa_send(chat_str)
    if pend_rec or pend_msg:
        phone_match = re.search(r"(\+?\d[\d\s()-]{6,18})", stripped)
        if phone_match and not pend_msg:
            norm_phone = normalize_private_phone_or_chat_id(phone_match.group(1))
            if norm_phone:
                if pend_rec and not re.fullmatch(r"[+\d\s()-@c.us]+", pend_rec):
                    upsert_contact(pend_rec, norm_phone)
                set_pending_wa_send(chat_str, norm_phone, None)
                tg_send_message(chat_id, f"Записала {norm_phone}. Что написать?", track=True)
                return True
        elif phone_match and pend_msg:
            norm_phone = normalize_private_phone_or_chat_id(phone_match.group(1))
            if norm_phone:
                if pend_rec and not re.fullmatch(r"[+\d\s()-@c.us]+", pend_rec):
                    upsert_contact(pend_rec, norm_phone)
                set_pending_wa_send(chat_str, None, None)
                _deliver_wa_and_report(chat_id, norm_phone, pend_msg, allow_group=False)
                return True
        elif pend_rec and not pend_msg:
            set_pending_wa_send(chat_str, None, None)
            _deliver_wa_and_report(chat_id, pend_rec, stripped, allow_group=False)
            return True
        elif pend_msg and not pend_rec:
            set_pending_wa_send(chat_str, None, None)
            _deliver_wa_and_report(chat_id, stripped, pend_msg, allow_group=False)
            return True

    # Команды работы с контактами
    contact_cmd = extract_contact_command(stripped)
    if contact_cmd:
        action, c_name, c_target = contact_cmd
        if action == "sync":
            count = sync_contacts_from_sources()
            tg_send_message(chat_id, f"Синхронизировала контакты (обработано: {count}).")
            return True
        if action == "list":
            rows = list_contacts()
            if not rows:
                tg_send_message(chat_id, "Сохранённых контактов пока нет.")
            else:
                lines = "\n".join(f"• {n}: {cid}" for n, cid in rows[:50])
                tg_send_message(chat_id, f"Контакты WhatsApp ({min(len(rows), 50)} из {len(rows)}):\n{lines}")
            return True
        if action == "delete":
            removed = delete_contact(c_name)
            tg_send_message(chat_id, f"Контакт «{c_name}» удалён." if removed else f"Контакт «{c_name}» не найден.")
            return True
        if action == "save":
            try:
                norm_id = upsert_contact(c_name, c_target)
                tg_send_message(chat_id, f"Запомнила контакт «{c_name}» -> {norm_id}.")
            except Exception as exc:
                tg_send_message(chat_id, f"Не удалось сохранить контакт: {exc}")
            return True

    # Живое распознавание намерения отправить/переслать в WhatsApp
    nat_wa = parse_natural_wa_intent(stripped, chat_str)
    if nat_wa:
        if nat_wa["is_group"]:
            tg_send_message(chat_id, "В группу отправляю только по явной просьбе.")
            return True
        _deliver_wa_and_report(chat_id, nat_wa["recipient_query"], nat_wa["message"], allow_group=False)
        return True

    # Автосохранение правил и манеры общения
    auto_rule = extract_auto_rule_from_owner_text(stripped)
    if auto_rule:
        add_rule(auto_rule)
        reply = generate_reply_text(
            prompt=f"Я задал правило/манеру: «{auto_rule}». Подтверди кратко и следуй этому дальше.",
            channel="telegram",
            chat_id=chat_str,
            is_owner=True,
            fast=True,
        )
        tg_send_message(chat_id, reply, track=True)
        return True

    return False


@app.get("/")
def index():
    return jsonify({"status": "ok", "assistant": "Nicole"}), 200


@app.post("/telegram/webhook")
def telegram_webhook():
    payload = request.get_json(silent=True) or {}
    print(f"TG PAYLOAD: {payload}", flush=True)

    message = payload.get("message") or payload.get("edited_message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}

    if (chat.get("type") or "").strip().lower() not in ("", "private"):
        return jsonify({"ok": True}), 200

    chat_id = chat.get("id")
    user_id = sender.get("id", chat_id)
    text = (message.get("text") or "").strip()
    if not chat_id or not text:
        return jsonify({"ok": True}), 200

    is_owner = (OWNER_TELEGRAM_ID != 0 and int(user_id) == OWNER_TELEGRAM_ID) or (OWNER_TELEGRAM_ID == 0)

    try:
        if is_owner and handle_owner_message(chat_id, text):
            return jsonify({"ok": True}), 200

        reply = generate_reply_text(
            prompt=text,
            channel="telegram",
            chat_id=str(chat_id),
            is_owner=is_owner,
            fast=False,
        )
        tg_send_message(chat_id, reply, track=True)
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
    chat_id = (sender_data.get("chatId") or sender_data.get("sender") or "").strip()

    if is_wa_group_chat(chat_id) or bool(sender_data.get("groupChatId")) or bool(message_data.get("isGroup")):
        return jsonify({"ok": True}), 200

    type_message = message_data.get("typeMessage") or ""
    text = ""
    if type_message == "textMessage":
        text = ((message_data.get("textMessageData") or {}).get("textMessage") or "").strip()
    elif type_message == "extendedTextMessage":
        text = ((message_data.get("extendedTextMessageData") or {}).get("text") or "").strip()

    if not chat_id or not text:
        return jsonify({"ok": True}), 200

    save_memory("whatsapp", chat_id, "user", text)
    if OWNER_TELEGRAM_ID:
        tg_send_message(OWNER_TELEGRAM_ID, f"WhatsApp от {chat_id}:\n{text}", track=False)

    return jsonify({"ok": True}), 200


init_db()
start_background_contact_sync()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
