import os
import re
import json
import time
import base64
import sqlite3
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, request


def clean_env(value: Optional[str], default: str = "") -> str:
    raw = value if value is not None else default
    return re.sub(r"\s+", "", raw)


def clean_text_env(value: Optional[str], default: str = "") -> str:
    raw = value if value is not None else default
    return re.sub(r"[\r\n]+", " ", raw).strip()


def mask_secret(secret: str) -> str:
    if not secret:
        return "<empty>"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}...{secret[-4:]}"


TELEGRAM_BOT_TOKEN = clean_env(os.getenv("TELEGRAM_BOT_TOKEN"))
GEMINI_API_KEY = clean_env(os.getenv("GEMINI_API_KEY"))
GEMINI_TEXT_MODEL = clean_env(
    os.getenv("GEMINI_TEXT_MODEL") or os.getenv("GEMINI_MODEL"), "gemini-2.5-flash"
)
GEMINI_PRO_MODEL = clean_env(os.getenv("GEMINI_PRO_MODEL"), "gemini-2.5-pro")
GEMINI_IMAGE_MODEL = clean_env(os.getenv("GEMINI_IMAGE_MODEL"), "gemini-2.5-flash-image")
GREEN_API_ID_INSTANCE = clean_env(
    os.getenv("GREEN_API_ID_INSTANCE") or os.getenv("GREENAPI_INSTANCE_ID")
)
GREEN_API_TOKEN_INSTANCE = clean_env(
    os.getenv("GREEN_API_TOKEN_INSTANCE") or os.getenv("GREENAPI_TOKEN")
)
GREEN_API_BASE_URL = clean_env(
    os.getenv("GREEN_API_BASE_URL"), "https://api.green-api.com"
).rstrip("/")
OWNER_TELEGRAM_ID = clean_env(
    os.getenv("OWNER_TELEGRAM_ID") or os.getenv("ADMIN_CHAT_ID")
)
DB_PATH = re.sub(r"[\r\n]+", "", os.getenv("DB_PATH") or "nicole_assistant.db").strip()
DEFAULT_SYSTEM_PROMPT = clean_text_env(
    os.getenv("NICOLE_SYSTEM_PROMPT"),
    (
        "Ты — Николь, умный, внимательный и практичный личный AI-ассистент. "
        "Помогаешь с переписками, памятью диалогов, контактами, генерацией и анализом изображений, "
        "работой с голосом и документами, поиском в интернете, локациями и эскалацией важных вопросов в WhatsApp. "
        "Пиши чётко, живо и по делу, без лишней воды."
    ),
)

app = Flask(__name__)
DB_LOCK = threading.Lock()
DEDUP_LOCK = threading.Lock()
SEEN_EVENTS: Dict[str, float] = {}
DEDUP_TTL_SECONDS = 300.0


def ensure_db_directory(db_path: str) -> None:
    directory = os.path.dirname(db_path)
    if directory:
        os.makedirs(directory, exist_ok=True)


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    ensure_db_directory(DB_PATH)
    with DB_LOCK:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS messages_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    msg_type TEXT DEFAULT 'text',
                    content TEXT,
                    meta_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS dialog_memory (
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    summary TEXT DEFAULT '',
                    recent_turns_json TEXT DEFAULT '[]',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (channel, user_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS contacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    phone TEXT DEFAULT '',
                    tg_id TEXT DEFAULT '',
                    wa_id TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_key TEXT UNIQUE NOT NULL,
                    rule_value TEXT NOT NULL,
                    category TEXT DEFAULT 'general',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_state (
                    state_key TEXT PRIMARY KEY,
                    state_value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS escalations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wa_chat_id TEXT NOT NULL,
                    sender_name TEXT DEFAULT '',
                    question_text TEXT NOT NULL,
                    status TEXT DEFAULT 'open',
                    owner_reply TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    answered_at TIMESTAMP
                )
                """
            )

            migrations: List[Tuple[str, str, str]] = [
                ("messages_archive", "msg_type", "TEXT DEFAULT 'text'"),
                ("messages_archive", "meta_json", "TEXT"),
                ("dialog_memory", "recent_turns_json", "TEXT DEFAULT '[]'"),
                ("contacts", "wa_id", "TEXT DEFAULT ''"),
                ("bot_rules", "category", "TEXT DEFAULT 'general'"),
            ]
            for table, col, col_def in migrations:
                cur.execute(f"PRAGMA table_info({table})")
                existing_cols = {row["name"] for row in cur.fetchall()}
                if col not in existing_cols:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")

            defaults = [
                ("assistant_enabled", "1"),
                ("wa_auto_reply", "1"),
                ("wa_escalate_all", "0"),
                ("preferred_model", GEMINI_TEXT_MODEL),
            ]
            for k, v in defaults:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO bot_state (state_key, state_value)
                    VALUES (?, ?)
                    """,
                    (k, v),
                )

            conn.commit()
        finally:
            conn.close()


def is_duplicate_event(event_key: str) -> bool:
    if not event_key:
        return False
    now = time.monotonic()
    with DEDUP_LOCK:
        expired = [k for k, ts in SEEN_EVENTS.items() if now - ts > DEDUP_TTL_SECONDS]
        for k in expired:
            del SEEN_EVENTS[k]
        if event_key in SEEN_EVENTS:
            return True
        SEEN_EVENTS[event_key] = now
        return False


def get_bot_state(key: str, default: str = "") -> str:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT state_value FROM bot_state WHERE state_key = ?",
                (key,),
            ).fetchone()
            return str(row["state_value"]) if row else default
        finally:
            conn.close()


def set_bot_state(key: str, value: str) -> None:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO bot_state (state_key, state_value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(state_key) DO UPDATE SET
                    state_value = excluded.state_value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, str(value)),
            )
            conn.commit()
        finally:
            conn.close()


def archive_message(
    channel: str,
    user_id: str,
    direction: str,
    content: str,
    msg_type: str = "text",
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    meta_str = json.dumps(meta, ensure_ascii=False) if meta else ""
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO messages_archive (channel, user_id, direction, msg_type, content, meta_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (channel, str(user_id), direction, msg_type, content or "", meta_str),
            )
            conn.commit()
        finally:
            conn.close()


def get_recent_archive(channel: str, user_id: str, limit: int = 12) -> List[Dict[str, Any]]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            rows = conn.execute(
                """
                SELECT direction, msg_type, content, created_at
                FROM messages_archive
                WHERE channel = ? AND user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (channel, str(user_id), limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]
        finally:
            conn.close()


def get_dialog_memory(channel: str, user_id: str) -> Dict[str, Any]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT summary, recent_turns_json FROM dialog_memory WHERE channel = ? AND user_id = ?",
                (channel, str(user_id)),
            ).fetchone()
            if not row:
                return {"summary": "", "turns": []}
            try:
                turns = json.loads(row["recent_turns_json"] or "[]")
            except Exception:
                turns = []
            return {"summary": row["summary"] or "", "turns": turns}
        finally:
            conn.close()


def update_dialog_memory(
    channel: str,
    user_id: str,
    user_text: str,
    assistant_text: str,
    max_turns: int = 10,
) -> None:
    mem = get_dialog_memory(channel, user_id)
    turns: List[Dict[str, str]] = mem["turns"]
    turns.append({"role": "user", "text": user_text[:1500]})
    turns.append({"role": "assistant", "text": assistant_text[:2000]})
    if len(turns) > max_turns * 2:
        turns = turns[-(max_turns * 2) :]

    summary = mem["summary"]
    if len(turns) >= max_turns * 2 and GEMINI_API_KEY:
        older = turns[:6]
        older_txt = "\n".join(f"{t['role']}: {t['text']}" for t in older)
        new_summary = call_gemini_text(
            f"Обнови краткую выжимку диалога (до 6 предложений, только важные факты и договорённости).\n"
            f"Старая выжимка: {summary or 'нет'}\nНовые реплики:\n{older_txt}",
            system_instruction="Ты сжимаешь историю диалога в краткую фактическую память.",
            model=GEMINI_TEXT_MODEL,
        )
        if new_summary and not new_summary.startswith("Ошибка"):
            summary = new_summary.strip()
            turns = turns[6:]

    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO dialog_memory (channel, user_id, summary, recent_turns_json, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(channel, user_id) DO UPDATE SET
                    summary = excluded.summary,
                    recent_turns_json = excluded.recent_turns_json,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (channel, str(user_id), summary, json.dumps(turns, ensure_ascii=False)),
            )
            conn.commit()
        finally:
            conn.close()


def clear_dialog_memory(channel: str, user_id: str) -> None:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                "DELETE FROM dialog_memory WHERE channel = ? AND user_id = ?",
                (channel, str(user_id)),
            )
            conn.commit()
        finally:
            conn.close()


def upsert_rule(rule_key: str, rule_value: str, category: str = "self_improvement") -> None:
    clean_key = re.sub(r"\s+", "_", (rule_key or "").strip().lower())
    if not clean_key:
        return
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO bot_rules (rule_key, rule_value, category, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(rule_key) DO UPDATE SET
                    rule_value = excluded.rule_value,
                    category = excluded.category,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (clean_key, rule_value.strip(), category),
            )
            conn.commit()
        finally:
            conn.close()


def delete_rule(rule_key: str) -> bool:
    clean_key = re.sub(r"\s+", "_", (rule_key or "").strip().lower())
    with DB_LOCK:
        conn = get_db_connection()
        try:
            cur = conn.execute("DELETE FROM bot_rules WHERE rule_key = ?", (clean_key,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def list_rules(limit: int = 30) -> List[Dict[str, Any]]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            rows = conn.execute(
                """
                SELECT rule_key, rule_value, category, updated_at
                FROM bot_rules
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def add_or_update_contact(
    name: str,
    phone: str = "",
    tg_id: str = "",
    wa_id: str = "",
    notes: str = "",
) -> int:
    clean_name = (name or "").strip()
    with DB_LOCK:
        conn = get_db_connection()
        try:
            existing = conn.execute(
                "SELECT id, phone, tg_id, wa_id, notes FROM contacts WHERE LOWER(name) = LOWER(?)",
                (clean_name,),
            ).fetchone()
            if existing:
                new_phone = phone.strip() or existing["phone"]
                new_tg = tg_id.strip() or existing["tg_id"]
                new_wa = wa_id.strip() or existing["wa_id"]
                new_notes = notes.strip() or existing["notes"]
                conn.execute(
                    """
                    UPDATE contacts
                    SET phone = ?, tg_id = ?, wa_id = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (new_phone, new_tg, new_wa, new_notes, existing["id"]),
                )
                conn.commit()
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO contacts (name, phone, tg_id, wa_id, notes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (clean_name, phone.strip(), tg_id.strip(), wa_id.strip(), notes.strip()),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def search_contacts(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    q = f"%{(query or '').strip()}%"
    with DB_LOCK:
        conn = get_db_connection()
        try:
            if not (query or "").strip():
                rows = conn.execute(
                    "SELECT id, name, phone, tg_id, wa_id, notes FROM contacts ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, name, phone, tg_id, wa_id, notes
                    FROM contacts
                    WHERE LOWER(name) LIKE LOWER(?)
                       OR LOWER(phone) LIKE LOWER(?)
                       OR LOWER(tg_id) LIKE LOWER(?)
                       OR LOWER(wa_id) LIKE LOWER(?)
                       OR LOWER(notes) LIKE LOWER(?)
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (q, q, q, q, q, limit),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def create_escalation(wa_chat_id: str, sender_name: str, question_text: str) -> int:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO escalations (wa_chat_id, sender_name, question_text, status)
                VALUES (?, ?, ?, 'open')
                """,
                (wa_chat_id, sender_name or "", question_text),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def get_latest_open_escalation() -> Optional[Dict[str, Any]]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                """
                SELECT id, wa_chat_id, sender_name, question_text, status, created_at
                FROM escalations
                WHERE status = 'open'
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def close_escalation(esc_id: int, owner_reply: str) -> Optional[Dict[str, Any]]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT id, wa_chat_id, sender_name, question_text FROM escalations WHERE id = ?",
                (esc_id,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE escalations
                SET status = 'answered', owner_reply = ?, answered_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (owner_reply, esc_id),
            )
            conn.commit()
            return dict(row)
        finally:
            conn.close()


def build_system_prompt(extra_context: str = "") -> str:
    rules = list_rules(limit=25)
    parts = [DEFAULT_SYSTEM_PROMPT]
    if rules:
        rules_lines = "\n".join(f"- [{r['rule_key']}]: {r['rule_value']}" for r in rules)
        parts.append(f"Накопленные правила и самоулучшения:\n{rules_lines}")
    if extra_context:
        parts.append(extra_context)
    return "\n\n".join(p for p in parts if p).strip()


# ==============================================================================
# TELEGRAM API
# ==============================================================================


def tg_api_url(method: str) -> str:
    clean_method = re.sub(r"\s+", "", method or "").lstrip("/")
    return f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{clean_method}"


def tg_file_url(file_path: str) -> str:
    clean_path = re.sub(r"\s+", "", file_path or "").lstrip("/")
    return f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{clean_path}"


def tg_call(method: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 25) -> Dict[str, Any]:
    if not TELEGRAM_BOT_TOKEN:
        print(f"[TG] Missing TELEGRAM_BOT_TOKEN for method={method}")
        return {"ok": False, "error": "missing_token"}
    url = tg_api_url(method)
    try:
        resp = requests.post(url, json=payload or {}, timeout=timeout)
        if not resp.ok:
            print(f"[TG ERROR] method={method} status={resp.status_code} body={resp.text[:500]}")
            return {"ok": False, "status": resp.status_code, "error": resp.text}
        return resp.json()
    except Exception as exc:
        print(f"[TG EXC] method={method} token={mask_secret(TELEGRAM_BOT_TOKEN)} err={exc}")
        return {"ok": False, "error": str(exc)}


def tg_send_chat_action(chat_id: Any, action: str = "typing") -> None:
    tg_call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)


def run_with_tg_typing(
    chat_id: Any,
    fn: Callable[[], Any],
    action: str = "typing",
    interval: float = 4.0,
) -> Any:
    stop_event = threading.Event()

    def _keep_typing() -> None:
        while not stop_event.is_set():
            tg_send_chat_action(chat_id, action)
            stop_event.wait(interval)

    worker = threading.Thread(target=_keep_typing, daemon=True)
    worker.start()
    try:
        return fn()
    finally:
        stop_event.set()
        worker.join(timeout=1.0)


def split_message_chunks(text: str, max_len: int = 4000) -> List[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: List[str] = []
    current = ""
    for line in clean.splitlines(keepends=True):
        if len(current) + len(line) <= max_len:
            current += line
        else:
            if current:
                chunks.append(current.strip())
            current = line
            while len(current) > max_len:
                chunks.append(current[:max_len])
                current = current[max_len:]
    if current.strip():
        chunks.append(current.strip())
    return chunks


def tg_send_message(chat_id: Any, text: str, pre_delay: float = 0.25) -> None:
    chunks = split_message_chunks(text, max_len=4000)
    if not chunks:
        return
    if pre_delay > 0:
        time.sleep(pre_delay)
    for part in chunks:
        tg_call("sendMessage", {"chat_id": chat_id, "text": part})
    archive_message("telegram", str(chat_id), "out", text, msg_type="text")


def tg_send_photo_bytes(
    chat_id: Any,
    image_bytes: bytes,
    caption: str = "",
    filename: str = "image.png",
    pre_delay: float = 0.25,
) -> bool:
    if not TELEGRAM_BOT_TOKEN or not image_bytes:
        return False
    tg_send_chat_action(chat_id, "upload_photo")
    if pre_delay > 0:
        time.sleep(pre_delay)
    url = tg_api_url("sendPhoto")
    try:
        files = {"photo": (filename, image_bytes, "image/png")}
        data: Dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
        resp = requests.post(url, data=data, files=files, timeout=45)
        if not resp.ok:
            print(f"[TG SEND_PHOTO ERROR] status={resp.status_code} body={resp.text[:500]}")
            return False
        archive_message("telegram", str(chat_id), "out", caption or "[photo]", msg_type="photo")
        return True
    except Exception as exc:
        print(f"[TG SEND_PHOTO EXC] err={exc}")
        return False


def tg_send_document_bytes(
    chat_id: Any,
    doc_bytes: bytes,
    filename: str = "document.txt",
    caption: str = "",
    mime_type: str = "application/octet-stream",
    pre_delay: float = 0.25,
) -> bool:
    if not TELEGRAM_BOT_TOKEN or not doc_bytes:
        return False
    tg_send_chat_action(chat_id, "upload_document")
    if pre_delay > 0:
        time.sleep(pre_delay)
    url = tg_api_url("sendDocument")
    try:
        files = {"document": (filename, doc_bytes, mime_type)}
        data: Dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
        resp = requests.post(url, data=data, files=files, timeout=45)
        if not resp.ok:
            print(f"[TG SEND_DOC ERROR] status={resp.status_code} body={resp.text[:500]}")
            return False
        archive_message(
            "telegram",
            str(chat_id),
            "out",
            caption or f"[document: {filename}]",
            msg_type="document",
        )
        return True
    except Exception as exc:
        print(f"[TG SEND_DOC EXC] err={exc}")
        return False


def tg_send_location(
    chat_id: Any,
    latitude: float,
    longitude: float,
    title: str = "",
    pre_delay: float = 0.25,
) -> bool:
    tg_send_chat_action(chat_id, "find_location")
    if pre_delay > 0:
        time.sleep(pre_delay)
    res = tg_call(
        "sendLocation",
        {"chat_id": chat_id, "latitude": float(latitude), "longitude": float(longitude)},
    )
    if res.get("ok"):
        if title:
            tg_send_message(chat_id, f"📍 {title} ({latitude:.6f}, {longitude:.6f})", pre_delay=0)
        archive_message(
            "telegram",
            str(chat_id),
            "out",
            f"{title} ({latitude}, {longitude})".strip(),
            msg_type="location",
        )
        return True
    return False


def tg_download_file(file_id: str) -> Tuple[Optional[bytes], str]:
    info = tg_call("getFile", {"file_id": file_id}, timeout=20)
    if not info.get("ok"):
        return None, ""
    file_path = ((info.get("result") or {}).get("file_path")) or ""
    if not file_path:
        return None, ""
    url = tg_file_url(file_path)
    try:
        resp = requests.get(url, timeout=40)
        if not resp.ok:
            print(f"[TG FILE DOWNLOAD ERROR] status={resp.status_code}")
            return None, file_path
        return resp.content, file_path
    except Exception as exc:
        print(f"[TG FILE DOWNLOAD EXC] err={exc}")
        return None, file_path


# ==============================================================================
# WHATSAPP (GREEN API)
# ==============================================================================


def green_api_url(endpoint: str) -> str:
    clean_ep = re.sub(r"\s+", "", endpoint or "").lstrip("/")
    return (
        f"{GREEN_API_BASE_URL}/waInstance{GREEN_API_ID_INSTANCE}/"
        f"{clean_ep}/{GREEN_API_TOKEN_INSTANCE}"
    )


def green_set_typing(chat_id: str, presence: str = "typing") -> None:
    if not (GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE):
        return
    try:
        url = green_api_url("sendChatState")
        resp = requests.post(
            url,
            json={"chatId": chat_id, "chatPresence": presence},
            timeout=10,
        )
        if not resp.ok:
            print(f"[WA CHAT_STATE] status={resp.status_code} body={resp.text[:300]}")
    except Exception as exc:
        print(f"[WA CHAT_STATE EXC] err={exc}")


def green_send_message(chat_id: str, text: str, pre_delay: float = 0.25) -> bool:
    if not (GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE):
        print("[WA] Missing GreenAPI credentials")
        return False
    clean_text = (text or "").strip()
    if not clean_text:
        return False
    green_set_typing(chat_id, "typing")
    if pre_delay > 0:
        time.sleep(pre_delay)
    try:
        url = green_api_url("sendMessage")
        resp = requests.post(
            url,
            json={"chatId": chat_id, "message": clean_text},
            timeout=25,
        )
        if not resp.ok:
            print(f"[WA SEND ERROR] status={resp.status_code} body={resp.text[:500]}")
            return False
        archive_message("whatsapp", chat_id, "out", clean_text, msg_type="text")
        return True
    except Exception as exc:
        print(f"[WA SEND EXC] err={exc}")
        return False


def green_send_location(
    chat_id: str,
    latitude: float,
    longitude: float,
    name_location: str = "Локация",
    address: str = "",
    pre_delay: float = 0.25,
) -> bool:
    if not (GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE):
        return False
    green_set_typing(chat_id, "typing")
    if pre_delay > 0:
        time.sleep(pre_delay)
    try:
        url = green_api_url("sendLocation")
        payload = {
            "chatId": chat_id,
            "latitude": float(latitude),
            "longitude": float(longitude),
            "nameLocation": name_location,
            "address": address,
        }
        resp = requests.post(url, json=payload, timeout=25)
        if not resp.ok:
            print(f"[WA SEND_LOC ERROR] status={resp.status_code} body={resp.text[:500]}")
            return False
        archive_message(
            "whatsapp",
            chat_id,
            "out",
            f"{name_location} ({latitude}, {longitude})",
            msg_type="location",
        )
        return True
    except Exception as exc:
        print(f"[WA SEND_LOC EXC] err={exc}")
        return False


def escalate_whatsapp_to_owner(
    wa_chat_id: str,
    sender_name: str,
    question_text: str,
    reason: str = "требуется внимание владельца",
) -> int:
    esc_id = create_escalation(wa_chat_id, sender_name, question_text)
    if not OWNER_TELEGRAM_ID:
        return esc_id
    notice = (
        f"📩 Эскалация из WhatsApp #{esc_id}\n"
        f"От: {sender_name or wa_chat_id} ({wa_chat_id})\n"
        f"Причина: {reason}\n"
        f"Сообщение: {question_text}\n\n"
        f"Ответить можно командой:\n"
        f"/wa_reply {esc_id} Ваш ответ"
    )
    tg_send_message(OWNER_TELEGRAM_ID, notice, pre_delay=0)
    return esc_id


# ==============================================================================
# GOOGLE GEMINI API (ТЕКСТ, ПОИСК, КАРТИНКИ, ГОЛОС, ДОКУМЕНТЫ, ЛОКАЦИИ)
# ==============================================================================


def call_gemini_text(
    prompt_text: str,
    system_instruction: str = "",
    model: Optional[str] = None,
    use_search: bool = False,
    history_turns: Optional[List[Dict[str, str]]] = None,
    inline_parts: Optional[List[Dict[str, Any]]] = None,
) -> str:
    if not GEMINI_API_KEY:
        return "Ошибка: не задан GEMINI_API_KEY."

    active_model = (
        clean_env(model)
        or get_bot_state("preferred_model", GEMINI_TEXT_MODEL)
        or GEMINI_TEXT_MODEL
    )
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{active_model}:generateContent"

    contents: List[Dict[str, Any]] = []
    if history_turns:
        for turn in history_turns[-16:]:
            role = "model" if turn.get("role") == "assistant" else "user"
            t_text = (turn.get("text") or "").strip()
            if t_text:
                contents.append({"role": role, "parts": [{"text": t_text}]})

    user_parts: List[Dict[str, Any]] = []
    if inline_parts:
        user_parts.extend(inline_parts)
    if prompt_text:
        user_parts.append({"text": prompt_text})
    if not user_parts:
        user_parts.append({"text": "Обработай запрос."})

    contents.append({"role": "user", "parts": user_parts})

    payload: Dict[str, Any] = {"contents": contents}
    if system_instruction:
        payload["system_instruction"] = {"parts": [{"text": system_instruction}]}
    if use_search:
        payload["tools"] = [{"google_search": {}}]

    try:
        resp = requests.post(
            endpoint,
            params={"key": GEMINI_API_KEY},
            json=payload,
            timeout=60,
        )
        if not resp.ok:
            print(f"[GEMINI ERROR] model={active_model} status={resp.status_code} body={resp.text[:500]}")
            return f"Ошибка Gemini API (статус {resp.status_code})."
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return "Модель вернула пустой ответ."
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
        return "\n".join(texts).strip() or "Модель не вернула текст."
    except Exception as exc:
        print(f"[GEMINI EXC] model={active_model} err={exc}")
        return "Ошибка соединения с Gemini API."


def generate_gemini_image(prompt_text: str) -> Tuple[Optional[bytes], str]:
    if not GEMINI_API_KEY:
        return None, "Не задан GEMINI_API_KEY."
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_IMAGE_MODEL}:generateContent"
    )
    payload: Dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
    }
    try:
        resp = requests.post(
            endpoint,
            params={"key": GEMINI_API_KEY},
            json=payload,
            timeout=75,
        )
        if not resp.ok:
            print(f"[GEMINI IMAGE ERROR] status={resp.status_code} body={resp.text[:500]}")
            return None, f"Не удалось сгенерировать изображение (статус {resp.status_code})."
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return None, "Модель не вернула изображение."
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        caption_parts: List[str] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("text"):
                caption_parts.append(p["text"])
            inline = p.get("inlineData") or p.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                img_bytes = base64.b64decode(inline["data"])
                return img_bytes, "\n".join(caption_parts).strip()
        return None, "\n".join(caption_parts).strip() or "Изображение не найдено в ответе."
    except Exception as exc:
        print(f"[GEMINI IMAGE EXC] err={exc}")
        return None, "Ошибка генерации изображения."


def search_places_with_gemini(query: str) -> Tuple[str, Optional[Tuple[float, float, str]]]:
    prompt = (
        f"Найди информацию по запросу о месте/локации: {query}\n"
        f"Дай краткое описание, адрес и ориентиры на русском языке. "
        f"Если известны точные географические координаты, укажи их отдельной строкой в формате:\n"
        f"COORDS: широта, долгота"
    )
    answer = call_gemini_text(
        prompt,
        system_instruction="Ты помощник по поиску мест и геолокации. Указывай координаты только если уверен в них.",
        model=GEMINI_TEXT_MODEL,
        use_search=True,
    )
    coords: Optional[Tuple[float, float, str]] = None
    m = re.search(r"COORDS:\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", answer, re.IGNORECASE)
    if m:
        lat = float(m.group(1))
        lon = float(m.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            coords = (lat, lon, query.strip())
    clean_answer = re.sub(r"(?im)^COORDS:.*$", "", answer).strip()
    return clean_answer, coords


def build_document_bytes(title: str, content: str) -> bytes:
    header = f"{title}\n{'=' * len(title)}\n\n" if title else ""
    return (header + (content or "")).encode("utf-8")


# ==============================================================================
# КОМАНДЫ УПРАВЛЕНИЯ, ПАМЯТЬ, КОНТАКТЫ И САМОУЛУЧШЕНИЯ
# ==============================================================================


def handle_assistant_commands(channel: str, user_id: str, text: str) -> Optional[str]:
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None

    parts = stripped.split(maxsplit=2)
    cmd = parts[0].lower().split("@")[0]
    arg1 = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""

    if cmd in ("/start", "/help"):
        return (
            "Привет! Я — Николь, твой личный AI-ассистент.\n\n"
            "Что умею:\n"
            "• Обычный диалог с памятью и историей\n"
            "• Поиск в интернете: /search <запрос>\n"
            "• Генерация картинок: /img или /draw <описание>\n"
            "• Создание текстового файла/документа: /doc <тема или текст>\n"
            "• Места и координаты: /place или /geo <место>\n"
            "• Контакты: /contact_add Имя | телефон | заметка и /contact_find <поиск>\n"
            "• Самоулучшения и правила: /rule_add <ключ> <правило>, /rules, /rule_del <ключ>\n"
            "• Память и статус: /memory, /reset_memory, /status, /bot_on, /bot_off\n"
            "• Ответ в WhatsApp по эскалации: /wa_reply <id или пусто> <текст>"
        )

    if cmd == "/status":
        enabled = get_bot_state("assistant_enabled", "1")
        wa_auto = get_bot_state("wa_auto_reply", "1")
        model = get_bot_state("preferred_model", GEMINI_TEXT_MODEL)
        rules_cnt = len(list_rules(limit=100))
        return (
            f"📊 Статус Николь:\n"
            f"• Ассистент активен: {'да' if enabled == '1' else 'нет'}\n"
            f"• Автоответ в WhatsApp: {'да' if wa_auto == '1' else 'нет'}\n"
            f"• Модель: {model}\n"
            f"• Активных правил: {rules_cnt}\n"
            f"• GreenAPI: {'настроен' if (GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE) else 'не задан'}"
        )

    if cmd == "/bot_on":
        set_bot_state("assistant_enabled", "1")
        return "✅ Ассистент Николь включён."

    if cmd == "/bot_off":
        set_bot_state("assistant_enabled", "0")
        return "⏸ Ассистент Николь поставлен на паузу (команды управления остаются доступными)."

    if cmd == "/model":
        if not arg1:
            return f"Текущая модель: {get_bot_state('preferred_model', GEMINI_TEXT_MODEL)}"
        set_bot_state("preferred_model", clean_env(arg1))
        return f"✅ Модель переключена на: {clean_env(arg1)}"

    if cmd == "/memory":
        mem = get_dialog_memory(channel, user_id)
        recent = get_recent_archive(channel, user_id, limit=5)
        summary = mem["summary"] or "Пока пусто."
        recent_txt = (
            "\n".join(f"[{r['direction']}] {(r['content'] or '')[:120]}" for r in recent)
            or "Нет сообщений."
        )
        return f"🧠 Выжимка памяти:\n{summary}\n\n🕒 Последние сообщения:\n{recent_txt}"

    if cmd == "/reset_memory":
        clear_dialog_memory(channel, user_id)
        return "🧹 Память текущего диалога очищена."

    if cmd == "/rule_add":
        if not arg1 or not rest:
            return "Использование: /rule_add <ключ_правила> <текст правила>"
        upsert_rule(arg1, rest, category="self_improvement")
        return f"📌 Правило [{arg1.lower()}] сохранено и будет учитываться в ответах."

    if cmd == "/rule_del":
        if not arg1:
            return "Использование: /rule_del <ключ_правила>"
        deleted = delete_rule(arg1)
        return "🗑 Правило удалено." if deleted else "Правило не найдено."

    if cmd == "/rules":
        rules = list_rules(limit=25)
        if not rules:
            return "Правил самоулучшения пока нет. Добавь через /rule_add <ключ> <правило>."
        lines = [f"• {r['rule_key']}: {r['rule_value']}" for r in rules]
        return "📜 Накопленные правила:\n" + "\n".join(lines)

    if cmd == "/contact_add":
        raw_payload = stripped[len(parts[0]) :].strip()
        if not raw_payload:
            return "Использование: /contact_add Имя | телефон | заметка"
        chunks = [c.strip() for c in raw_payload.split("|")]
        name = chunks[0]
        phone = chunks[1] if len(chunks) > 1 else ""
        notes = " | ".join(chunks[2:]) if len(chunks) > 2 else ""
        cid = add_or_update_contact(name=name, phone=phone, notes=notes)
        return f"👤 Контакт #{cid} сохранён: {name}" + (f" ({phone})" if phone else "")

    if cmd == "/contact_find":
        q = stripped[len(parts[0]) :].strip()
        found = search_contacts(q, limit=10)
        if not found:
            return "Контакты не найдены."
        lines = []
        for c in found:
            info = f"• {c['name']}"
            if c.get("phone"):
                info += f" — {c['phone']}"
            if c.get("notes"):
                info += f" ({c['notes']})"
            lines.append(info)
        return "📇 Найденные контакты:\n" + "\n".join(lines)

    if cmd == "/wa_reply":
        body_after_cmd = stripped[len(parts[0]) :].strip()
        if not body_after_cmd:
            return "Использование: /wa_reply [id_эскалации] <текст ответа>"
        first_tok, *rest_toks = body_after_cmd.split(maxsplit=1)
        if first_tok.isdigit() and rest_toks:
            esc_id = int(first_tok)
            reply_txt = rest_toks[0].strip()
            esc = close_escalation(esc_id, reply_txt)
            if not esc:
                return f"Эскалация #{esc_id} не найдена."
            ok = green_send_message(esc["wa_chat_id"], reply_txt)
            return (
                f"✅ Ответ отправлен в WhatsApp ({esc['wa_chat_id']})."
                if ok
                else "⚠️ Не удалось отправить в WhatsApp."
            )
        else:
            esc = get_latest_open_escalation()
            if not esc:
                return "Нет открытых эскалаций из WhatsApp."
            close_escalation(int(esc["id"]), body_after_cmd)
            ok = green_send_message(esc["wa_chat_id"], body_after_cmd)
            return (
                f"✅ Ответ отправлен по эскалации #{esc['id']} ({esc['wa_chat_id']})."
                if ok
                else "⚠️ Не удалось отправить в WhatsApp."
            )

    return None


def process_text_with_memory(
    channel: str, user_id: str, user_text: str, use_search: bool = False
) -> str:
    mem = get_dialog_memory(channel, user_id)
    sys_prompt = build_system_prompt()
    answer = call_gemini_text(
        user_text,
        system_instruction=sys_prompt,
        use_search=use_search,
        history_turns=mem.get("turns") or [],
    )
    update_dialog_memory(channel, user_id, user_text, answer)
    return answer


# ==============================================================================
# МАРШРУТЫ FLASK И ОБРАБОТЧИКИ ВЕБХУКОВ
# ==============================================================================


@app.get("/")
def healthcheck():
    return jsonify(
        {
            "status": "ok",
            "assistant": "Nicole",
            "model": get_bot_state("preferred_model", GEMINI_TEXT_MODEL),
            "tg_configured": bool(TELEGRAM_BOT_TOKEN),
            "wa_configured": bool(GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE),
        }
    )


@app.post("/telegram/webhook")
def telegram_webhook():
    try:
        update = request.get_json(silent=True) or {}
        update_id = update.get("update_id")
        if update_id is not None and is_duplicate_event(f"tg:{update_id}"):
            return jsonify({"ok": True})

        message = (
            update.get("message")
            or update.get("edited_message")
            or update.get("channel_post")
            or {}
        )
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not chat_id:
            return jsonify({"ok": True})

        str_chat_id = str(chat_id)
        text = (message.get("text") or message.get("caption") or "").strip()

        if text.startswith("/"):
            archive_message("telegram", str_chat_id, "in", text, msg_type="command")
            cmd_resp = run_with_tg_typing(
                chat_id,
                lambda: handle_assistant_commands("telegram", str_chat_id, text),
                action="typing",
            )
            if cmd_resp is not None:
                lower_t = text.lower()
                if lower_t.startswith("/img ") or lower_t.startswith("/draw "):
                    img_prompt = text.split(maxsplit=1)[1].strip()
                    img_bytes, img_note = run_with_tg_typing(
                        chat_id,
                        lambda: generate_gemini_image(img_prompt),
                        action="upload_photo",
                    )
                    if img_bytes:
                        tg_send_photo_bytes(
                            chat_id, img_bytes, caption=img_note or img_prompt[:200]
                        )
                    else:
                        tg_send_message(chat_id, img_note or "Не удалось создать картинку.")
                    return jsonify({"ok": True})

                if lower_t.startswith("/search "):
                    q = text.split(maxsplit=1)[1].strip()
                    ans = run_with_tg_typing(
                        chat_id,
                        lambda: process_text_with_memory("telegram", str_chat_id, q, use_search=True),
                        action="typing",
                    )
                    tg_send_message(chat_id, ans)
                    return jsonify({"ok": True})

                if lower_t.startswith("/doc "):
                    topic = text.split(maxsplit=1)[1].strip()
                    doc_body = run_with_tg_typing(
                        chat_id,
                        lambda: call_gemini_text(
                            f"Подготовь структурированный документ на тему: {topic}",
                            system_instruction=build_system_prompt(),
                        ),
                        action="upload_document",
                    )
                    doc_bytes = build_document_bytes(topic[:80], doc_body)
                    tg_send_document_bytes(
                        chat_id,
                        doc_bytes,
                        filename="nicole_document.txt",
                        caption=f"Документ: {topic[:120]}",
                        mime_type="text/plain; charset=utf-8",
                    )
                    return jsonify({"ok": True})

                if lower_t.startswith("/place ") or lower_t.startswith("/geo "):
                    place_q = text.split(maxsplit=1)[1].strip()
                    desc, coords = run_with_tg_typing(
                        chat_id,
                        lambda: search_places_with_gemini(place_q),
                        action="find_location",
                    )
                    tg_send_message(chat_id, desc)
                    if coords:
                        tg_send_location(chat_id, coords[0], coords[1], title=coords[2])
                    return jsonify({"ok": True})

                tg_send_message(chat_id, cmd_resp)
                return jsonify({"ok": True})

        if get_bot_state("assistant_enabled", "1") != "1":
            return jsonify({"ok": True})

        # 1. Голосовое сообщение или аудио
        voice = message.get("voice") or message.get("audio")
        if voice and voice.get("file_id"):
            archive_message("telegram", str_chat_id, "in", text or "[voice]", msg_type="voice")
            audio_bytes, file_path = run_with_tg_typing(
                chat_id,
                lambda: tg_download_file(voice["file_id"]),
                action="typing",
            )
            if audio_bytes:
                mime = (
                    "audio/ogg"
                    if file_path.endswith(".oga") or file_path.endswith(".ogg")
                    else "audio/mpeg"
                )
                if voice.get("mime_type"):
                    mime = voice["mime_type"]

                part = {
                    "inline_data": {
                        "mime_type": mime,
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                }
                prompt = (
                    "Распознай голосовое сообщение и ответь на него как ассистент Николь. "
                    + (f"Комментарий пользователя: {text}" if text else "")
                )
                reply = run_with_tg_typing(
                    chat_id,
                    lambda: call_gemini_text(
                        prompt,
                        system_instruction=build_system_prompt(),
                        history_turns=get_dialog_memory("telegram", str_chat_id).get("turns") or [],
                        inline_parts=[part],
                    ),
                    action="typing",
                )
                update_dialog_memory("telegram", str_chat_id, text or "[голосовое сообщение]", reply)
                tg_send_message(chat_id, reply)
            else:
                tg_send_message(chat_id, "Не удалось скачать голосовое сообщение.")
            return jsonify({"ok": True})

        # 2. Фотография
        photos = message.get("photo")
        if photos and isinstance(photos, list):
            best_photo = photos[-1]
            file_id = best_photo.get("file_id")
            archive_message("telegram", str_chat_id, "in", text or "[photo]", msg_type="photo")
            if file_id:
                img_bytes, _ = run_with_tg_typing(
                    chat_id,
                    lambda: tg_download_file(file_id),
                    action="typing",
                )
                if img_bytes:
                    part = {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(img_bytes).decode("ascii"),
                        }
                    }
                    prompt = text or "Подробно разбери и опиши это изображение, помоги с ним."
                    reply = run_with_tg_typing(
                        chat_id,
                        lambda: call_gemini_text(
                            prompt,
                            system_instruction=build_system_prompt(),
                            history_turns=get_dialog_memory("telegram", str_chat_id).get("turns") or [],
                            inline_parts=[part],
                        ),
                        action="typing",
                    )
                    update_dialog_memory("telegram", str_chat_id, f"[фото] {prompt}", reply)
                    tg_send_message(chat_id, reply)
                    return jsonify({"ok": True})

        # 3. Документ
        doc = message.get("document")
        if doc and doc.get("file_id"):
            doc_name = doc.get("file_name") or "file"
            mime_type = doc.get("mime_type") or "application/octet-stream"
            archive_message(
                "telegram",
                str_chat_id,
                "in",
                f"[doc: {doc_name}] {text}".strip(),
                msg_type="document",
            )
            doc_bytes, _ = run_with_tg_typing(
                chat_id,
                lambda: tg_download_file(doc["file_id"]),
                action="typing",
            )
            if doc_bytes:
                if mime_type.startswith(
                    ("text/", "application/json", "application/xml")
                ) or doc_name.endswith((".txt", ".md", ".py", ".json", ".csv", ".log", ".html")):
                    snippet = doc_bytes.decode("utf-8", errors="replace")[:15000]
                    prompt = (
                        f"Проанализируй документ '{doc_name}'. "
                        f"{text or 'Сделай краткое резюме и выдели главное.'}\n\nСодержимое:\n{snippet}"
                    )
                    reply = run_with_tg_typing(
                        chat_id,
                        lambda: process_text_with_memory("telegram", str_chat_id, prompt),
                        action="typing",
                    )
                else:
                    part = {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(doc_bytes).decode("ascii"),
                        }
                    }
                    prompt = text or f"Проанализируй файл '{doc_name}'."
                    reply = run_with_tg_typing(
                        chat_id,
                        lambda: call_gemini_text(
                            prompt,
                            system_instruction=build_system_prompt(),
                            inline_parts=[part],
                        ),
                        action="typing",
                    )
                tg_send_message(chat_id, reply)
            else:
                tg_send_message(chat_id, "Не удалось загрузить документ.")
            return jsonify({"ok": True})

        # 4. Геолокация
        loc = message.get("location")
        if loc and "latitude" in loc and "longitude" in loc:
            lat = loc["latitude"]
            lon = loc["longitude"]
            archive_message(
                "telegram", str_chat_id, "in", f"Location: {lat}, {lon}", msg_type="location"
            )
            reply = run_with_tg_typing(
                chat_id,
                lambda: process_text_with_memory(
                    "telegram",
                    str_chat_id,
                    f"Пользователь прислал геопозицию: широта {lat}, долгота {lon}. {text or 'Подскажи, что рядом или как можно использовать эти координаты.'}",
                    use_search=True,
                ),
                action="find_location",
            )
            tg_send_message(chat_id, reply)
            return jsonify({"ok": True})

        # 5. Обычный текст
        if text:
            archive_message("telegram", str_chat_id, "in", text, msg_type="text")
            need_search = any(
                k in text.lower()
                for k in [
                    "новости",
                    "курс",
                    "погода",
                    "найди в сети",
                    "загугли",
                    "актуальн",
                    "2026",
                ]
            )
            reply = run_with_tg_typing(
                chat_id,
                lambda: process_text_with_memory("telegram", str_chat_id, text, use_search=need_search),
                action="typing",
            )
            tg_send_message(chat_id, reply)

        return jsonify({"ok": True})
    except Exception as exc:
        print(f"[TG WEBHOOK EXC] err={exc}")
        return jsonify({"ok": True})


@app.post("/whatsapp/webhook")
def whatsapp_webhook():
    try:
        body = request.get_json(silent=True) or {}
        type_webhook = body.get("typeWebhook")
        id_message = body.get("idMessage") or ""
        if id_message and is_duplicate_event(f"wa:{id_message}"):
            return jsonify({"ok": True})

        if type_webhook not in ("incomingMessageReceived",):
            return jsonify({"ok": True})

        sender_data = body.get("senderData") or {}
        msg_data = body.get("messageData") or {}
        chat_id = clean_env(sender_data.get("chatId"))
        sender_name = sender_data.get("senderName") or sender_data.get("sender") or ""
        if not chat_id or ("@g.us" in chat_id and get_bot_state("wa_groups_enabled", "0") != "1"):
            return jsonify({"ok": True})

        if get_bot_state("assistant_enabled", "1") != "1":
            return jsonify({"ok": True})

        green_set_typing(chat_id, "typing")

        msg_type = msg_data.get("typeMessage") or "unknown"
        text_msg = ""
        if msg_type == "textMessage":
            text_msg = ((msg_data.get("textMessageData") or {}).get("textMessage") or "").strip()
        elif msg_type == "extendedTextMessage":
            text_msg = (
                (msg_data.get("extendedTextMessageData") or {}).get("text") or ""
            ).strip()
        elif msg_type == "locationMessage":
            loc_d = msg_data.get("locationMessageData") or {}
            lat = loc_d.get("latitude")
            lon = loc_d.get("longitude")
            name_loc = loc_d.get("nameLocation") or ""
            text_msg = f"[Локация {name_loc}: {lat}, {lon}]".strip()
        elif msg_type in ("imageMessage", "audioMessage", "voiceMessage", "documentMessage"):
            file_d = msg_data.get("fileMessageData") or {}
            caption = (file_d.get("caption") or "").strip()
            fname = file_d.get("fileName") or msg_type
            text_msg = f"[{msg_type}: {fname}] {caption}".strip()

        if not text_msg:
            return jsonify({"ok": True})

        archive_message(
            "whatsapp",
            chat_id,
            "in",
            text_msg,
            msg_type=msg_type,
            meta={"sender_name": sender_name},
        )

        lower_q = text_msg.lower()
        escalation_triggers = [
            "позвать",
            "владелец",
            "хозяин",
            "семен",
            "семён",
            "человек",
            "оператор",
            "срочно",
            "перезвони",
            "цена",
            "оплата",
            "договориться",
        ]
        should_escalate = (get_bot_state("wa_escalate_all", "0") == "1") or any(
            w in lower_q for w in escalation_triggers
        )

        if should_escalate:
            escalate_whatsapp_to_owner(
                wa_chat_id=chat_id,
                sender_name=sender_name,
                question_text=text_msg,
                reason="запрос требует участия владельца",
            )

        if get_bot_state("wa_auto_reply", "1") == "1":
            wa_sys = build_system_prompt(
                "Ты общаешься в WhatsApp от имени ассистента Николь. Отвечай вежливо, кратко и по делу."
            )
            mem = get_dialog_memory("whatsapp", chat_id)
            reply = call_gemini_text(
                text_msg,
                system_instruction=wa_sys,
                history_turns=mem.get("turns") or [],
            )
            update_dialog_memory("whatsapp", chat_id, text_msg, reply)
            green_send_message(chat_id, reply)

        return jsonify({"ok": True})
    except Exception as exc:
        print(f"[WA WEBHOOK EXC] err={exc}")
        return jsonify({"ok": True})


init_db()

if __name__ == "__main__":
    port = int(clean_env(os.getenv("PORT"), "5000") or "5000")
    app.run(host="0.0.0.0", port=port)
