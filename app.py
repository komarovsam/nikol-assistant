import atexit
import base64
import csv
import hashlib
import hmac
import html
import io
import ipaddress
import json
import os
import re
import socket
import sqlite3
import tempfile
import threading
import time
try:
    import fcntl
except ImportError:
    fcntl = None
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlparse

import requests
from requests.adapters import HTTPAdapter
from flask import Flask, jsonify, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_REQUEST_BYTES", str(20 * 1024 * 1024)))

# =============================================================================
# CONFIG. Старые переменные окружения сохранены для совместимости с Render.
# =============================================================================
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_ALLOWED_USER_ID = (os.getenv("TELEGRAM_ALLOWED_USER_ID") or "").strip()
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = (os.getenv("OPENAI_MODEL") or "gpt-4.1").strip()
OPENAI_LIGHT_MODEL = (os.getenv("OPENAI_LIGHT_MODEL") or "gpt-4o-mini").strip()
OPENAI_WA_MODEL = (os.getenv("OPENAI_WA_MODEL") or OPENAI_MODEL).strip()
OPENAI_SMART_ROUTING = (os.getenv("OPENAI_SMART_ROUTING") or "1").strip() == "1"
OPENAI_ENABLE_WEB_SEARCH = (os.getenv("OPENAI_ENABLE_WEB_SEARCH") or "1").strip() == "1"
OPENAI_WA_WEB_SEARCH = (os.getenv("OPENAI_WA_WEB_SEARCH") or "0").strip() == "1"
OPENAI_FALLBACK_MODELS = ("gpt-4.1", "gpt-4o", "gpt-4o-mini")
OPENAI_IMAGE_MODEL = (os.getenv("OPENAI_IMAGE_MODEL") or "gpt-image-1").strip()
OPENAI_TTS_MODEL = (os.getenv("OPENAI_TTS_MODEL") or "gpt-4o-mini-tts").strip()
OPENAI_TTS_VOICE = (os.getenv("OPENAI_TTS_VOICE") or "nova").strip()

GREEN_API_ID_INSTANCE = (os.getenv("GREEN_API_ID_INSTANCE") or "").strip()
GREEN_API_TOKEN_INSTANCE = (os.getenv("GREEN_API_TOKEN_INSTANCE") or "").strip()
GREEN_API_BASE_URL = (os.getenv("GREEN_API_BASE_URL") or "https://api.green-api.com").rstrip("/")

LOCAL_POLLING = (os.getenv("LOCAL_POLLING") or "0").strip() == "1"
REQUIRE_WEBHOOK_SECRET = (os.getenv("REQUIRE_WEBHOOK_SECRET") or "1").strip() == "1"
REQUIRE_ALLOWED_TG_USER_FOR_MINIAPP = (os.getenv("REQUIRE_ALLOWED_TG_USER_FOR_MINIAPP") or "1").strip() == "1"
AUTO_START_BG_LOOPS = (os.getenv("AUTO_START_BG_LOOPS") or "1").strip() == "1"
MINIAPP_AUTH_TTL_SECONDS = max(60, int(os.getenv("MINIAPP_AUTH_TTL_SECONDS", "86400")))
MAX_DOC_BYTES = max(1024, int(os.getenv("MAX_DOC_BYTES", str(512 * 1024))))
# Постоянное хранилище. На Render подключи Persistent Disk с Mount Path=/var/data.
# Если диск существует, база по умолчанию живёт на нём, а не в эфемерной папке деплоя.
NIKOL_DATA_DIR = (os.getenv("NIKOL_DATA_DIR") or ("/var/data" if os.path.isdir("/var/data") else os.getcwd())).strip()
os.makedirs(NIKOL_DATA_DIR, exist_ok=True)
DB_PATH = (os.getenv("DB_PATH") or os.path.join(NIKOL_DATA_DIR, "nikol_assistant.db")).strip()
DB_BACKUP_DIR = (
    os.getenv("DB_BACKUP_DIR")
    or os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "nikol_backups")
).strip()
LEGACY_DB_PATHS = tuple(dict.fromkeys([
    os.path.abspath("nikol_assistant.db"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "nikol_assistant.db"),
]))
DB_BACKUP_INTERVAL = max(60, int(os.getenv("DB_BACKUP_INTERVAL", "300")))
_last_db_backup = 0.0

WA_WEEKLY_SYNC_INTERVAL = max(3600, int(os.getenv("WA_WEEKLY_SYNC_INTERVAL", str(7 * 24 * 3600))))
WA_AUTO_SYNC_ON_START = (os.getenv("WA_AUTO_SYNC_ON_START") or "1").strip() == "1"
WA_AUTO_SYNC_MINUTES = max(60, int(os.getenv("WA_AUTO_SYNC_MINUTES", "10080")))
OUTBOX_RETRY_INTERVAL = max(15, int(os.getenv("OUTBOX_RETRY_INTERVAL", "60")))
_last_wa_weekly_sync = 0.0
_wa_sync_lock = threading.Lock()
_db_backup_lock = threading.Lock()
_db_init_lock = threading.Lock()
_db_restore_lock = threading.Lock()
_bg_loops_started = False
_bg_loops_lock = threading.Lock()

TELEGRAM_WEBHOOK_SECRET = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()
WHATSAPP_WEBHOOK_SECRET = (os.getenv("WHATSAPP_WEBHOOK_SECRET") or "").strip()
MAX_HISTORY = max(4, min(int(os.getenv("MAX_HISTORY", "20")), 50))
MAX_FILE_BYTES = min(
    int(app.config["MAX_CONTENT_LENGTH"]),
    max(1024 * 1024, int(os.getenv("MAX_FILE_BYTES", str(20 * 1024 * 1024)))),
)
OPENAI_TRANSCRIPTION_MODEL = (os.getenv("OPENAI_TRANSCRIPTION_MODEL") or "gpt-transcribe").strip()
OWNER_TZ_OFFSET_HOURS = int(os.getenv("OWNER_TZ_OFFSET_HOURS", "5"))
OWNER_TZ = timezone(timedelta(hours=OWNER_TZ_OFFSET_HOURS))

# Пауза автоответа в чате WhatsApp после ручного сообщения владельца (сек). 0 = выключено.
WA_OWNER_TAKEOVER_PAUSE_SECONDS = max(0, int(os.getenv("WA_OWNER_TAKEOVER_PAUSE_SECONDS", "1800")))
# Ожидание остальных фото из альбома WhatsApp (сек), чтобы собрать все лица в один запрос.
WA_ALBUM_COLLECT_SECONDS = max(0.0, float(os.getenv("WA_ALBUM_COLLECT_SECONDS", "2.8")))
# Срок хранения референсных фото в чате для редактирования/замены лиц (сек).
IMAGE_REF_TTL_SECONDS = max(60, int(os.getenv("IMAGE_REF_TTL_SECONDS", "1800")))
MAX_RECENT_IMAGES_PER_CHAT = max(1, min(int(os.getenv("MAX_RECENT_IMAGES_PER_CHAT", "6")), 10))
_wa_album_lock = threading.Lock()
_wa_album_seq = {}

# Жесткие таймауты (connect, read) и пул потоков
REQUEST_TIMEOUT = (8, 45)
WA_EXECUTOR = None
try:
    WA_EXECUTOR = ThreadPoolExecutor(max_workers=max(4, int(os.getenv("WA_EXECUTOR_WORKERS", "16"))))
except Exception:
    WA_EXECUTOR = None

session = requests.Session()
session.headers.update({"User-Agent": "Nikol-Assistant/3.10-v25"})
_http_adapter = HTTPAdapter(pool_connections=24, pool_maxsize=24)
session.mount("https://", _http_adapter)
session.mount("http://", _http_adapter)

# Дедупликация уведомлений владельцу (ключ -> timestamp)
_notify_dedup_lock = threading.Lock()
_notify_dedup_cache = {}
_notify_context_lock = threading.Lock()
_last_mentioned_contacts = []  # список (name, chat_id)

_ALLOWED_TABLES = {
    "settings",
    "knowledge",
    "contacts",
    "contact_styles",
    "messages",
    "finances",
    "processed_updates",
    "command_history",
    "wa_tasks",
    "wa_chat_aliases",
    "outbox_queue",
    "pending_wa_drafts",
    "ui_actions",
    "reminders",
    "schedule_entries",
    "pending_broadcasts",
    "leases",
    "wa_outbox_log",
    "recent_images",
}


def _detect_image_mime(raw_bytes):
    if not raw_bytes:
        return "image/jpeg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/jpeg"


def _escape_like(value):
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _request_with_retry(method, url, retries=2, timeout=REQUEST_TIMEOUT, **kwargs):
    """Короткие ретраи на 429/5xx и сетевые ошибки."""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(0.8 * (attempt + 1))
                continue
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    if last_exc:
        raise last_exc


# =============================================================================
# DATABASE & MIGRATIONS
# =============================================================================
def _norm_text_ru(value):
    return str(value or "").strip().lower().replace("ё", "е")


def _open_db_connection(path=None):
    target_path = path or DB_PATH
    parent = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(target_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.create_function("lower", 1, lambda s: s.lower().replace("ё", "е") if isinstance(s, str) else s)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db(_backup=True):
    with _db_restore_lock:
        conn = _open_db_connection(DB_PATH)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        if _backup and not _db_restore_lock.locked():
            maybe_backup_database()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def owner_now():
    return datetime.now(OWNER_TZ)


def acquire_lease(name, ttl_seconds=120):
    """Атомарный lease/lock в SQLite для защиты от дублей в multi-worker окружении."""
    now_ts = time.time()
    expires_at = now_ts + max(10, float(ttl_seconds))
    try:
        with db(_backup=False) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS leases (name TEXT PRIMARY KEY, expires_at REAL NOT NULL, updated_at TEXT NOT NULL)")
            conn.execute("DELETE FROM leases WHERE name=? AND expires_at <= ?", (name, now_ts))
            cur = conn.execute(
                """
                INSERT INTO leases(name, expires_at, updated_at) VALUES(?,?,?)
                ON CONFLICT(name) DO UPDATE SET expires_at=excluded.expires_at, updated_at=excluded.updated_at
                WHERE leases.expires_at <= ?
                """,
                (name, expires_at, now_iso(), now_ts),
            )
            return cur.rowcount == 1
    except Exception:
        return False


def release_lease(name):
    try:
        with db(_backup=False) as conn:
            conn.execute("DELETE FROM leases WHERE name=?", (name,))
    except Exception:
        pass


def next_quiet_end_timestamp(now_ts=None):
    """Возвращает timestamp ближайшего окончания тихих часов в таймзоне владельца."""
    now_dt = datetime.fromtimestamp(now_ts or time.time(), OWNER_TZ)
    q_start = int(get_setting("quiet_start_hour", "23") or "23") % 24
    q_end = int(get_setting("quiet_end_hour", "7") or "7") % 24
    if q_start == q_end:
        return (now_ts or time.time()) + 60
    h = now_dt.hour
    in_quiet = (h >= q_start or h < q_end) if q_start > q_end else (q_start <= h < q_end)
    if not in_quiet:
        return now_ts or time.time()
    target = now_dt.replace(hour=q_end, minute=0, second=0, microsecond=0)
    if target <= now_dt:
        target = target + timedelta(days=1)
    return target.timestamp()


def _write_sqlite_snapshot(source_path, dest_path):
    source = _open_db_connection(source_path)
    try:
        try:
            source.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
        target = sqlite3.connect(dest_path, timeout=30)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def migrate_legacy_database_if_needed():
    """Однократно переносит старую базу из рабочей папки в постоянное хранилище.

    Ничего не перезаписывает: если целевая БД уже существует, она считается основной.
    Перенос выполняется SQLite backup API, чтобы корректно учесть WAL.
    """
    target = os.path.abspath(DB_PATH)
    if os.path.exists(target) and os.path.getsize(target) > 0:
        return False
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    for legacy in LEGACY_DB_PATHS:
        source_path = os.path.abspath(legacy)
        if source_path == target or not os.path.isfile(source_path) or os.path.getsize(source_path) == 0:
            continue
        source = None
        destination = None
        temp_path = target + ".migration.tmp"
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            source = _open_db_connection(source_path)
            destination = sqlite3.connect(temp_path, timeout=30)
            source.backup(destination)
            destination.commit()
            destination.close()
            destination = None
            source.close()
            source = None
            check = sqlite3.connect(temp_path, timeout=10)
            try:
                result = check.execute("PRAGMA integrity_check").fetchone()
                tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not result or result[0] != "ok" or not {"settings", "knowledge", "contacts", "messages"}.issubset(tables):
                    raise RuntimeError("старая база не прошла проверку")
            finally:
                check.close()
            os.replace(temp_path, target)
            print(f"[Николь] Старая база перенесена в постоянное хранилище: {target}")
            return True
        except Exception as exc:
            print("[Николь] Не удалось перенести старую базу:", repr(exc))
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass
        finally:
            if destination is not None:
                destination.close()
            if source is not None:
                source.close()
    return False


def maybe_backup_database(force=False):
    """Создаёт согласованный SQLite-снимок + WAL checkpoint."""
    global _last_db_backup
    if not _db_backup_lock.acquire(blocking=False):
        return
    try:
        now = time.time()
        if not force and now - _last_db_backup < DB_BACKUP_INTERVAL:
            return
        if not os.path.exists(DB_PATH):
            return
        os.makedirs(DB_BACKUP_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        backup_path = os.path.join(DB_BACKUP_DIR, f"nikol_{stamp}.sqlite3")
        _write_sqlite_snapshot(DB_PATH, backup_path)
        copies = sorted(
            (os.path.join(DB_BACKUP_DIR, name) for name in os.listdir(DB_BACKUP_DIR) if name.endswith(".sqlite3")),
            key=os.path.getmtime,
            reverse=True,
        )
        for old in copies[30:]:
            try:
                os.remove(old)
            except OSError:
                pass
        _last_db_backup = time.time()
        print(f"[Николь] Резервная копия БД создана: {backup_path}")
    except Exception as exc:
        print("[Николь] Не удалось создать резервную копию БД:", repr(exc))
    finally:
        _db_backup_lock.release()


def _apply_schema_and_defaults(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS knowledge (
        id INTEGER PRIMARY KEY AUTOINCREMENT, fact TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS contacts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        phone TEXT DEFAULT '', chat_id TEXT DEFAULT '',
        tg_username TEXT DEFAULT '', tg_user_id TEXT DEFAULT '',
        role_note TEXT DEFAULT '', source TEXT DEFAULT 'manual',
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS contact_styles (
        contact_key TEXT PRIMARY KEY,
        tone TEXT DEFAULT '',
        salutation TEXT DEFAULT '',
        notes TEXT DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL,
        chat_id TEXT NOT NULL, sender_name TEXT DEFAULT '',
        direction TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
        wa_message_id TEXT DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_messages_chat
        ON messages(platform, chat_id, id);
    CREATE TABLE IF NOT EXISTS finances (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
        amount REAL NOT NULL, currency TEXT DEFAULT 'KZT',
        category TEXT DEFAULT 'общее', note TEXT DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS processed_updates (
        update_key TEXT PRIMARY KEY, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS command_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL DEFAULT 'telegram',
        chat_id TEXT NOT NULL, command_text TEXT NOT NULL, response_text TEXT DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_command_history_chat ON command_history(chat_id,id);
    CREATE TABLE IF NOT EXISTS wa_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        contact_name TEXT DEFAULT '',
        goal TEXT NOT NULL,
        rules TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        last_summary TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_wa_tasks_chat_status ON wa_tasks(chat_id,status);
    CREATE TABLE IF NOT EXISTS wa_chat_aliases (
        alias_id TEXT PRIMARY KEY,
        canonical_id TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS outbox_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel TEXT NOT NULL,
        target TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_at REAL NOT NULL DEFAULT 0,
        last_error TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        status TEXT DEFAULT 'pending'
    );
    CREATE INDEX IF NOT EXISTS idx_outbox_retry ON outbox_queue(status, next_retry_at, id);
    CREATE INDEX IF NOT EXISTS idx_processed_updates_created ON processed_updates(created_at);
    CREATE TABLE IF NOT EXISTS pending_wa_drafts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_chat_id TEXT NOT NULL,
        target_raw TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        contact_name TEXT DEFAULT '',
        draft_text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ui_actions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_chat_id TEXT NOT NULL,
        action_type TEXT NOT NULL DEFAULT 'dyn_btn',
        prompt_text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        text TEXT NOT NULL,
        due_at REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, due_at);
    CREATE TABLE IF NOT EXISTS schedule_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        student_name TEXT NOT NULL,
        group_name TEXT DEFAULT '',
        weekday INTEGER NOT NULL,
        time_slot TEXT NOT NULL,
        contact_chat_id TEXT DEFAULT '',
        fee_amount REAL DEFAULT 0,
        currency TEXT DEFAULT 'KZT',
        payment_status TEXT DEFAULT 'pending',
        payment_note TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pending_broadcasts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_chat_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        items_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS leases (
        name TEXT PRIMARY KEY,
        expires_at REAL NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS wa_outbox_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        seq INTEGER NOT NULL,
        chat_id TEXT NOT NULL,
        contact_name TEXT DEFAULT '',
        text TEXT NOT NULL,
        wa_message_id TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'sent',
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_wa_outbox_log_seq ON wa_outbox_log(id DESC);
    CREATE TABLE IF NOT EXISTS recent_images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        image_bytes BLOB NOT NULL,
        mime TEXT NOT NULL DEFAULT 'image/jpeg',
        caption TEXT DEFAULT '',
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_recent_images_chat ON recent_images(platform, chat_id, created_at);
    """)
    _ensure_column(conn, "contacts", "timezone", "TEXT DEFAULT 'UTC+5'")
    _ensure_column(conn, "contacts", "format_pref", "TEXT DEFAULT ''")
    _ensure_column(conn, "contacts", "agreements", "TEXT DEFAULT ''")
    _ensure_column(conn, "outbox_queue", "status", "TEXT DEFAULT 'pending'")
    _ensure_column(conn, "messages", "wa_message_id", "TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_wa_msgid ON messages(platform, chat_id, wa_message_id)")

    defaults = {
        "user_name": "Семён Викторович",
        "assistant_name": "Николь",
        "wa_global_enabled": "1",
        "wa_style": "вежливый, деловой, живой",
        "tg_style": "живой, естественный, без канцелярита",
        "wa_delegated_chats": "[]",
        "wa_allow_all_chats": "0",
        "legacy_wa_autoreply": "1",
        "wa_facts_only_reports": "1",
        "wa_mirror_delegated_to_tg": "0",
        "wa_summary_to_tg": "0",
        "wa_auto_send_from_tg": "1",
        "wa_first_reply_greeting": "",
        "wa_last_weekly_sync": "",
        "tg_voice_no_text_dup": "1",
        "quiet_hours_enabled": "1",
        "quiet_start_hour": "23",
        "quiet_end_hour": "7",
        "briefing_morning_done": "",
        "briefing_evening_done": "",
    }
    for key, value in defaults.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, value))

    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    conn.execute("DELETE FROM processed_updates WHERE created_at < ?", (cutoff,))


def restore_database_from_bytes(raw_bytes):
    """Безопасно проверяет SQLite-файл и атомарно восстанавливает базу (с сохранением копии до ресторa)."""
    if not raw_bytes or len(raw_bytes) > 100 * 1024 * 1024:
        return False, "Файл пустой или превышает лимит 100 МБ."
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="nikol_restore_", suffix=".sqlite3", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
        check = sqlite3.connect(temp_path, timeout=20)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()
            fk_issues = check.execute("PRAGMA foreign_key_check").fetchall()
            tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"settings", "knowledge", "contacts", "messages", "wa_tasks", "outbox_queue", "reminders"}
            if not integrity or integrity[0] != "ok" or fk_issues or not required.issubset(tables):
                return False, "Файл не прошёл проверку целостности или это не резервная копия Николь."
        finally:
            check.close()

        with _db_restore_lock, _db_backup_lock, _db_init_lock:
            if os.path.exists(DB_PATH):
                os.makedirs(DB_BACKUP_DIR, exist_ok=True)
                pre_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
                pre_path = os.path.join(DB_BACKUP_DIR, f"pre_restore_{pre_stamp}.sqlite3")
                try:
                    _write_sqlite_snapshot(DB_PATH, pre_path)
                except Exception:
                    pass
            for suffix in ("-wal", "-shm"):
                sidecar = DB_PATH + suffix
                if os.path.exists(sidecar):
                    try:
                        os.remove(sidecar)
                    except OSError:
                        pass
            os.replace(temp_path, DB_PATH)
            conn = _open_db_connection(DB_PATH)
            try:
                _apply_schema_and_defaults(conn)
                conn.commit()
            finally:
                conn.close()
        maybe_backup_database(force=True)
        return True, "Восстановление завершено. Данные из резервной копии загружены."
    except Exception as exc:
        print("[Database restore]", repr(exc))
        return False, "Не удалось восстановить базу. Исходный файл не удалён."
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def restore_latest_backup_if_needed():
    """Восстанавливает БД из последнего валидного снимка только при отсутствии/повреждении основного файла."""
    needs_restore = False
    if not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0:
        needs_restore = True
    else:
        try:
            check = sqlite3.connect(DB_PATH, timeout=10)
            try:
                integrity = check.execute("PRAGMA integrity_check").fetchone()
                tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not integrity or integrity[0] != "ok" or not {"settings", "contacts", "messages", "outbox_queue", "reminders"}.issubset(tables):
                    needs_restore = True
            finally:
                check.close()
        except Exception:
            needs_restore = True
    if not needs_restore or not os.path.isdir(DB_BACKUP_DIR):
        return False
    copies = sorted(
        (
            os.path.join(DB_BACKUP_DIR, name)
            for name in os.listdir(DB_BACKUP_DIR)
            if name.endswith(".sqlite3") and not name.startswith("pre_restore_")
        ),
        key=os.path.getmtime,
        reverse=True,
    )
    for backup_path in copies:
        try:
            with open(backup_path, "rb") as f:
                raw_bak = f.read()
            ok, info = restore_database_from_bytes(raw_bak)
            if ok:
                print(f"[Николь] БД автоматически восстановлена из {backup_path}: {info}")
                return True
        except Exception as exc:
            print(f"[Николь] Ошибка автовосстановления из {backup_path}:", repr(exc))
    return False


def _ensure_column(conn, table, col, col_def):
    if table not in _ALLOWED_TABLES:
        raise ValueError(f"Table not allowed: {table}")
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", col):
        raise ValueError(f"Invalid column name: {col}")
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


def init_db():
    with _db_init_lock:
        with db(_backup=False) as conn:
            _apply_schema_and_defaults(conn)


def get_setting(key, default=""):
    with db(_backup=False) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with db(_backup=False) as conn:
        conn.execute(
            """
            INSERT INTO settings(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, str(value)),
        )


def mark_update_once(key):
    if not key:
        return True
    try:
        with db(_backup=False) as conn:
            conn.execute("INSERT INTO processed_updates(update_key,created_at) VALUES(?,?)", (key, now_iso()))
        return True
    except sqlite3.IntegrityError:
        return False


def unmark_update(key):
    if not key:
        return
    try:
        with db(_backup=False) as conn:
            conn.execute("DELETE FROM processed_updates WHERE update_key=?", (key,))
    except Exception:
        pass


# =============================================================================
# MEMORY / HISTORY / SEARCH
# =============================================================================
def log_message(platform, chat_id, sender_name, direction, text, wa_message_id=""):
    with db() as conn:
        conn.execute(
            """
            INSERT INTO messages(platform,chat_id,sender_name,direction,text,created_at,wa_message_id)
            VALUES(?,?,?,?,?,?,?)
            """,
            (platform, str(chat_id), sender_name or "", direction, (text or "")[:12000], now_iso(), str(wa_message_id or "")[:128]),
        )


def log_owner_command(chat_id, command_text):
    command_text = (command_text or "").strip()
    if not command_text:
        return
    with db(_backup=False) as conn:
        conn.execute(
            "INSERT INTO command_history(platform,chat_id,command_text,created_at) VALUES('telegram',?,?,?)",
            (str(chat_id), command_text[:12000], now_iso()),
        )


def search_messages(query, platform="", limit=15):
    q = (query or "").strip()
    if not q:
        return []
    pattern = f"%{_escape_like(q.lower())}%"
    with db(_backup=False) as conn:
        if platform:
            rows = conn.execute(
                """
                SELECT platform, chat_id, sender_name, direction, text, created_at
                FROM messages WHERE platform=? AND lower(text) LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT ?
                """,
                (platform, pattern, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT platform, chat_id, sender_name, direction, text, created_at
                FROM messages WHERE lower(text) LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT ?
                """,
                (pattern, int(limit)),
            ).fetchall()
    return [dict(r) for r in reversed(rows)]


def add_knowledge(fact):
    fact = (fact or "").strip()
    if not fact:
        return False
    with db() as conn:
        exists = conn.execute("SELECT 1 FROM knowledge WHERE lower(fact)=lower(?)", (fact,)).fetchone()
        if not exists:
            conn.execute("INSERT INTO knowledge(fact,created_at) VALUES(?,?)", (fact, now_iso()))
            return True
    return False


def get_all_knowledge(limit=150):
    with db(_backup=False) as conn:
        return conn.execute("SELECT id,fact,created_at FROM knowledge ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def auto_remember_from_text(text, platform="telegram", chat_id="", sender_name=""):
    raw = (text or "").strip()
    if len(raw) < 4 or raw.startswith("/"):
        return 0
    low = raw.lower()
    if low.startswith(("обучаю", "правило", "запомни", "сохрани контакт", "запиши контакт", "добавь контакт")):
        return 0
    if raw.endswith("?") and len(raw) < 80:
        return 0
    markers = (
        "предпочитаю", "не люблю", "всегда", "никогда", "мой стиль", "моя манера",
        "жена", "муж", "мама", "папа", "сын", "дочь", "работаю", "живу",
        "график", "по пятницам", "по понедельникам", "оплата", "стоимость",
        "важно:", "учти что", "имейте в виду", "имей в виду", "напоминаю что",
        "каспи", "kaspi", "иин", "карт", "реквизит", "счет", "счёт", "iban",
        "адрес", "обращай", "называй", "веди диалог", "отвечай", "общайся",
        "передавай", "пиши ", "стиль", "тон ", "манер", "без дефис", "без тире",
        "не здоровай", "приветств", "от имени", "от лица",
    )
    has_digits_code = bool(re.search(r"\d{8,20}", re.sub(r"[\s\-()]", "", raw)))
    esc_label = ""
    esc_text = ""
    if platform == "telegram":
        try:
            esc_ts = float(get_setting("last_wa_escalation_ts", "0") or "0")
            if esc_ts and (time.time() - esc_ts) <= 7200:
                esc_label = (get_setting("last_wa_escalation_label", "") or "").strip()
                esc_text = (get_setting("last_wa_escalation_text", "") or "").strip()
        except Exception:
            pass
    is_esc_reply = bool(esc_label and (has_digits_code or len(raw) >= 4))
    if not any(m in low for m in markers) and not has_digits_code:
        if not (is_esc_reply and not raw.endswith("?")):
            return 0
    if is_esc_reply and has_digits_code:
        fact = f"[telegram] Данные владельца (ответ на вопрос от {esc_label}: «{esc_text[:120]}»): {raw[:400]}".strip()
    elif has_digits_code:
        fact = f"[{platform}] Данные/реквизиты от {sender_name or chat_id}: {raw[:400]}".strip()
    else:
        fact = f"[{platform}] {sender_name or chat_id}: {raw[:400]}".strip()
    return 1 if add_knowledge(fact) else 0


def knowledge_context_smart(query="", limit=80):
    rows = get_all_knowledge(250)
    if not rows:
        return "Пока нет."
    q_tokens = [t.lower() for t in re.findall(r"[а-яёa-z0-9]{3,}", query or "")]
    priority_markers = (
        "стиль", "тон ", "обращай", "называй", "правило", "всегда", "никогда",
        "веди диалог", "отвечай", "без дефис", "без тире", "не здоровай",
        "kaspi", "каспи", "иин", "реквизит", "данны", "карт", "счет", "счёт",
        "жена", "муж", "мама", "папа", "сын", "дочь", "от имени", "от лица",
    )
    if not q_tokens:
        return "\n".join(f"- {r['fact']}" for r in rows[:limit])
    scored = []
    for idx, r in enumerate(rows):
        fl = (r["fact"] or "").lower()
        token_score = sum(2 for t in q_tokens if t in fl)
        prio_score = 1 if any(m in fl for m in priority_markers) else 0
        scored.append((token_score + prio_score, -idx, r["fact"]))
    scored.sort(reverse=True)
    top = [f"- {fact}" for _, _, fact in scored[:limit]]
    return "\n".join(top) if top else "Пока нет."


def knowledge_context(limit=60):
    return "\n".join(f"- {r['fact']}" for r in get_all_knowledge(limit)) or "Пока нет."


def remove_knowledge_by_query(query):
    q = (query or "").strip()
    if not q:
        return 0
    with db() as conn:
        if q.isdigit():
            cur = conn.execute("DELETE FROM knowledge WHERE id=?", (int(q),))
        else:
            cur = conn.execute(
                "DELETE FROM knowledge WHERE lower(fact) LIKE ? ESCAPE '\\'",
                (f"%{_escape_like(q.lower())}%",),
            )
        return cur.rowcount


def set_contact_style(contact_key, tone="", salutation="", notes=""):
    key = (contact_key or "").strip().lower()
    if not key:
        return
    with db() as conn:
        existing = conn.execute("SELECT * FROM contact_styles WHERE contact_key=?", (key,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE contact_styles SET tone=?, salutation=?, notes=?, updated_at=?
                WHERE contact_key=?
                """,
                (
                    tone or existing["tone"],
                    salutation or existing["salutation"],
                    notes or existing["notes"],
                    now_iso(),
                    key,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO contact_styles(contact_key,tone,salutation,notes,updated_at)
                VALUES(?,?,?,?,?)
                """,
                (key, tone or "", salutation or "", notes or "", now_iso()),
            )


def get_contact_style(chat_id, contact_name=""):
    keys = []
    cid = canonical_wa_chat_id(chat_id)
    if cid:
        keys.append(cid.lower())
        if cid.endswith("@c.us"):
            keys.append(cid.split("@")[0].lower())
    if contact_name:
        keys.append(_norm_text_ru(contact_name))
        keys.append(contact_name.strip().lower())
    row = find_contact(chat_id)
    name_candidates = []
    if contact_name:
        name_candidates.append(_norm_text_ru(contact_name))
    if row:
        if row["phone"]:
            keys.append(row["phone"].lower())
        if row["name"]:
            keys.append(row["name"].strip().lower())
            keys.append(_norm_text_ru(row["name"]))
            name_candidates.append(_norm_text_ru(row["name"]))
        if row["role_note"]:
            keys.append(row["role_note"].strip().lower())
            keys.append(_norm_text_ru(row["role_note"]))
    # Подтягиваем роли из knowledge (например, "жена — Карина / Душа Моя")
    known_roles = ("жена", "муж", "мама", "папа", "сын", "дочь", "брат", "сестра", "друг", "подруга")
    clean_cands = [c for c in dict.fromkeys(name_candidates) if len(c) >= 3]
    phone_cand = cid.split("@")[0] if cid and cid.endswith("@c.us") else ""
    if clean_cands or phone_cand:
        for kr in get_all_knowledge(150):
            fn = _norm_text_ru(kr["fact"] or "")
            if any(c in fn for c in clean_cands) or (phone_cand and phone_cand in re.sub(r"\D", "", fn)):
                for role in known_roles:
                    if role in fn and role not in keys:
                        keys.append(role)
    # Также проверяем все ключи в contact_styles с учётом алиасов
    dedup_keys = [k for k in dict.fromkeys(keys) if k]
    with db(_backup=False) as conn:
        for k in dedup_keys:
            r = conn.execute("SELECT * FROM contact_styles WHERE contact_key=?", (k,)).fetchone()
            if r:
                return dict(r)
    return None


# =============================================================================
# CONTACTS / ALIASES / DELEGATION
# =============================================================================
def normalize_phone(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits.startswith("7"):
        digits = "7" + digits
    return digits


def is_all_chats_target(target):
    t = (target or "").strip().lower()
    return t in {"all", "*", "всем", "все", "всех", "всем подряд", "любым", "любые", "everyone", "никому"}


def canonical_wa_chat_id(raw_chat_id):
    s = (raw_chat_id or "").strip()
    if not s or is_all_chats_target(s):
        return ""
    if "@lid" in s.lower():
        return s.lower()
    if s.endswith("@g.us"):
        return s
    digits = "".join(ch for ch in s.split("@")[0] if ch.isdigit())
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if digits:
        return f"{digits}@c.us"
    return s.lower()


def normalize_wa_chat_id(value):
    value = (value or "").strip()
    if not value or is_all_chats_target(value):
        return ""
    if value.endswith("@g.us"):
        return value
    if "@lid" in value.lower():
        return value.lower()
    if value.endswith("@c.us"):
        value = value[:-5]
    phone = normalize_phone(value)
    return f"{phone}@c.us" if phone else ""


def link_wa_chat_alias(alias_id, canonical_id):
    a = (alias_id or "").strip().lower()
    c = canonical_wa_chat_id(canonical_id)
    if not a or not c or a == c:
        return
    try:
        with db(_backup=False) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO wa_chat_aliases(alias_id, canonical_id) VALUES (?, ?)",
                (a, c),
            )
    except Exception as exc:
        print(f"[WA alias] {exc}")


def resolve_wa_chat_aliases(chat_id):
    raw = (chat_id or "").strip()
    canon = canonical_wa_chat_id(raw)
    candidates = {x for x in (raw, canon) if x}
    if not canon:
        return list(candidates)
    try:
        with db(_backup=False) as conn:
            rows = conn.execute(
                "SELECT alias_id, canonical_id FROM wa_chat_aliases WHERE canonical_id = ? OR alias_id = ?",
                (canon, raw.lower()),
            ).fetchall()
            for r in rows:
                candidates.add(r["alias_id"])
                candidates.add(r["canonical_id"])
    except Exception:
        pass
    return [x for x in candidates if x]


def remember_mentioned_contacts(pairs):
    clean = []
    for name, cid in pairs or []:
        c = normalize_wa_chat_id(cid) or canonical_wa_chat_id(cid)
        if c:
            clean.append((name or c, c))
    if not clean:
        return
    with _notify_context_lock:
        global _last_mentioned_contacts
        _last_mentioned_contacts = clean[:10]


def get_last_mentioned_contacts():
    with _notify_context_lock:
        return list(_last_mentioned_contacts)


def is_wa_global_enabled():
    return get_setting("wa_global_enabled", "1") == "1"


def is_wa_chat_delegated(chat_id):
    if not is_wa_global_enabled():
        return False
    if get_setting("wa_allow_all_chats", "0") == "1":
        cid = normalize_wa_chat_id(chat_id)
        return bool(cid and not cid.endswith("@g.us"))
    cid = normalize_wa_chat_id(chat_id)
    if not cid:
        return False
    delegated = set(get_wa_delegated_chats())
    if cid in delegated:
        return True
    if cid.endswith("@c.us"):
        phone = cid.split("@")[0]
        return any(x.endswith("@c.us") and x.split("@")[0] == phone for x in delegated if phone)
    return False


def get_wa_delegated_chats():
    try:
        data = json.loads(get_setting("wa_delegated_chats", "[]"))
        return sorted({normalize_wa_chat_id(x) for x in data if normalize_wa_chat_id(x)})
    except Exception:
        return []


def set_wa_chat_delegated(chat_id, enabled=True):
    cid = normalize_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us"):
        return False
    chats = set(get_wa_delegated_chats())
    chats.add(cid) if enabled else chats.discard(cid)
    set_setting("wa_delegated_chats", json.dumps(sorted(chats)))
    return True




# =============================================================================
# RECENT IMAGES BUFFER (ALBUMS / FACE-PRESERVING EDITS)
# =============================================================================
def _normalize_media_chat_id(platform, chat_id):
    return normalize_wa_chat_id(chat_id) if platform == "whatsapp" else str(chat_id or "").strip()


def save_recent_image(platform, chat_id, raw_bytes, caption="", mime=""):
    if not raw_bytes or len(raw_bytes) > MAX_FILE_BYTES:
        return False
    cid = _normalize_media_chat_id(platform, chat_id)
    if not cid:
        return False
    img_mime = mime or _detect_image_mime(raw_bytes)
    now_ts = time.time()
    cutoff = now_ts - IMAGE_REF_TTL_SECONDS
    try:
        with db(_backup=False) as conn:
            conn.execute("DELETE FROM recent_images WHERE created_at < ?", (cutoff,))
            conn.execute(
                "INSERT INTO recent_images(platform, chat_id, image_bytes, mime, caption, created_at) VALUES(?,?,?,?,?,?)",
                (str(platform), cid, sqlite3.Binary(raw_bytes), img_mime, (caption or "")[:1000], now_ts),
            )
            rows = conn.execute(
                "SELECT id FROM recent_images WHERE platform=? AND chat_id=? ORDER BY created_at DESC, id DESC",
                (str(platform), cid),
            ).fetchall()
            if len(rows) > MAX_RECENT_IMAGES_PER_CHAT:
                old_ids = [(r["id"],) for r in rows[MAX_RECENT_IMAGES_PER_CHAT:]]
                conn.executemany("DELETE FROM recent_images WHERE id=?", old_ids)
        return True
    except Exception as exc:
        print("[Recent image save]", repr(exc))
        return False


def get_recent_images(platform, chat_id, limit=4, max_age_seconds=None):
    cid = _normalize_media_chat_id(platform, chat_id)
    if not cid:
        return []
    ttl = IMAGE_REF_TTL_SECONDS if max_age_seconds is None else max(30, int(max_age_seconds))
    cutoff = time.time() - ttl
    try:
        with db(_backup=False) as conn:
            if platform == "whatsapp":
                aliases = resolve_wa_chat_aliases(cid) or [cid]
                ph = ",".join("?" for _ in aliases)
                rows = conn.execute(
                    f"""
                    SELECT id, image_bytes, mime, caption, created_at
                    FROM recent_images
                    WHERE platform='whatsapp' AND chat_id IN ({ph}) AND created_at >= ?
                    ORDER BY created_at DESC, id DESC LIMIT ?
                    """,
                    (*aliases, cutoff, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, image_bytes, mime, caption, created_at
                    FROM recent_images
                    WHERE platform=? AND chat_id=? AND created_at >= ?
                    ORDER BY created_at DESC, id DESC LIMIT ?
                    """,
                    (str(platform), cid, cutoff, int(limit)),
                ).fetchall()
        out = []
        for r in reversed(rows):
            raw = bytes(r["image_bytes"]) if r["image_bytes"] is not None else b""
            if raw:
                out.append({
                    "id": r["id"],
                    "bytes": raw,
                    "mime": r["mime"] or _detect_image_mime(raw),
                    "caption": r["caption"] or "",
                    "created_at": r["created_at"],
                })
        return out
    except Exception as exc:
        print("[Recent image read]", repr(exc))
        return []


def _wait_for_wa_album_collect(chat_id, wait_seconds=None):
    """Короткий буфер для альбомов WhatsApp: если подряд пришло несколько фото, отвечает только последнее."""
    delay = WA_ALBUM_COLLECT_SECONDS if wait_seconds is None else float(wait_seconds)
    if delay <= 0:
        return True
    cid = normalize_wa_chat_id(chat_id) or str(chat_id or "")
    with _wa_album_lock:
        seq = _wa_album_seq.get(cid, 0) + 1
        _wa_album_seq[cid] = seq
    time.sleep(delay)
    with _wa_album_lock:
        return _wa_album_seq.get(cid, 0) == seq


_IMAGE_EDIT_INTENT_RE = re.compile(
    r"(?:из\s+(?:этих|двух|обеих|обоих|наших|моих|тех|присланных)\s+фото|"
    r"из\s+фото\s+одн|объедини|совмести|соедини|вместе\s+на\s+одн|"
    r"сделай\s+из\s+них|поменяй\s+лиц|замени\s+лиц|оставь\s+лиц|"
    r"наши\s+лиц|с\s+нашими\s+лиц|реальн\w*\s+лиц|моё\s+лицо|мое\s+лицо|"
    r"его\s+лицо|её\s+лицо|ее\s+лицо|переодень|помести\s+(?:нас|их|его|её|ее)|"
    r"на\s+этом\s+фото|на\s+этих\s+фото|как\s+будто\s+мы|рядом\s+с|в\s+пижам)",
    re.I,
)


def is_image_edit_request(text):
    return bool(_IMAGE_EDIT_INTENT_RE.search((text or "").strip()))


# =============================================================================
# ECONOMY: SMART WEB SEARCH & MODEL ROUTING
# =============================================================================
_WEB_SEARCH_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
_WEB_SEARCH_TRIGGER_RE = re.compile(
    r"(?:\b(?:найди|погугли|поищи|загугли|в\s+интернете|в\s+сети|ссылк\w*|сайт\w*|источник\w*|"
    r"погод\w*|курс\w*|доллар\w*|евро|тенге|рубл\w*|крипт\w*|биткоин\w*|акци\w*|"
    r"новост\w*|последн\w*\s+событ|свеж\w*\s+новост|сегодняшн\w*|"
    r"актуальн\w*|сколько\s+стоит|цен[аыуе]\b|прайс\w*|тариф\w*|"
    r"билет\w*|рейс\w*|авиа\w*|поезд\w*|расписан\w*\s+(?:поезд|автобус|рейс|кино|матч)|"
    r"часы\s+работы|график\s+работы|где\s+купить|отзыв\w*|рейтинг\w*|"
    r"матч\w*|чемпионат\w*|счёт\s+матча|счет\s+матча|вышел\s+ли|когда\s+выйдет|"
    r"202[5-9]|203\d)\b)",
    re.I,
)


def needs_web_search(text, platform="telegram"):
    """Включает платный web_search_preview только когда действительно нужен интернет."""
    if not OPENAI_ENABLE_WEB_SEARCH:
        return False
    raw = (text or "").strip()
    if not raw:
        return False
    if platform == "whatsapp" and not OPENAI_WA_WEB_SEARCH:
        # В WhatsApp веб-поиск только по явной просьбе найти в интернете/погуглить или при ссылке.
        return bool(_WEB_SEARCH_URL_RE.search(raw) or re.search(r"\b(?:найди|погугли|поищи|загугли|в\s+интернете)\b", raw, re.I))
    return bool(_WEB_SEARCH_URL_RE.search(raw) or _WEB_SEARCH_TRIGGER_RE.search(raw))


_HEAVY_TASK_RE = re.compile(
    r"(?:\b(?:код\w*|python|flask|sqlite|sql|json|html|css|script|скрипт\w*|ошибк\w*|баг\w*|"
    r"проанализир\w*|анализ\w*|отчёт\w*|отчет\w*|сводк\w*|доклад\w*|сравн\w*|"
    r"расчёт\w*|расчет\w*|посчитай|вычисли|бюджет\w*|договор\w*|контракт\w*|юридич\w*|"
    r"резюме|стратег\w*|таблиц\w*|презентац\w*|документ\w*|файл\w*|стать\w*|перевед\w*|"
    r"поручен\w*|рассыл\w*|расписан\w*|клавиатур\w*|кнопк\w*|стиль\w*|правил\w*|"
    r"запомни|забудь|удали\w*|отмен\w*|напомн\w*|оплат\w*|контакт\w*|"
    r"напиши\s+|спроси\s+|передай\s+|уточни\s+|отправь\s+|скинь\s+|черкни\s+|"
    r"сделай\s+фото|нарисуй|сгенерируй|объедини|поменяй\s+лиц|замени\s+лиц)\b)",
    re.I,
)


def needs_heavy_model(platform, text, image_b64="", has_web=False, extra_context=""):
    """Выбирает тяжёлую модель (gpt-4.1) только для сложных запросов, иначе — лёгкую (gpt-4o-mini)."""
    if not OPENAI_SMART_ROUTING:
        return True
    if has_web or image_b64:
        return True
    raw = (text or "").strip()
    if len(raw) >= 320 or raw.count("\n") >= 5:
        return True
    if raw.startswith(("Файл ", "Документ ")):
        return True
    if _HEAVY_TASK_RE.search(raw) or is_image_edit_request(raw):
        return True
    if platform == "whatsapp" and extra_context and "Активное поручение #" in extra_context:
        return True
    return False


# =============================================================================
# OWNER MANUAL ACTIVITY / TAKEOVER IN WHATSAPP
# =============================================================================
def mark_owner_active_in_wa_chat(chat_id, pause_seconds=None):
    """Ставит паузу на автоответ Николь в этом чате, пока владелец пишет сам."""
    ttl = WA_OWNER_TAKEOVER_PAUSE_SECONDS if pause_seconds is None else max(0, int(pause_seconds))
    if ttl <= 0:
        return False
    cid = normalize_wa_chat_id(chat_id) or canonical_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us"):
        return False
    set_setting(f"wa_owner_active_until:{cid}", str(time.time() + ttl))
    return True


def clear_owner_active_in_wa_chat(chat_id):
    cid = normalize_wa_chat_id(chat_id) or canonical_wa_chat_id(chat_id)
    if not cid:
        return
    for alias in set([cid] + resolve_wa_chat_aliases(cid)):
        set_setting(f"wa_owner_active_until:{alias}", "0")


def is_owner_active_in_wa_chat(chat_id):
    """Проверяет, пишет ли сейчас владелец в этом чате (пауза автоответа)."""
    if WA_OWNER_TAKEOVER_PAUSE_SECONDS <= 0:
        return False, 0
    cid = normalize_wa_chat_id(chat_id) or canonical_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us"):
        return False, 0
    now_ts = time.time()
    max_until = 0.0
    for alias in set([cid] + resolve_wa_chat_aliases(cid)):
        try:
            until = float(get_setting(f"wa_owner_active_until:{alias}", "0") or "0")
            if until > max_until:
                max_until = until
        except Exception:
            pass
    if max_until > now_ts:
        return True, int(max_until - now_ts)
    return False, 0


def _is_bot_wa_message_id(msg_id):
    mid = str(msg_id or "").strip()
    if not mid:
        return False
    try:
        with db(_backup=False) as conn:
            r1 = conn.execute("SELECT 1 FROM wa_outbox_log WHERE wa_message_id=? LIMIT 1", (mid,)).fetchone()
            if r1:
                return True
            r2 = conn.execute(
                "SELECT 1 FROM messages WHERE platform='whatsapp' AND direction='out' AND sender_name='Николь' AND wa_message_id=? LIMIT 1",
                (mid,),
            ).fetchone()
            return r2 is not None
    except Exception:
        return False


def _execute_wa_media_item(wa_chat_id, kind, payload):
    if kind in ("GEN_IMAGE", "GEN_IMAGE_EDIT"):
        refs = get_recent_images("whatsapp", wa_chat_id, limit=4)
        use_edit = (kind == "GEN_IMAGE_EDIT") or (bool(refs) and is_image_edit_request(payload))
        if use_edit:
            if not refs:
                return False, "нет прикреплённых референсных фото для замены/объединения лиц"
            img, err = openai_edit_image(payload, refs)
        else:
            img, err = openai_generate_image(payload)
        if not img:
            return False, f"не удалось {'отредактировать' if use_edit else 'сгенерировать'} фото: {err}"
        ok, res = wa_send_file(wa_chat_id, img, "photo.png", caption="")
        if ok:
            log_message("whatsapp", wa_chat_id, "Николь", "out", f"[фото{' с заменой/сохранением лиц' if use_edit else ''}] {payload[:300]}")
            return True, "ok"
        return False, f"не удалось отправить фото: {res}"
    if kind == "GEN_DOC" and "::" in (payload or ""):
        filename, body = [x.strip() for x in payload.split("::", 1)]
        safe = os.path.basename(filename) or "document.txt"
        body_bytes = body.encode("utf-8")
        if len(body_bytes) > MAX_DOC_BYTES:
            return False, f"файл {safe} превышает лимит {MAX_DOC_BYTES} байт"
        if not re.search(r"\.(csv|txt|md|json|html)$", safe, re.I):
            return False, f"неподдерживаемый формат файла: {safe}"
        ok, res = wa_send_file(wa_chat_id, body_bytes, safe, caption="Готово.")
        if ok:
            log_message("whatsapp", wa_chat_id, "Николь", "out", f"[документ] {safe}")
            return True, "ok"
        return False, f"не удалось отправить файл {safe}: {res}"
    return False, "некорректный запрос медиа/документа"


def set_wa_chat_delegated_full(chat_id, enabled=True, contact_name=""):
    if is_all_chats_target(chat_id):
        prev_global = get_setting("wa_global_enabled", "1")
        prev_allow = get_setting("wa_allow_all_chats", "0")
        if enabled:
            set_setting("wa_global_enabled", "1")
            set_setting("wa_allow_all_chats", "1")
            set_setting("legacy_wa_autoreply", "1")
            set_setting("wa_mirror_delegated_to_tg", "0")
            set_setting("wa_summary_to_tg", "0")
            changed = not (prev_global == "1" and prev_allow == "1")
            return "все личные чаты WhatsApp", changed
        else:
            set_setting("wa_global_enabled", "0")
            set_setting("wa_allow_all_chats", "0")
            set_setting("legacy_wa_autoreply", "0")
            set_setting("wa_delegated_chats", "[]")
            with db() as conn:
                conn.execute("UPDATE wa_tasks SET status='cancelled', updated_at=? WHERE status='active'", (now_iso(),))
            changed = not (prev_global == "0" and prev_allow == "0")
            return "все личные чаты WhatsApp", changed

    canon = canonical_wa_chat_id(chat_id)
    if not canon:
        return "", False
    if contact_name:
        try:
            upsert_contact(
                contact_name,
                phone=canon.split("@")[0] if "@c.us" in canon else "",
                chat_id=canon,
                source="delegate",
            )
        except Exception:
            pass
    prev_mode = get_setting(f"wa_full_mode:{canon}", "")
    set_wa_chat_delegated(canon, bool(enabled))
    set_setting(f"wa_full_mode:{canon}", "1" if enabled else "0")
    if enabled:
        set_setting("wa_global_enabled", "1")
        set_setting("legacy_wa_autoreply", "1")
    changed = prev_mode != ("1" if enabled else "0")
    return canon, changed


def _strip_wa_display_suffix(value):
    s = (value or "").strip()
    s = re.sub(r"\s*\((?:whatsapp|wa|telegram|tg)\)\s*$", "", s, flags=re.I)
    return s.strip(" «»\"'")


def resolve_contact_chat(target):
    target = _strip_wa_display_suffix(target)
    if not target:
        return "", "Не указан собеседник."
    if is_all_chats_target(target):
        return "all", ""
    low = _norm_text_ru(target)
    if low in {"им", "их", "им всем", "ему", "ему же", "ей", "ей же", "им же"}:
        mentioned = get_last_mentioned_contacts()
        if mentioned:
            return mentioned[0][1], ""
    role_priority_cid = ""
    if low in {"жена", "жене", "жену", "супруга", "супруге", "муж", "мужу", "мама", "маме", "папа", "папе"}:
        for kr in get_all_knowledge(100):
            fn = _norm_text_ru(kr["fact"] or "")
            if low[:4] in fn:
                m_phone = re.search(r"(?:\+?7|8)[\s\-()]*(?:\d[\s\-()]*){9,10}", kr["fact"] or "")
                if m_phone:
                    cand = normalize_wa_chat_id(m_phone.group(0))
                    if cand and not cand.endswith("@g.us"):
                        role_priority_cid = cand
                        break
    if role_priority_cid:
        remember_mentioned_contacts([(contact_label(role_priority_cid, target), role_priority_cid)])
        return role_priority_cid, ""
    direct = normalize_wa_chat_id(target)
    if direct:
        return direct, ""
    tokens = [
        _norm_text_ru(t)
        for t in re.findall(r"[а-яёa-z0-9]{3,}", target)
        if _norm_text_ru(t) not in {"жене", "жена", "мужу", "муж", "контакту", "для", "с", "у", "им", "ему", "ей"}
    ]
    pat_target = f"%{_escape_like(low)}%"
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT name,phone,chat_id,role_note FROM contacts WHERE lower(name) LIKE ? ESCAPE '\\' OR lower(role_note) LIKE ? ESCAPE '\\' ORDER BY updated_at DESC LIMIT 30",
            (pat_target, pat_target),
        ).fetchall()
        if not rows and tokens:
            like_clauses = " OR ".join("lower(name) LIKE ? ESCAPE '\\' OR lower(role_note) LIKE ? ESCAPE '\\'" for _ in tokens)
            params = []
            for t in tokens:
                p = f"%{_escape_like(t)}%"
                params.extend([p, p])
            rows = conn.execute(
                f"SELECT name,phone,chat_id,role_note FROM contacts WHERE {like_clauses} ORDER BY updated_at DESC LIMIT 30",
                params,
            ).fetchall()
    matches = []
    for row in rows:
        cid = normalize_wa_chat_id(row["chat_id"] or row["phone"])
        if cid and not cid.endswith("@g.us"):
            matches.append((row["name"], cid))
    unique = list(dict.fromkeys(matches))
    if len(unique) == 1:
        remember_mentioned_contacts(unique)
        return unique[0][1], ""
    if len(unique) > 1:
        t_low = low
        # Отсекаем ложные совпадения подстроки (например «сын» внутри «Ерсын» / «Жанылсын»).
        word_pat = re.compile(rf"(?<!\w){re.escape(t_low)}(?!\w)", re.I)
        row_map = {}
        for row in rows:
            cid_r = normalize_wa_chat_id(row["chat_id"] or row["phone"])
            if cid_r and not cid_r.endswith("@g.us"):
                row_map[cid_r] = (_norm_text_ru(row["name"]), _norm_text_ru(row["role_note"]))
        wb_matches = [
            m for m in unique
            if word_pat.search(row_map.get(m[1], ("", ""))[0])
            or word_pat.search(row_map.get(m[1], ("", ""))[1])
        ]
        if len(wb_matches) == 1:
            remember_mentioned_contacts(wb_matches)
            return wb_matches[0][1], ""
        pool = wb_matches if wb_matches else unique
        exact = [m for m in pool if t_low == _norm_text_ru(m[0])]
        if len(exact) == 1:
            remember_mentioned_contacts(exact)
            return exact[0][1], ""
        options = ", ".join(dict.fromkeys(name for name, _ in pool[:5]))
        return "", f"Нашла несколько контактов: {options}. Уточни имя."

    # 1) Поиск по всем полям contacts, а также в истории WA (messages, wa_outbox_log, wa_tasks)
    extra_hits = lookup_contact_anywhere(target)
    if len(extra_hits) == 1:
        row = extra_hits[0]
        cid = normalize_wa_chat_id(row.get("chat_id") or row.get("phone") or "")
        if cid and not cid.endswith("@g.us"):
            remember_mentioned_contacts([(row.get("name") or cid, cid)])
            return cid, ""
    elif len(extra_hits) > 1:
        uniq_extra = []
        seen_cids = set()
        for row in extra_hits:
            cid = normalize_wa_chat_id(row.get("chat_id") or row.get("phone") or "")
            if cid and not cid.endswith("@g.us") and cid not in seen_cids:
                seen_cids.add(cid)
                uniq_extra.append((row.get("name") or cid, cid))
        if len(uniq_extra) == 1:
            remember_mentioned_contacts(uniq_extra)
            return uniq_extra[0][1], ""
        if len(uniq_extra) > 1:
            exact = [m for m in uniq_extra if low == _norm_text_ru(m[0])]
            if len(exact) == 1:
                remember_mentioned_contacts(exact)
                return exact[0][1], ""
            options = ", ".join(dict.fromkeys(name for name, _ in uniq_extra[:5]))
            return "", f"Нашла несколько контактов: {options}. Уточни имя."

    # 2) Проверка сохранённых фактов в knowledge (например: "жена — Душа Моя")
    with db(_backup=False) as conn:
        k_rows = conn.execute(
            "SELECT fact FROM knowledge WHERE lower(fact) LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT 30",
            (pat_target,),
        ).fetchall()
        all_contacts = conn.execute("SELECT name, phone, chat_id FROM contacts ORDER BY updated_at DESC LIMIT 300").fetchall()
    for kr in k_rows:
        fact_raw = kr["fact"] or ""
        fact_norm = _norm_text_ru(fact_raw)
        # Если в факте есть номер телефона
        m_phone = re.search(r"(?:\+?7|8)[\s\-\()]*(?:\d[\s\-\()]*){9,10}", fact_raw)
        if m_phone:
            cid_p = normalize_wa_chat_id(m_phone.group(0))
            if cid_p and not cid_p.endswith("@g.us"):
                remember_mentioned_contacts([(contact_label(cid_p, target), cid_p)])
                return cid_p, ""
        # Если в факте упомянуто имя существующего контакта
        matched_from_fact = []
        for c in all_contacts:
            c_name = (c["name"] or "").strip()
            c_name_norm = _norm_text_ru(c_name)
            cid_c = normalize_wa_chat_id(c["chat_id"] or c["phone"])
            if cid_c and not cid_c.endswith("@g.us") and len(c_name_norm) >= 3 and c_name_norm in fact_norm:
                matched_from_fact.append((c_name, cid_c))
        if len(set(cid_x for _, cid_x in matched_from_fact)) == 1:
            remember_mentioned_contacts([matched_from_fact[0]])
            return matched_from_fact[0][1], ""

    return "", "Не нашла этот контакт. Уточни имя."


def upsert_contact(
    name,
    phone="",
    chat_id="",
    tg_username="",
    tg_user_id="",
    role_note="",
    source="manual",
    timezone_str="",
    format_pref="",
    agreements="",
):
    name = (name or "").strip()
    phone = normalize_phone(phone)
    chat_id = normalize_wa_chat_id(chat_id or phone)
    if not phone and chat_id.endswith("@c.us"):
        phone = normalize_phone(chat_id.split("@")[0])
    tg_username = (tg_username or "").strip().lstrip("@")
    tg_user_id = str(tg_user_id or "").strip()
    role_note = (role_note or "").strip()
    if not any((name, phone, tg_user_id, chat_id)):
        return
    with db() as conn:
        row = None
        if phone:
            row = conn.execute("SELECT * FROM contacts WHERE phone=? LIMIT 1", (phone,)).fetchone()
        if not row and chat_id:
            row = conn.execute("SELECT * FROM contacts WHERE chat_id=? LIMIT 1", (chat_id,)).fetchone()
        if not row and tg_user_id:
            row = conn.execute("SELECT * FROM contacts WHERE tg_user_id=? LIMIT 1", (tg_user_id,)).fetchone()
        if row:
            conn.execute(
                """
                UPDATE contacts SET name=?, phone=?, chat_id=?, tg_username=?, tg_user_id=?,
                role_note=?, source=?, timezone=?, format_pref=?, agreements=?, updated_at=?
                WHERE id=?
                """,
                (
                    name or row["name"],
                    phone or row["phone"],
                    chat_id or row["chat_id"],
                    tg_username or row["tg_username"],
                    tg_user_id or row["tg_user_id"],
                    (row["role_note"] if (row["role_note"] and role_note == "поручение WhatsApp") else (role_note or row["role_note"])),
                    source,
                    timezone_str or row["timezone"] or "UTC+5",
                    format_pref or row["format_pref"] or "",
                    agreements or row["agreements"] or "",
                    now_iso(),
                    row["id"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO contacts(name,phone,chat_id,tg_username,tg_user_id,role_note,source,timezone,format_pref,agreements,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    name or phone or tg_user_id or chat_id,
                    phone,
                    chat_id,
                    tg_username,
                    tg_user_id,
                    role_note,
                    source,
                    timezone_str or "UTC+5",
                    format_pref or "",
                    agreements or "",
                    now_iso(),
                ),
            )


def find_contact(chat_id):
    cid = normalize_wa_chat_id(chat_id)
    phone = cid.split("@")[0] if cid.endswith("@c.us") else ""
    with db(_backup=False) as conn:
        return conn.execute(
            "SELECT * FROM contacts WHERE chat_id=? OR (? != '' AND phone=?) LIMIT 1",
            (cid, phone, phone),
        ).fetchone()


def _clean_contact_display(name, fallback="Контакт"):
    s = (name or "").strip()
    if not s or "@" in s or re.fullmatch(r"\+?\d{7,15}", re.sub(r"[\s\-()]", "", s)):
        fb = (fallback or "").strip()
        if fb and "@" not in fb and not re.fullmatch(r"\+?\d{7,15}", re.sub(r"[\s\-()]", "", fb)):
            return fb
        return "Контакт"
    return s


def contact_label(chat_id, fallback="Контакт"):
    row = find_contact(chat_id)
    if row:
        return _clean_contact_display(row["name"], fallback)
    return _clean_contact_display(fallback, "Контакт")


def contact_names_list(limit=80):
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT name FROM contacts ORDER BY updated_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    names = []
    seen = set()
    for r in rows:
        nm = _clean_contact_display(r["name"], "")
        if nm and nm != "Контакт" and nm.lower() not in seen:
            seen.add(nm.lower())
            names.append(nm)
    return "\n".join(f"- {n}" for n in names) or "Контактов пока нет."


def contact_context():
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT name,phone,chat_id,tg_username,role_note,format_pref,agreements FROM contacts ORDER BY updated_at DESC LIMIT 80"
        ).fetchall()
    return "\n".join(
        "- "
        + " ".join(
            x
            for x in (
                r["name"],
                f"[{r['role_note']}]" if r["role_note"] else "",
                f"тел: +{r['phone']}" if r["phone"] else "",
                f"WA: {r['chat_id']}" if r["chat_id"] else "",
                f"TG: @{r['tg_username']}" if r["tg_username"] else "",
                f"формат: {r['format_pref']}" if r["format_pref"] else "",
            )
            if x
        )
        for r in rows
    ) or "Контактов пока нет."


def save_contact_from_text(text, platform="telegram", chat_id="", sender_name=""):
    raw = (text or "").strip()
    if not raw:
        return None
    low = raw.lower()
    triggers = ("контакт", "номер", "сохрани", "запиши", "добавь", "телефон", "wa", "whatsapp", "тг", "tg", "telegram", "@")
    phones = []
    for m in re.findall(r"(?:\+?7|8)[\s\-\()]*(?:\d[\s\-\()]*){9,10}", raw):
        p = normalize_phone(m)
        if p and len(p) >= 10 and p not in phones:
            phones.append(p)
    usernames = [u.lstrip("@") for u in re.findall(r"@([a-zA-Z0-9_]{3,32})", raw)]
    wa_ids = [normalize_wa_chat_id(x) for x in re.findall(r"\b\d{10,15}@(?:c\.us|lid|g\.us)\b", raw, re.I)]
    wa_ids = [x for x in wa_ids if x]

    has_trigger = any(t in low for t in triggers) or bool(phones) or bool(wa_ids)
    if not has_trigger:
        return None

    name = ""
    m_name = re.search(
        r"(?:сохрани|запиши|добавь|контакт|номер)?\s*(?:контакт\s+)?([А-ЯЁA-Z][а-яёa-zA-Z0-9_\- ]{1,35}?)(?:\s*[-–—:,]\s*|\s+(?:тел|телефон|номер|wa|whatsapp|тг|tg|@|\+?\d))",
        raw,
        re.I,
    )
    if m_name:
        cand = m_name.group(1).strip(" -–—:,")
        if cand.lower() not in {"контакт", "номер", "телефон", "сохрани", "запиши", "добавь", "wa", "whatsapp", "тг", "tg"}:
            name = cand

    if not name and raw:
        stripped = re.sub(r"(?:сохрани|запиши|добавь|контакт|номер|телефон|wa|whatsapp|тг|tg)", " ", raw, flags=re.I)
        stripped = re.sub(r"(?:\+?7|8)[\s\-\()]*(?:\d[\s\-\()]*){9,10}", " ", stripped)
        stripped = re.sub(r"@[a-zA-Z0-9_]{3,32}", " ", stripped)
        stripped = re.sub(r"\b\d{10,15}@(?:c\.us|lid|g\.us)\b", " ", stripped, flags=re.I)
        stripped = re.sub(r"[^А-ЯЁа-яёA-Za-z0-9_\- ]+", " ", stripped)
        cand = " ".join(stripped.split()).strip()
        if 1 < len(cand) <= 40:
            name = cand

    role_note = ""
    m_role = re.search(r"\(([^)]{2,60})\)", raw)
    if m_role:
        role_note = m_role.group(1).strip()

    saved = []
    tg_uid = str(chat_id) if platform == "telegram" and str(chat_id).isdigit() and not phones and not wa_ids else ""
    tg_user = usernames[0] if usernames else ""

    if phones or wa_ids or tg_user:
        phone_main = phones[0] if phones else ""
        chat_main = wa_ids[0] if wa_ids else (f"{phone_main}@c.us" if phone_main else "")
        label_name = name or sender_name or (f"+{phone_main}" if phone_main else (f"@{tg_user}" if tg_user else chat_main))
        upsert_contact(
            label_name,
            phone=phone_main,
            chat_id=chat_main,
            tg_username=tg_user,
            tg_user_id=tg_uid,
            role_note=role_note or f"из {platform}",
            source=f"{platform}_chat",
        )
        saved.append(label_name)
        for extra_p in phones[1:]:
            upsert_contact(
                f"{label_name} ({extra_p})",
                phone=extra_p,
                chat_id=f"{extra_p}@c.us",
                role_note=role_note or f"из {platform}",
                source=f"{platform}_chat",
            )
            saved.append(extra_p)
    elif platform == "whatsapp" and chat_id and name and ("сохрани" in low or "запиши" in low or "контакт" in low):
        cid = normalize_wa_chat_id(chat_id)
        p = cid.split("@")[0] if cid.endswith("@c.us") else ""
        upsert_contact(name, phone=p, chat_id=cid, role_note=role_note or "из whatsapp", source="wa_chat")
        saved.append(name)

    return saved or None


def lookup_contact_anywhere(query):
    q = _strip_wa_display_suffix(query)
    if not q:
        return []
    low = _norm_text_ru(q).lstrip("@")
    digits = normalize_phone(q)
    pat = f"%{_escape_like(low)}%"
    results = []
    seen_cids = set()
    with db(_backup=False) as conn:
        rows = conn.execute(
            """
            SELECT * FROM contacts
            WHERE lower(name) LIKE ? ESCAPE '\\'
               OR lower(role_note) LIKE ? ESCAPE '\\'
               OR lower(tg_username) LIKE ? ESCAPE '\\'
               OR lower(chat_id) LIKE ? ESCAPE '\\'
               OR (? != '' AND length(?) >= 7 AND phone LIKE ? ESCAPE '\\')
            ORDER BY updated_at DESC LIMIT 30
            """,
            (pat, pat, pat, pat, digits, digits, f"%{_escape_like(digits)}%"),
        ).fetchall()
        for r in rows:
            d = dict(r)
            cid = normalize_wa_chat_id(d.get("chat_id") or d.get("phone") or "")
            if cid:
                seen_cids.add(cid)
            results.append(d)

        # Fallback: имена, встречавшиеся в исходящих WA, поручениях и входящих сообщениях WA
        wa_task_rows = conn.execute(
            """
            SELECT contact_name AS name, chat_id FROM wa_tasks
            WHERE lower(contact_name) LIKE ? ESCAPE '\\'
            ORDER BY id DESC LIMIT 10
            """,
            (pat,),
        ).fetchall()
        for r in wa_task_rows:
            cid = normalize_wa_chat_id(r["chat_id"] or "")
            if cid and not cid.endswith("@g.us") and cid not in seen_cids:
                seen_cids.add(cid)
                results.append({"name": r["name"] or cid, "chat_id": cid, "phone": cid.split("@")[0] if cid.endswith("@c.us") else "", "role_note": "wa_tasks"})

        wa_out_rows = conn.execute(
            """
            SELECT contact_name AS name, chat_id FROM wa_outbox_log
            WHERE lower(contact_name) LIKE ? ESCAPE '\\'
            ORDER BY id DESC LIMIT 10
            """,
            (pat,),
        ).fetchall()
        for r in wa_out_rows:
            cid = normalize_wa_chat_id(r["chat_id"] or "")
            if cid and not cid.endswith("@g.us") and cid not in seen_cids:
                seen_cids.add(cid)
                results.append({"name": r["name"] or cid, "chat_id": cid, "phone": cid.split("@")[0] if cid.endswith("@c.us") else "", "role_note": "wa_outbox"})

        wa_msg_rows = conn.execute(
            """
            SELECT sender_name AS name, chat_id FROM messages
            WHERE platform='whatsapp' AND direction='in'
              AND lower(sender_name) LIKE ? ESCAPE '\\'
              AND chat_id NOT LIKE '%@g.us'
            ORDER BY id DESC LIMIT 15
            """,
            (pat,),
        ).fetchall()
        for r in wa_msg_rows:
            cid = normalize_wa_chat_id(r["chat_id"] or "")
            if cid and not cid.endswith("@g.us") and cid not in seen_cids:
                seen_cids.add(cid)
                results.append({"name": r["name"] or cid, "chat_id": cid, "phone": cid.split("@")[0] if cid.endswith("@c.us") else "", "role_note": "wa_messages"})
    return results


# =============================================================================
# WA TASKS / DRAFTS / UI ACTIONS / REMINDERS / SCHEDULE / OUTBOX
# =============================================================================
def create_wa_task(chat_id, contact_name, goal, rules=""):
    cid = normalize_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us") or not goal or not wa_is_configured():
        return 0
    set_wa_chat_delegated(cid, True)
    phone = cid.split("@")[0] if cid.endswith("@c.us") else ""
    upsert_contact(contact_name or phone or cid, phone=phone, chat_id=cid, role_note="поручение WhatsApp", source="wa_task")
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO wa_tasks(chat_id,contact_name,goal,rules,status,created_at,updated_at)
            VALUES(?,?,?,?,'active',?,?)
            """,
            (cid, (contact_name or "").strip(), str(goal)[:3000], str(rules)[:3000], now_iso(), now_iso()),
        )
        return cur.lastrowid


def get_active_wa_task(chat_id):
    cid = normalize_wa_chat_id(chat_id)
    if not cid:
        return None
    with db(_backup=False) as conn:
        row = conn.execute(
            "SELECT * FROM wa_tasks WHERE chat_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if not row and cid.endswith("@c.us"):
            phone = cid.split("@")[0]
            row = conn.execute(
                "SELECT * FROM wa_tasks WHERE chat_id LIKE ? ESCAPE '\\' AND status='active' ORDER BY id DESC LIMIT 1",
                (f"{_escape_like(phone)}@c.us",),
            ).fetchone()
    return row


def active_tasks_context(limit=15):
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT id,chat_id,contact_name,goal FROM wa_tasks WHERE status='active' ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    if not rows:
        return "нет"
    return "; ".join(f"#{r['id']} {r['contact_name'] or r['chat_id']}: {r['goal']}" for r in rows)


def active_wa_tasks():
    with db(_backup=False) as conn:
        return conn.execute("SELECT id FROM wa_tasks WHERE status='active'").fetchall()


def cancel_wa_task(chat_id):
    cid = normalize_wa_chat_id(chat_id)
    with db() as conn:
        cur = conn.execute(
            "UPDATE wa_tasks SET status='cancelled',updated_at=? WHERE chat_id=? AND status='active'",
            (now_iso(), cid),
        )
        if cur.rowcount == 0 and cid.endswith("@c.us"):
            phone = cid.split("@")[0]
            cur = conn.execute(
                "UPDATE wa_tasks SET status='cancelled',updated_at=? WHERE chat_id LIKE ? ESCAPE '\\' AND status='active'",
                (now_iso(), f"{_escape_like(phone)}@c.us"),
            )
        return cur.rowcount


def add_wa_task_guidance(chat_id, instruction):
    cid = normalize_wa_chat_id(chat_id)
    with db() as conn:
        task = conn.execute(
            "SELECT * FROM wa_tasks WHERE chat_id=? AND status IN ('active','waiting_owner') ORDER BY id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if not task and cid.endswith("@c.us"):
            phone = cid.split("@")[0]
            task = conn.execute(
                "SELECT * FROM wa_tasks WHERE chat_id LIKE ? ESCAPE '\\' AND status IN ('active','waiting_owner') ORDER BY id DESC LIMIT 1",
                (f"{_escape_like(phone)}@c.us",),
            ).fetchone()
    if not task:
        return False
    updated_rules = (task["rules"] or "").strip()
    updated_rules += ("\n" if updated_rules else "") + "Дополнительное указание владельца: " + str(instruction).strip()
    with db() as conn:
        conn.execute(
            "UPDATE wa_tasks SET rules=?,status='active',updated_at=? WHERE id=?",
            (updated_rules[:5000], now_iso(), task["id"]),
        )
    return True


def create_pending_wa_draft(tg_chat_id, target_raw, chat_id, contact_name, draft_text):
    with db(_backup=False) as conn:
        cur = conn.execute(
            """
            INSERT INTO pending_wa_drafts(tg_chat_id,target_raw,chat_id,contact_name,draft_text,status,created_at)
            VALUES(?,?,?,?,?,'pending',?)
            """,
            (str(tg_chat_id), str(target_raw), str(chat_id), str(contact_name or ""), str(draft_text)[:4000], now_iso()),
        )
        return cur.lastrowid


def get_pending_wa_draft(draft_id):
    with db(_backup=False) as conn:
        return conn.execute("SELECT * FROM pending_wa_drafts WHERE id=?", (int(draft_id),)).fetchone()


def set_pending_wa_draft_status(draft_id, status):
    with db(_backup=False) as conn:
        conn.execute("UPDATE pending_wa_drafts SET status=? WHERE id=?", (str(status), int(draft_id)))


def create_ui_action(tg_chat_id, prompt_text, action_type="dyn_btn"):
    with db(_backup=False) as conn:
        cur = conn.execute(
            "INSERT INTO ui_actions(tg_chat_id,action_type,prompt_text,status,created_at) VALUES(?,?,?,'pending',?)",
            (str(tg_chat_id), str(action_type), str(prompt_text)[:1000], now_iso()),
        )
        return cur.lastrowid


def get_ui_action(action_id):
    with db(_backup=False) as conn:
        return conn.execute("SELECT * FROM ui_actions WHERE id=?", (int(action_id),)).fetchone()


def set_ui_action_status(action_id, status):
    with db(_backup=False) as conn:
        conn.execute("UPDATE ui_actions SET status=? WHERE id=?", (str(status), int(action_id)))


def create_reminder(chat_id, text, delay_minutes=0, due_ts=0.0):
    now_ts = time.time()
    target_ts = float(due_ts) if due_ts else (now_ts + max(5, float(delay_minutes) * 60.0))
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO reminders(chat_id,text,due_at,status,created_at) VALUES(?,?,?,'pending',?)",
            (str(chat_id), str(text)[:2000], target_ts, now_iso()),
        )
        return cur.lastrowid, target_ts


def flush_due_reminders_once():
    now_ts = time.time()
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status='pending' AND due_at <= ? ORDER BY due_at ASC LIMIT 30",
            (now_ts,),
        ).fetchall()
    fired = 0
    for row in rows:
        try:
            tg_send_text_with_status_buttons(
                row["chat_id"],
                f"⏰ Напоминание: {row['text']}",
                entity_type="reminder",
                entity_id=row["id"],
            )
            with db(_backup=False) as conn:
                conn.execute("UPDATE reminders SET status='sent' WHERE id=?", (row["id"],))
            fired += 1
        except Exception as exc:
            print("[Reminder send]", repr(exc))
    return fired


def add_schedule_entry(student_name, weekday, time_slot, group_name="", contact_chat_id="", fee_amount=0, currency="KZT", note=""):
    cid = normalize_wa_chat_id(contact_chat_id) if contact_chat_id else ""
    if not cid and student_name:
        resolved, _ = resolve_contact_chat(student_name)
        cid = resolved if resolved not in ("", "all") else ""
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO schedule_entries(student_name,group_name,weekday,time_slot,contact_chat_id,fee_amount,currency,payment_status,payment_note,active,created_at)
            VALUES(?,?,?,?,?,?,?,'pending',?,1,?)
            """,
            (student_name.strip(), group_name.strip(), int(weekday), time_slot.strip(), cid, float(fee_amount or 0), currency or "KZT", note.strip(), now_iso()),
        )
        return cur.lastrowid


def get_schedule_for_weekday(weekday):
    with db(_backup=False) as conn:
        return conn.execute(
            "SELECT * FROM schedule_entries WHERE active=1 AND weekday=? ORDER BY time_slot ASC",
            (int(weekday),),
        ).fetchall()


def add_finance(kind, amount, currency="KZT", category="общее", note=""):
    amount = float(amount)
    if amount <= 0 or amount > 1_000_000_000_000:
        raise ValueError("Некорректная сумма")
    with db() as conn:
        conn.execute(
            "INSERT INTO finances(kind,amount,currency,category,note,created_at) VALUES(?,?,?,?,?,?)",
            (kind, amount, currency or "KZT", category or "общее", note or "", now_iso()),
        )


def finance_summary():
    with db(_backup=False) as conn:
        return conn.execute(
            "SELECT kind,currency,SUM(amount) AS total FROM finances GROUP BY kind,currency ORDER BY currency,kind"
        ).fetchall()


def enqueue_outbox(channel, target, payload, last_error="", deliver_after=0.0, status="pending"):
    try:
        delay = float(deliver_after) if deliver_after else (time.time() + OUTBOX_RETRY_INTERVAL)
        with db(_backup=False) as conn:
            conn.execute(
                """
                INSERT INTO outbox_queue(channel,target,payload_json,attempts,next_retry_at,last_error,created_at,status)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (str(channel), str(target), json.dumps(payload or {}, ensure_ascii=False), 0 if deliver_after else 1, delay, str(last_error)[:500], now_iso(), status),
            )
    except Exception as exc:
        print("[Outbox enqueue]", repr(exc))


WA_DONE_RE = re.compile(r"\[WA_TASK_DONE\s*:\s*([\s\S]*?)\]")
WA_NEED_OWNER_RE = re.compile(r"\[WA_NEED_OWNER\s*:\s*([\s\S]*?)\]")


def flush_outbox_once(limit=25):
    now_ts = time.time()
    try:
        with db(_backup=False) as conn:
            rows = conn.execute(
                "SELECT * FROM outbox_queue WHERE status IN ('pending','retry','paused_ai') AND next_retry_at <= ? ORDER BY id ASC LIMIT ?",
                (now_ts, int(limit)),
            ).fetchall()
    except Exception as exc:
        print("[Outbox read]", repr(exc))
        return 0
    sent = 0
    for row in rows:
        channel = row["channel"]
        target = row["target"]
        status_cur = row["status"]
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            payload = {}
        ok = False
        err = ""
        paused_by_user = False
        if channel == "whatsapp":
            if status_cur == "paused_ai":
                incoming_text = (payload.get("text") or "").strip()
                if incoming_text and is_wa_global_enabled() and OPENAI_API_KEY:
                    reply, ai_err = ask_wa_delegated_reply(
                        target,
                        contact_label(target, target),
                        incoming_text,
                        is_first_time=not has_prior_wa_incoming(target),
                    )
                    if not ai_err and reply:
                        need_owner_match = WA_NEED_OWNER_RE.search(reply or "")
                        raw_reply = WA_NEED_OWNER_RE.sub("", WA_DONE_RE.sub("", reply or "")).strip()
                        clean_reply = _apply_wa_style_postfilters(target, process_wa_media_tags(target, raw_reply, contact_name=contact_label(target, target)), contact_name=contact_label(target, target), has_media_image=False)
                        extra_owner_match = WA_NEED_OWNER_RE.search(clean_reply or "")
                        clean_reply = WA_NEED_OWNER_RE.sub("", clean_reply or "").strip()
                        if clean_reply and not _is_wa_garbage_reply(clean_reply) and not _wa_has_recent_duplicate_reply(target, clean_reply):
                            ok, err = wa_send_message(target, clean_reply, _allow_queue=False)
                        else:
                            ok = True
                        dispatch_wa_escalation(target, contact_label(target, target), need_owner_match, extra_owner_match)
                    else:
                        err = ai_err or "AI still unavailable"
                else:
                    paused_by_user = True
                    err = "AI paused or WA disabled"
            else:
                text = (payload.get("text") or "").strip()
                if not is_wa_global_enabled():
                    paused_by_user = True
                    err = "WA paused by owner"
                elif text and wa_is_configured():
                    ok, err = wa_send_message(target, text, _allow_queue=False)
        elif channel == "telegram":
            text = (payload.get("text") or "").strip()
            if text and TELEGRAM_BOT_TOKEN:
                res = tg_api("sendMessage", {"chat_id": target, "text": text[:3900]})
                ok = bool(res and res.get("ok"))
                err = "Telegram API error" if not ok else ""
        try:
            with db(_backup=False) as conn:
                if ok:
                    conn.execute("DELETE FROM outbox_queue WHERE id=?", (row["id"],))
                    sent += 1
                elif paused_by_user:
                    conn.execute(
                        "UPDATE outbox_queue SET status=?, next_retry_at=?, last_error=? WHERE id=?",
                        (status_cur if status_cur == "paused_ai" else "retry", time.time() + 300, err[:500], row["id"]),
                    )
                else:
                    attempts = int(row["attempts"] or 0) + 1
                    new_status = "dead" if attempts >= 12 else ("paused_ai" if status_cur == "paused_ai" else "retry")
                    backoff = min(3600, OUTBOX_RETRY_INTERVAL * (2 ** min(attempts, 6)))
                    conn.execute(
                        "UPDATE outbox_queue SET attempts=?, status=?, next_retry_at=?, last_error=? WHERE id=?",
                        (attempts, new_status, time.time() + backoff, (err or "retry")[:500], row["id"]),
                    )
        except Exception as exc:
            print("[Outbox update]", repr(exc))
    return sent


# =============================================================================
# TELEGRAM
# =============================================================================
def tg_api(method, payload=None, files=None, data=None, timeout=45):
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = _request_with_retry("POST", url, data=data or {}, files=files, timeout=(8, timeout))
        else:
            r = _request_with_retry("POST", url, json=payload or {}, timeout=(8, timeout))
        result = r.json()
        if r.status_code >= 400 or not result.get("ok", False):
            print(f"[Telegram {method}] HTTP {r.status_code}: {str(result)[:500]}")
        return result
    except requests.RequestException as exc:
        print(f"[Telegram {method}] {exc}")
        return None


def tg_answer_callback(callback_query_id, text=""):
    if callback_query_id:
        tg_api("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text[:180]})


def tg_show_typing(chat_id):
    if chat_id:
        tg_api("sendChatAction", {"chat_id": str(chat_id), "action": "typing"}, timeout=10)


@contextmanager
def typing_heartbeat(platform, chat_id):
    stop_event = threading.Event()

    def pulse():
        while not stop_event.is_set():
            try:
                if platform == "telegram":
                    tg_show_typing(chat_id)
                    wait_seconds = 4
                else:
                    wa_show_typing(chat_id)
                    wait_seconds = 12
            except Exception as exc:
                print(f"[{platform} typing heartbeat]", repr(exc))
                wait_seconds = 5
            stop_event.wait(wait_seconds)

    worker = threading.Thread(target=pulse, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop_event.set()
        worker.join(timeout=1)


DEFAULT_TG_KEYBOARD_ROWS = [
    ["📊 Сводка", "💬 Последние WA"],
    ["📒 Контакты", "🧠 Память"],
    ["🤝 Поручения"],
    ["💾 Резервная копия"],
    ["⚙️ Настройки и Статус"],
]


def _normalize_keyboard_rows(obj, max_rows=24, max_per_row=8):
    if isinstance(obj, dict) and isinstance(obj.get("rows"), list):
        obj = obj["rows"]
    if not isinstance(obj, list):
        return []
    if obj and all(isinstance(x, str) for x in obj):
        cleaned = [x.strip()[:40] for x in obj if x and x.strip()]
        return [cleaned[i : i + 2] for i in range(0, len(cleaned), 2)][:max_rows]
    rows = []
    for row in obj[:max_rows]:
        if isinstance(row, list):
            btns = [str(b).strip()[:40] for b in row[:max_per_row] if str(b).strip()]
            if btns:
                rows.append(btns)
        elif isinstance(row, str) and row.strip():
            rows.append([row.strip()[:40]])
    return rows


def get_tg_keyboard_rows():
    raw = (get_setting("tg_custom_keyboard", "") or "").strip()
    if not raw or raw.lower() == "hidden":
        return []
    try:
        rows = _normalize_keyboard_rows(json.loads(raw))
        if rows:
            return rows
    except Exception:
        pass
    return [list(r) for r in DEFAULT_TG_KEYBOARD_ROWS]


def tg_main_keyboard():
    raw = (get_setting("tg_custom_keyboard", "") or "").strip()
    if raw.lower() == "hidden":
        return {"remove_keyboard": True}
    rows = get_tg_keyboard_rows()
    if not rows:
        rows = DEFAULT_TG_KEYBOARD_ROWS
    return {
        "keyboard": [[{"text": btn} for btn in row] for row in rows],
        "resize_keyboard": True,
    }


def tg_send_text(chat_id, text, keyboard=False, _allow_queue=True, _log_history=True):
    if not text:
        return
    if _log_history:
        try:
            log_message("telegram", str(chat_id), "Николь", "out", str(text))
        except Exception as exc:
            print("[Telegram history]", repr(exc))
    for i in range(0, len(text), 3900):
        chunk = text[i : i + 3900]
        payload = {"chat_id": chat_id, "text": chunk}
        if keyboard:
            payload["reply_markup"] = tg_main_keyboard()
            keyboard = False
        res = tg_api("sendMessage", payload)
        if not res or not res.get("ok"):
            if _allow_queue:
                enqueue_outbox("telegram", str(chat_id), {"text": chunk}, "Telegram send failed")


def tg_send_text_with_status_buttons(chat_id, text, entity_type="task", entity_id=0):
    tg_api(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (text or "")[:3900],
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "✅ Выполнил", "callback_data": f"st_done:{entity_type}:{entity_id}"},
                        {"text": "❌ Не выполнил", "callback_data": f"st_fail:{entity_type}:{entity_id}"},
                        {"text": "⏳ +15м", "callback_data": f"st_snooze:{entity_type}:{entity_id}"},
                    ]
                ]
            },
        },
    )


def tg_send_draft_approval(chat_id, draft_id, contact_label_text, chat_target, draft_text):
    text = (
        f"✉️ Черновик для {contact_label_text}:\n"
        f"«{draft_text}»\n\nПодтвердить отправку?"
    )
    tg_api(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text[:3900],
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "✅ Отправить", "callback_data": f"wa_draft_send:{draft_id}"},
                        {"text": "✏️ Уточнить", "callback_data": f"wa_draft_edit:{draft_id}"},
                        {"text": "❌ Отменить", "callback_data": f"wa_draft_cancel:{draft_id}"},
                    ]
                ]
            },
        },
    )


def tg_send_broadcast_approval(chat_id, broadcast_id, reason, items):
    lines = [f"📣 Рассылка ({reason}) — {len(items)} получателей:"]
    for it in items[:20]:
        lines.append(f"• {it.get('name')}: «{it.get('message')}»")
    lines.append("\nОтправить всем из списка?")
    tg_api(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": "\n".join(lines)[:3900],
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "✅ Разослать всем", "callback_data": f"bcast_send:{broadcast_id}"},
                        {"text": "❌ Отменить", "callback_data": f"bcast_cancel:{broadcast_id}"},
                    ]
                ]
            },
        },
    )


def tg_send_dynamic_buttons(chat_id, text, buttons):
    rows = []
    for item in (buttons or [])[:8]:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("text") or "").strip()[:40]
        prompt = str(item.get("prompt") or item.get("action") or label).strip()[:180]
        if not label or not prompt:
            continue
        btn_id = create_ui_action(chat_id, prompt, action_type="dyn_btn")
        rows.append([{"text": label, "callback_data": f"dyn_btn:{btn_id}"}])
    payload = {"chat_id": chat_id, "text": (text or "Готово.")[:3900]}
    if rows:
        payload["reply_markup"] = {"inline_keyboard": rows}
    res = tg_api("sendMessage", payload)
    if not res or not res.get("ok"):
        enqueue_outbox("telegram", str(chat_id), {"text": text}, "Telegram dynamic buttons failed")


def tg_send_text_with_buttons(chat_id, text, buttons, keyboard=False, _log_history=True):
    if buttons:
        if _log_history:
            try:
                log_message("telegram", str(chat_id), "Николь", "out", str(text))
            except Exception as exc:
                print("[Telegram history]", repr(exc))
        tg_send_dynamic_buttons(chat_id, text, buttons)
        return
    tg_send_text(chat_id, text, keyboard=keyboard, _log_history=_log_history)


def tg_send_document(chat_id, content, filename, caption=""):
    tg_api(
        "sendDocument",
        files={"document": (filename, content, "application/octet-stream")},
        data={"chat_id": str(chat_id), "caption": caption[:900]},
        timeout=90,
    )


def tg_send_photo(chat_id, content, caption=""):
    tg_api(
        "sendPhoto",
        files={"photo": ("image.png", content, "image/png")},
        data={"chat_id": str(chat_id), "caption": caption[:900]},
        timeout=90,
    )


def tg_send_voice(chat_id, content):
    res = tg_api(
        "sendVoice",
        files={"voice": ("reply.ogg", content, "audio/ogg")},
        data={"chat_id": str(chat_id)},
        timeout=90,
    )
    return bool(res and res.get("ok"))


def tg_download_file(file_id, max_bytes=MAX_FILE_BYTES):
    info = tg_api("getFile", {"file_id": file_id})
    if not info or not info.get("ok"):
        return b"", ""
    res = info.get("result") or {}
    path = res.get("file_path", "")
    file_size = res.get("file_size")
    if not path or (isinstance(file_size, int) and file_size > max_bytes):
        return b"", ""
    try:
        r = _request_with_retry("GET", f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{path}", timeout=(8, 60), stream=True)
        if r.status_code != 200:
            r.close()
            return b"", ""
        chunks = []
        total = 0
        for chunk in r.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                r.close()
                return b"", ""
            chunks.append(chunk)
        r.close()
        return b"".join(chunks), os.path.basename(path)
    except requests.RequestException:
        return b"", ""


def _cleanup_notify_dedup_cache(now_ts):
    stale = [k for k, ts in _notify_dedup_cache.items() if now_ts - ts > 3600]
    for k in stale:
        _notify_dedup_cache.pop(k, None)


def dispatch_wa_escalation(chat_id, label, need_owner_match, extra_owner_match):
    parts = []
    if need_owner_match:
        parts.append(need_owner_match.group(1).strip())
    if extra_owner_match:
        parts.append(extra_owner_match.group(1).strip())
    clean_parts = list(dict.fromkeys(p for p in parts if p))
    if clean_parts:
        joined = " / ".join(clean_parts)
        remember_mentioned_contacts([(label, chat_id)])
        try:
            set_setting("last_wa_escalation_chat_id", str(chat_id or ""))
            set_setting("last_wa_escalation_label", str(label or ""))
            set_setting("last_wa_escalation_text", joined[:600])
            set_setting("last_wa_escalation_ts", str(time.time()))
        except Exception:
            pass
        notify_owner(
            f"{label}: {joined}",
            dedup_key=f"wa_q:{chat_id}",
            window_sec=120,
            critical=True,
        )


def notify_owner(text, dedup_key="", window_sec=60, critical=False):
    if not TELEGRAM_ALLOWED_USER_ID or not text:
        return
    now_ts = time.time()
    key_lease = f"notify:{dedup_key}" if dedup_key else ""
    if dedup_key:
        with _notify_dedup_lock:
            _cleanup_notify_dedup_cache(now_ts)
            last_ts = _notify_dedup_cache.get(dedup_key, 0.0)
            if now_ts - last_ts < window_sec:
                return
        if not acquire_lease(key_lease, ttl_seconds=max(10, float(window_sec))):
            return
    if not critical and get_setting("quiet_hours_enabled", "1") == "1":
        h = owner_now().hour
        q_start = int(get_setting("quiet_start_hour", "23") or "23") % 24
        q_end = int(get_setting("quiet_end_hour", "7") or "7") % 24
        in_quiet = (h >= q_start or h < q_end) if q_start > q_end else (q_start <= h < q_end)
        if in_quiet:
            deliver_after = next_quiet_end_timestamp(now_ts)
            enqueue_outbox(
                "telegram",
                TELEGRAM_ALLOWED_USER_ID,
                {"text": f"🌙 [Утренний алерт] {text}"},
                "Quiet hours",
                deliver_after=deliver_after,
            )
            if dedup_key:
                with _notify_dedup_lock:
                    _notify_dedup_cache[dedup_key] = now_ts
            return
    try:
        tg_send_text(TELEGRAM_ALLOWED_USER_ID, text)
        if dedup_key:
            with _notify_dedup_lock:
                _notify_dedup_cache[dedup_key] = now_ts
    except Exception:
        if key_lease:
            release_lease(key_lease)
        raise


# =============================================================================
# WHATSAPP GREEN-API
# =============================================================================
def _is_private_or_reserved_ip(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return True


def _is_safe_media_url(url):
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        return False
    try:
        addr_info = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        if not addr_info:
            return False
        for _, _, _, _, sockaddr in addr_info:
            if _is_private_or_reserved_ip(sockaddr[0]):
                return False
    except Exception:
        return False
    return True


def _resolve_safe_ips(hostname, port):
    ips = []
    addr_info = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        if not _is_private_or_reserved_ip(ip_str) and ip_str not in ips:
            ips.append(ip_str)
    return ips


def _download_wa_media(url, max_bytes=MAX_FILE_BYTES):
    import http.client
    import ssl

    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return b""
    host = parsed.hostname.lower()
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        return b""
    port = parsed.port or 443
    try:
        safe_ips = _resolve_safe_ips(host, port)
    except Exception:
        return b""
    if not safe_ips:
        return b""
    path_and_query = parsed.path or "/"
    if parsed.query:
        path_and_query += "?" + parsed.query
    ctx = ssl.create_default_context()
    conn = None
    try:
        conn = http.client.HTTPSConnection(safe_ips[0], port=port, timeout=15, context=ctx)
        conn.sock = ctx.wrap_socket(
            socket.create_connection((safe_ips[0], port), timeout=10),
            server_hostname=host,
        )
        conn.request("GET", path_and_query, headers={"Host": host, "User-Agent": "Nikol-Assistant/3.9-v23"})
        resp = conn.getresponse()
        if resp.status != 200:
            return b""
        cl = resp.getheader("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            return b""
        chunks = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return b""
            chunks.append(chunk)
        return b"".join(chunks)
    except Exception:
        return b""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def wa_is_configured():
    return bool(GREEN_API_ID_INSTANCE and GREEN_API_TOKEN_INSTANCE)


def green_url(method):
    return f"{GREEN_API_BASE_URL}/waInstance{GREEN_API_ID_INSTANCE}/{method}/{GREEN_API_TOKEN_INSTANCE}"


def wa_show_typing(chat_id):
    if not is_wa_global_enabled():
        return
    cid = normalize_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us") or not wa_is_configured():
        return
    try:
        r = _request_with_retry("POST", green_url("sendTyping"), retries=0, timeout=(4, 8), json={"chatId": cid, "typingTime": 20000})
        if r.status_code >= 400 and r.status_code not in (400, 404):
            print(f"[WA typing] Green-API {r.status_code}: {r.text[:250]}")
    except requests.RequestException as exc:
        print("[WA typing]", exc)


def wa_send_humanlike(chat_id, text, delay_override=None):
    if not is_wa_global_enabled():
        return False, "Глобальный режим WhatsApp остановлен владельцем."
    clean = (text or "").strip()
    if not clean:
        return False, "Пустое сообщение."
    wa_show_typing(chat_id)
    delay = delay_override if delay_override is not None else min(3.5, max(0.6, len(clean) / 240.0))
    if delay > 0:
        time.sleep(delay)
    return wa_send_message(chat_id, clean)


def wa_send_message(chat_id, text, _allow_queue=True):
    if not is_wa_global_enabled():
        return False, "Глобальный режим WhatsApp остановлен владельцем."
    cid = (chat_id or "").strip()
    if cid.endswith("@g.us"):
        return False, "Отправка в группы WhatsApp запрещена."
    cid = normalize_wa_chat_id(cid)
    if not cid:
        return False, "Некорректный чат."
    if not wa_is_configured():
        if _allow_queue:
            enqueue_outbox("whatsapp", cid, {"text": str(text)[:4000]}, "Green-API не настроен")
        return False, "Green-API не настроен (сообщение поставлено в очередь)."
    try:
        r = _request_with_retry("POST", green_url("sendMessage"), retries=2, timeout=(6, 30), json={"chatId": cid, "message": str(text)[:4000]})
        if r.status_code == 200:
            msg_id = ""
            try:
                resp_json = r.json() if r.content else {}
                msg_id = str((resp_json or {}).get("idMessage") or "").strip()
            except Exception:
                msg_id = ""
            log_message("whatsapp", cid, "Николь", "out", text, wa_message_id=msg_id)
            try:
                record_wa_outbox_send(cid, text, msg_id)
            except Exception as exc:
                print("[WA outbox log]", repr(exc))
            return True, "ok"
        err = f"Green-API {r.status_code}: {r.text[:250]}"
        if r.status_code in (401, 402, 403):
            notify_owner(f"🔑 Green-API вернул {r.status_code} при отправке в {cid}. Проверь токен/инстанс.", dedup_key="wa_auth_err", window_sec=900, critical=True)
        elif _allow_queue and r.status_code in (408, 429, 500, 502, 503, 504):
            enqueue_outbox("whatsapp", cid, {"text": str(text)[:4000]}, err)
        return False, err
    except requests.RequestException as exc:
        if _allow_queue:
            enqueue_outbox("whatsapp", cid, {"text": str(text)[:4000]}, str(exc))
        return False, str(exc)


def wa_send_file(chat_id, content, filename, caption=""):
    if not is_wa_global_enabled():
        return False, "Глобальный режим WhatsApp остановлен владельцем."
    cid = (chat_id or "").strip()
    if cid.endswith("@g.us"):
        return False, "Отправка в группы WhatsApp запрещена."
    cid = normalize_wa_chat_id(cid)
    if not cid or not content or not wa_is_configured():
        return False, "Некорректный чат, файл или настройки Green-API."
    try:
        r = _request_with_retry(
            "POST",
            green_url("sendFileByUpload"),
            retries=1,
            timeout=(8, 90),
            data={"chatId": cid, "fileName": filename, "caption": caption},
            files={"file": (filename, content, "application/octet-stream")},
        )
        return (True, "ok") if r.status_code == 200 else (False, f"Green-API {r.status_code}")
    except requests.RequestException as exc:
        return False, str(exc)


def wa_delete_message(chat_id, message_id, only_sender=False):
    """Удаляет отправленное ботом сообщение в WhatsApp через Green-API deleteMessage."""
    if not wa_is_configured():
        return False, "Green-API не настроен."
    cid = normalize_wa_chat_id(chat_id)
    msg_id = (message_id or "").strip()
    if not cid or cid.endswith("@g.us"):
        return False, "Некорректный личный чат WA."
    if not msg_id:
        return False, "Не найден idMessage для удаления."
    try:
        r = _request_with_retry(
            "POST",
            green_url("deleteMessage"),
            retries=1,
            timeout=(6, 20),
            json={"chatId": cid, "idMessage": msg_id},
        )
        if r.status_code == 200:
            with db() as conn:
                conn.execute(
                    "UPDATE messages SET text='[удалено по запросу владельца]' WHERE platform='whatsapp' AND chat_id=? AND wa_message_id=?",
                    (cid, msg_id),
                )
            return True, "ok"
        return False, f"Green-API {r.status_code}: {r.text[:200]}"
    except requests.RequestException as exc:
        return False, str(exc)


def record_wa_outbox_send(chat_id, text, wa_message_id=""):
    """Записывает исходящее сообщение бота в хронологический журнал (1-й, 2-й, 3-й получатель)."""
    cid = normalize_wa_chat_id(chat_id) or str(chat_id or "").strip()
    if not cid:
        return
    label = contact_label(cid, cid)
    with db(_backup=False) as conn:
        next_seq = (conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM wa_outbox_log").fetchone()[0]) or 1
        conn.execute(
            """
            INSERT INTO wa_outbox_log(seq, chat_id, contact_name, text, wa_message_id, status, created_at)
            VALUES(?,?,?,?,?,'sent',?)
            """,
            (int(next_seq), cid, label, (text or "")[:4000], str(wa_message_id or "")[:128], now_iso()),
        )


def _parse_ordinal_index(text):
    """Распознаёт порядковый номер из русской фразы: первому->1, второму->2, третьему->3, последнему->-1."""
    s = (text or "").strip().lower()
    if not s:
        return None
    ordinal_map = {
        "перв": 1, "1-м": 1, "1му": 1, "1ом": 1,
        "втор": 2, "2-м": 2, "2му": 2, "2ом": 2,
        "трет": 3, "3-м": 3, "3му": 3, "3ем": 3,
        "четверт": 4, "четвёрт": 4, "4-м": 4, "4му": 4, "4ом": 4,
        "пят": 5, "5-м": 5, "5му": 5, "5ом": 5,
        "шест": 6, "6-м": 6, "6му": 6, "6ом": 6,
        "седьм": 7, "7-м": 7, "7му": 7, "7ом": 7,
        "восьм": 8, "8-м": 8, "8му": 8, "8ом": 8,
        "девят": 9, "9-м": 9, "9му": 9, "9ом": 9,
        "десят": 10, "10-м": 10, "10му": 10, "10ом": 10,
        "последн": -1, "крайн": -1,
    }
    for k, idx in ordinal_map.items():
        if re.search(rf"\b{re.escape(k)}[а-яё]*\b", s):
            return idx
    m_num = re.search(r"(?:№|#)?\s*(\d{1,2})\s*(?:-?(?:му|м|ом|ем|й|го))?\b", s)
    if m_num:
        return int(m_num.group(1))
    return None


def get_recent_wa_send_batches(limit_chats=10):
    """Возвращает последние уникальные чаты, куда бот отправлял сообщения, в порядке отправки (1-й, 2-й, 3-й...)."""
    with db(_backup=False) as conn:
        rows = conn.execute(
            """
            SELECT id, seq, chat_id, contact_name, text, wa_message_id, status, created_at
            FROM wa_outbox_log
            WHERE status != 'deleted'
            ORDER BY id DESC LIMIT 120
            """
        ).fetchall()
    seen = set()
    ordered_rev = []
    for r in rows:
        cid = normalize_wa_chat_id(r["chat_id"]) or r["chat_id"]
        if cid in seen:
            continue
        seen.add(cid)
        ordered_rev.append(dict(r))
        if len(ordered_rev) >= limit_chats:
            break
    ordered_rev.reverse()
    return ordered_rev


def delete_wa_bot_message_by_ordinal(ordinal, query=""):
    """Удаляет сообщение в WA по порядковому номеру отправки (1=первому, 2=второму, 3=третьему, -1=последнему)."""
    batches = get_recent_wa_send_batches(limit_chats=20)
    if not batches:
        return 0, ["Не нашла историю исходящих сообщений бота в WhatsApp."]
    if ordinal == -1:
        chosen = batches[-1]
    else:
        if ordinal < 1 or ordinal > len(batches):
            summary = "; ".join(
                f"{i+1}) {contact_label(b['chat_id'], b['contact_name'] or b['chat_id'])}"
                for i, b in enumerate(batches)
            )
            return 0, [f"Всего в последней серии отправок {len(batches)} чат(а/ов): {summary}."]
        chosen = batches[ordinal - 1]

    cid = chosen["chat_id"]
    label = contact_label(cid, chosen.get("contact_name") or cid)
    aliases = resolve_wa_chat_aliases(cid)
    q_pat = f"%{_escape_like((query or '').strip().lower())}%" if query else ""

    with db(_backup=False) as conn:
        if q_pat:
            ph = ",".join("?" for _ in aliases)
            row = conn.execute(
                f"""
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                  AND chat_id IN ({ph}) AND lower(text) LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT 1
                """,
                (*aliases, q_pat),
            ).fetchone()
        else:
            ph = ",".join("?" for _ in aliases)
            row = conn.execute(
                f"""
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                  AND chat_id IN ({ph})
                ORDER BY id DESC LIMIT 1
                """,
                (*aliases,),
            ).fetchone()

    msg_id = (row["wa_message_id"] if row else "") or (chosen.get("wa_message_id") or "")
    msg_text = (row["text"] if row else "") or (chosen.get("text") or "")
    if not msg_id:
        return 0, [f"У {label} (№{ordinal if ordinal > 0 else 'последний'}) не сохранён idMessage для удаления."]

    ok, err = wa_delete_message(cid, msg_id)
    if ok:
        with db(_backup=False) as conn:
            conn.execute("UPDATE wa_outbox_log SET status='deleted' WHERE wa_message_id=?", (msg_id,))
        pos_label = "последнему" if ordinal == -1 else f"{ordinal}-му"
        return 1, [f"🗑️ Удалено сообщение {pos_label} ({label}): «{msg_text[:90]}»"]
    return 0, [f"⚠️ Не удалось удалить у {label}: {err}"]


def delete_last_wa_bot_messages(target="", count=1, query="", ordinal=None):
    """Находит исходящие сообщения бота в WA по порядковому номеру, контакту/чату или тексту и удаляет их."""
    if ordinal is not None:
        return delete_wa_bot_message_by_ordinal(int(ordinal), query=query)

    parsed_ord = _parse_ordinal_index(target)
    if parsed_ord is not None and not normalize_wa_chat_id(target):
        return delete_wa_bot_message_by_ordinal(parsed_ord, query=query)

    count = max(1, min(int(count or 1), 10))
    cid = ""
    if target and not is_all_chats_target(target):
        resolved, err = resolve_contact_chat(target)
        if err or not resolved or resolved == "all":
            return 0, [err or f"Не нашла контакт «{target}»."]
        cid = resolved
    aliases = resolve_wa_chat_aliases(cid) if cid else []
    q_pat = f"%{_escape_like((query or '').strip().lower())}%" if query else ""
    with db(_backup=False) as conn:
        if aliases and q_pat:
            ph = ",".join("?" for _ in aliases)
            rows = conn.execute(
                f"""
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                  AND chat_id IN ({ph}) AND lower(text) LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT ?
                """,
                (*aliases, q_pat, count),
            ).fetchall()
        elif aliases:
            ph = ",".join("?" for _ in aliases)
            rows = conn.execute(
                f"""
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                  AND chat_id IN ({ph})
                ORDER BY id DESC LIMIT ?
                """,
                (*aliases, count),
            ).fetchall()
        elif q_pat:
            rows = conn.execute(
                """
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                  AND lower(text) LIKE ? ESCAPE '\\'
                ORDER BY id DESC LIMIT ?
                """,
                (q_pat, count),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, chat_id, text, wa_message_id FROM messages
                WHERE platform='whatsapp' AND direction='out' AND wa_message_id != ''
                ORDER BY id DESC LIMIT ?
                """,
                (count,),
            ).fetchall()
    if not rows:
        return 0, ["Не нашла отправленных ботом сообщений с ID для удаления."]
    deleted = 0
    details = []
    for r in rows:
        ok, err = wa_delete_message(r["chat_id"], r["wa_message_id"])
        label = contact_label(r["chat_id"], r["chat_id"])
        if ok:
            deleted += 1
            with db(_backup=False) as conn:
                conn.execute("UPDATE wa_outbox_log SET status='deleted' WHERE wa_message_id=?", (r["wa_message_id"],))
            details.append(f"🗑️ Удалено у {label}: «{(r['text'] or '')[:80]}»")
        else:
            details.append(f"⚠️ Не удалось удалить у {label}: {err}")
    return deleted, details


def wa_get_contact_info(chat_id):
    cid = normalize_wa_chat_id(chat_id)
    if not cid or cid.endswith("@g.us") or not wa_is_configured():
        return {}
    try:
        r = _request_with_retry("POST", green_url("getContactInfo"), retries=0, timeout=(4, 12), json={"chatId": cid})
        return r.json() if r.status_code == 200 else {}
    except Exception:
        return {}


def wa_fetch_recent_chats(limit=10, include_groups=False, minutes=1440):
    if not wa_is_configured():
        return []
    try:
        r = _request_with_retry("GET", green_url("lastIncomingMessages"), retries=1, timeout=(6, 20), params={"minutes": minutes})
        if r.status_code != 200 or not isinstance(r.json(), list):
            return []
        result = []
        for item in r.json():
            sender = item.get("senderData") or {}
            cid = sender.get("chatId") or ""
            is_group = cid.endswith("@g.us")
            if is_group and not include_groups:
                continue
            if not is_group and not cid.endswith("@c.us"):
                continue
            md = item.get("messageData") or {}
            text = (
                (md.get("textMessageData") or {}).get("textMessage")
                or (md.get("extendedTextMessageData") or {}).get("text")
                or f"[{md.get('typeMessage', 'медиа')}]"
            )
            result.append((cid, sender.get("senderName") or sender.get("chatName") or cid, text))
            if len(result) >= limit:
                break
        return result
    except Exception:
        return []


def wa_sync_contacts_and_messages(minutes=10080, force=False):
    global _last_wa_weekly_sync
    if not wa_is_configured():
        return {"ok": False, "contacts": 0, "messages": 0}
    if not _wa_sync_lock.acquire(blocking=False):
        return {"ok": False, "contacts": 0, "messages": 0}
    if not acquire_lease("wa_sync", ttl_seconds=300):
        _wa_sync_lock.release()
        return {"ok": True, "skipped": True, "contacts": 0, "messages": 0}
    synced_contacts = 0
    synced_messages = 0
    contacts_ok = False
    messages_ok = False
    try:
        now_ts = time.time()
        last_iso = get_setting("wa_last_weekly_sync", "")
        if not force and _last_wa_weekly_sync and (now_ts - _last_wa_weekly_sync < WA_WEEKLY_SYNC_INTERVAL):
            return {"ok": True, "skipped": True, "contacts": 0, "messages": 0}
        if not force and last_iso:
            try:
                last_dt = datetime.fromisoformat(last_iso)
                if (datetime.now(timezone.utc) - last_dt).total_seconds() < WA_WEEKLY_SYNC_INTERVAL:
                    _last_wa_weekly_sync = now_ts
                    return {"ok": True, "skipped": True, "contacts": 0, "messages": 0}
            except ValueError:
                pass
        try:
            rc = _request_with_retry("GET", green_url("getContacts"), retries=1, timeout=(6, 25))
            if rc.status_code == 200 and isinstance(rc.json(), list):
                for item in rc.json():
                    if not isinstance(item, dict):
                        continue
                    cid = normalize_wa_chat_id(item.get("id") or item.get("chatId") or "")
                    if not cid or cid.endswith("@g.us"):
                        continue
                    phone = cid.split("@")[0] if cid.endswith("@c.us") else ""
                    name = (item.get("name") or item.get("contactName") or phone or cid).strip()
                    upsert_contact(name, phone=phone, chat_id=cid, role_note="WhatsApp", source="wa_sync")
                    synced_contacts += 1
                contacts_ok = True
        except Exception as exc:
            print("[WA sync contacts]", repr(exc))
        try:
            rm = _request_with_retry("GET", green_url("lastIncomingMessages"), retries=1, timeout=(6, 30), params={"minutes": int(minutes)})
            if rm.status_code == 200 and isinstance(rm.json(), list):
                for item in reversed(rm.json()):
                    if not isinstance(item, dict):
                        continue
                    sender = item.get("senderData") or {}
                    raw_cid = sender.get("chatId") or ""
                    is_group = raw_cid.endswith("@g.us")
                    cid = raw_cid if is_group else normalize_wa_chat_id(raw_cid)
                    if not cid:
                        continue
                    msg_id = str(item.get("idMessage") or "").strip()
                    if msg_id and not mark_update_once(f"wa:{msg_id}"):
                        continue
                    label = (sender.get("senderName") or sender.get("chatName") or cid).strip()
                    md = item.get("messageData") or {}
                    body = (
                        (md.get("textMessageData") or {}).get("textMessage")
                        or (md.get("extendedTextMessageData") or {}).get("text")
                        or f"[{md.get('typeMessage', 'медиа')}]"
                    )
                    if body:
                        log_message("whatsapp", cid, label, "in", body, wa_message_id=msg_id)
                        synced_messages += 1
                messages_ok = True
        except Exception as exc:
            print("[WA sync messages]", repr(exc))
        if contacts_ok or messages_ok:
            _last_wa_weekly_sync = time.time()
            set_setting("wa_last_weekly_sync", now_iso())
        return {"ok": contacts_ok or messages_ok, "contacts": synced_contacts, "messages": synced_messages}
    finally:
        release_lease("wa_sync")
        _wa_sync_lock.release()


# =============================================================================
# OPENAI RESPONSES API & POST-FILTERS
# =============================================================================
def openai_request(payload, timeout=90):
    if not OPENAI_API_KEY:
        return None, "Не задан OPENAI_API_KEY."
    try:
        r = _request_with_retry(
            "POST",
            "https://api.openai.com/v1/responses",
            retries=1,
            timeout=(8, timeout),
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
            json=payload,
        )
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            msg = (data.get("error") or {}).get("message") or f"HTTP {r.status_code}"
            return None, f"Ошибка OpenAI: {msg}"
        return data, ""
    except requests.RequestException as exc:
        return None, f"Сеть OpenAI недоступна: {exc}"


def response_text(data):
    if not data:
        return ""
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"].strip()
    parts = []
    for item in data.get("output") or []:
        for c in item.get("content") or []:
            if c.get("type") in ("output_text", "text") and c.get("text"):
                parts.append(c["text"])
    return "\n".join(parts).strip()


def openai_chat_with_fallback(messages, preferred_model="", temperature=0.2, use_web=False):
    instructions = ""
    input_items = []
    user_blob_parts = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if role == "system":
            instructions = (instructions + "\n" + content).strip() if instructions else content
        else:
            input_items.append({"role": role, "content": content})
            if isinstance(content, str):
                user_blob_parts.append(content)
    actual_use_web = bool(use_web and needs_web_search("\n".join(user_blob_parts)))
    base_model = preferred_model or (OPENAI_MODEL if actual_use_web else OPENAI_LIGHT_MODEL)
    models = []
    for m in (base_model, OPENAI_LIGHT_MODEL, OPENAI_MODEL, OPENAI_WA_MODEL, *OPENAI_FALLBACK_MODELS):
        if m and m not in models:
            models.append(m)
    last_err = None
    for model_name in models:
        try:
            payload = {
                "model": model_name,
                "instructions": instructions or "Ты помощник.",
                "input": input_items or [{"role": "user", "content": ""}],
                "store": False,
            }
            if actual_use_web:
                payload["tools"] = [{"type": "web_search_preview"}]
            data, err = openai_request(payload, timeout=75)
            if err:
                raise RuntimeError(err)
            return response_text(data)
        except Exception as exc:
            last_err = exc
    raise last_err or RuntimeError("OpenAI unavailable")


def detect_wa_delegation_intent(owner_text):
    txt = (owner_text or "").strip()
    if not txt:
        return None
    low = txt.lower().replace("ё", "е")
    revoke_markers = (
        "закрой доступ", "отключи автоответ", "не отвечай больше", "не отвечай никому",
        "выключи автоответ", "перестань отвечать всем", "останови автоответ",
        "отключи ответы всем", "не отвечай всем", "хватит отвечать всем",
    )
    if any(k in low for k in revoke_markers):
        return {"action": "revoke", "target": "all", "full_access": True, "has_extra": False}
    allow_markers = (
        "разрешаю отвечать", "разреши отвечать", "разрешаю общаться", "разреши общаться",
        "дай доступ всем", "включи автоответ всем", "включи автоответ",
        "отвечай всем", "отвечай на все", "отвечай каждому", "отвечай за меня",
        "веди диалог со всеми", "общайся со всеми", "переписывайся со всеми",
        "всем кто мне пишет", "всем, кто мне пишет", "тем кто пишет", "всем кто пишет",
    )
    if any(k in low for k in allow_markers):
        style_extra_markers = (
            "стил", "тон", "манер", "обращай", "называй", "вежлив", "кратк", "дружеск",
            "без дефис", "без тире", "от имени", "от лица", "использ", "правил", "кроме",
            "пиши как", "говори как", "напиши что", "отвечай что", "спрашивай",
        )
        has_extra = any(m in low for m in style_extra_markers) or len(low) > 85
        return {"action": "allow", "target": "all", "full_access": True, "has_extra": has_extra}
    return None


_OWNER_ADDR_RE = re.compile(
    r"^\s*(?:сем[её]н(?:\s+викторович)?|владелец|хозяин)\s*[,:—-]",
    re.I,
)



_WA_MEDIA_REFUSAL_RE = re.compile(
    r"(?:вместо картинки[^\n]*\[стикер\]|не вижу[^\n]*(?:стикер|картинк|фото|изображен)|"
    r"отображается только[^\n]*\[стикер\]|ответила наугад|прислать его скриншотом|"
    r"не могу просмотреть[^\n]*(?:стикер|картинк|фото))",
    re.I,
)


def _is_wa_media_refusal(text):
    return bool(_WA_MEDIA_REFUSAL_RE.search((text or "").strip()))


def _wa_has_recent_duplicate_reply(chat_id, text, window_seconds=25):
    cid = normalize_wa_chat_id(chat_id)
    candidate = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not cid or not candidate:
        return False
    aliases = resolve_wa_chat_aliases(cid) or [cid]
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(5, int(window_seconds)))).isoformat()
    placeholders = ",".join("?" for _ in aliases)
    try:
        with db(_backup=False) as conn:
            rows = conn.execute(
                f"""
                SELECT text FROM messages
                WHERE platform='whatsapp' AND direction='out'
                  AND chat_id IN ({placeholders}) AND created_at >= ?
                ORDER BY id DESC LIMIT 6
                """,
                (*aliases, cutoff),
            ).fetchall()
        for r in rows:
            prev = re.sub(r"\s+", " ", (r["text"] or "").strip().lower())
            if prev == candidate:
                return True
            if len(candidate) >= 24 and (candidate[:40] in prev or prev[:40] in candidate):
                return True
    except Exception:
        pass
    return False


def _is_wa_garbage_reply(text):
    s = (text or "").strip().lower()
    if not s or s in {"готово.", "готово", "ок", "окей", "---"}:
        return True
    bad_markers = (
        "принял, семён викторович",
        "принял, семенов викторович",
        "продолжаю диалог в заданном стиле",
        "с учётом приоритетов",
        "переключаюсь на непрерывную работу",
    )
    return any(m in s for m in bad_markers)


def _sanitize_wa_reply_leakage(text):
    t = (text or "").strip()
    if not t:
        return ""
    forbidden_lines = (
        "переключаюсь на непрерывную работу",
        "беру в работу без ожидания подтверждения",
        "без дублирования в telegram",
        "общаюсь только здесь, в whatsapp-чате",
        "активное поручение",
        "активное поручение #",
        "режим: непрерывный автономный диалог",
        "как поступить? передать, что договорились",
        "принял, семён викторович",
        "продолжаю диалог в заданном стиле",
        "с учётом приоритетов",
    )
    cleaned_lines = []
    leaked_owner_lines = []
    for line in t.splitlines():
        st = line.strip()
        if st == "---":
            continue
        low = st.lower()
        if any(f in low for f in forbidden_lines):
            continue
        if _OWNER_ADDR_RE.match(line):
            leaked_owner_lines.append(st)
            continue
        cleaned_lines.append(line)
    out = "\n".join(cleaned_lines).strip()
    _leak_tags = "|".join((
        "WA_TASK", "WA_DELEGATE", "WA_GUIDE", "WA_STOP", "SEND_WA", "SEND_WA_NOW", "SEND_WA_IMAGE",
        "LEARN", "FORGET", "SET_STYLE", "SET_KEYBOARD", "ADD_KEYBOARD_BUTTONS", "REMOVE_KEYBOARD_BUTTONS", "SET_CONTACT_STYLE",
        "FINANCE", "SAVE_CONTACT", "REMIND", "ADD_SCHEDULE", "MARK_PAID",
        "BROADCAST_SCHEDULE", "ANALYZE_CHATS", "BUTTONS", "WA_TASK_DONE",
    ))
    out = re.sub(rf"\[(?:{_leak_tags})\s*:[^\]]*\]", "", out).strip()
    if leaked_owner_lines and not WA_NEED_OWNER_RE.search(out):
        escalation = " | ".join(leaked_owner_lines)[:400]
        out = (out + "\n" if out else "") + f"[WA_NEED_OWNER: {escalation}]"
    return out


_WA_GREETING_WORDS_RE = re.compile(
    r"(?:\b(?:привет(?:ик|ствую)?|здравствуй(?:те)?|добр(?:ый\s+день|ое\s+утро|ый\s+вечер|ой\s+ночи|ого\s+дня|ого\s+времени\s+суток)|салам(?:\s+алейкум)?|ассаламу\s+алейкум|с[әа]лем(?:етс[іи]з(?:\s+бе)?)?|хай|hello|hi)\b)",
    re.I,
)

_WA_LEADING_GREETING_CLAUSE_RE = re.compile(
    r"^\s*(?:"
    r"(?:[А-ЯЁA-Z][а-яёa-zA-Z\-]{1,25}(?:\s+[А-ЯЁA-Z][а-яёa-zA-Z\-]{1,25}){0,2}\s*,\s*)?"
    r"(?:привет(?:ик|ствую)?|здравствуй(?:те)?|добр(?:ый\s+день|ое\s+утро|ый\s+вечер|ой\s+ночи|ого\s+дня|ого\s+времени\s+суток)|салам(?:\s+алейкум)?|ассаламу\s+алейкум|с[әа]лем(?:етс[іи]з(?:\s+бе)?)?|хай|hello|hi)"
    r"(?:\s*,\s*[А-ЯЁA-Z][а-яёa-zA-Z\-]{1,25}(?:\s+[А-ЯЁA-Z][а-яёa-zA-Z\-]{1,25}){0,2})?"
    r"[!.,;:\s]*"
    r")+",
    re.I,
)

_WA_SELF_INTRO_RE = re.compile(
    r"^\s*(?:это\s+(?:снова\s+|опять\s+)?(?:твоя\s+|ваша\s+)?(?:помощница\s+)?николь|я\s+николь(?:\s*,?\s*(?:твоя|ваша)?\s*помощница)?)[!.,;:\s]*",
    re.I,
)


def _wa_style_rules_blob(chat_id="", contact_name=""):
    parts = [get_setting("wa_style", "")]
    if chat_id or contact_name:
        cs = get_contact_style(chat_id, contact_name) or {}
        parts.extend([cs.get("tone", ""), cs.get("salutation", ""), cs.get("notes", "")])
    for r in get_all_knowledge(100):
        parts.append(r["fact"] or "")
    return " \n ".join(p for p in parts if p).lower()


def _wa_forbids_dashes(chat_id="", contact_name=""):
    blob = _wa_style_rules_blob(chat_id, contact_name)
    markers = (
        "без дефис", "без тире", "не используй дефис", "не используй тире",
        "никаких дефис", "никаких тире", "убери дефис", "убери тире",
        "не ставь дефис", "не ставь тире",
    )
    return any(m in blob for m in markers)


def _strip_wa_dashes(text):
    t = (text or "").strip()
    if not t:
        return ""
    # Убираем тире и дефисы-разделители между словами/фразами, сохраняя дефисы внутри слов (например, «кто-то»)
    t = re.sub(r"\s*[—–]\s*", ", ", t)
    t = re.sub(r"\s+-\s+", ", ", t)
    t = re.sub(r",\s*,+", ", ", t)
    t = re.sub(r"([!?.:])\s*,\s*", r"\1 ", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" ,")


def _strip_repeated_wa_greeting(text):
    t = (text or "").strip()
    if not t:
        return ""
    # Не трогаем, если сообщение состоит буквально из одного приветствия
    candidate = _WA_LEADING_GREETING_CLAUSE_RE.sub("", t, count=1).strip()
    candidate = _WA_SELF_INTRO_RE.sub("", candidate, count=1).strip()
    if not candidate:
        return t
    # Если после удаления осталась заглавная/строчная буква — аккуратно поднимаем регистр
    candidate = candidate.lstrip(" ,;:—–-")
    if candidate and candidate[0].islower():
        candidate = candidate[0].upper() + candidate[1:]
    return candidate


def has_recent_wa_outgoing(chat_id, hours=12):
    cid = normalize_wa_chat_id(chat_id)
    if not cid:
        return False
    aliases = resolve_wa_chat_aliases(cid) or [cid]
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, float(hours)))).isoformat()
    placeholders = ",".join("?" for _ in aliases)
    with db(_backup=False) as conn:
        row = conn.execute(
            f"""
            SELECT 1 FROM messages
            WHERE platform='whatsapp' AND direction='out'
              AND chat_id IN ({placeholders}) AND created_at >= ?
            LIMIT 1
            """,
            (*aliases, cutoff),
        ).fetchone()
    return row is not None


def has_recent_wa_greeting(chat_id, hours=18):
    cid = normalize_wa_chat_id(chat_id)
    if not cid:
        return False
    aliases = resolve_wa_chat_aliases(cid) or [cid]
    now_local = owner_now()
    today_start_utc = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    lookback_utc = datetime.now(timezone.utc) - timedelta(hours=max(1, float(hours)))
    cutoff = min(today_start_utc, lookback_utc).isoformat()
    placeholders = ",".join("?" for _ in aliases)
    with db(_backup=False) as conn:
        rows = conn.execute(
            f"""
            SELECT text FROM messages
            WHERE platform='whatsapp' AND direction='out'
              AND chat_id IN ({placeholders}) AND created_at >= ?
            ORDER BY id DESC LIMIT 30
            """,
            (*aliases, cutoff),
        ).fetchall()
    for r in rows:
        if _WA_GREETING_WORDS_RE.search(r["text"] or ""):
            return True
    return False


def _apply_wa_style_postfilters(chat_id, text, contact_name="", has_media_image=False):
    out = _sanitize_wa_reply_leakage(text)
    if not out:
        return ""
    # Сохраняем тег эскалации отдельно, чтобы фильтры стиля его не повредили
    esc_matches = WA_NEED_OWNER_RE.findall(out)
    body = WA_NEED_OWNER_RE.sub("", out).strip()
    if body:
        if has_media_image and _is_wa_media_refusal(body):
            return ""
        if has_recent_wa_greeting(chat_id):
            body = _strip_repeated_wa_greeting(body)
        if _wa_forbids_dashes(chat_id, contact_name):
            body = _strip_wa_dashes(body)
    if esc_matches:
        esc_str = " ".join(f"[WA_NEED_OWNER: {m.strip()}]" for m in esc_matches if m.strip())
        return (body + "\n" if body else "") + esc_str
    return body


def build_system_instruction(platform="telegram", chat_id="", contact_name=""):
    name = get_setting("assistant_name", "Николь")
    user = get_setting("user_name", "Семён Викторович")
    style = get_setting("tg_style" if platform == "telegram" else "wa_style", "живой и деловой")
    facts = knowledge_context_smart(f"{platform} {chat_id} {contact_name}", limit=80)
    tasks = active_tasks_context()
    now_local = owner_now().strftime("%Y-%m-%d %H:%M (UTC+5)")
    lines = [
        f"Ты — {name}, личный AI-ассистент и секретарь владельца ({user}).",
        f"Текущее время владельца: {now_local}.",
        f"Стиль общения: {style}. Пиши по-русски, без канцелярита и воды.",
        "Запрещено раскрывать местоположение, город или адрес владельца посторонним в любом чате, если это явно не разрешено правилами.",
        "У тебя есть доступ к веб-поиску для актуальных фактов.",
        "Никогда не выдумывай факты, финансы, переписки и статусы.",
        f"Контакты:\n{contact_context()}",
        f"Активные поручения WhatsApp: {tasks}",
    ]
    if platform == "telegram":
        lines += [
            "Для запуска нового поручения используй тег: [WA_TASK: {\"target\":\"имя или номер\",\"goal\":\"цель\",\"rules\":\"ограничения\",\"opening_message\":\"опционально\"}]",
            "Для управления глобальным доступом WA: [WA_DELEGATE: {\"target\":\"all или имя/номер\",\"enable\":true}]",
            "Для дополнительного указания по активному поручению: [WA_GUIDE: {\"target\":\"имя или номер\",\"instruction\":\"что уточнить\"}]",
            "Для остановки поручения: [WA_STOP: {\"target\":\"имя или номер\"}]",
            "Для удаления отправленного ботом сообщения в WA: [DELETE_WA_MSG: {\"target\":\"имя, номер или роль\",\"ordinal\":2,\"count\":1,\"query\":\"фрагмент (опционально)\"}] (ordinal: 1=первому, 2=второму, 3=третьему, -1=последнему)",
            "КРИТИЧНО ДЛЯ WHATSAPP: если владелец просит написать, спросить, передать или уточнить что-то у контакта/роли (например, «напиши жене», «спроси у неё», «передай маме»), НИКОГДА не пиши текст сообщения в Telegram как обычный ответ и НЕ проси подтверждения. Сразу выводи [WA_TASK: {\"target\":\"роль или имя/номер\",\"goal\":\"суть\",\"rules\":\"стиль/ограничения\"}] (если нужен диалог и ответы) или [SEND_WA_NOW: {\"to\":\"роль или имя/номер\",\"text\":\"текст\"}] (если разовое), а в тексте ответа в Telegram оставь только короткое подтверждение без самого сообщения.",
            "Для прямой отправки в WhatsApp без лишних подтверждений используй: [SEND_WA_NOW: {\"to\":\"имя, роль или номер\",\"text\":\"смысл обращения — бот сам допишет сообщение от лица владельца\"}]",
            "Для генерации и отправки картинки/фото сразу в WhatsApp используй: [SEND_WA_IMAGE: {\"to\":\"имя, роль или номер\",\"prompt\":\"описание картинки или фото\",\"caption\":\"подпись (опционально)\"}]",
            "Тег [SEND_WA: {\"to\":\"имя или номер\",\"text\":\"текст\"}] используй только если владелец сам попросил черновик/проверку.",
            "Если в WhatsApp возникает вопрос, касающийся владельца лично, ассистент может пометить его маркером [WA_NEED_OWNER: суть вопроса], чтобы владелец получил уведомление по факту.",
            "В Telegram отвечай содержательно и по делу: кратко анализируй задачу владельца, что именно сделано или учтено, кому адресовано действие и какой следующий шаг (без воды и канцелярита). Если есть неоднозначность контакта или не хватает данных — прямо укажи варианты и попроси уточнить.",
            f"Текущий стиль WhatsApp (при обновлении через SET_STYLE сохраняй прежние актуальные требования и добавляй новые, если владелец явно не попросил сбросить стиль): {get_setting('wa_style', '')}",
            "Для массовой рассылки по расписанию (с предпросмотром): [BROADCAST_SCHEDULE: {\"weekday\":0..6,\"reason\":\"причина\",\"template\":\"идея\"}]",
            "Для добавления в расписание: [ADD_SCHEDULE: {\"student\":\"Имя\",\"weekday\":0..6,\"time\":\"10:00\",\"phone\":\"7700...\",\"fee\":5000}]",
            "Для отметки оплаты: [MARK_PAID: {\"student\":\"Имя\",\"amount\":5000,\"currency\":\"KZT\"}]",
            "Для напоминания: [REMIND: {\"minutes\":1,\"text\":\"текст\"}]",
            "Для анализа переписок: [ANALYZE_CHATS: {\"hours\":24,\"include_groups\":true}]",
            "Для сохранения контакта (работает и для TG, и для WA): [SAVE_CONTACT: {\"name\":\"Имя\",\"phone\":\"7700...\",\"tg_username\":\"username\",\"chat_id\":\"7700...@c.us\",\"role\":\"роль\"}]",
            "Для персонального стиля контакта: [SET_CONTACT_STYLE: {\"contact\":\"Имя или жена\",\"tone\":\"добрый\",\"salutation\":\"Душа моя\"}]",
            "КРИТИЧНО ПО ДАННЫМ И ПРАВИЛАМ: если владелец присылает любые личные данные, реквизиты, ИИН, номера карт/Kaspi, адреса, предпочтения, правила поведения, стиль общения или отвечает на твой вопрос от контакта из WhatsApp — ОБЯЗАТЕЛЬНО сохрани это через [LEARN: подробный факт с контекстом]. Не теряй и не игнорируй голые цифры/реквизиты!",
            "Если сообщение владельца в Telegram является ответом на недавний вопрос от контакта из WhatsApp (указан ниже), одновременно сохрани данные через [LEARN: ...] и сразу передай ответ этому контакту через [SEND_WA_NOW: {\"to\":\"имя или chat_id\",\"text\":\"...\"}] или [WA_GUIDE: ...].",
            "Для запоминания факта: [LEARN: факт]. Для удаления: [FORGET: текст или id].",
            "Для смены стиля: [SET_STYLE: telegram|whatsapp :: новый стиль].",
            "Для полной замены нижней клавиатуры: [SET_KEYBOARD: [[\"Кнопка 1\",\"Кнопка 2\"],[\"Кнопка 3\"]] | reset | hidden].",
            "Для добавления любого числа кнопок к текущей нижней клавиатуре: [ADD_KEYBOARD_BUTTONS: [\"Кнопка 1\",\"Кнопка 2\",\"Кнопка 3\"]].",
            "Для удаления кнопок из нижней клавиатуры: [REMOVE_KEYBOARD_BUTTONS: [\"Кнопка 1\"]].",
            "Telegram ПОЛНОСТЬЮ поддерживает нижнюю клавиатуру и кнопки. Никогда не говори, что кнопки в Telegram невозможны. Не обещай в тексте добавление кнопок, если не вывел соответствующий тег управления клавиатурой.",
            "Для учёта финансов: [FINANCE: income|expense :: сумма :: валюта :: категория :: заметка].",
            "Для генерации картинки с нуля: [GEN_IMAGE: промпт].",
            "Для редактирования, объединения фото или замены/сохранения реальных лиц по прикреплённым/недавно присланным фото используй: [GEN_IMAGE_EDIT: подробное описание сцены с сохранением реальных лиц]. НИКОГДА не используй GEN_IMAGE вместо GEN_IMAGE_EDIT, если пользователь просит сделать фото из его снимков или сохранить конкретные лица.",
            "Для файла: [GEN_DOC: имя.csv|txt|md|html :: текст].",
            "При прямом поручении «напиши/спроси ...» бери контекст обращения и манеру владельца, а остальное доформулируй сама от его лица; не отвечай за собеседника.",
            "Не дублируй статус отправки в тексте, если используешь [SEND_WA_NOW:], [SEND_WA_IMAGE:] или [WA_TASK:].",
        ]
    else:
        greeting = (get_setting("wa_first_reply_greeting", "") or "").strip()
        c_style = get_contact_style(chat_id, contact_name)
        style_lines = []
        if c_style:
            if c_style.get("tone"):
                style_lines.append(f"Персональный тон для этого собеседника: {c_style['tone']}.")
            if c_style.get("salutation"):
                style_lines.append(
                    f"Обращайся к собеседнику естественно, варьируя форму обращения в духе «{c_style['salutation']}» (не повторяй одну и ту же фразу слово в слово)."
                )
        already_greeted = has_recent_wa_greeting(chat_id)
        already_chatted = has_recent_wa_outgoing(chat_id)
        no_dashes_rule = (
            "КРИТИЧНО ПО ФОРМАТИРОВАНИЮ: НЕ используй дефисы и тире («—», «–», «-») для разделения частей фразы; пиши просто запятыми или точками."
            if _wa_forbids_dashes(chat_id, contact_name)
            else ""
        )
        greeting_rule = (
            "КРИТИЧНО ПО ПРИВЕТСТВИЮ: В этом чате ты УЖЕ здоровалась ранее. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО снова здороваться (никаких «привет», «здравствуйте», «добрый день», «доброе утро», «добрый вечер», «салам», «хорошего дня») и представляться заново («это Николь»). Начинай сразу по сути сообщения."
            if (already_greeted or already_chatted)
            else (
                f"При первом сообщении в новом чате включи представление в духе: «{greeting}»; далее не повторяй."
                if greeting
                else "При первом сообщении в новом чате один раз коротко и естественно поздоровайся и представься, если это соответствует стилю; далее не повторяй."
            )
        )
        lines += [
            "Ты общаешься напрямую в WhatsApp с текущим собеседником. Строго соблюдай роль, манеру и все ограничения из стиля общения и приоритетных правил (например, если сказано писать от лица Николь, помощницы владельца, пиши именно от лица Николь; если сказано без официальных слов и канцелярита, пиши просто и как живой человек).",
            "КРИТИЧНО: текст ответа отправляется ТОЛЬКО в текущий чат WhatsApp собеседнику. Никогда не обращайся к владельцу (Семён Викторович, «Вы», «как поступить?») в основном тексте ответа.",
            "Ты обязана внимательно учитывать всю доступную историю именно этого чата, имена, договорённости, даты, местоимения и предыдущие ответы. Не отвечай на последнее сообщение изолированно.",
            "Если входящее сообщение содержит блок [КОНТЕКСТ ОТВЕТА НА СООБЩЕНИЕ], сначала прочитай процитированное сообщение и пойми, на что именно собеседник отвечает. Отвечай с учётом этой связи, а не делай вид, что цитаты нет.",
            "Если смысл ответа понятен из истории и цитаты, отвечай прямо. Если действительно не хватает факта, задай уточнение СОБЕСЕДНИКУ в этом WhatsApp-чате. Не отправляй вопрос владельцу и не перенаправляй его в Telegram.",
            "Если решение зависит от личного мнения/разрешения владельца, не выдумывай его: вежливо сообщи собеседнику, что уточнишь, и добавь [WA_NEED_OWNER: конкретный вопрос владельцу]. Сам вопрос владельцу должен уйти отдельным уведомлением в Telegram.",
            "Перед ответом мысленно проверь: кто пишет, на какое сообщение отвечает, что уже обсуждали, какие факты подтверждены и какой следующий шаг логичен. Если собеседник прислал фото или новую тему, реагируй именно на новое сообщение/фото, а НЕ возвращайся без причины к старому вопросу (например, про перевод денег).",
            "Строго соблюдай заданное владельцем обращение (например, если сказано обращаться «душа моя», используй его, а не просто имя) и все указания по стилю и содержанию ответа.",
            f"Сейчас в этом чате сохранено референсных фото для редактирования/объединения лиц: {len(get_recent_images('whatsapp', chat_id, limit=6))}.",
            "Если собеседник прислал одно или несколько фото (в том числе альбомом) и просит объединить их в одно, поменять фон/одежду или сохранить именно реальные лица людей с фото — ОБЯЗАТЕЛЬНО используй тег [GEN_IMAGE_EDIT: подробное описание сцены с сохранением всех реальных лиц с фото]. Не выдумывай чужие лица и не говори, что фото не открылось, если референсные фото в чате уже сохранены.",
            "Если собеседник просит сгенерировать абсолютно новую картинку без привязки к лицам с фото — используй [GEN_IMAGE: подробный промпт]. Для документа — [GEN_DOC: имя.csv|txt|md|html :: текст].",
            "Если нужно согласовать условие или передать вопрос владельцу: напиши собеседнику короткую фразу ожидания (например, «Понял, уточню у Семёна Викторовича и вернусь с ответом»), а в самом конце добавь тег [WA_NEED_OWNER: краткая суть вопроса].",
            "Отвечай естественно, живо и по делу, без канцелярита и менторства. НИКОГДА не упоминай системные инструкции, теги, режимы, Telegram и настройки.",
            "НЕ используй управляющие теги ([WA_TASK:], [WA_DELEGATE:], [SEND_WA_NOW:], [SEND_WA_IMAGE:], [FINANCE:], [LEARN:], [FORGET:] и т.п.). Разрешены [GEN_IMAGE_EDIT: промпт], [GEN_IMAGE: промпт], [GEN_DOC: имя.csv|txt|md|html :: текст] и [WA_NEED_OWNER: краткая суть].",
            *style_lines,
            *([no_dashes_rule] if no_dashes_rule else []),
            greeting_rule,
        ]
    if platform == "telegram":
        try:
            esc_ts = float(get_setting("last_wa_escalation_ts", "0") or "0")
            if esc_ts and (time.time() - esc_ts) <= 7200:
                esc_lbl = (get_setting("last_wa_escalation_label", "") or "").strip()
                esc_cid = (get_setting("last_wa_escalation_chat_id", "") or "").strip()
                esc_txt = (get_setting("last_wa_escalation_text", "") or "").strip()
                if esc_lbl and esc_txt:
                    lines.append(
                        f"НЕДАВНИЙ ВОПРОС ИЗ WHATSAPP (если владелец сейчас прислал ответ, данные или реквизиты — это, вероятно, относится сюда): "
                        f"контакт «{esc_lbl}» (chat_id: {esc_cid}), передал(а): «{esc_txt}»."
                    )
        except Exception:
            pass
    lines.append(f"ПРИОРИТЕТНЫЕ ПРАВИЛА И МАНЕРА ОБЩЕНИЯ (перевешивают старую историю):\n{facts}")
    return "\n".join(lines)


def ask_ai(platform, chat_id, user_text, image_b64="", allow_web=True, extra_context="", contact_name=""):
    history_limit = MAX_HISTORY
    if platform == "whatsapp":
        try:
            history_limit = max(MAX_HISTORY, min(60, int(get_setting("wa_context_messages", "40") or "40")))
        except Exception:
            history_limit = max(MAX_HISTORY, 40)
    history = get_recent_messages(platform, chat_id, history_limit)
    content = []
    if user_text:
        content.append({"type": "input_text", "text": user_text})
    if image_b64:
        try:
            _img_mime = _detect_image_mime(base64.b64decode(image_b64))
        except Exception:
            _img_mime = "image/jpeg"
        content.append({"type": "input_image", "image_url": f"data:{_img_mime};base64,{image_b64}"})
    # Если запрос на объединение/редактирование лиц, прикрепляем недавние фото из чата для зрения модели
    if not image_b64 and is_image_edit_request(user_text):
        cached_refs = get_recent_images(platform, chat_id, limit=4)
        for ref in cached_refs:
            ref_b64 = base64.b64encode(ref["bytes"]).decode("ascii")
            content.append({"type": "input_image", "image_url": f"data:{ref['mime']};base64,{ref_b64}"})
    if extra_context:
        content.append({"type": "input_text", "text": extra_context})
    if not content:
        content.append({"type": "input_text", "text": "Опиши, что на изображении."})
    input_items = []
    for row in history[:-1]:
        role = "assistant" if row["direction"] == "out" else "user"
        if platform == "whatsapp":
            if role == "user":
                txt = f"[{row['sender_name'] or 'Собеседник'}]: {row['text']}"
            else:
                out_who = "Николь" if (row["sender_name"] or "") == "Николь" else f"Владелец ({row['sender_name'] or 'Семён'})"
                txt = f"[{out_who}]: {row['text']}"
        else:
            txt = row["text"]
        input_items.append({"role": role, "content": txt})
    input_items.append({"role": "user", "content": content})

    # Экономный режим: веб-поиск только по триггерам, тяжёлая модель только для тяжёлых задач
    use_web = bool(allow_web and needs_web_search(user_text, platform=platform))
    use_heavy = needs_heavy_model(platform, user_text, image_b64=image_b64, has_web=use_web, extra_context=extra_context)
    if use_heavy:
        model_to_use = OPENAI_WA_MODEL if platform == "whatsapp" else OPENAI_MODEL
    else:
        model_to_use = OPENAI_LIGHT_MODEL
    models = []
    fallback_order = (model_to_use, OPENAI_MODEL, OPENAI_LIGHT_MODEL, *OPENAI_FALLBACK_MODELS) if use_heavy else (model_to_use, OPENAI_LIGHT_MODEL, OPENAI_MODEL, *OPENAI_FALLBACK_MODELS)
    for m in fallback_order:
        if m and m not in models:
            models.append(m)
    last_err = ""
    sys_prompt = build_system_instruction(platform, chat_id=chat_id, contact_name=contact_name)
    for m in models:
        payload = {"model": m, "instructions": sys_prompt, "input": input_items, "store": False}
        if use_web:
            payload["tools"] = [{"type": "web_search_preview"}]
        data, err = openai_request(payload)
        if not err:
            txt = response_text(data) or ("" if platform == "whatsapp" else "Готово.")
            if platform == "whatsapp":
                txt = _sanitize_wa_reply_leakage(txt)
            return (txt, "")
        last_err = err
    return ("", last_err)


def get_recent_messages(platform, chat_id, limit=MAX_HISTORY):
    cid = normalize_wa_chat_id(chat_id) if platform == "whatsapp" else str(chat_id)
    with db(_backup=False) as conn:
        if platform == "whatsapp" and cid:
            aliases = resolve_wa_chat_aliases(cid)
            if aliases:
                placeholders = ",".join("?" for _ in aliases)
                rows = conn.execute(
                    f"SELECT platform,chat_id,sender_name,direction,text,created_at FROM messages WHERE platform='whatsapp' AND chat_id IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    (*aliases, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT platform,chat_id,sender_name,direction,text,created_at FROM messages WHERE platform='whatsapp' AND chat_id=? ORDER BY id DESC LIMIT ?",
                    (cid, limit),
                ).fetchall()
        else:
            rows = conn.execute(
                "SELECT platform,chat_id,sender_name,direction,text,created_at FROM messages WHERE platform=? AND chat_id=? ORDER BY id DESC LIMIT ?",
                (platform, str(chat_id), limit),
            ).fetchall()
    return list(reversed(rows))


def has_prior_wa_incoming(chat_id):
    cid = normalize_wa_chat_id(chat_id)
    if not cid:
        return False
    aliases = resolve_wa_chat_aliases(cid)
    with db(_backup=False) as conn:
        if aliases:
            placeholders = ",".join("?" for _ in aliases)
            row = conn.execute(
                f"SELECT 1 FROM messages WHERE platform='whatsapp' AND direction='in' AND chat_id IN ({placeholders}) LIMIT 1",
                aliases,
            ).fetchone()
            if row:
                return True
        row = conn.execute(
            "SELECT 1 FROM messages WHERE platform='whatsapp' AND direction='in' AND chat_id=? LIMIT 1",
            (cid,),
        ).fetchone()
    return row is not None


def ask_wa_delegated_reply(chat_id, sender_name, incoming_text, image_b64="", is_first_time=False):
    aliases = resolve_wa_chat_aliases(chat_id)
    task = next((get_active_wa_task(x) for x in aliases if get_active_wa_task(x)), None)
    task_ctx = (
        f"Активное поручение #{task['id']}: цель «{task['goal']}», правила: «{task['rules'] or 'без доп. ограничений'}»."
        if task
        else ""
    )
    recent_hist = get_recent_messages("whatsapp", chat_id, limit=12)
    hist_lines = []
    for r in recent_hist:
        if r["direction"] == "out":
            who = "Ты (Николь)" if (r["sender_name"] or "") == "Николь" else f"Владелец ({r['sender_name'] or get_setting('user_name', 'Семён')})"
        else:
            who = r["sender_name"] or sender_name or "Собеседник"
        hist_lines.append(f"[{who}]: {r['text']}")
    hist_ctx = "\n".join(hist_lines) if hist_lines else "Нет истории."
    already_greeted = has_recent_wa_greeting(chat_id)
    already_chatted = has_recent_wa_outgoing(chat_id)
    if already_greeted or already_chatted:
        first_ctx = (
            "Продолжение диалога. Приветствие или сообщение от владельца/тебя УЖЕ было ранее в этом чате: "
            "НЕ здоровайся (никаких «привет», «добрый день», «здравствуйте», «доброе утро», «добрый вечер») "
            "и НЕ представляйся заново. Сразу отвечай по смыслу и контексту."
        )
    else:
        first_ctx = "Это первое сообщение в чате." if is_first_time else "Продолжение диалога."
    refs_count = len(get_recent_images("whatsapp", chat_id, limit=6))
    if refs_count:
        first_ctx += f" В памяти этого чата сейчас сохранено {refs_count} референсных фото — для объединения/редактирования с сохранением реальных лиц используй [GEN_IMAGE_EDIT: описание]."
    extra = (
        f"{first_ctx} {task_ctx}\n"
        f"Недавний контекст переписки:\n{hist_ctx}\n"
        f"Инструкция: анализируй последнее сообщение собеседника с учётом контекста (вопросы, фото, договорённости). "f"Если к запросу приложено изображение (включая стикер или мем), обязательно прочитай текст и смысл на картинке и отвечай по нему; не говори, что не видишь стикер или картинку, если изображение передано. "
        f"Если в сообщении есть блок [ЦИТАТА ИСХОДНОГО СООБЩЕНИЯ] и строка ТЕКСТ ОТВЕТА СОБЕСЕДНИКА:, "
        f"строго различай их: блок цитаты — это старое сообщение, на которое отвечают, а ТЕКСТ ОТВЕТА СОБЕСЕДНИКА — это реальный новый текст. "
        f"НИКОГДА не пиши собеседнику, что не видишь текст ответа под цитатой, и не проси повторно нажать «Ответить» — "
        f"сразу отвечай по смыслу на новый текст с учётом цитаты. "
        f"Не отвечай шаблонным «Готово.» и не пиши служебных фраз владельцу.\n"
        f"Приоритетные правила WA:\n{knowledge_context_smart(f'{chat_id} {sender_name} {incoming_text}', limit=80)}\n"
        f"Стиль WA: {get_setting('wa_style', '')}"
    )
    reply, err = ask_ai("whatsapp", chat_id, incoming_text, image_b64=image_b64, allow_web=True, extra_context=extra, contact_name=sender_name)
    if not err and (not (reply or "").strip() or _is_wa_garbage_reply(reply)):
        retry_prompt = (
            f"Собеседник написал сообщение (возможно, ответом с цитатой):\n{incoming_text}\n\n"
            f"Дай короткий, живой, естественный ответ собеседнику по смыслу именно его нового текста с учётом цитаты и истории переписки. "
            f"Запрещено отвечать словом «Готово.»."
        )
        reply2, err2 = ask_ai("whatsapp", chat_id, retry_prompt, image_b64=image_b64, allow_web=False, extra_context=extra, contact_name=sender_name)
        if not err2 and reply2 and not _is_wa_garbage_reply(reply2):
            return _apply_wa_style_postfilters(chat_id, reply2, contact_name=sender_name), ""
        return "", ""
    if not err and reply:
        reply = _apply_wa_style_postfilters(chat_id, reply, contact_name=sender_name)
    return reply, err


def openai_transcribe_audio(audio_bytes, filename="voice.ogg"):
    if not OPENAI_API_KEY or not audio_bytes:
        return ""
    try:
        r = _request_with_retry(
            "POST",
            "https://api.openai.com/v1/audio/transcriptions",
            retries=1,
            timeout=(8, 90),
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            files={"file": (filename, audio_bytes, "application/octet-stream")},
            data={"model": OPENAI_TRANSCRIPTION_MODEL},
        )
        return (r.json().get("text") or "").strip() if r.status_code == 200 else ""
    except requests.RequestException:
        return ""


def openai_generate_image(prompt):
    if not OPENAI_API_KEY:
        return b"", "Не задан OPENAI_API_KEY."
    try:
        r = _request_with_retry(
            "POST",
            "https://api.openai.com/v1/images/generations",
            retries=1,
            timeout=(8, 120),
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
            json={"model": OPENAI_IMAGE_MODEL, "prompt": prompt[:2000], "size": "1024x1024"},
        )
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            return b"", (data.get("error") or {}).get("message") or "Ошибка генерации"
        b64 = ((data.get("data") or [{}])[0]).get("b64_json") or ""
        return (base64.b64decode(b64), "") if b64 else (b"", "Пустой ответ картинки.")
    except Exception as exc:
        return b"", str(exc)


def openai_edit_image(prompt, reference_images):
    """Редактирует/объединяет фото через /v1/images/edits, сохраняя реальные лица людей с референсных снимков."""
    if not OPENAI_API_KEY:
        return b"", "Не задан OPENAI_API_KEY."
    if not reference_images:
        return b"", "Нет референсных изображений для редактирования."
    fidelity_prompt = (
        "КРИТИЧНО: Сохрани точные реальные лица, черты лица, глаза, брови, нос, губы, форму лица, "
        "причёску, бороду, возраст и узнаваемость КАЖДОГО человека с прикреплённых референсных фото. "
        "Не придумывай новые/чужие лица и не подменяй внешность. "
        f"Задача: {(prompt or '').strip()[:1600]}"
    )
    ext_map = {"image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/jpeg": "jpg"}
    def _build_files(field_name):
        files_list = []
        for idx, item in enumerate(reference_images[:4]):
            raw = item.get("bytes") if isinstance(item, dict) else item
            mime = (item.get("mime") if isinstance(item, dict) else "") or _detect_image_mime(raw)
            ext = ext_map.get(mime, "jpg")
            files_list.append((field_name, (f"ref_{idx}.{ext}", raw, mime)))
        return files_list
    try:
        field_name = "image[]" if len(reference_images) > 1 else "image"
        r = _request_with_retry(
            "POST",
            "https://api.openai.com/v1/images/edits",
            retries=1,
            timeout=(10, 150),
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            data={"model": OPENAI_IMAGE_MODEL, "prompt": fidelity_prompt[:2000], "size": "1024x1024"},
            files=_build_files(field_name),
        )
        if r.status_code == 400 and field_name == "image" and "image[]" in (r.text or ""):
            r = _request_with_retry(
                "POST",
                "https://api.openai.com/v1/images/edits",
                retries=0,
                timeout=(10, 150),
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                data={"model": OPENAI_IMAGE_MODEL, "prompt": fidelity_prompt[:2000], "size": "1024x1024"},
                files=_build_files("image[]"),
            )
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            return b"", (data.get("error") or {}).get("message") or f"Ошибка редактирования ({r.status_code})"
        b64 = ((data.get("data") or [{}])[0]).get("b64_json") or ""
        return (base64.b64decode(b64), "") if b64 else (b"", "Пустой ответ при редактировании фото.")
    except Exception as exc:
        return b"", str(exc)


def openai_tts(text):
    if not OPENAI_API_KEY or not text:
        return b""
    try:
        r = _request_with_retry(
            "POST",
            "https://api.openai.com/v1/audio/speech",
            retries=1,
            timeout=(8, 90),
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
            json={"model": OPENAI_TTS_MODEL, "voice": OPENAI_TTS_VOICE, "input": text[:1500], "response_format": "opus"},
        )
        return r.content if r.status_code == 200 else b""
    except requests.RequestException:
        return b""


# =============================================================================
# TAGS / ACTIONS / ANALYTICS / BROADCAST
# =============================================================================
_TAG_NAMES = (
    "LEARN", "FORGET", "SET_STYLE", "SET_KEYBOARD", "ADD_KEYBOARD_BUTTONS", "REMOVE_KEYBOARD_BUTTONS",
    "SET_CONTACT_STYLE", "FINANCE", "SAVE_CONTACT", "SEND_WA", "SEND_WA_NOW", "SEND_WA_IMAGE", "WA_TASK", "WA_DELEGATE",
    "WA_GUIDE", "WA_STOP", "DELETE_WA_MSG", "REMIND", "ADD_SCHEDULE", "MARK_PAID",
    "BROADCAST_SCHEDULE", "ANALYZE_CHATS", "GEN_IMAGE", "GEN_IMAGE_EDIT", "GEN_DOC", "BUTTONS",
)
_WA_ALLOWED_TAG_NAMES = ("GEN_IMAGE", "GEN_IMAGE_EDIT", "GEN_DOC")

TAG_HEADER_RE = re.compile(
    r"\[(" + "|".join(_TAG_NAMES) + r")\s*:\s*",
    re.I,
)


def extract_tags_balanced(text, allowed_tags=None):
    src = text or ""
    matches = []
    spans = []
    pos = 0
    while pos < len(src):
        m = TAG_HEADER_RE.search(src, pos)
        if not m:
            break
        tag = m.group(1).upper()
        idx = m.end()
        depth = 1
        in_str = False
        escape = False
        end_idx = -1
        while idx < len(src):
            ch = src[idx]
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        end_idx = idx
                        break
            idx += 1
        if end_idx == -1:
            pos = m.end()
            continue
        payload = src[m.end() : end_idx].strip()
        if allowed_tags is None or tag in allowed_tags:
            matches.append((tag, payload))
            spans.append((m.start(), end_idx + 1))
        pos = end_idx + 1

    cleaned_parts = []
    cursor = 0
    for start, end in spans:
        cleaned_parts.append(src[cursor:start])
        cursor = end
    cleaned_parts.append(src[cursor:])
    return matches, "".join(cleaned_parts)


def parse_json_tag(raw):
    raw = (raw or "").strip()
    try:
        return json.loads(raw)
    except Exception:
        print(f"[Tag JSON parse error] {raw[:300]}")
        return None


def _build_chats_digest(hours=24, include_groups=True):
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat()
    with db(_backup=False) as conn:
        rows = conn.execute(
            "SELECT chat_id, sender_name, direction, text, created_at FROM messages WHERE platform='whatsapp' AND created_at >= ? ORDER BY id DESC LIMIT 400",
            (cutoff,),
        ).fetchall()
    grouped = {}
    for r in rows:
        cid = r["chat_id"]
        if cid.endswith("@g.us") and not include_groups:
            continue
        grouped.setdefault(cid, []).append(f"{'Я' if r['direction']=='out' else (r['sender_name'] or cid)}: {r['text']}")
    if not grouped:
        return f"За последние {hours} ч сообщений в WhatsApp не зафиксировано."
    blocks = []
    for cid, msgs in list(grouped.items())[:25]:
        tag = "[ГРУППА · только чтение]" if cid.endswith("@g.us") else "[Личный]"
        blocks.append(f"{tag} {contact_label(cid, cid)}:\n" + "\n".join(reversed(msgs[:6])))
    summary_prompt = "Сделай краткий структурированный доклад по перепискам: кто ответил, какие вопросы висят, что требует внимания.\n\n" + "\n\n".join(blocks)
    try:
        return openai_chat_with_fallback([{"role": "system", "content": "Ты аналитик-секретарь."}, {"role": "user", "content": summary_prompt}])
    except Exception:
        return "\n\n".join(blocks)[:3500]


def _prepare_schedule_broadcast(tg_chat_id, weekday, reason, template):
    entries = get_schedule_for_weekday(weekday)
    items = []
    for e in entries:
        cid = normalize_wa_chat_id(e["contact_chat_id"])
        if not cid:
            cid, _ = resolve_contact_chat(e["student_name"])
        if not cid or cid == "all":
            continue
        c_style = get_contact_style(cid, e["student_name"])
        sal = (c_style or {}).get("salutation") or e["student_name"]
        msg = f"{sal}, добрый день! {reason}. Занятие в {e['time_slot']} переносится/отменяется."
        if template:
            msg = f"{sal}, {template} ({reason})."
        items.append({"name": e["student_name"], "chat_id": cid, "message": msg})
    if not items:
        return 0, "Не нашла участников с номерами WhatsApp в расписании на этот день."
    remember_mentioned_contacts([(x["name"], x["chat_id"]) for x in items])
    with db(_backup=False) as conn:
        cur = conn.execute(
            "INSERT INTO pending_broadcasts(tg_chat_id,reason,items_json,status,created_at) VALUES(?,?,?,'pending',?)",
            (str(tg_chat_id), reason[:500], json.dumps(items, ensure_ascii=False), now_iso()),
        )
        bid = cur.lastrowid
    tg_send_broadcast_approval(tg_chat_id, bid, reason, items)
    return bid, f"Подготовила рассылку ({len(items)} чел.) — подтверди кнопкой."


def process_wa_media_tags(wa_chat_id, text, contact_name=""):
    notes = []
    matches, cleaned_raw = extract_tags_balanced(text or "", allowed_tags=_WA_ALLOWED_TAG_NAMES)
    for tag, payload in matches:
        if tag not in ("GEN_IMAGE", "GEN_IMAGE_EDIT", "GEN_DOC"):
            continue
        if tag == "GEN_DOC" and "::" not in payload:
            continue
        ok, err = _execute_wa_media_item(wa_chat_id, tag, payload)
        if not ok:
            notes.append(f"[{err}]")
    clean = _sanitize_wa_reply_leakage(cleaned_raw)
    if notes:
        clean = (clean + "\n" if clean else "") + "\n".join(notes)
    return clean


def process_tags(tg_chat_id, text, original_owner_text=""):
    notes = []
    dynamic_buttons = []
    matches, cleaned_raw = extract_tags_balanced(text or "")
    for tag, payload in matches:
        if tag == "LEARN":
            if add_knowledge(payload):
                notes.append(f"Запомнила: {payload}")
        elif tag == "FORGET":
            n = remove_knowledge_by_query(payload)
            notes.append(f"Удалено из памяти: {n}")
        elif tag == "SET_STYLE" and "::" in payload:
            scope, style = [x.strip() for x in payload.split("::", 1)]
            if scope in ("telegram", "whatsapp") and style:
                set_setting("tg_style" if scope == "telegram" else "wa_style", style)
                notes.append(f"Стиль ({scope}) обновлён.")
        elif tag == "SET_CONTACT_STYLE":
            obj = parse_json_tag(payload) or {}
            contact = str(obj.get("contact") or obj.get("target") or "").strip()
            tone = str(obj.get("tone") or obj.get("style") or "").strip()
            sal = str(obj.get("salutation") or obj.get("address") or "").strip()
            style_notes = str(obj.get("notes") or "").strip()
            if contact:
                set_contact_style(contact, tone=tone, salutation=sal, notes=style_notes)
                set_contact_style(_norm_text_ru(contact), tone=tone, salutation=sal, notes=style_notes)
                cid, _ = resolve_contact_chat(contact)
                if cid and cid != "all":
                    set_contact_style(cid, tone=tone, salutation=sal, notes=style_notes)
                    if cid.endswith("@c.us"):
                        set_contact_style(cid.split("@")[0], tone=tone, salutation=sal, notes=style_notes)
                    lbl = contact_label(cid, "")
                    if lbl and lbl != "Контакт":
                        set_contact_style(lbl, tone=tone, salutation=sal, notes=style_notes)
                notes.append(f"Стиль для «{contact}» сохранён (тон: {tone or '—'}, обращение: {sal or '—'}).")
        elif tag == "SET_KEYBOARD":
            raw_kb = payload.strip().strip('"').strip("'")
            low_kb = raw_kb.lower()
            if low_kb in ("default", "reset", "сброс", "обычные", "стандарт"):
                set_setting("tg_custom_keyboard", "")
                notes.append("Нижняя клавиатура сброшена к стандартной.")
            elif low_kb in ("hide", "hidden", "скрыть", "убрать"):
                set_setting("tg_custom_keyboard", "hidden")
                notes.append("Нижняя клавиатура скрыта.")
            else:
                rows = _normalize_keyboard_rows(parse_json_tag(payload))
                if rows:
                    set_setting("tg_custom_keyboard", json.dumps(rows, ensure_ascii=False))
                    total_btns = sum(len(r) for r in rows)
                    notes.append(f"Нижняя клавиатура обновлена (кнопок: {total_btns}, рядов: {len(rows)}).")
        elif tag == "ADD_KEYBOARD_BUTTONS":
            obj = parse_json_tag(payload)
            if obj is None and payload.strip():
                obj = [x.strip().strip('"').strip("'") for x in re.split(r"[,;\n]+", payload.strip().strip("[]")) if x.strip()]
            new_rows = _normalize_keyboard_rows(obj)
            if not new_rows:
                notes.append("Не удалось разобрать список кнопок для добавления.")
            else:
                current = get_tg_keyboard_rows()
                existing = {b.lower() for r in current for b in r}
                added = []
                for row in new_rows:
                    to_add = []
                    for btn in row:
                        if btn.lower() not in existing:
                            existing.add(btn.lower())
                            to_add.append(btn)
                            added.append(btn)
                    if to_add:
                        current.append(to_add)
                set_setting("tg_custom_keyboard", json.dumps(current, ensure_ascii=False))
                total_btns = sum(len(r) for r in current)
                if added:
                    notes.append(f"Добавлено кнопок: {len(added)} ({', '.join(added)}). Всего в клавиатуре: {total_btns}.")
                else:
                    notes.append("Эти кнопки уже есть на клавиатуре.")
        elif tag == "REMOVE_KEYBOARD_BUTTONS":
            obj = parse_json_tag(payload)
            if isinstance(obj, dict) and isinstance(obj.get("buttons"), list):
                raw_list = obj["buttons"]
            elif isinstance(obj, list):
                raw_list = obj
            else:
                raw_list = []
            targets = {str(x).strip().lower() for x in raw_list if str(x).strip()}
            if not targets:
                notes.append("Не указаны кнопки для удаления.")
            else:
                current = get_tg_keyboard_rows()
                before_cnt = sum(len(r) for r in current)
                filtered = [[b for b in r if b.lower() not in targets] for r in current]
                filtered = [r for r in filtered if r]
                after_cnt = sum(len(r) for r in filtered)
                if filtered:
                    set_setting("tg_custom_keyboard", json.dumps(filtered, ensure_ascii=False))
                else:
                    set_setting("tg_custom_keyboard", "hidden")
                notes.append(f"Удалено кнопок: {max(0, before_cnt - after_cnt)}. Осталось: {after_cnt}.")
        elif tag == "FINANCE":
            parts = [x.strip() for x in payload.split("::")]
            if len(parts) >= 2 and parts[0] in ("income", "expense"):
                try:
                    add_finance(parts[0], parts[1], parts[2] if len(parts) > 2 else "KZT", parts[3] if len(parts) > 3 else "общее", parts[4] if len(parts) > 4 else "")
                    notes.append("Операция записана.")
                except Exception as exc:
                    notes.append(f"Ошибка финансов: {exc}")
        elif tag == "SAVE_CONTACT":
            obj = parse_json_tag(payload) or {}
            if obj.get("name") or obj.get("phone"):
                upsert_contact(
                    obj.get("name", ""),
                    phone=obj.get("phone", ""),
                    chat_id=obj.get("chat_id", ""),
                    tg_username=obj.get("tg_username", ""),
                    role_note=obj.get("role", ""),
                    format_pref=obj.get("format", ""),
                    agreements=obj.get("agreements", ""),
                    source="ai",
                )
                notes.append(f"Контакт сохранён: {obj.get('name') or obj.get('phone')}")
        elif tag == "SEND_WA":
            obj = parse_json_tag(payload) or {}
            raw_target = obj.get("to") or obj.get("target") or obj.get("phone") or ""
            cid, err = resolve_contact_chat(raw_target)
            msg = (obj.get("text") or "").strip()
            if err:
                notes.append(f"Не отправила в WhatsApp: {err}")
            elif cid and msg:
                label = contact_label(cid, raw_target)
                if get_setting("wa_auto_send_from_tg", "1") == "1":
                    ok, res = wa_send_humanlike(cid, msg, delay_override=0.0)
                    if ok:
                        notes.append("Выполнила.")
                    else:
                        notes.append(f"Не удалось отправить ({label}): {res}")
                else:
                    draft_id = create_pending_wa_draft(tg_chat_id, raw_target, cid, label, msg)
                    tg_send_draft_approval(tg_chat_id, draft_id, label, cid, msg)
                    notes.append(f"Черновик для {label} готов.")
        elif tag == "SEND_WA_NOW":
            obj = parse_json_tag(payload) or {}
            raw_target = obj.get("to") or obj.get("target") or obj.get("phone") or ""
            cid, err = resolve_contact_chat(raw_target)
            raw_msg = (obj.get("text") or obj.get("goal") or "").strip()
            rules = (obj.get("rules") or "").strip()
            if err:
                notes.append(f"Не отправила в WhatsApp: {err}")
            elif cid and raw_msg:
                label = contact_label(cid, raw_target)
                msg = _compose_wa_outgoing_message(cid, label, raw_msg, rules=rules, is_direct_send=True) or raw_msg
                ok, res = wa_send_humanlike(cid, msg, delay_override=0.0)
                if ok:
                    notes.append("Выполнила.")
                else:
                    notes.append(f"Не удалось отправить ({label}): {res}")
        elif tag == "SEND_WA_IMAGE":
            obj = parse_json_tag(payload) or {}
            raw_target = obj.get("to") or obj.get("target") or obj.get("phone") or ""
            prompt = (obj.get("prompt") or obj.get("text") or "").strip()
            caption = (obj.get("caption") or "").strip()
            cid, err = resolve_contact_chat(raw_target)
            if err:
                notes.append(f"Не отправила фото в WhatsApp: {err}")
            elif not prompt:
                notes.append("Не отправила фото в WhatsApp: не указан промпт.")
            else:
                label = contact_label(cid, raw_target)
                refs = get_recent_images("telegram", tg_chat_id, limit=4) or get_recent_images("whatsapp", cid, limit=4)
                use_edit = bool(refs) and is_image_edit_request(prompt or original_owner_text)
                img, gen_err = openai_edit_image(prompt, refs) if use_edit else openai_generate_image(prompt)
                if not img:
                    notes.append(f"⚠️ Ошибка генерации фото для WA ({label}): {gen_err}")
                else:
                    ok, res = wa_send_file(cid, img, "photo.png", caption=caption[:900])
                    if ok:
                        log_message("whatsapp", cid, "Николь", "out", f"[фото] {caption or prompt}"[:4000])
                        notes.append("Готово.")
                    else:
                        notes.append(f"⚠️ Ошибка отправки фото в WA ({label}): {res}")
        elif tag == "WA_DELEGATE":
            obj = parse_json_tag(payload) or {}
            target = str(obj.get("target") or obj.get("to") or obj.get("phone") or "").strip()
            enable = bool(obj.get("enable", True))
            label, changed = set_wa_chat_delegated_full(target, enabled=enable, contact_name=target)
            if label:
                if changed:
                    notes.append("Принято." if enable else "Остановила.")
            else:
                notes.append(f"Не удалось определить чат WA для «{target}».")
        elif tag == "WA_TASK":
            obj = parse_json_tag(payload) or {}
            target = obj.get("target") or obj.get("to") or obj.get("phone") or ""
            goal = (obj.get("goal") or obj.get("task") or "").strip()
            rules = (obj.get("rules") or "").strip()[:2000]
            cid, err = resolve_contact_chat(target)
            if err:
                notes.append(f"Не создала поручение: {err}")
            elif not goal:
                notes.append("Не создала поручение: не указана цель.")
            elif not wa_is_configured():
                notes.append("Не создала поручение: Green-API не настроен.")
            else:
                label = contact_label(cid, target)
                set_wa_chat_delegated_full(cid, enabled=True, contact_name=label)
                task_id = create_wa_task(cid, label, goal, rules)
                seed_intent = (obj.get("opening_message") or goal).strip()
                opening = _compose_wa_outgoing_message(cid, label, seed_intent, rules=rules, is_direct_send=False)
                if opening:
                    ok, res = wa_send_humanlike(cid, opening, delay_override=0.0)
                    notes.append("Выполнила." if ok else f"Ошибка: {res}")
                else:
                    notes.append("Принято.")
        elif tag == "WA_GUIDE":
            obj = parse_json_tag(payload) or {}
            target = obj.get("target") or obj.get("to") or obj.get("phone") or ""
            instruction = (obj.get("instruction") or obj.get("text") or "").strip()[:2000]
            cid, err = resolve_contact_chat(target)
            if err or not instruction:
                notes.append(f"Указание не применено: {err or 'пустой текст'}")
            elif add_wa_task_guidance(cid, instruction):
                label = contact_label(cid, target)
                reply, _ = ask_ai(
                    "whatsapp",
                    cid,
                    f"Новое указание владельца: {instruction}. Напиши следующее сообщение собеседнику.",
                    allow_web=False,
                    contact_name=label,
                )
                reply = _sanitize_wa_reply_leakage(reply)
                if reply:
                    ok, res = wa_send_humanlike(cid, reply, delay_override=0.0)
                    notes.append("Принято." if ok else f"Ошибка отправки: {res}")
                else:
                    notes.append("Принято.")
            else:
                notes.append(f"Не нашла активное поручение для {target}.")
        elif tag == "WA_STOP":
            obj = parse_json_tag(payload) or {}
            target = obj.get("target") or obj.get("to") or obj.get("phone") or ""
            if is_all_chats_target(target):
                set_wa_chat_delegated_full("all", enabled=False)
                notes.append("Остановила.")
            else:
                cid, err = resolve_contact_chat(target)
                if err:
                    notes.append(f"Не остановила поручение: {err}")
                else:
                    stopped = cancel_wa_task(cid)
                    set_wa_chat_delegated(cid, False)
                    notes.append("Остановила.")
        elif tag == "DELETE_WA_MSG":
            obj = parse_json_tag(payload) or {}
            target = str(obj.get("target") or obj.get("to") or "").strip()
            try:
                cnt = int(obj.get("count") or 1)
            except (TypeError, ValueError):
                cnt = 1
            q = str(obj.get("query") or obj.get("text") or "").strip()
            ord_val = obj.get("ordinal")
            if ord_val is not None:
                try:
                    ord_val = int(ord_val)
                except (TypeError, ValueError):
                    ord_val = None
            deleted, details = delete_last_wa_bot_messages(target=target, count=cnt, query=q, ordinal=ord_val)
            notes.extend(details or [f"Удалено сообщений: {deleted}."])
        elif tag == "REMIND":
            obj = parse_json_tag(payload) or {}
            mins = float(obj.get("minutes") or 1)
            rtext = str(obj.get("text") or "Напоминание").strip()
            rid, due_ts = create_reminder(tg_chat_id, rtext, delay_minutes=mins)
            due_str = datetime.fromtimestamp(due_ts, OWNER_TZ).strftime("%H:%M")
            notes.append(f"⏰ Напоминание #{rid} поставлено на {due_str} (UTC+5).")
        elif tag == "ADD_SCHEDULE":
            obj = parse_json_tag(payload) or {}
            st = str(obj.get("student") or "").strip()
            try:
                wd = int(obj.get("weekday", 0))
            except (TypeError, ValueError):
                wd = 0
            ts = str(obj.get("time") or "10:00").strip()
            if st:
                add_schedule_entry(st, wd, ts, contact_chat_id=obj.get("phone", ""), fee_amount=obj.get("fee", 0), currency=obj.get("currency", "KZT"), note=obj.get("note", ""))
                notes.append(f"📅 Добавлено в расписание: {st} ({ts}).")
        elif tag == "MARK_PAID":
            obj = parse_json_tag(payload) or {}
            st = str(obj.get("student") or "").strip()
            try:
                amt = float(obj.get("amount") or 0)
            except (TypeError, ValueError):
                amt = 0.0
            curr = str(obj.get("currency") or "KZT").strip()
            if st:
                with db() as conn:
                    conn.execute(
                        "UPDATE schedule_entries SET payment_status='paid' WHERE lower(student_name) LIKE ? ESCAPE '\\'",
                        (f"%{_escape_like(st.lower())}%",),
                    )
                if amt > 0:
                    add_finance("income", amt, curr, "занятия", f"Оплата: {st}")
                notes.append(f"💳 Оплата отмечена: {st}.")
        elif tag == "BROADCAST_SCHEDULE":
            obj = parse_json_tag(payload) or {}
            wd = int(obj.get("weekday", owner_now().weekday()))
            reason = str(obj.get("reason") or "перенос занятий").strip()
            tmpl = str(obj.get("template") or "").strip()
            _, msg = _prepare_schedule_broadcast(tg_chat_id, wd, reason, tmpl)
            notes.append(msg)
        elif tag == "ANALYZE_CHATS":
            obj = parse_json_tag(payload) or {}
            hrs = int(obj.get("hours", 24))
            inc_grp = bool(obj.get("include_groups", True))
            notes.append(_build_chats_digest(hours=hrs, include_groups=inc_grp))
        elif tag in ("GEN_IMAGE", "GEN_IMAGE_EDIT"):
            refs = get_recent_images("telegram", tg_chat_id, limit=4)
            use_edit = (tag == "GEN_IMAGE_EDIT") or (bool(refs) and is_image_edit_request(payload))
            if use_edit:
                if not refs:
                    notes.append("Нет прикреплённых фото для замены/объединения лиц.")
                    continue
                img, err = openai_edit_image(payload, refs)
            else:
                img, err = openai_generate_image(payload)
            if img:
                tg_send_photo(tg_chat_id, img, caption=payload[:300])
                notes.append("Фото готово." if use_edit else "Картинка отправлена.")
            else:
                notes.append(f"Ошибка картинки: {err}")
        elif tag == "GEN_DOC" and "::" in payload:
            filename, body = [x.strip() for x in payload.split("::", 1)]
            safe = os.path.basename(filename) or "document.txt"
            body_bytes = body.encode("utf-8")
            if len(body_bytes) > MAX_DOC_BYTES:
                notes.append(f"Файл {safe} превышает лимит {MAX_DOC_BYTES} байт.")
            elif re.search(r"\.(csv|txt|md|json|html)$", safe, re.I):
                tg_send_document(tg_chat_id, body_bytes, safe, "Готово.")
                notes.append(f"Файл {safe} отправлен.")
        elif tag == "BUTTONS":
            obj = parse_json_tag(payload)
            if isinstance(obj, list):
                dynamic_buttons.extend(obj[:8])

    _silent_prefixes = (
        "запомнила:", "удалено из памяти:", "стиль (", "стиль для ",
        "нижняя клавиатура ", "добавлено кнопок:", "эти кнопки уже есть",
        "удалено кнопок:", "операция записана.", "контакт сохранён:",
        "черновик для ", "⏰ напоминание #", "📅 добавлено в расписание:",
        "💳 оплата отмечена:", "подготовила рассылку", "картинка отправлена.",
        "файл ", "принято.", "принято", "выполнила.", "выполнила",
        "выполнил.", "выполнил", "хорошо.", "хорошо", "готово.", "готово",
        "ок.", "ок", "остановила.", "остановила", "остановил.", "остановил",
    )
    _action_tags = {
        "LEARN", "FORGET", "SET_STYLE", "SET_CONTACT_STYLE",
        "SET_KEYBOARD", "ADD_KEYBOARD_BUTTONS", "REMOVE_KEYBOARD_BUTTONS",
        "FINANCE", "SAVE_CONTACT", "SEND_WA", "SEND_WA_NOW", "SEND_WA_IMAGE",
        "WA_DELEGATE", "WA_TASK", "WA_GUIDE", "WA_STOP", "REMIND",
        "ADD_SCHEDULE", "MARK_PAID", "BROADCAST_SCHEDULE",
    }
    def _is_silent_note(n_text):
        low_n = (n_text or "").strip().lower()
        if not low_n:
            return True
        if any(err_k in low_n for err_k in ("ошибка", "не удалось", "не нашла", "не отправила", "не создала", "не остановила", "указание не применено", "превышает лимит", "⚠️")):
            return False
        return any(low_n.startswith(p) for p in _silent_prefixes)

    important_notes = [n for n in dict.fromkeys(notes) if n and n.strip() and not _is_silent_note(n)]
    had_action_tag = any(t in _action_tags for t, _ in matches)
    clean = cleaned_raw.strip()

    if important_notes:
        out = (clean + "\n\n" if clean else "") + "\n".join(important_notes)
        return (out, dynamic_buttons)
    if clean:
        return (clean, dynamic_buttons)
    if had_action_tag and notes:
        return ("\n".join(dict.fromkeys(notes)), dynamic_buttons)
    return ("Задача обработана, но текстовый отчёт пуст — уточни, что проверить.", dynamic_buttons)


# =============================================================================
# CONTACTS IMPORT / EXPORT
# =============================================================================
def parse_vcf_contacts(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="ignore")
    text = re.sub(r"\r\n[ \t]", "", text)
    count = 0
    for card in text.split("BEGIN:VCARD"):
        if "END:VCARD" not in card:
            continue
        fn = ""
        phones = []
        for line in card.splitlines():
            up = line.upper()
            if up.startswith("FN:") or up.startswith("FN;"):
                fn = line.split(":", 1)[1].strip()
            elif up.startswith("TEL:") or up.startswith("TEL;"):
                ph = normalize_phone(line.split(":", 1)[1])
                if ph:
                    phones.append(ph)
        for ph in phones:
            upsert_contact(fn or ph, phone=ph, source="vcf")
            count += 1
    return count


def parse_csv_contacts(raw_bytes):
    text = raw_bytes.decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    count = 0
    for row in reader:
        low = {k.lower().strip(): (v or "").strip() for k, v in row.items() if k}
        name = low.get("name") or low.get("имя") or low.get("fio") or ""
        phone = normalize_phone(low.get("phone") or low.get("телефон") or low.get("tel") or "")
        role = low.get("role") or low.get("заметка") or low.get("note") or ""
        if phone or name:
            upsert_contact(name or phone, phone=phone, role_note=role, source="csv")
            count += 1
    return count


def export_contacts_csv():
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "phone", "chat_id", "tg_username", "role_note", "source"])
    with db(_backup=False) as conn:
        for r in conn.execute("SELECT name,phone,chat_id,tg_username,role_note,source FROM contacts ORDER BY name"):
            writer.writerow([r["name"], r["phone"], r["chat_id"], r["tg_username"], r["role_note"], r["source"]])
    return out.getvalue().encode("utf-8-sig")


# =============================================================================
# COMMANDS & HANDLERS
# =============================================================================
def handle_command(chat_id, text):
    cmd = text.strip()
    low = cmd.lower()
    if low in ("/start", "/menu"):
        tg_send_text(chat_id, "Николь на связи. Управляй мной в свободной форме, голосом, фото или файлами.", keyboard=True)
        return True
    if cmd in ("📊 Сводка", "/summary"):
        rows = finance_summary()
        lines = [f"{r['currency']}: {'доход' if r['kind']=='income' else 'расход'} {r['total']:.2f}" for r in rows]
        with db(_backup=False) as conn:
            unpaid = conn.execute("SELECT student_name, time_slot, fee_amount, currency FROM schedule_entries WHERE active=1 AND payment_status!='paid'").fetchall()
        unpaid_lines = [f"• {u['student_name']} ({u['time_slot']}): {u['fee_amount']} {u['currency']}" for u in unpaid]
        tg_send_text(chat_id, "📊 Финансовая сводка:\n" + ("\n".join(lines) or "Операций пока нет.") + ("\n\n⏳ Не оплатили:\n" + "\n".join(unpaid_lines) if unpaid_lines else ""))
        return True
    if cmd in ("💬 Последние WA", "/wa"):
        chats = wa_fetch_recent_chats(12, include_groups=True)
        lines = [f"• {'[ГР] ' if cid.endswith('@g.us') else ''}{contact_label(cid, name)}: {txt}" for cid, name, txt in chats]
        tg_send_text(chat_id, "💬 Последние сообщения WA:\n" + ("\n".join(lines) or "Нет данных."))
        return True
    if low == "/digest":
        tg_send_text(chat_id, _build_chats_digest(hours=24, include_groups=True))
        return True
    if cmd in ("📒 Контакты", "/contacts"):
        tg_send_text(chat_id, "📒 Контакты:\n" + contact_names_list())
        return True
    if cmd in ("🤝 Поручения", "/tasks"):
        with db(_backup=False) as conn:
            rows = conn.execute("SELECT * FROM wa_tasks ORDER BY id DESC LIMIT 15").fetchall()
        if not rows:
            tg_send_text(chat_id, "🤝 Поручений пока нет.")
        else:
            for r in rows[:8]:
                tg_send_text_with_status_buttons(chat_id, f"#{r['id']} [{r['status']}] {contact_label(r['chat_id'], r['contact_name'])}: {r['goal']}", "task", r["id"])
        return True
    if cmd in ("🧠 Память", "/memory"):
        rows = get_all_knowledge(40)
        tg_send_text(chat_id, "🧠 Память:\n" + ("\n".join(f"#{r['id']}: {r['fact']}" for r in rows) or "Пусто."))
        return True
    if cmd in ("💾 Резервная копия", "/backup"):
        maybe_backup_database(force=True)
        if os.path.exists(DB_PATH):
            with open(DB_PATH, "rb") as f:
                tg_send_document(chat_id, f.read(), "nikol_backup.sqlite3", "Резервная копия базы Николь")
        return True
    if cmd in ("⚙️ Настройки и Статус", "/status"):
        with db(_backup=False) as conn:
            active_tasks_count = conn.execute("SELECT COUNT(*) FROM wa_tasks WHERE status='active'").fetchone()[0]
            outbox_active = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status IN ('pending','retry','paused_ai')").fetchone()[0]
            outbox_dead = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status='dead'").fetchone()[0]
            pending_rem = conn.execute("SELECT COUNT(*) FROM reminders WHERE status='pending'").fetchone()[0]
        tg_send_text(
            chat_id,
            f"⚙️ Статус Николь\n"
            f"WA глобально: {'ВКЛ' if is_wa_global_enabled() else 'СТОП'}\n"
            f"Все личные чаты WA: {'да' if get_setting('wa_allow_all_chats','0')=='1' else 'нет'}\n"
            f"Тихий режим WA (без TG-уведомлений): {'да' if get_setting('wa_summary_to_tg','0')=='0' else 'нет'}\n"
            f"Модель: {OPENAI_LIGHT_MODEL} (лёгкая) → {OPENAI_MODEL} (тяжёлая) | Веб-поиск: {'по запросу' if OPENAI_ENABLE_WEB_SEARCH else 'выкл'}\n"
            f"Пауза автоответа при ручном ответе: {WA_OWNER_TAKEOVER_PAUSE_SECONDS // 60} мин\n"
            f"Активных поручений: {active_tasks_count} | Напоминаний: {pending_rem} | Outbox: {outbox_active} (dead: {outbox_dead})",
        )
        return True
    if low in ("/auto_send_on", "/автоотправка_вкл"):
        set_setting("wa_auto_send_from_tg", "1")
        tg_send_text(chat_id, "✅ Прямая отправка в WA из Telegram включена (без запросов подтверждения).", keyboard=True)
        return True
    if low in ("/auto_send_off", "/автоотправка_выкл"):
        set_setting("wa_auto_send_from_tg", "0")
        tg_send_text(chat_id, "✉️ Включено подтверждение черновиков перед отправкой в WA.", keyboard=True)
        return True
    if low.startswith("/find "):
        hits = search_messages(cmd[6:].strip(), limit=15)
        lines = [f"[{h['platform']}] {h['sender_name'] or h['chat_id']}: {h['text']}" for h in hits]
        tg_send_text(chat_id, "🔎 Найдено:\n" + ("\n".join(lines) or "Ничего не найдено."))
        return True
    if low.startswith("/learn "):
        fact = cmd[7:].strip()
        if fact and add_knowledge(fact):
            tg_send_text(chat_id, f"🧠 Запомнила: {fact}", keyboard=True)
        return True
    if low.startswith("/forget "):
        n = remove_knowledge_by_query(cmd[8:].strip())
        tg_send_text(chat_id, f"🗑️ Удалено: {n}", keyboard=True)
        return True
    if low == "/del_wa" or low.startswith("/del_wa "):
        arg = cmd[7:].strip()
        deleted, details = delete_last_wa_bot_messages(target=arg, count=1)
        tg_send_text(chat_id, "\n".join(details) if details else f"Удалено: {deleted}", keyboard=True)
        return True
    return False


def is_allowed_tg_user(user_id):
    if not TELEGRAM_ALLOWED_USER_ID:
        return True
    return str(user_id) == str(TELEGRAM_ALLOWED_USER_ID)


def _handle_owner_delegation_intent(chat_id, text):
    intent = detect_wa_delegation_intent(text)
    if not intent or not intent.get("target"):
        return False
    target = str(intent["target"]).strip()
    enable = intent.get("action") == "allow"
    label, changed = set_wa_chat_delegated_full(target, enabled=enable)
    if not label:
        return False
    if intent.get("has_extra"):
        # Оставляем проход в AI, чтобы дополнительно применились стиль, правила и ограничения
        return False
    tg_send_text(chat_id, "Хорошо", keyboard=True)
    return True


_WA_DIRECT_INTENT_RE = re.compile(
    r"^(?:напиши|спроси|передай|уточни|позвони|напомни|черкни|отпиши|скинь|отправь) ",
    re.I,
)


def _extract_wa_target_from_owner_text(text):
    t = (text or "").strip()
    if not t:
        return "", ""
    low = t.lower()
    role_map = [
        ("жене", "жена"), ("жену", "жена"), ("жена", "жена"), ("супруге", "жена"),
        ("мужу", "муж"), ("мужа", "муж"), ("муж", "муж"),
        ("маме", "мама"), ("маму", "мама"), ("мама", "мама"),
        ("папе", "папа"), ("папу", "папа"), ("папа", "папа"),
        ("сыну", "сын"), ("сына", "сын"), ("сын", "сын"),
        ("дочке", "дочь"), ("дочери", "дочь"), ("дочь", "дочь"),
    ]
    for word, role in role_map:
        if re.search(rf"\b{re.escape(word)}\b", low):
            cid, err = resolve_contact_chat(role)
            if cid and cid != "all":
                return cid, contact_label(cid, role)
            facts = [r["fact"] for r in get_all_knowledge(150)]
            for fact in facts:
                if role in fact.lower():
                    m_phone = re.search(r"(?:\+?7|8)[\s\-\()]*(?:\d[\s\-\()]*){9,10}", fact)
                    if m_phone:
                        cid2, _ = resolve_contact_chat(m_phone.group(0))
                        if cid2 and cid2 != "all":
                            return cid2, contact_label(cid2, role)
                    for hit in lookup_contact_anywhere(role):
                        cid3 = normalize_wa_chat_id(hit.get("chat_id") or hit.get("phone") or "")
                        if cid3 and not cid3.endswith("@g.us"):
                            return cid3, hit.get("name") or role
    if re.search(r"\b(?:ей|её|ее|нему|его|им)\b", low):
        mentioned = get_last_mentioned_contacts()
        if mentioned:
            return mentioned[0][1], mentioned[0][0]
    return "", ""


def _compose_wa_outgoing_message(cid, label, intent_text, rules="", is_direct_send=False):
    c_style = get_contact_style(cid, label) or {}
    global_style = (get_setting("wa_style", "живой, естественный") or "").strip()
    style_parts = []
    if global_style:
        style_parts.append(f"общий стиль: {global_style}")
    if c_style.get("salutation"):
        style_parts.append(f"обращение в духе «{c_style['salutation']}»")
    if c_style.get("tone"):
        style_parts.append(f"тон для контакта: {c_style['tone']}")
    if rules:
        style_parts.append(f"правила: {rules}")
    style_line = "; ".join(style_parts) if style_parts else "живой, естественный"

    already_greeted = has_recent_wa_greeting(cid) or has_recent_wa_outgoing(cid)
    greeting_note = (
        "КРИТИЧНО: В этом чате уже было приветствие или сообщение ранее. "
        "НЕ здоровайся (никаких «привет», «добрый день», «здравствуйте», «доброе утро», «добрый вечер», «хорошего дня») "
        "и НЕ представляйся заново. Пиши сразу по сути сообщения."
        if already_greeted
        else "Это первое сообщение в разговоре — можно один раз коротко и естественно поздороваться."
    )
    dash_note = (
        "НЕ используй дефисы и тире («—», «–», «-») для разделения мыслей; пиши просто запятыми или точками."
        if _wa_forbids_dashes(cid, label)
        else ""
    )
    mode_line = (
        "Это сообщение по поручению с возможным продолжением диалога."
        if not is_direct_send
        else "Это сообщение по просьбе владельца."
    )
    prompt = (
        f"Смысл сообщения от владельца: «{(intent_text or '').strip()}».\n"
        f"Манера речи и стиль (строго соблюдай каждую деталь, включая от чьего лица писать): {style_line}.\n"
        f"{mode_line}\n"
        f"{greeting_note}\n"
        f"{dash_note}\n"
        f"Передай суть живо и естественно, точно соблюдая указанную модель общения и роль (если сказано писать от лица Николь, помощницы владельца, пиши от лица Николь). "
        f"Выведи ТОЛЬКО готовый текст сообщения для {label}, без кавычек, пояснений и обращений к владельцу."
    )
    msg_text, err = ask_ai("whatsapp", cid, prompt, allow_web=False, contact_name=label)
    if err or not msg_text:
        return ""
    return _apply_wa_style_postfilters(cid, msg_text, contact_name=label).strip().strip("«»\"")


def _try_wa_fallback_dispatch(chat_id, owner_text, ai_reply):
    raw = (owner_text or "").strip()
    if not raw or not _WA_DIRECT_INTENT_RE.match(raw):
        return False, ""
    if not wa_is_configured() or not is_wa_global_enabled():
        return False, ""
    if any(tag in (ai_reply or "") for tag in ("[SEND_WA_NOW:", "[SEND_WA:", "[SEND_WA_IMAGE:", "[WA_TASK:", "[WA_GUIDE:")):
        return False, ""
    cid, label = _extract_wa_target_from_owner_text(raw)
    if not cid:
        return False, ""
    is_question = bool(re.search(r"\b(?:спроси|узнай|уточни|проверь|поинтересуйся)\b", raw.lower()))
    c_style = get_contact_style(cid, label) or {}
    rules_hint = f"обращение: {c_style['salutation']}" if c_style.get("salutation") else ""
    msg_text = _compose_wa_outgoing_message(cid, label, raw, rules=rules_hint, is_direct_send=not is_question)
    if not msg_text:
        return False, ""
    set_wa_chat_delegated_full(cid, enabled=True, contact_name=label)
    if is_question:
        create_wa_task(cid, label, raw, rules=f"Стиль: {c_style.get('tone') or get_setting('wa_style', '')}")
    ok, res = wa_send_humanlike(cid, msg_text, delay_override=0.0)
    if ok:
        return True, "Хорошо"
    return True, f"Не удалось отправить ({label}): {res}"


def _handle_tg_text_message(chat_id, user_id, sender_name, text, image_b64="", voice_input=False):
    if not text and not image_b64:
        return
    if text and handle_command(chat_id, text):
        return

    edit_draft_id = (get_setting(f"tg_edit_draft_id:{chat_id}", "") or "").strip()
    if text and edit_draft_id.isdigit():
        set_setting(f"tg_edit_draft_id:{chat_id}", "")
        draft = get_pending_wa_draft(int(edit_draft_id))
        if draft:
            new_id = create_pending_wa_draft(chat_id, draft["target_raw"], draft["chat_id"], draft["contact_name"], text.strip())
            tg_send_draft_approval(chat_id, new_id, draft["contact_name"] or draft["chat_id"], draft["chat_id"], text.strip())
            return

    log_message("telegram", chat_id, sender_name, "in", text or "[фото]")
    if text:
        log_owner_command(chat_id, text)
        auto_remember_from_text(text, platform="telegram", chat_id=chat_id, sender_name=sender_name)
        m_learn = re.match(r"^(?:обучаю|правило|запомни как правило|запомни что)\s*[:\-]?\s*(.+)$", text.strip(), re.I | re.S)
        if m_learn:
            fact = m_learn.group(1).strip()
            if fact and add_knowledge(fact):
                tg_send_text(chat_id, "Хорошо", keyboard=True)
                return
        if _handle_owner_delegation_intent(chat_id, text):
            return
        m_del_wa = re.match(
            r"^(?:удали|отмени|сотри)\s+(?:сообщен(?:ие|ия)\s+)?(?:в\s+(?:wa|whatsapp|ватсап[е]?)\s*)?(?:у|для|кому)?\s*(.+)$",
            text.strip(),
            re.I,
        )
        if m_del_wa and re.search(r"\b(?:wa|whatsapp|ватсап|перв|втор|трет|четверт|четвёрт|пят|последн|крайн|отправил|сообщен)\b", text, re.I):
            raw_cand = (m_del_wa.group(1) or "").strip()
            raw_cand = re.sub(r"^(?:последн(?:ее|ие)\s+)?(?:сообщен(?:ие|ия)\s+)?(?:в\s+(?:wa|whatsapp|ватсап[е]?)\s*)?(?:которое\s+(?:ты\s+)?отправил[аи]?\s*)?(?:у|для|кому)?\s*", "", raw_cand, flags=re.I).strip()
            ord_idx = _parse_ordinal_index(raw_cand)
            if ord_idx is not None and not normalize_wa_chat_id(raw_cand) and len(raw_cand.split()) <= 2:
                deleted, details = delete_last_wa_bot_messages(count=1, ordinal=ord_idx)
            else:
                deleted, details = delete_last_wa_bot_messages(target=raw_cand, count=1)
            tg_send_text(chat_id, "\n".join(details) if details else f"Удалено: {deleted}", keyboard=True)
            return
        if re.match(r"^(?:сохрани|запиши|добавь)\s+(?:контакт|номер|телефон)\b", text.strip(), re.I):
            saved_c = save_contact_from_text(text, platform="telegram", chat_id=chat_id, sender_name=sender_name)
            if saved_c:
                tg_send_text(chat_id, "Хорошо", keyboard=True)
                return
        m_wa_img = re.match(
            r"^(?:сделай|сгенерируй|нарисуй|создай)\s+(?:фото|картинку|изображение)\s+(?:и\s+)?(?:отправь|скинь|пришли)\s+(?:в\s+(?:wa|whatsapp|ватсап[е]?)\s+)?(.+?)\s*[:\-–—]\s*(.+)$",
            text.strip(),
            re.I | re.S,
        )
        if m_wa_img:
            raw_target, prompt = m_wa_img.group(1).strip(), m_wa_img.group(2).strip()
            cid, err = resolve_contact_chat(raw_target)
            if err or not cid or cid == "all":
                tg_send_text(chat_id, err or f"Не нашла контакт «{raw_target}».", keyboard=True)
                return
            with typing_heartbeat("telegram", chat_id):
                img, gen_err = openai_generate_image(prompt)
                if not img:
                    tg_send_text(chat_id, f"⚠️ Не удалось сгенерировать фото: {gen_err}", keyboard=True)
                    return
                ok, res = wa_send_file(cid, img, "photo.png", caption="")
                label = contact_label(cid, raw_target)
                if ok:
                    log_message("whatsapp", cid, "Николь", "out", f"[фото] {prompt}"[:4000])
                    tg_send_text(chat_id, "Хорошо", keyboard=True)
                else:
                    tg_send_text(chat_id, f"⚠️ Ошибка отправки в WA ({label}): {res}", keyboard=True)
            return

    with typing_heartbeat("telegram", chat_id):
        reply, err = ask_ai("telegram", chat_id, text, image_b64=image_b64, allow_web=True)
        if err:
            tg_send_text(chat_id, err)
            return
        if any(t in reply for t in ("[SEND_WA_NOW:", "[SEND_WA_IMAGE:", "[WA_TASK:")):
            _lines = []
            for _ln in (reply or "").splitlines():
                _low = _ln.strip().lower()
                if any(k in _low for k in (
                    "сейчас напишу", "готово отправлять", "что-то добавить",
                    "отправила ", "отправлено в wa", "подтвердить отправку",
                )):
                    continue
                _lines.append(_ln)
            reply = "\n".join(_lines).strip()
        handled_wa, wa_status = _try_wa_fallback_dispatch(chat_id, text, reply)
        if handled_wa:
            final, dynamic_buttons = (wa_status or "Готово."), []
        else:
            final, dynamic_buttons = process_tags(chat_id, reply, original_owner_text=text)
        if voice_input:
            spoken = re.sub(r"\[[^\]]+\]", "", final).strip()
            ogg = openai_tts(spoken) if spoken else b""
            no_dup = get_setting("tg_voice_no_text_dup", "1") == "1"
            if ogg and tg_send_voice(chat_id, ogg):
                try:
                    log_message("telegram", str(chat_id), "Николь", "out", str(final))
                except Exception:
                    pass
                if not no_dup:
                    tg_send_text_with_buttons(chat_id, final, dynamic_buttons, keyboard=True, _log_history=False)
            else:
                tg_send_text_with_buttons(chat_id, final, dynamic_buttons, keyboard=True)
        else:
            tg_send_text_with_buttons(chat_id, final, dynamic_buttons, keyboard=True)


def process_telegram_update(update):
    uid = update.get("update_id")
    dedup_key = f"tg:{uid}" if uid is not None else ""
    if dedup_key and not mark_update_once(dedup_key):
        return

    try:
        cq = update.get("callback_query")
        if cq:
            cq_id = cq.get("id")
            from_user = cq.get("from") or {}
            user_id = str(from_user.get("id") or "")
            chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id") or user_id)
            if not is_allowed_tg_user(user_id):
                return
            data = str(cq.get("data") or "")
            if data.startswith(("wa_draft_send:", "wa_draft_edit:", "wa_draft_cancel:", "dyn_btn:")):
                action, raw_id = data.split(":", 1)
                if not raw_id.isdigit():
                    tg_answer_callback(cq_id, "Некорректный ID")
                    return
                if action == "dyn_btn":
                    act = get_ui_action(int(raw_id))
                    if not act or act["status"] != "pending":
                        tg_answer_callback(cq_id, "Уже обработано")
                        return
                    set_ui_action_status(act["id"], "used")
                    tg_answer_callback(cq_id, "Выполняю")
                    sender_name = " ".join(x for x in (from_user.get("first_name", ""), from_user.get("last_name", "")) if x) or "Владелец"
                    _handle_tg_text_message(chat_id, user_id, sender_name, act["prompt_text"])
                    return
                draft = get_pending_wa_draft(int(raw_id))
                if not draft or draft["status"] != "pending":
                    tg_answer_callback(cq_id, "Уже обработано")
                    return
                if action == "wa_draft_cancel":
                    set_pending_wa_draft_status(draft["id"], "cancelled")
                    tg_answer_callback(cq_id, "Отменено")
                    tg_send_text(chat_id, "❌ Черновик отменён.", keyboard=True)
                    return
                if action == "wa_draft_edit":
                    set_pending_wa_draft_status(draft["id"], "editing")
                    set_setting(f"tg_edit_draft_id:{chat_id}", str(draft["id"]))
                    tg_answer_callback(cq_id, "Жду правку")
                    tg_send_text(chat_id, f"✏️ Напиши новый текст для {draft['contact_name'] or draft['chat_id']}.", keyboard=True)
                    return
                ok, res = wa_send_humanlike(draft["chat_id"], draft["draft_text"], delay_override=0.0)
                set_pending_wa_draft_status(draft["id"], "sent" if ok else "failed")
                tg_answer_callback(cq_id, "Отправлено" if ok else "Ошибка")
                tg_send_text(chat_id, "Хорошо" if ok else f"Ошибка: {res}", keyboard=True)
                return
            if data.startswith(("bcast_send:", "bcast_cancel:")):
                action, raw_id = data.split(":", 1)
                if not raw_id.isdigit():
                    tg_answer_callback(cq_id, "Некорректный ID")
                    return
                with db(_backup=False) as conn:
                    b = conn.execute("SELECT * FROM pending_broadcasts WHERE id=?", (int(raw_id),)).fetchone()
                if not b or b["status"] != "pending":
                    tg_answer_callback(cq_id, "Уже обработано")
                    return
                if action == "bcast_cancel":
                    with db(_backup=False) as conn:
                        conn.execute("UPDATE pending_broadcasts SET status='cancelled' WHERE id=?", (b["id"],))
                    tg_answer_callback(cq_id, "Отменено")
                    tg_send_text(chat_id, "❌ Рассылка отменена.", keyboard=True)
                    return
                with db(_backup=False) as conn:
                    conn.execute("UPDATE pending_broadcasts SET status='sending' WHERE id=?", (b["id"],))
                tg_answer_callback(cq_id, "Запущено")
                tg_send_text(chat_id, "📣 Рассылка запущена в фоне...", keyboard=True)
                def _run_bcast(bid, b_chat_id, items_raw):
                    items_local = json.loads(items_raw or "[]")
                    sent_cnt = 0
                    for it in items_local:
                        if not is_wa_global_enabled():
                            break
                        ok, _ = wa_send_humanlike(it.get("chat_id", ""), it.get("message", ""), delay_override=1.2)
                        if ok:
                            sent_cnt += 1
                    with db(_backup=False) as conn:
                        conn.execute("UPDATE pending_broadcasts SET status='sent' WHERE id=?", (bid,))
                    tg_send_text(b_chat_id, f"✅ Рассылка завершена: отправлено {sent_cnt} из {len(items_local)}.", keyboard=True)
                threading.Thread(target=_run_bcast, args=(b["id"], chat_id, b["items_json"]), daemon=True).start()
                return
            if data.startswith(("st_done:", "st_fail:", "st_snooze:")):
                action, etype, eid = data.split(":", 2)
                if etype == "task" and eid.isdigit():
                    status = "completed" if action == "st_done" else ("cancelled" if action == "st_fail" else "active")
                    with db() as conn:
                        conn.execute("UPDATE wa_tasks SET status=?, updated_at=? WHERE id=?", (status, now_iso(), int(eid)))
                    tg_answer_callback(cq_id, "Статус обновлён")
                elif etype == "reminder" and eid.isdigit():
                    if action == "st_snooze":
                        with db(_backup=False) as conn:
                            conn.execute("UPDATE reminders SET status='pending', due_at=? WHERE id=?", (time.time() + 900, int(eid)))
                        tg_answer_callback(cq_id, "Отложено на 15 мин")
                    else:
                        with db(_backup=False) as conn:
                            conn.execute("UPDATE reminders SET status=? WHERE id=?", ("done" if action == "st_done" else "missed", int(eid)))
                        tg_answer_callback(cq_id, "Отмечено")
                return
            tg_answer_callback(cq_id)
            return

        msg = update.get("message") or update.get("edited_message") or {}
        if not msg:
            return
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        user_id = str((msg.get("from") or {}).get("id") or "")
        if not chat_id or not is_allowed_tg_user(user_id):
            return
        sender_name = " ".join(x for x in ((msg.get("from") or {}).get("first_name", ""), (msg.get("from") or {}).get("last_name", "")) if x) or "Владелец"
        text = (msg.get("text") or msg.get("caption") or "").strip()
        image_b64 = ""
        voice_input = False

        if msg.get("contact"):
            c = msg["contact"]
            upsert_contact(
                " ".join(x for x in (c.get("first_name", ""), c.get("last_name", "")) if x) or c.get("phone_number", ""),
                phone=c.get("phone_number", ""),
                tg_user_id=str(c.get("user_id") or ""),
                source="tg_contact",
            )
            tg_send_text(chat_id, "Контакт сохранён.")
            return

        doc = msg.get("document")
        if doc:
            fname = (doc.get("file_name") or "file").lower()
            is_db_doc = fname.endswith((".sqlite3", ".db"))
            limit = 100 * 1024 * 1024 if is_db_doc else MAX_FILE_BYTES
            raw, _ = tg_download_file(doc.get("file_id", ""), max_bytes=limit)
            if not raw:
                tg_send_text(chat_id, "Не удалось скачать файл или превышен лимит.")
                return
            if is_db_doc or raw[:15] == b"SQLite format 3":
                ok, info = restore_database_from_bytes(raw)
                tg_send_text(chat_id, info, keyboard=ok)
                return
            if fname.endswith(".vcf"):
                tg_send_text(chat_id, f"Импортировано контактов из VCF: {parse_vcf_contacts(raw)}")
                return
            if fname.endswith(".csv"):
                tg_send_text(chat_id, f"Импортировано контактов из CSV: {parse_csv_contacts(raw)}")
                return
            text = (text + "\n\n" if text else "") + f"Файл {doc.get('file_name')}:\n{raw.decode('utf-8', errors='ignore')[:8000]}"

        if msg.get("voice") or msg.get("audio"):
            media = msg.get("voice") or msg.get("audio")
            raw, _ = tg_download_file(media.get("file_id", ""))
            transcript = openai_transcribe_audio(raw, "voice.ogg")
            if transcript:
                text = (text + "\n" if text else "") + transcript
                voice_input = True
            else:
                tg_send_text(chat_id, "Не удалось распознать голосовое сообщение.")
                return

        if msg.get("photo"):
            raw, _ = tg_download_file(msg["photo"][-1].get("file_id", ""))
            if raw:
                image_b64 = base64.b64encode(raw).decode("ascii")
                save_recent_image("telegram", chat_id, raw, caption=text, mime=_detect_image_mime(raw))

        _handle_tg_text_message(chat_id, user_id, sender_name, text, image_b64=image_b64, voice_input=voice_input)
    except Exception as exc:
        print("[Telegram update error]", repr(exc))
        if dedup_key:
            unmark_update(dedup_key)
        raise


def verify_webhook_secret(expected):
    if not expected:
        return not REQUIRE_WEBHOOK_SECRET
    provided = (
        request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        or request.headers.get("X-Webhook-Secret")
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        or request.args.get("secret", "")
    )
    return hmac.compare_digest(provided, expected)


def _extract_and_save_wa_contact_cards(md, platform_source="wa_contact"):
    saved_names = []
    cards = []
    cm = md.get("contactMessage")
    if isinstance(cm, dict):
        cards.append(cm)
    cam = md.get("contactsArrayMessage")
    if isinstance(cam, dict):
        for c in cam.get("contacts") or []:
            if isinstance(c, dict):
                cards.append(c)
    elif isinstance(cam, list):
        for c in cam:
            if isinstance(c, dict):
                cards.append(c)

    for card in cards:
        display_name = (
            card.get("displayName")
            or card.get("fullName")
            or card.get("name")
            or ""
        ).strip()
        vcard = card.get("vcard") or ""
        phones = []
        if vcard:
            vcard_norm = re.sub(r"\r\n[ \t]", "", str(vcard))
            if not display_name:
                m_fn = re.search(r"(?im)^FN[^:]*:(.+)$", vcard_norm)
                if m_fn:
                    display_name = m_fn.group(1).strip()
            for m_tel in re.findall(r"(?im)^TEL[^:]*:(.+)$", vcard_norm):
                p = normalize_phone(m_tel)
                if p and p not in phones:
                    phones.append(p)
        for key in ("phoneNumber", "phone", "waId", "jid", "chatId"):
            val = card.get(key)
            if isinstance(val, str) and val.strip():
                p = normalize_phone(val)
                if p and p not in phones:
                    phones.append(p)
        if not phones:
            continue
        main_phone = phones[0]
        main_cid = f"{main_phone}@c.us"
        label = display_name or f"+{main_phone}"
        upsert_contact(
            label,
            phone=main_phone,
            chat_id=main_cid,
            role_note="WhatsApp карточка",
            source=platform_source,
        )
        saved_names.append(label)
        for extra_p in phones[1:]:
            upsert_contact(
                f"{label} ({extra_p})",
                phone=extra_p,
                chat_id=f"{extra_p}@c.us",
                role_note="WhatsApp карточка",
                source=platform_source,
            )
            saved_names.append(f"{label} ({extra_p})")
    return saved_names



def _wa_extract_reply_context(message_data):
    """Извлекает контекст ответа на конкретное сообщение из разных форматов Green-API."""
    md = message_data if isinstance(message_data, dict) else {}
    candidates = []
    for key in ("quotedMessage", "replyMessage", "contextInfo", "messageContextInfo"):
        value = md.get(key)
        if isinstance(value, dict):
            candidates.append(value)
            for nested_key in ("contextInfo", "quotedMessage", "replyMessage", "message"):
                nested = value.get(nested_key)
                if isinstance(nested, dict):
                    candidates.append(nested)
    # В extendedTextMessageData сам текст ответа лежит в .text, поэтому добавляем в кандидаты
    # только его вложенные поля цитаты/контекста, чтобы не перепутать ответ с цитатой!
    for key in ("extendedTextMessageData", "textMessageData", "extendedTextMessage"):
        value = md.get(key)
        if isinstance(value, dict):
            if value.get("stanzaId") or value.get("quotedMessageId") or value.get("participant"):
                candidates.append({
                    "stanzaId": value.get("stanzaId"),
                    "quotedMessageId": value.get("quotedMessageId"),
                    "participant": value.get("participant") or value.get("participantChatId"),
                    "quotedText": value.get("quotedText"),
                    "quotedMessage": value.get("quotedMessage"),
                })
            for nested_key in ("contextInfo", "quotedMessage", "replyMessage", "message"):
                nested = value.get(nested_key)
                if isinstance(nested, dict):
                    candidates.append(nested)

    message_id = ""
    participant = ""
    quoted_text = ""
    def _extract_quoted_obj_text(q_obj):
        if not isinstance(q_obj, dict):
            return ""
        ext_d = q_obj.get("extendedTextMessageData")
        txt_d = q_obj.get("textMessageData")
        ext_m = q_obj.get("extendedTextMessage")
        file_d = q_obj.get("fileMessageData")
        raw = (
            q_obj.get("quotedText")
            or q_obj.get("textMessage")
            or q_obj.get("conversation")
            or q_obj.get("body")
            or q_obj.get("caption")
            or q_obj.get("text")
            or (ext_d.get("text") if isinstance(ext_d, dict) else "")
            or (txt_d.get("textMessage") if isinstance(txt_d, dict) else "")
            or (ext_m.get("text") if isinstance(ext_m, dict) else "")
            or (file_d.get("caption") if isinstance(file_d, dict) else "")
            or ""
        )
        if raw and str(raw).strip():
            return str(raw).strip()
        qtype = str(q_obj.get("typeMessage") or "").strip()
        media_labels = {
            "imageMessage": "[фото]",
            "videoMessage": "[видео]",
            "audioMessage": "[голосовое сообщение]",
            "voiceMessage": "[голосовое сообщение]",
            "documentMessage": "[документ]",
            "stickerMessage": "[стикер]",
            "contactMessage": "[контакт]",
        }
        return media_labels.get(qtype, "")

    for item in candidates:
        message_id = message_id or str(
            item.get("stanzaId") or item.get("quotedMessageId") or
            item.get("idMessage") or item.get("messageId") or ""
        ).strip()
        participant = participant or str(item.get("participant") or item.get("participantChatId") or "").strip()
        quoted_text = quoted_text or _extract_quoted_obj_text(item)
        q = item.get("quotedMessage")
        if isinstance(q, dict):
            quoted_text = quoted_text or _extract_quoted_obj_text(q)

    return message_id[:256], participant[:256], quoted_text[:3000]


def _wa_find_quoted_message(chat_id, message_id):
    if not message_id:
        return ""
    cid = normalize_wa_chat_id(chat_id)
    aliases = resolve_wa_chat_aliases(cid) if cid else []
    aliases = list(dict.fromkeys([cid] + list(aliases))) if cid else []
    if not aliases:
        return ""
    placeholders = ",".join("?" for _ in aliases)
    with db(_backup=False) as conn:
        row = conn.execute(
            f"""SELECT sender_name,direction,text FROM messages
                WHERE platform='whatsapp' AND chat_id IN ({placeholders})
                AND wa_message_id=? ORDER BY id DESC LIMIT 1""",
            (*aliases, str(message_id)),
        ).fetchone()
    if not row:
        return ""
    who = row["sender_name"] or ("Николь" if row["direction"] == "out" else "Собеседник")
    return f"{who}: {row['text']}"


def _process_whatsapp_payload(payload):
    if not isinstance(payload, dict):
        return
    event_type = payload.get("typeWebhook") or ""
    if event_type not in ("incomingMessageReceived", "editedMessage", "outgoingMessageReceived", "outgoingAPIMessageReceived"):
        return
    msg_id = str(payload.get("idMessage") or "").strip()
    ts = str(payload.get("timestamp") or "").strip()
    sender = payload.get("senderData") or {}
    raw_chat = sender.get("chatId") or sender.get("sender") or ""
    is_outgoing_event = (
        event_type in ("outgoingMessageReceived", "outgoingAPIMessageReceived")
        or sender.get("sender") == "me"
        or payload.get("fromMe") is True
    )
    if msg_id:
        dedupe_key = f"wa:{event_type}:{msg_id}:{ts}" if event_type == "editedMessage" else f"wa:{event_type}:{msg_id}"
    else:
        digest = hashlib.sha256(f"{event_type}:{raw_chat}:{ts}:{json.dumps(payload.get('messageData') or {}, sort_keys=True)}".encode("utf-8")).hexdigest()[:24]
        dedupe_key = f"wa:fb:{digest}"
    if not mark_update_once(dedupe_key):
        return

    # Если владелец сам написал сообщение в WhatsApp — запоминаем контекст и ставим автоответ на паузу.
    if is_outgoing_event:
        try:
            is_group_out = raw_chat.endswith("@g.us")
            cid_out = raw_chat if is_group_out else (normalize_wa_chat_id(raw_chat) or canonical_wa_chat_id(raw_chat))
            canon_out = canonical_wa_chat_id(raw_chat)
            if raw_chat and canon_out and raw_chat.lower() != canon_out.lower():
                link_wa_chat_alias(raw_chat, canon_out)
            if not cid_out:
                return
            is_bot_msg = (event_type == "outgoingAPIMessageReceived") or _is_bot_wa_message_id(msg_id)
            if is_bot_msg:
                return
            md_out = payload.get("messageData") or {}
            mtype_out = md_out.get("typeMessage") or ""
            out_text = ""
            if mtype_out == "textMessage":
                out_text = ((md_out.get("textMessageData") or {}).get("textMessage") or "").strip()
            elif mtype_out in ("extendedTextMessage", "quotedMessage"):
                ext_out = md_out.get("extendedTextMessageData") or {}
                txt_out = md_out.get("textMessageData") or {}
                out_text = (ext_out.get("text") or txt_out.get("textMessage") or md_out.get("textMessage") or md_out.get("text") or "").strip()
            elif mtype_out in ("imageMessage", "videoMessage", "documentMessage"):
                fmd_out = md_out.get("fileMessageData") or {}
                cap_out = (fmd_out.get("caption") or "").strip()
                out_text = cap_out or f"[{mtype_out}]"
                if mtype_out == "imageMessage":
                    url_out = (fmd_out.get("downloadUrl") or fmd_out.get("url") or "").strip()
                    if url_out:
                        raw_img_out = _download_wa_media(url_out)
                        if raw_img_out:
                            save_recent_image("whatsapp", cid_out, raw_img_out, caption=cap_out, mime=_detect_image_mime(raw_img_out))
            elif mtype_out in ("audioMessage", "voiceMessage"):
                out_text = "[голосовое сообщение от владельца]"
            else:
                out_text = f"[{mtype_out or 'сообщение владельца'}]"
            owner_name = get_setting("user_name", "Владелец")
            if out_text:
                log_message("whatsapp", cid_out, owner_name, "out", out_text, wa_message_id=msg_id)
            if not is_group_out:
                mark_owner_active_in_wa_chat(cid_out)
        except Exception as exc:
            print("[WA outgoing owner track]", repr(exc))
        return

    try:
        is_group = raw_chat.endswith("@g.us")
        cid = raw_chat if is_group else (normalize_wa_chat_id(raw_chat) or canonical_wa_chat_id(raw_chat))
        canon = canonical_wa_chat_id(raw_chat)
        if raw_chat and canon and raw_chat.lower() != canon.lower():
            link_wa_chat_alias(raw_chat, canon)
        if not cid:
            return

        phone = cid.split("@")[0] if cid.endswith("@c.us") else ""
        sender_name = (sender.get("senderName") or sender.get("senderContactName") or sender.get("chatName") or "").strip()
        if not is_group:
            existing = find_contact(cid)
            if not existing:
                info = wa_get_contact_info(cid)
                display_name = (info.get("name") or info.get("contactName") or sender_name or phone or cid).strip()
                upsert_contact(display_name, phone=phone, chat_id=cid, role_note="WhatsApp", source="wa_incoming")
            else:
                display_name = sender_name or existing["name"] or phone or cid
        else:
            display_name = sender_name or cid

        md = payload.get("messageData") or {}
        mtype = md.get("typeMessage") or ""
        quoted_id, quoted_participant, quoted_text = _wa_extract_reply_context(md)
        if quoted_id and not quoted_text:
            quoted_text = _wa_find_quoted_message(cid, quoted_id)
        text = ""
        image_b64 = ""
        if mtype == "textMessage":
            text = ((md.get("textMessageData") or {}).get("textMessage") or "").strip()
        elif mtype in ("extendedTextMessage", "quotedMessage"):
            ext = md.get("extendedTextMessageData") or {}
            txt_d = md.get("textMessageData") or {}
            ext_alt = md.get("extendedTextMessage") or {}
            fmd = md.get("fileMessageData") or {}
            text = (
                ext.get("text")
                or txt_d.get("textMessage")
                or ext_alt.get("text")
                or md.get("textMessage")
                or md.get("text")
                or fmd.get("caption")
                or ""
            ).strip()
        elif mtype == "editedMessage":
            edited = md.get("editedMessageData") or {}
            text = (edited.get("textMessage") or (edited.get("extendedTextMessageData") or {}).get("text") or "").strip()
        elif mtype in ("audioMessage", "voiceMessage"):
            url = (md.get("fileMessageData") or {}).get("downloadUrl") or ""
            if url:
                raw = _download_wa_media(url)
                text = (openai_transcribe_audio(raw, "wa_voice.ogg") if raw else "") or "[голосовое сообщение]"
        elif mtype == "albumMessage":
            # Green-API присылает маркер альбома отдельно от самих фотографий — не отвечаем преждевременно.
            log_message("whatsapp", cid, contact_label(cid, display_name), "in", "[альбом: ожидание фото]", wa_message_id=msg_id)
            return
        elif mtype == "imageMessage":
            fmd_img = md.get("fileMessageData") or {}
            caption = (fmd_img.get("caption") or "").strip()
            url = (fmd_img.get("downloadUrl") or fmd_img.get("url") or (md.get("imageMessageData") or {}).get("downloadUrl") or "").strip()
            text = caption or "[фото]"
            if url:
                raw = _download_wa_media(url)
                if raw:
                    image_b64 = base64.b64encode(raw).decode("ascii")
                    save_recent_image("whatsapp", cid, raw, caption=caption, mime=_detect_image_mime(raw))
        elif mtype == "stickerMessage":
            sticker_data = md.get("stickerMessageData") or md.get("fileMessageData") or {}
            emoji = (sticker_data.get("emoji") or "").strip()
            url = (
                sticker_data.get("downloadUrl")
                or sticker_data.get("url")
                or (md.get("fileMessageData") or {}).get("downloadUrl")
                or ""
            )
            text = f"[стикер {emoji}]".strip() if emoji else "[стикер]"
            if url:
                raw = _download_wa_media(url)
                if raw:
                    image_b64 = base64.b64encode(raw).decode("ascii")
        elif mtype == "documentMessage":
            fmd = md.get("fileMessageData") or {}
            fname = (fmd.get("fileName") or "document").strip()
            caption = (fmd.get("caption") or "").strip()
            url = fmd.get("downloadUrl") or ""
            snippet = ""
            if url:
                raw = _download_wa_media(url)
                if raw and b"\x00" not in raw[:2048]:
                    snippet = raw.decode("utf-8", errors="ignore")[:6000]
            text = (caption + "\n" if caption else "") + f"Документ {fname}" + (f":\n{snippet}" if snippet else "")
        elif mtype in ("contactMessage", "contactsArrayMessage"):
            saved_cards = _extract_and_save_wa_contact_cards(md, platform_source="wa_contact_card")
            text = (
                f"[карточка контакта: {', '.join(saved_cards)}]"
                if saved_cards
                else f"[{mtype}]"
            )
        elif mtype == "reactionMessage":
            rm = md.get("reactionMessage") or {}
            emoji = (rm.get("text") or rm.get("emoji") or "").strip()
            target_id = str((rm.get("key") or {}).get("id") or rm.get("stanzaId") or "").strip()
            if target_id and not quoted_id:
                quoted_id = target_id
                quoted_text = _wa_find_quoted_message(cid, quoted_id)
            text = f"[реакция {emoji}]".strip() if emoji else "[реакция]"
        else:
            text = f"[{mtype or 'сообщение'}]"

        raw_reply_body = (text or "").strip()
        if quoted_id or quoted_text:
            body_part = raw_reply_body or "Собеседник ответил цитатой без дополнительного текста. Отреагируй по смыслу цитаты."
            participant_name = contact_label(quoted_participant, "Вы") if quoted_participant else "Собеседник"
            quote_block = (
                "[ЦИТАТА ИСХОДНОГО СООБЩЕНИЯ]\n"
                f"Автор цитаты: {participant_name}\n"
                f"Процитированный текст: {quoted_text or 'текст цитаты не передан'}\n"
                "[КОНЕЦ ЦИТАТЫ]\n"
                "ТЕКСТ ОТВЕТА СОБЕСЕДНИКА:\n"
            )
            text = quote_block + body_part
        was_first_incoming = not has_prior_wa_incoming(cid)
        was_already_greeted = has_recent_wa_greeting(cid) or has_recent_wa_outgoing(cid)
        label = contact_label(cid, display_name)
        media_note = " [изображение приложено]" if (image_b64 and mtype in ("stickerMessage", "imageMessage")) else ""
        logged_text = (("[изменено] " if event_type == "editedMessage" else "") + text + media_note)
        log_message("whatsapp", cid, label, "in", logged_text, wa_message_id=msg_id)
        if raw_reply_body and re.match(r"^(?:сохрани|запиши|добавь)\s+(?:контакт|номер|телефон)\b", raw_reply_body, re.I):
            save_contact_from_text(raw_reply_body, platform="whatsapp", chat_id=cid, sender_name=label)

        if is_group:
            return

        if not is_wa_global_enabled():
            return

        # Не влезаем в диалог, если владелец сам недавно написал в этом чате
        owner_busy, owner_rem = is_owner_active_in_wa_chat(cid)
        if owner_busy:
            print(f"[WA pause] Владелец активен в {cid}, осталось {owner_rem}с — пропускаю автоответ.")
            return

        # Для фото даём короткую паузу, чтобы собрать все снимки из альбома WhatsApp в один ответ
        if mtype == "imageMessage":
            if not _wait_for_wa_album_collect(cid):
                return
            recent_imgs = get_recent_images("whatsapp", cid, limit=4)
            # Если подпись была на первом фото альбома, подтягиваем её к объединённому запросу
            if recent_imgs and (not text or text == "[фото]"):
                captions = [im["caption"] for im in recent_imgs if im.get("caption")]
                if captions:
                    text = captions[-1]

        aliases = resolve_wa_chat_aliases(cid)
        active_task = next((get_active_wa_task(x) for x in aliases if get_active_wa_task(x)), None)
        delegated = any(is_wa_chat_delegated(x) for x in aliases)
        legacy_autoreply = get_setting("legacy_wa_autoreply", "1") == "1"

        if delegated and (active_task or legacy_autoreply):
            with typing_heartbeat("whatsapp", cid):
                reply, err = ask_wa_delegated_reply(cid, label, text, image_b64=image_b64, is_first_time=(was_first_incoming and not was_already_greeted))
                if err:
                    enqueue_outbox("whatsapp", cid, {"text": text}, f"AI error: {err}", status="paused_ai")
                    notify_owner(f"⚠️ Ошибка WA ({label}): {err}", dedup_key=f"wa_err:{cid}", window_sec=300, critical=True)
                    return
                has_media_img = bool(image_b64)
                need_owner_match = WA_NEED_OWNER_RE.search(reply or "")
                raw_reply = WA_NEED_OWNER_RE.sub("", WA_DONE_RE.sub("", reply or "")).strip()
                clean_reply = _apply_wa_style_postfilters(
                    cid,
                    process_wa_media_tags(cid, raw_reply, contact_name=label),
                    contact_name=label,
                    has_media_image=has_media_img,
                )
                extra_owner_match = WA_NEED_OWNER_RE.search(clean_reply or "")
                clean_reply = WA_NEED_OWNER_RE.sub("", clean_reply or "").strip()
                if clean_reply and not _is_wa_garbage_reply(clean_reply):
                    if _wa_has_recent_duplicate_reply(cid, clean_reply, window_seconds=25):
                        return
                    ok, res = wa_send_humanlike(cid, clean_reply)
                    if ok and get_setting("wa_mirror_delegated_to_tg", "0") == "1":
                        notify_owner(f"📤 WA · {label}: {clean_reply}", dedup_key=f"wa_m:{cid}", window_sec=30)
                elif clean_reply and _is_wa_garbage_reply(clean_reply):
                    notify_owner(f"🛡️ Заблокирован мусорный автоответ WA ({label}): «{clean_reply[:120]}»", dedup_key=f"wa_trash:{cid}", window_sec=120)
                dispatch_wa_escalation(cid, label, need_owner_match, extra_owner_match)
        else:
            if get_setting("wa_summary_to_tg", "0") == "1":
                notify_owner(f"📌 WA · {label}: {logged_text[:200]}", dedup_key=f"wa_s:{cid}", window_sec=120)
    except Exception as exc:
        print("[WhatsApp payload error]", repr(exc))
        if dedup_key:
            unmark_update(dedup_key)
        raise


# =============================================================================
# BACKGROUND LOOPS
# =============================================================================
def _start_background_loops():
    global _bg_loops_started
    if not AUTO_START_BG_LOOPS:
        return
    with _bg_loops_lock:
        if _bg_loops_started:
            return
        _bg_loops_started = True

    def outbox_worker():
        time.sleep(5)
        if acquire_lease("outbox_flush", ttl_seconds=45):
            try:
                flush_due_reminders_once()
                flush_outbox_once()
            finally:
                release_lease("outbox_flush")
        while True:
            try:
                if acquire_lease("outbox_flush", ttl_seconds=45):
                    try:
                        flush_outbox_once()
                    finally:
                        release_lease("outbox_flush")
            except Exception as exc:
                print("[Outbox loop]", repr(exc))
            time.sleep(OUTBOX_RETRY_INTERVAL)

    def reminders_and_briefings_worker():
        time.sleep(5)
        while True:
            try:
                if acquire_lease("reminders_tick", ttl_seconds=18):
                    try:
                        flush_due_reminders_once()
                    finally:
                        release_lease("reminders_tick")
                now_loc = owner_now()
                today_str = now_loc.strftime("%Y-%m-%d")
                if TELEGRAM_ALLOWED_USER_ID:
                    if now_loc.hour == 8 and acquire_lease(f"briefing_morning:{today_str}", ttl_seconds=86400):
                        if get_setting("briefing_morning_done") != today_str:
                            entries = get_schedule_for_weekday(now_loc.weekday())
                            sched_txt = ", ".join(f"{e['time_slot']} {e['student_name']}" for e in entries) or "нет"
                            tg_send_text(TELEGRAM_ALLOWED_USER_ID, f"☀️ Утренний брифинг ({today_str}):\nРасписание: {sched_txt}\nАктивных поручений: {len(active_wa_tasks())}")
                            set_setting("briefing_morning_done", today_str)
                    elif now_loc.hour == 21 and acquire_lease(f"briefing_evening:{today_str}", ttl_seconds=86400):
                        if get_setting("briefing_evening_done") != today_str:
                            tg_send_text(TELEGRAM_ALLOWED_USER_ID, f"🌆 Вечерний брифинг ({today_str}):\nАктивных поручений: {len(active_wa_tasks())}\n{_build_chats_digest(hours=12, include_groups=False)[:1500]}")
                            set_setting("briefing_evening_done", today_str)
            except Exception as exc:
                print("[Reminders/Briefing loop]", repr(exc))
            time.sleep(20)

    def sync_worker():
        time.sleep(8)
        if WA_AUTO_SYNC_ON_START and wa_is_configured():
            try:
                wa_sync_contacts_and_messages(minutes=WA_AUTO_SYNC_MINUTES, force=True)
            except Exception as exc:
                print("[WA startup sync]", repr(exc))
        while True:
            try:
                wa_sync_contacts_and_messages(minutes=WA_AUTO_SYNC_MINUTES, force=False)
            except Exception as exc:
                print("[WA sync loop]", repr(exc))
            time.sleep(3600)

    for fn in (outbox_worker, reminders_and_briefings_worker, sync_worker):
        threading.Thread(target=fn, daemon=True).start()


def _shutdown_executor():
    if WA_EXECUTOR is not None:
        try:
            WA_EXECUTOR.shutdown(wait=False)
        except Exception:
            pass


# =============================================================================
# MINI APP & WEBHOOKS
# =============================================================================
def _verify_tg_init_data(init_data_raw):
    if not TELEGRAM_BOT_TOKEN:
        return False, {}
    if REQUIRE_ALLOWED_TG_USER_FOR_MINIAPP and not TELEGRAM_ALLOWED_USER_ID:
        return False, {}
    if not init_data_raw:
        return False, {}
    try:
        pairs = dict(parse_qsl(init_data_raw, keep_blank_values=True))
        received_hash = pairs.pop("hash", "")
        if not received_hash:
            return False, {}
        auth_date_raw = pairs.get("auth_date", "")
        if not auth_date_raw.isdigit():
            return False, {}
        auth_ts = int(auth_date_raw)
        if abs(time.time() - auth_ts) > MINIAPP_AUTH_TTL_SECONDS:
            return False, {}
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", TELEGRAM_BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, received_hash):
            return False, {}
        user_obj = json.loads(pairs.get("user") or "{}")
        if TELEGRAM_ALLOWED_USER_ID and str(user_obj.get("id") or "") != str(TELEGRAM_ALLOWED_USER_ID):
            return False, {}
        return True, user_obj
    except Exception:
        return False, {}


def _require_miniapp_auth():
    init_data = request.headers.get("X-Telegram-Init-Data") or request.args.get("initData") or ""
    ok, _ = _verify_tg_init_data(init_data)
    return ok


MINI_APP_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Кабинет Николь</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 p-4 max-w-xl mx-auto space-y-4">
  <h1 class="text-xl font-bold">Кабинет Николь</h1>
  <div id="status" class="text-xs text-slate-400">Загрузка...</div>
  <div id="totals" class="grid grid-cols-2 gap-2"></div>
  <div class="bg-slate-900 p-3 rounded-xl space-y-2">
    <div class="text-sm font-semibold">Расписание и оплаты</div>
    <div id="schedule" class="text-xs space-y-1"></div>
  </div>
  <script>
    const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
    if (tg) { tg.ready(); tg.expand(); }
    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }
    fetch("/api/summary", { headers: { "X-Telegram-Init-Data": tg ? tg.initData : "" } })
      .then(r => r.json()).then(d => {
        if (!d.ok) { document.getElementById("status").textContent = "Нет доступа"; return; }
        document.getElementById("status").textContent = `WA: ${d.wa_global_enabled ? "ВКЛ" : "СТОП"} · Outbox: ${Number(d.outbox_queued || 0)} (dead: ${Number(d.outbox_dead || 0)})`;
        document.getElementById("totals").innerHTML = (d.finance_totals || []).map(x =>
          `<div class="bg-slate-900 p-3 rounded-xl"><div class="text-xs text-slate-400">${esc(x.kind)} · ${esc(x.currency)}</div><div class="font-bold">${esc(x.total)}</div></div>`
        ).join("");
        document.getElementById("schedule").innerHTML = (d.schedule || []).map(s =>
          `<div>#${esc(s.weekday)} ${esc(s.time_slot)} — ${esc(s.student_name)} [${esc(s.payment_status)}]</div>`
        ).join("") || "Пусто";
      }).catch(() => {
        document.getElementById("status").textContent = "Ошибка загрузки данных";
      });
  </script>
</body>
</html>
"""


@app.get("/app")
def mini_app_page():
    headers = {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://telegram.org https://cdn.tailwindcss.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "frame-ancestors https://web.telegram.org https://telegram.org;"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    return MINI_APP_HTML, 200, headers


@app.get("/api/summary")
def api_summary():
    if not _require_miniapp_auth():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    with db(_backup=False) as conn:
        totals = [dict(r) for r in conn.execute("SELECT kind,currency,SUM(amount) AS total FROM finances GROUP BY kind,currency").fetchall()]
        sched = [dict(r) for r in conn.execute("SELECT * FROM schedule_entries WHERE active=1 ORDER BY weekday, time_slot LIMIT 500").fetchall()]
        outbox_queued = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status IN ('pending','retry','paused_ai')").fetchone()[0]
        outbox_dead = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status='dead'").fetchone()[0]
    return jsonify({"ok": True, "wa_global_enabled": is_wa_global_enabled(), "outbox_queued": outbox_queued, "outbox_dead": outbox_dead, "finance_totals": totals, "schedule": sched})


@app.post("/telegram-webhook")
def telegram_webhook():
    if not verify_webhook_secret(TELEGRAM_WEBHOOK_SECRET):
        return jsonify({"ok": False}), 401
    payload = request.get_json(silent=True) or {}
    if WA_EXECUTOR is not None:
        WA_EXECUTOR.submit(process_telegram_update, payload)
    else:
        threading.Thread(target=process_telegram_update, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/whatsapp-webhook")
def whatsapp_webhook():
    if not verify_webhook_secret(WHATSAPP_WEBHOOK_SECRET):
        return jsonify({"ok": False}), 401
    payload = request.get_json(silent=True) or {}
    if WA_EXECUTOR is not None:
        WA_EXECUTOR.submit(_process_whatsapp_payload, payload)
    else:
        threading.Thread(target=_process_whatsapp_payload, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})


@app.get("/health")
def health():
    queued = 0
    dead = 0
    try:
        with db(_backup=False) as conn:
            queued = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status IN ('pending','retry','paused_ai')").fetchone()[0]
            dead = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status='dead'").fetchone()[0]
    except Exception:
        queued = -1
    return jsonify({"ok": True, "wa_global_enabled": is_wa_global_enabled(), "tasks": len(active_wa_tasks()), "wa_configured": wa_is_configured(), "outbox_queued": queued, "outbox_dead": dead})


def run_polling():
    print("[Николь] Запущен локальный polling Telegram...")
    offset = 0
    while True:
        res = tg_api("getUpdates", {"offset": offset, "timeout": 25})
        if not res or not res.get("ok"):
            time.sleep(3)
            continue
        for upd in res.get("result") or []:
            offset = upd["update_id"] + 1
            if WA_EXECUTOR is not None:
                WA_EXECUTOR.submit(process_telegram_update, upd)
            else:
                threading.Thread(target=process_telegram_update, args=(upd,), daemon=True).start()


@contextmanager
def _bootstrap_file_lock():
    """Межпроцессный замок на отдельном файле, чтобы не создавать и не открывать DB_PATH до миграции/восстановления."""
    lock_path = os.path.abspath(DB_PATH) + ".bootstrap.lock"
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    if fcntl is None:
        with _db_init_lock:
            yield
        return
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _bootstrap_runtime():
    if os.getenv("SKIP_DB_BOOTSTRAP", "0") == "1":
        return
    with _bootstrap_file_lock():
        migrated = migrate_legacy_database_if_needed()
        restored = restore_latest_backup_if_needed()
        init_db()
        if migrated or restored or acquire_lease("db_bootstrap_backup", ttl_seconds=30):
            try:
                maybe_backup_database(force=True)
            finally:
                if not (migrated or restored):
                    release_lease("db_bootstrap_backup")
        print(f"[Николь] Основная база данных: {os.path.abspath(DB_PATH)}")
        print(f"[Николь] Каталог резервных копий: {os.path.abspath(DB_BACKUP_DIR)}")
    atexit.register(lambda: maybe_backup_database(force=True))
    atexit.register(_shutdown_executor)
    _start_background_loops()


try:
    _bootstrap_runtime()
except Exception as exc:
    print("[Николь] Безопасный старт с предупреждением:", repr(exc))

if __name__ == "__main__":
    if LOCAL_POLLING:
        run_polling()
    else:
        port = int(os.getenv("PORT", "10000"))
        app.run(host="0.0.0.0", port=port)
































































