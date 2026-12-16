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

# ==========================================
# 1. НАСТРОЙКИ И КЛЮЧИ
# ==========================================
DEFAULT_NEW_TOKEN = '9105804705:AAFLNy78kzhg4DIc7x20oT1mE05x-gsb1RI'
PUBLIC_BASE_URL = (
    os.environ.get('RENDER_EXTERNAL_URL', 'https://nikol-assistant.onrender.com')
    .strip()
    .rstrip('/')
)

MAIN_TG_TOKEN = (
    os.environ.get('TELEGRAM_BOT_TOKEN') or DEFAULT_NEW_TOKEN
).strip()
AGENT_TG_TOKEN = (
    os.environ.get('TG_AGENT_TOKEN') or DEFAULT_NEW_TOKEN
).strip()

ALLOWED_TG_ID = (
    os.environ.get('TELEGRAM_ALLOWED_USER_ID')
    or os.environ.get('ALLOWED_TELEGRAM_USER_ID')
    or ''
).strip()

GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '').strip()
# Используем топовый доступный движок по умолчанию (gemini-2.5-pro), если не задан другой
TEXT_MODEL = (
    os.environ.get('GEMINI_MODEL')
    or os.environ.get('GEMINI_TEXT_MODEL')
    or 'gemini-2.5-pro'
).strip()
IMAGE_MODEL = os.environ.get(
    'GEMINI_IMAGE_MODEL', 'gemini-2.5-flash-image'
).strip()

WA_INSTANCE_ID = (
    os.environ.get('GREEN_API_ID_INSTANCE')
    or os.environ.get('WHATSAPP_INSTANCE_ID')
    or ''
).strip()
WA_API_TOKEN = (
    os.environ.get('GREEN_API_TOKEN_INSTANCE')
    or os.environ.get('WHATSAPP_API_TOKEN')
    or ''
).strip()


def _default_green_api_url(instance_id):
  # Стандартный рабочий хост Green-API по умолчанию
  return 'https://api.green-api.com'


WA_API_URL = (
    os.environ.get('GREEN_API_URL')
    or os.environ.get('WHATSAPP_API_URL')
    or _default_green_api_url(WA_INSTANCE_ID)
).strip().rstrip('/')

WA_MEDIA_URL = (
    os.environ.get('GREEN_API_MEDIA_URL')
    or os.environ.get('WHATSAPP_MEDIA_URL')
    or WA_API_URL
).strip().rstrip('/')

DB_PATH = os.environ.get('DB_PATH', 'nikol_hub.db')
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


# ==========================================
# 2. БАЗА ДАННЫХ (ОБУЧЕНИЕ, НАСТРОЙКИ WA, КОНТАКТЫ, ФИНАНСЫ)
# ==========================================
def init_db():
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('''
        CREATE TABLE IF NOT EXISTS main_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            role TEXT,
            content TEXT
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS wa_contacts (
            alias TEXT PRIMARY KEY,
            phone TEXT NOT NULL
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS wa_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT,
            sender_name TEXT,
            phone TEXT,
            message_text TEXT,
            suggested_reply TEXT,
            status TEXT DEFAULT 'pending',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS finance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT,
            amount REAL,
            note TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS user_state (
            user_id TEXT PRIMARY KEY,
            mode TEXT,
            target_id TEXT
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS knowledge_base (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    ''')
  cur.execute(
      "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('wa_mode',"
      " 'approve')"
  )
  cur.execute(
      "INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('wa_style',"
      " 'вежливый, деловой, живой и без канцеляризмов')"
  )
  conn.commit()
  conn.close()


def get_setting(key, default=''):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('SELECT value FROM bot_settings WHERE key = ?', (key,))
  row = cur.fetchone()
  conn.close()
  return row[0] if row else default


def set_setting(key, value):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)',
      (key, str(value)),
  )
  conn.commit()
  conn.close()


def add_knowledge(fact):
  clean = fact.strip()
  if not clean:
    return
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('INSERT INTO knowledge_base (fact) VALUES (?)', (clean,))
  conn.commit()
  conn.close()


def get_all_knowledge():
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('SELECT id, fact FROM knowledge_base ORDER BY id DESC LIMIT 30')
  rows = cur.fetchall()
  conn.close()
  return rows


def delete_knowledge(fact_id):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('DELETE FROM knowledge_base WHERE id = ?', (fact_id,))
  conn.commit()
  conn.close()


def set_user_state(user_id, mode='', target_id=''):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT OR REPLACE INTO user_state (user_id, mode, target_id)'
      ' VALUES (?, ?, ?)',
      (str(user_id), mode, str(target_id)),
  )
  conn.commit()
  conn.close()


def get_user_state(user_id):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT mode, target_id FROM user_state WHERE user_id = ?',
      (str(user_id),),
  )
  row = cur.fetchone()
  conn.close()
  return row if row else ('', '')


def save_main_msg(user_id, role, content):
  if not content:
    return
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO main_messages (user_id, role, content) VALUES (?, ?, ?)',
      (str(user_id), role, content),
  )
  conn.commit()
  conn.close()


def get_all_contacts():
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('SELECT alias, phone FROM wa_contacts ORDER BY alias')
  rows = cur.fetchall()
  conn.close()
  return {k: v for k, v in rows}


def save_contact(alias, phone):
  clean_phone = re.sub(r'\D', '', phone)
  if not clean_phone or not alias.strip():
    return False
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT OR REPLACE INTO wa_contacts (alias, phone) VALUES (?, ?)',
      (alias.strip().lower(), clean_phone),
  )
  conn.commit()
  conn.close()
  return True


def log_wa_event(
    chat_id, sender_name, phone, text, suggested_reply='', status='pending'
):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO wa_events (chat_id, sender_name, phone, message_text,'
      ' suggested_reply, status) VALUES (?, ?, ?, ?, ?, ?)',
      (chat_id, sender_name, phone, text, suggested_reply, status),
  )
  event_id = cur.lastrowid
  conn.commit()
  conn.close()
  return event_id


def get_wa_event(event_id):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT id, chat_id, sender_name, phone, message_text, suggested_reply,'
      ' status FROM wa_events WHERE id = ?',
      (event_id,),
  )
  row = cur.fetchone()
  conn.close()
  return row


def update_wa_event_status(event_id, status):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'UPDATE wa_events SET status = ? WHERE id = ?', (status, event_id)
  )
  conn.commit()
  conn.close()


def get_recent_wa_events(limit=8):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT id, chat_id, sender_name, phone, message_text, status FROM'
      ' wa_events ORDER BY id DESC LIMIT ?',
      (limit,),
  )
  rows = cur.fetchall()
  conn.close()
  return rows


def add_finance_record(kind, amount, note):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO finance_records (kind, amount, note) VALUES (?, ?, ?)',
      (kind, float(amount), note),
  )
  conn.commit()
  conn.close()


def get_finance_summary():
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      "SELECT COALESCE(SUM(amount), 0) FROM finance_records WHERE kind = 'income'"
  )
  inc = cur.fetchone()[0]
  cur.execute(
      'SELECT COALESCE(SUM(amount), 0) FROM finance_records WHERE kind ='
      " 'expense'"
  )
  exp = cur.fetchone()[0]
  cur.execute(
      'SELECT kind, amount, note FROM finance_records ORDER BY id DESC LIMIT 5'
  )
  recent = cur.fetchall()
  conn.close()
  return inc, exp, recent


def parse_finance_from_context(user_text, forced_kind=''):
  """Умно разбирает суммы и контекст ('обед вышел на 1500', 'пришло 30к за заказ') и определяет доход/расход."""
  if not user_text:
    return None

  # Быстрый разбор через топовый движок Gemini с учётом контекста
  if client:
    try:
      kind_hint = (
          f"Принудительный тип операции: '{forced_kind}' ('income' = доход, 'expense' = расход)."
          if forced_kind in ('income', 'expense')
          else 'Определи по смыслу фразы, это доход (income) или расход (expense).'
      )
      prompt = f"""Разбери финансовую запись пользователя из контекста.
{kind_hint}
Фраза: "{user_text}"

Верни строго JSON без markdown:
{{"kind": "income или expense", "amount": число, "note": "краткое описание"}}
Если суммы в фразе нет, верни {{"amount": 0}}."""

      resp = client.models.generate_content(
          model=TEXT_MODEL,
          contents=prompt,
          config=types.GenerateContentConfig(temperature=0.2),
      )
      raw = re.sub(r'```json|```', '', (resp.text or '')).strip()
      data = json.loads(raw)
      amt = float(str(data.get('amount') or 0).replace(',', '.').replace(' ', ''))
      if amt > 0:
        kind = forced_kind if forced_kind in ('income', 'expense') else (
            'income' if str(data.get('kind')).lower() == 'income' else 'expense'
        )
        note = str(data.get('note') or user_text).strip()
        return kind, amt, note
    except Exception as e:
      print(f'[Finance AI parse fallback] {e}')

  # Резервный локальный парсер (включая суффиксы 'к'/'тыс')
  m = re.search(r'(\d+(?:[.,]\d+)?)\s*(к|тыс)?', user_text.lower())
  if not m:
    return None
  amt = float(m.group(1).replace(',', '.'))
  if m.group(2) in ('к', 'тыс'):
    amt *= 1000.0
  if amt <= 0:
    return None

  if forced_kind in ('income', 'expense'):
    kind = forced_kind
  else:
    income_markers = ('пришл', 'доход', 'зарплат', 'получил', 'оплатил клиент', 'прилетело', 'аванс', 'выручк')
    kind = 'income' if any(w in user_text.lower() for w in income_markers) else 'expense'

  note = re.sub(r'(\d+(?:[.,]\d+)?)\s*(к|тыс)?', '', user_text, count=1, flags=re.IGNORECASE).strip(' -—:,.')
  return kind, amt, (note or 'операция')


def build_system_instruction():
  wa_mode = get_setting('wa_mode', 'approve')
  wa_style = get_setting('wa_style', 'вежливый, деловой, живой')
  facts = get_all_knowledge()
  facts_block = (
      '\n'.join(f'- {f[1]}' for f in facts)
      if facts
      else '- Пока специальных правил нет'
  )

  return f"""Ты — Сэм, умный обучаемый ИИ-ассистент Семёна Викторовича и главный командный центр в Telegram.
Твоя задача: помогать Семёну, обучаться новым правилам и управлять ботом-исполнителем в WhatsApp.

Текущие настройки WhatsApp-агента:
- Режим ответов на входящие: {wa_mode} ('approve' = строго после одобрения Семёна, 'auto' = авто-ответ по правилам)
- Стиль общения в WhatsApp: {wa_style}

База знаний и правила, которым Семён тебя обучил:
{facts_block}

Если Семён просит запомнить правило, факт, прайс, график или инструкцию (например: «Запомни...», «Обучись...», «Правило:...»), добавь в конце ответа тег:
[LEARN: точная формулировка правила или факта]

Если Семён приказывает написать или ответить кому-то в WhatsApp (по имени контакта, номеру или из входящих сообщений):
1. Найди получателя в списке контактов или недавних входящих WhatsApp.
2. Сам сгенерируй грамотный, естественный текст сообщения от лица Семёна на основе его поручения, стиля общения ({wa_style}) и твоей базы знаний.
3. Добавь в самом конце ответа JSON-команду для WhatsApp-бота:
[WA_ACTION: {{"phone": "77001234567", "text": "сгенерированный текст для whatsapp", "image_prompt": ""}}]

Если Семён просит нарисовать картинку только для Telegram — укажи "phone": "", "image_prompt": "описание на английском".
Если не хватает контакта (нет в базе и не назван номер) — вежливо уточни номер у Семёна и НЕ добавляй [WA_ACTION].
Общайся живо, чётко, без канцеляризмов."""


def build_main_prompt(user_id, new_user_text):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT role, content FROM main_messages WHERE user_id = ? ORDER BY id'
      ' DESC LIMIT 16',
      (str(user_id),),
  )
  rows = cur.fetchall()
  conn.close()
  rows.reverse()

  contacts = get_all_contacts()
  contacts_line = 'Адресная книга контактов WA: ' + (
      ', '.join(f'{k}: {v}' for k, v in contacts.items())
      if contacts
      else 'пусто'
  )
  recent_wa = get_recent_wa_events(limit=6)
  wa_line = 'Последние входящие в WA: ' + (
      '; '.join(f'[{r[5]}] {r[2]} ({r[3] or r[1]}): «{r[4]}»' for r in recent_wa)
      if recent_wa
      else 'нет'
  )

  lines = [contacts_line, wa_line, '', 'История диалога:']
  for role, content in rows:
    who = 'Семён' if role == 'user' else 'Сэм'
    lines.append(f'{who}: {content}')
  lines.append(f'Семён: {new_user_text}')
  lines.append('Сэм:')
  return '\n'.join(lines)


# ==========================================
# 3. МЕНЮ И КНОПКИ КАБИНЕТА В TELEGRAM
# ==========================================
CABINET_KEYBOARD = {
    'keyboard': [
        [{'text': '💬 WhatsApp Центр'}, {'text': '🧠 Память и Обучение'}],
        [{'text': '📒 Контакты'}, {'text': '💰 Финансы'}],
        [{'text': '⚙️ Настройки и Статус'}],
    ],
    'resize_keyboard': True,
    'persistent': True,
}


def tg_typing(token, chat_id, action='typing'):
  if not token or not chat_id:
    return
  try:
    requests.post(
        f'https://api.telegram.org/bot{token}/sendChatAction',
        json={'chat_id': chat_id, 'action': action},
        timeout=5,
    )
  except Exception:
    pass


def tg_send_text(token, chat_id, text, reply_markup=None):
  if not token or not chat_id or not text:
    return
  payload = {'chat_id': chat_id, 'text': text[:4000]}
  if reply_markup:
    payload['reply_markup'] = reply_markup
  try:
    requests.post(
        f'https://api.telegram.org/bot{token}/sendMessage',
        json=payload,
        timeout=10,
    )
  except Exception as e:
    print(f'[TG sendMessage error] {e}')


def tg_answer_callback(token, callback_id, text=''):
  if not token or not callback_id:
    return
  try:
    requests.post(
        f'https://api.telegram.org/bot{token}/answerCallbackQuery',
        json={'callback_query_id': callback_id, 'text': text},
        timeout=5,
    )
  except Exception:
    pass


def tg_send_photo(token, chat_id, img_bytes, caption=''):
  if not token or not chat_id or not img_bytes:
    return
  try:
    requests.post(
        f'https://api.telegram.org/bot{token}/sendPhoto',
        data={'chat_id': chat_id, 'caption': (caption or '')[:1024]},
        files={'photo': ('image.png', io.BytesIO(img_bytes), 'image/png')},
        timeout=25,
    )
  except Exception as e:
    print(f'[TG sendPhoto error] {e}')


def tg_download_voice(token, file_id):
  if not token or not file_id:
    return None
  try:
    info = requests.get(
        f'https://api.telegram.org/bot{token}/getFile',
        params={'file_id': file_id},
        timeout=10,
    ).json()
    file_path = info.get('result', {}).get('file_path')
    if not file_path:
      return None
    return requests.get(
        f'https://api.telegram.org/file/bot{token}/{file_path}', timeout=15
    ).content
  except Exception as e:
    print(f'[TG voice download error] {e}')
    return None


def register_webhooks():
  time.sleep(2)
  if not PUBLIC_BASE_URL:
    return
  targets = []
  if MAIN_TG_TOKEN:
    targets.append((MAIN_TG_TOKEN, f'{PUBLIC_BASE_URL}/telegram-webhook'))
  if AGENT_TG_TOKEN and AGENT_TG_TOKEN != MAIN_TG_TOKEN:
    targets.append((AGENT_TG_TOKEN, f'{PUBLIC_BASE_URL}/wa-agent-webhook'))

  for token, hook_url in targets:
    try:
      r = requests.get(
          f'https://api.telegram.org/bot{token}/setWebhook',
          params={'url': hook_url},
          timeout=10,
      )
      print(f'[setWebhook -> {hook_url}] {r.text}')
    except Exception as e:
      print(f'[setWebhook error] {e}')


# ==========================================
# 4. GEMINI И WHATSAPP УТИЛИТЫ
# ==========================================
def transcribe_voice(ogg_bytes):
  if not client or not ogg_bytes:
    return None
  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=[
            types.Part.from_bytes(data=ogg_bytes, mime_type='audio/ogg'),
            (
                'Распознай речь из этого голосового сообщения точно и верни'
                ' только текст без пояснений и кавычек.'
            ),
        ],
    )
    return (resp.text or '').strip()
  except Exception as e:
    print(f'[Gemini audio error] {e}')
    return None


def generate_image_bytes(prompt):
  if not client or not prompt:
    return None
  try:
    resp = client.models.generate_content(
        model=IMAGE_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=['IMAGE', 'TEXT'],
        ),
    )
    for cand in getattr(resp, 'candidates', None) or []:
      for part in getattr(getattr(cand, 'content', None), 'parts', None) or []:
        inline_data = getattr(part, 'inline_data', None)
        if inline_data and getattr(inline_data, 'data', None):
          raw = inline_data.data
          return raw if isinstance(raw, bytes) else base64.b64decode(raw)
  except Exception as e:
    print(f'[Gemini image error] {e}')
  return None


def _wa_bases():
  if not (WA_API_URL and WA_INSTANCE_ID and WA_API_TOKEN):
    return None, None
  api_base = f'{WA_API_URL}/waInstance{WA_INSTANCE_ID}'
  media_base = (
      f'{WA_MEDIA_URL}/waInstance{WA_INSTANCE_ID}' if WA_MEDIA_URL else api_base
  )
  return api_base, media_base


def wa_send(target, text='', img_bytes=None, caption=''):
  target_str = str(target or '').strip()
  if not target_str:
    return False, 'не указан получатель'

  if '@' not in target_str:
    digits = re.sub(r'\D', '', target_str)
    if not digits:
      return False, 'некорректный номер'
    chat_id = f'{digits}@c.us'
  else:
    chat_id = target_str

  api_base, media_base = _wa_bases()
  if not api_base:
    return False, 'WhatsApp API не подключён в Render'

  typing_ms = int(min(max(len(text or caption or '') * 45, 2000), 8000))
  try:
    requests.post(
        f'{api_base}/sendTyping/{WA_API_TOKEN}',
        json={
            'chatId': chat_id,
            'typingTime': typing_ms,
            'typingType': 'image' if img_bytes else 'text',
        },
        timeout=6,
    )
  except Exception:
    pass

  time.sleep(min(typing_ms / 1000.0, 2.5))

  try:
    if img_bytes:
      r = requests.post(
          f'{media_base}/sendFileByUpload/{WA_API_TOKEN}',
          data={
              'chatId': chat_id,
              'fileName': 'image.png',
              'caption': (caption or text or '')[:1024],
              'typingTime': typing_ms,
              'typingType': 'image',
          },
          files={'file': ('image.png', io.BytesIO(img_bytes), 'image/png')},
          timeout=30,
      )
      return r.ok, 'отправлено' if r.ok else f'ошибка WA: {r.text}'

    if text:
      r = requests.post(
          f'{api_base}/sendMessage/{WA_API_TOKEN}',
          json={
              'chatId': chat_id,
              'message': text,
              'typingTime': typing_ms,
          },
          timeout=15,
      )
      return r.ok, 'отправлено' if r.ok else f'ошибка WA: {r.text}'
    return False, 'пустое сообщение'
  except Exception as e:
    return False, f'ошибка сети WA: {e}'


def analyze_incoming_wa(sender_name, phone, text):
  if not client:
    return f'Сообщение от {sender_name}: {text}', 'Принял, скоро отвечу.'

  wa_style = get_setting('wa_style', 'вежливый, деловой, живой')
  facts = get_all_knowledge()
  facts_block = (
      '\n'.join(f'- {f[1]}' for f in facts) if facts else '- Правил пока нет'
  )

  prompt = f"""Ты — ИИ-агент WhatsApp для Семёна. Проанализируй входящее сообщение и составь ответ строго по правилам Семёна.
Стиль общения: {wa_style}
Правила и знания Семёна:
{facts_block}

Отправитель: {sender_name} ({phone})
Текст сообщения: {text}

Верни ответ строго в формате JSON без markdown:
{{"summary": "короткая выжимка в 1-2 предложения: кто написал, чего хочет, насколько срочно", "draft": "текст ответа от лица Семёна с учётом его стиля и правил"}}"""

  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.5),
    )
    raw = re.sub(r'```json|```', '', (resp.text or '')).strip()
    parsed = json.loads(raw)
    return (
        parsed.get('summary') or text,
        parsed.get('draft') or 'Принял, чуть позже отвечу.',
    )
  except Exception:
    return f'Входящее от {sender_name}: {text}', 'Принял, чуть позже отвечу.'


# ==========================================
# 5. ЭКРАНЫ ЛИЧНОГО КАБИНЕТА В TELEGRAM
# ==========================================
def show_cabinet_home(token, chat_id):
  api_base, _ = _wa_bases()
  wa_mode = get_setting('wa_mode', 'approve')
  mode_label = (
      '🔒 Только по вашему одобрению'
      if wa_mode == 'approve'
      else '⚡ Авто-ответ по правилам'
  )
  wa_status = 'подключён' if api_base else 'ожидает настройки Green-API'
  facts_count = len(get_all_knowledge())
  contacts_count = len(get_all_contacts())

  text = (
      '🎛 Командный центр Сэма\n\n'
      f'• Шлюз WhatsApp: {wa_status}\n'
      f'• Режим ответов WA: {mode_label}\n'
      f'• Правил в памяти ИИ: {facts_count} | Контактов: {contacts_count}\n\n'
      'Выбирайте раздел ниже или просто напишите / надиктуйте задачу:'
  )
  tg_send_text(token, chat_id, text, reply_markup=CABINET_KEYBOARD)


def show_wa_center(token, chat_id):
  wa_mode = get_setting('wa_mode', 'approve')
  wa_style = get_setting('wa_style', 'вежливый, деловой, живой')
  mode_text = (
      '🔒 Строгий (только после вашего одобрения)'
      if wa_mode == 'approve'
      else '⚡ Авто-ответ (по вашим правилам + отчёт вам)'
  )

  lines = [
      '💬 Управление WhatsApp-ботом\n',
      f'• Режим: {mode_text}',
      f'• Стиль ответов: {wa_style}\n',
      'Последние входящие:',
  ]
  events = get_recent_wa_events(limit=5)
  if not events:
    lines.append('— входящих сообщений пока нет')
  else:
    for ev in events:
      ev_id, _, name, phone, msg_txt, status = ev
      lines.append(f'#{ev_id} | {name} ({phone}): «{msg_txt}» [{status}]')

  inline = {
      'inline_keyboard': [
          [
              {
                  'text': '🔒 Режим: Одобрять',
                  'callback_data': 'wa_mode:approve',
              },
              {'text': '⚡ Режим: Авто', 'callback_data': 'wa_mode:auto'},
          ],
          [{'text': '🎭 Изменить стиль ответов', 'callback_data': 'wa_style'}],
          [{'text': '✍️ Написать через ИИ в WA', 'callback_data': 'wa_new'}],
          [{'text': '🔄 Обновить', 'callback_data': 'wa_refresh'}],
      ]
  }
  tg_send_text(token, chat_id, '\n'.join(lines), reply_markup=inline)


def show_knowledge_panel(token, chat_id):
  facts = get_all_knowledge()
  lines = [
      '🧠 Обучаемая память ИИ\n',
      'Сэм учитывает эти знания при общении с вами и при генерации ответов в'
      ' WhatsApp:\n',
  ]
  if not facts:
    lines.append(
        '— Пока пусто. Вы можете обучить меня кнопкой ниже или фразой'
        ' «Запомни: ...» в чате.'
    )
  else:
    for idx, (f_id, fact) in enumerate(facts[:15], 1):
      lines.append(f'{idx}. [#{f_id}] {fact}')

  inline = {
      'inline_keyboard': [
          [{'text': '➕ Обучить новому правилу', 'callback_data': 'know_add'}],
          [{'text': '🗑 Удалить правило по №', 'callback_data': 'know_del'}],
      ]
  }
  tg_send_text(token, chat_id, '\n'.join(lines), reply_markup=inline)


def show_finance_panel(token, chat_id):
  inc, exp, recent = get_finance_summary()
  bal = inc - exp
  lines = [
      '💰 Финансовый кабинет\n',
      f'• Поступления: +{inc:,.0f}',
      f'• Расходы: -{exp:,.0f}',
      f'• Баланс: {bal:,.0f}\n',
      'Последние операции:',
  ]
  if not recent:
    lines.append('— пока записей нет')
  else:
    for kind, amount, note in recent:
      sign = '+' if kind == 'income' else '-'
      lines.append(f'• {sign}{amount:,.0f} — {note}')

  inline = {
      'inline_keyboard': [
          [
              {'text': '➕ Доход', 'callback_data': 'fin_add_inc'},
              {'text': '➖ Расход', 'callback_data': 'fin_add_exp'},
          ]
      ]
  }
  tg_send_text(token, chat_id, '\n'.join(lines), reply_markup=inline)


def show_contacts_panel(token, chat_id):
  contacts = get_all_contacts()
  if not contacts:
    text = (
        '📒 Адресная книга WhatsApp\n\nСписок пока пуст. Добавьте контакты,'
        ' чтобы давать команды по имени (например: «Напиши Алексею...»).'
    )
  else:
    items = '\n'.join(f'• {k.capitalize()}: {v}' for k, v in contacts.items())
    text = f'📒 Адресная книга WhatsApp\n\n{items}'

  inline = {
      'inline_keyboard': [
          [{'text': '➕ Добавить контакт(ы)', 'callback_data': 'contact_add'}]
      ]
  }
  tg_send_text(token, chat_id, text, reply_markup=inline)


def show_settings_panel(token, chat_id):
  api_base, _ = _wa_bases()
  wa_mode = get_setting('wa_mode', 'approve')
  text = (
      '⚙️ Настройки и диагностика\n\n'
      f'• Модель ИИ: {TEXT_MODEL}\n'
      f'• Ключ Gemini: {"активен" if GEMINI_API_KEY else "НЕ ЗАДАН"}\n'
      f'• Шлюз WhatsApp (Green-API): {"активен" if api_base else "НЕ ЗАДАН"}\n'
      '• Режим WhatsApp:'
      f' {"Строгий (одобрение)" if wa_mode == "approve" else "Авто-ответ по правилам"}\n'
      f'• Webhook URL для Green-API:\n{PUBLIC_BASE_URL}/whatsapp/webhook'
  )
  tg_send_text(token, chat_id, text, reply_markup=CABINET_KEYBOARD)


# ==========================================
# 6. ОБРАБОТКА ВХОДЯЩИХ ИЗ TELEGRAM И WHATSAPP
# ==========================================
def handle_callback(token, cb):
  cb_id = cb.get('id')
  data = cb.get('data', '')
  msg = cb.get('message') or {}
  chat_id = str(msg.get('chat', {}).get('id', ''))
  user_id = str(cb.get('from', {}).get('id', ''))

  if ALLOWED_TG_ID and user_id != ALLOWED_TG_ID:
    return

  if data.startswith('wa_mode:'):
    new_mode = data.split(':', 1)[1]
    set_setting('wa_mode', new_mode)
    label = (
        'Режим: только по одобрению'
        if new_mode == 'approve'
        else 'Режим: авто-ответ по правилам'
    )
    tg_answer_callback(token, cb_id, label)
    show_wa_center(token, chat_id)

  elif data == 'wa_style':
    set_user_state(user_id, 'awaiting_wa_style', '')
    tg_answer_callback(token, cb_id)
    tg_send_text(
        token,
        chat_id,
        '🎭 Напишите, как WhatsApp-бот должен общаться с людьми.\n'
        'Например: «Кратко, уверенно, на Вы» или «Дружелюбно и по-свойски».',
    )

  elif data.startswith('wa_send_draft:'):
    ev_id = int(data.split(':', 1)[1])
    ev = get_wa_event(ev_id)
    if not ev:
      tg_answer_callback(token, cb_id, 'Сообщение не найдено')
      return
    _, wa_chat_id, name, _, _, draft, _ = ev
    ok, status = wa_send(wa_chat_id, text=draft)
    if ok:
      update_wa_event_status(ev_id, 'отправлено')
      tg_answer_callback(token, cb_id, 'Отправлено в WhatsApp!')
      tg_send_text(
          token, chat_id, f'✅ Отправлено в WhatsApp для {name}:\n«{draft}»'
      )
    else:
      tg_answer_callback(token, cb_id, 'Ошибка отправки')
      tg_send_text(token, chat_id, f'❌ Не удалось отправить: {status}')

  elif data.startswith('wa_custom_reply:'):
    ev_id = int(data.split(':', 1)[1])
    ev = get_wa_event(ev_id)
    if not ev:
      tg_answer_callback(token, cb_id, 'Сообщение не найдено')
      return
    set_user_state(user_id, 'awaiting_wa_reply', str(ev_id))
    tg_answer_callback(token, cb_id, 'Жду указание')
    tg_send_text(
        token,
        chat_id,
        f'✍️ Напишите или надиктуйте голосом, что ответить для {ev[2]} (ИИ'
        ' красиво оформит текст и отправит):',
    )

  elif data.startswith('wa_ignore:'):
    ev_id = int(data.split(':', 1)[1])
    update_wa_event_status(ev_id, 'пропущено')
    tg_answer_callback(token, cb_id, 'Пропущено')
    tg_send_text(token, chat_id, f'🔕 Сообщение #{ev_id} оставлено без ответа.')

  elif data == 'wa_new':
    set_user_state(user_id, 'awaiting_wa_new', '')
    tg_answer_callback(token, cb_id)
    tg_send_text(
        token,
        chat_id,
        '✍️ Напишите задачу для отправки в WhatsApp.\n'
        'Например: «Алексей скажи что буду в 18:00» или «77001234567'
        ' уточни по оплате».',
    )

  elif data == 'wa_refresh':
    tg_answer_callback(token, cb_id, 'Обновлено')
    show_wa_center(token, chat_id)

  elif data == 'know_add':
    set_user_state(user_id, 'awaiting_know_add', '')
    tg_answer_callback(token, cb_id)
    tg_send_text(
        token,
        chat_id,
        '🧠 Напишите новое правило или информацию, которую должен запомнить'
        ' ИИ:\nНапример: «Если спрашивают цену — консультация стоит 10 000'
        ' тенге, запись через этот чат».',
    )

  elif data == 'know_del':
    set_user_state(user_id, 'awaiting_know_del', '')
    tg_answer_callback(token, cb_id)
    tg_send_text(
        token,
        chat_id,
        '🗑 Введите номер # правила из списка, которое нужно удалить'
        ' (например: 3):',
    )

  elif data in ('fin_add_inc', 'fin_add_exp'):
    mode = 'awaiting_fin_inc' if data == 'fin_add_inc' else 'awaiting_fin_exp'
    set_user_state(user_id, mode, '')
    tg_answer_callback(token, cb_id)
    label = 'доход' if data == 'fin_add_inc' else 'расход'
    tg_send_text(
        token,
        chat_id,
        f'Введите {label} в формате: Сумма Комментарий\nНапример: 15000 обед',
    )

  elif data == 'contact_add':
    set_user_state(user_id, 'awaiting_contact', '')
    tg_answer_callback(token, cb_id)
    tg_send_text(
        token,
        chat_id,
        'Введите контакт (или сразу список, каждый с новой строки):\n'
        'Алексей 77001234567\n'
        'Марина 77019876543',
    )


def generate_ai_message_for_wa(recipient_name, raw_instruction):
  if not client:
    return raw_instruction
  wa_style = get_setting('wa_style', 'вежливый, деловой, живой')
  facts = get_all_knowledge()
  facts_block = '\n'.join(f'- {f[1]}' for f in facts) if facts else '- Нет'
  prompt = f"""Семён дал поручение отправить сообщение в WhatsApp для: {recipient_name}.
Суть поручения Семёна: {raw_instruction}
Стиль общения: {wa_style}
Правила и знания Семёна:
{facts_block}

Напиши только готовый текст сообщения для отправки в WhatsApp от имени Семёна (без кавычек и лишних пояснений)."""
  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.6),
    )
    return (resp.text or raw_instruction).strip()
  except Exception:
    return raw_instruction


def handle_tg_update(token, data):
  if 'callback_query' in data:
    handle_callback(token, data['callback_query'])
    return

  msg = data.get('message')
  if not msg:
    return

  chat_id = str(msg.get('chat', {}).get('id', ''))
  user_id = str(msg.get('from', {}).get('id', ''))

  if ALLOWED_TG_ID and user_id != ALLOWED_TG_ID:
    return

  tg_typing(token, chat_id, 'typing')

  user_text = ''
  if 'text' in msg:
    user_text = msg['text'].strip()
  elif 'voice' in msg:
    ogg = tg_download_voice(token, msg['voice'].get('file_id'))
    if ogg:
      user_text = transcribe_voice(ogg) or ''
      if user_text:
        tg_send_text(token, chat_id, f'услышал: «{user_text}»')
        tg_typing(token, chat_id, 'typing')

  if not user_text:
    return

  # Навигация по кнопкам кабинета
  if user_text in ('/start', '/menu', 'Меню', 'Кабинет'):
    set_user_state(user_id, '', '')
    show_cabinet_home(token, chat_id)
    return
  if user_text == '💬 WhatsApp Центр':
    set_user_state(user_id, '', '')
    show_wa_center(token, chat_id)
    return
  if user_text == '🧠 Память и Обучение':
    set_user_state(user_id, '', '')
    show_knowledge_panel(token, chat_id)
    return
  if user_text == '💰 Финансы':
    set_user_state(user_id, '', '')
    show_finance_panel(token, chat_id)
    return
  if user_text == '📒 Контакты':
    set_user_state(user_id, '', '')
    show_contacts_panel(token, chat_id)
    return
  if user_text == '⚙️ Настройки и Статус':
    set_user_state(user_id, '', '')
    show_settings_panel(token, chat_id)
    return

  # Обработка пошаговых состояний из кнопок
  mode, target_id = get_user_state(user_id)
  if mode == 'awaiting_wa_style':
    set_user_state(user_id, '', '')
    set_setting('wa_style', user_text)
    tg_send_text(token, chat_id, f'✅ Стиль ответов обновлён: «{user_text}»')
    show_wa_center(token, chat_id)
    return

  if mode == 'awaiting_know_add':
    set_user_state(user_id, '', '')
    add_knowledge(user_text)
    tg_send_text(token, chat_id, '✅ Запомнил и добавил в базу знаний ИИ!')
    show_knowledge_panel(token, chat_id)
    return

  if mode == 'awaiting_know_del':
    set_user_state(user_id, '', '')
    digits = re.sub(r'\D', '', user_text)
    if digits:
      delete_knowledge(int(digits))
      tg_send_text(token, chat_id, f'🗑 Правило #{digits} удалено.')
    show_knowledge_panel(token, chat_id)
    return

  if mode == 'awaiting_wa_reply' and target_id:
    set_user_state(user_id, '', '')
    ev = get_wa_event(int(target_id))
    if ev:
      crafted = generate_ai_message_for_wa(ev[2], user_text)
      ok, status = wa_send(ev[1], text=crafted)
      if ok:
        update_wa_event_status(int(target_id), 'отправлено')
        tg_send_text(
            token,
            chat_id,
            f'✅ ИИ оформил и отправил в WhatsApp для {ev[2]}:\n«{crafted}»',
            reply_markup=CABINET_KEYBOARD,
        )
      else:
        tg_send_text(
            token,
            chat_id,
            f'❌ Ошибка отправки: {status}',
            reply_markup=CABINET_KEYBOARD,
        )
    return

  if mode == 'awaiting_wa_new':
    set_user_state(user_id, '', '')
    parts = user_text.split(maxsplit=1)
    if len(parts) < 2:
      tg_send_text(
          token, chat_id, 'Нужно указать имя контакта (или номер) и суть текста.'
      )
      return
    recipient, raw_body = parts[0], parts[1]
    contacts = get_all_contacts()
    phone = contacts.get(recipient.lower(), recipient)
    crafted = generate_ai_message_for_wa(recipient, raw_body)
    ok, status = wa_send(phone, text=crafted)
    tg_send_text(
        token,
        chat_id,
        f'{"✅ Отправлено" if ok else "❌ Ошибка"} ({phone}):\n«{crafted}»\n[{status}]',
        reply_markup=CABINET_KEYBOARD,
    )
    return

  if mode in ('awaiting_fin_inc', 'awaiting_fin_exp'):
    set_user_state(user_id, '', '')
    forced_kind = 'income' if mode == 'awaiting_fin_inc' else 'expense'
    parsed = parse_finance_from_context(user_text, forced_kind=forced_kind)
    if parsed:
      kind, amt, note = parsed
      add_finance_record(kind, amt, note)
      label = 'Доход' if kind == 'income' else 'Расход'
      tg_send_text(token, chat_id, f'✅ Записал {label}: {amt:,.0f} — «{note}»')
      show_finance_panel(token, chat_id)
    else:
      tg_send_text(
          token,
          chat_id,
          'Не нашёл сумму в сообщении. Напишите, например: «обед вышел на 1500»'
          ' или «25000 зарплата».',
          reply_markup=CABINET_KEYBOARD,
      )
    return

  if mode == 'awaiting_contact':
    set_user_state(user_id, '', '')
    added = 0
    for line in user_text.splitlines():
      line = line.strip()
      if not line:
        continue
      m_phone = re.search(r'(\+?\d[\d\s\-()]{6,16}\d)', line)
      if m_phone:
        phone_digits = re.sub(r'\D', '', m_phone.group(1))
        name_part = line.replace(m_phone.group(1), '').strip(' -—:,;')
        if not name_part:
          name_part = f'Контакт {phone_digits[-4:]}'
        if save_contact(name_part, phone_digits):
          added += 1
    if added:
      tg_send_text(
          token,
          chat_id,
          f'✅ Сохранил в адресную книгу контактов: {added}',
          reply_markup=CABINET_KEYBOARD,
      )
      show_contacts_panel(token, chat_id)
    else:
      tg_send_text(
          token,
          chat_id,
          'Не удалось распознать номер. Напишите в формате: Алексей'
          ' 77001234567',
          reply_markup=CABINET_KEYBOARD,
      )
    return

  # Если пользователь в обычном чате явно указывает финансовую операцию с суммой (например: "потратил 3500 на такси" или "пришло 40000 за заказ")
  fin_intent_words = (
      'потрат', 'купил', 'оплат', 'вышел на', 'ушло', 'расход',
      'пришл', 'получил', 'заработ', 'доход', 'прилетело', 'зарплат', 'аванс', 'выручк'
  )
  has_number = bool(re.search(r'\d', user_text))
  if has_number and any(w in user_text.lower() for w in fin_intent_words):
    parsed = parse_finance_from_context(user_text)
    if parsed:
      kind, amt, note = parsed
      add_finance_record(kind, amt, note)
      label = 'Доход' if kind == 'income' else 'Расход'
      tg_send_text(
          token,
          chat_id,
          f'💰 Распознал и записал в финансы ({label}): {amt:,.0f} — «{note}»',
          reply_markup=CABINET_KEYBOARD,
      )
      return

  # Свободный диалог, обучение и голосовые команды через Gemini
  if not client:
    tg_send_text(token, chat_id, 'Не задан GEMINI_API_KEY в настройках Render.')
    return

  full_prompt = build_main_prompt(user_id, user_text)
  save_main_msg(user_id, 'user', user_text)

  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=build_system_instruction(),
            temperature=0.75,
        ),
    )
    raw_reply = resp.text or ''
  except Exception as e:
    tg_send_text(token, chat_id, f'Сбой Gemini: {e}')
    return

  # Обработка тега обучения [LEARN: ...]
  learn_matches = re.findall(r'\[LEARN:\s*(.*?)\s*\]', raw_reply, re.DOTALL)
  for fact in learn_matches:
    add_knowledge(fact)
  visible_reply = re.sub(
      r'\[LEARN:\s*.*?\s*\]', '', raw_reply, flags=re.DOTALL
  ).strip()

  # Обработка команды для WhatsApp-бота [WA_ACTION: ...]
  match = re.search(r'\[WA_ACTION:\s*(\{.*?\})\s*\]', visible_reply, re.DOTALL)
  visible_reply = re.sub(
      r'\[WA_ACTION:\s*\{.*?\}\s*\]', '', visible_reply, flags=re.DOTALL
  ).strip()

  if match:
    try:
      wa_action = json.loads(match.group(1))
      wa_phone = str(wa_action.get('phone') or '').strip()
      wa_text = str(wa_action.get('text') or '').strip()
      img_prompt = str(wa_action.get('image_prompt') or '').strip()
      img_bytes = None

      if img_prompt:
        tg_typing(token, chat_id, 'upload_photo')
        img_bytes = generate_image_bytes(img_prompt)
        if img_bytes and not wa_phone:
          tg_send_photo(
              token, chat_id, img_bytes, caption=visible_reply or 'Готово'
          )
          save_main_msg(user_id, 'assistant', visible_reply)
          return

      if wa_phone:
        contacts = get_all_contacts()
        resolved = contacts.get(wa_phone.lower(), wa_phone)
        _, status_msg = wa_send(
            resolved, text=wa_text or visible_reply, img_bytes=img_bytes
        )
        visible_reply = (
            f'{visible_reply}\n[Приказ WA-боту ({resolved}): {status_msg}]'
        ).strip()
    except Exception as e:
      visible_reply = f'{visible_reply}\n[Ошибка приказа WA: {e}]'.strip()

  save_main_msg(user_id, 'assistant', visible_reply)
  if visible_reply:
    tg_send_text(token, chat_id, visible_reply, reply_markup=CABINET_KEYBOARD)


# ==========================================
# 7. FLASK МАРШРУТЫ
# ==========================================
@app.route('/', methods=['GET'])
def health():
  api_base, _ = _wa_bases()
  return jsonify({
      'status': 'ok',
      'cabinet_ready': bool(MAIN_TG_TOKEN),
      'wa_agent_ready': bool(AGENT_TG_TOKEN),
      'wa_mode': get_setting('wa_mode', 'approve'),
      'whatsapp_gateway': bool(api_base),
  })


@app.route('/telegram-webhook', methods=['POST'])
def main_telegram_webhook():
  data = request.get_json(silent=True) or {}
  handle_tg_update(MAIN_TG_TOKEN, data)
  return 'OK', 200


@app.route('/wa-agent-webhook', methods=['POST'])
def wa_agent_telegram_webhook():
  data = request.get_json(silent=True) or {}
  handle_tg_update(AGENT_TG_TOKEN, data)
  return 'OK', 200


@app.route('/whatsapp/webhook', methods=['POST'])
def whatsapp_webhook():
  payload = request.get_json(silent=True) or {}
  if payload.get('typeWebhook') != 'incomingMessageReceived':
    return 'OK', 200

  sender_data = payload.get('senderData') or {}
  msg_data = payload.get('messageData') or {}

  chat_id = str(sender_data.get('chatId', ''))
  sender_name = str(
      sender_data.get('senderName')
      or sender_data.get('sender')
      or 'Неизвестный'
  )
  phone = re.sub(r'\D', '', str(sender_data.get('sender', '')))

  type_msg = msg_data.get('typeMessage', '')
  if type_msg == 'textMessage':
    text = (msg_data.get('textMessageData') or {}).get('textMessage', '')
  elif type_msg == 'extendedTextMessage':
    text = (msg_data.get('extendedTextMessageData') or {}).get('text', '')
  else:
    text = f'[вложение: {type_msg}]'

  if text:
    summary, draft = analyze_incoming_wa(sender_name, phone, text)
    wa_mode = get_setting('wa_mode', 'approve')
    notify_token = AGENT_TG_TOKEN or MAIN_TG_TOKEN

    if wa_mode == 'auto':
      ok, status = wa_send(chat_id, text=draft)
      ev_id = log_wa_event(
          chat_id,
          sender_name,
          phone,
          text,
          draft,
          status='авто-ответ' if ok else 'ошибка',
      )
      if notify_token and ALLOWED_TG_ID:
        report = (
            f'⚡ Авто-ответ WhatsApp (#{ev_id})\n'
            f'Кому: {sender_name} ({phone})\n'
            f'Входящее: «{text}»\n'
            f'Ответ бота: «{draft}»\n'
            f'Статус: {status}'
        )
        tg_send_text(notify_token, ALLOWED_TG_ID, report)
    else:
      ev_id = log_wa_event(
          chat_id, sender_name, phone, text, draft, status='pending'
      )
      if notify_token and ALLOWED_TG_ID:
        card = (
            f'📩 Новое в WhatsApp (#{ev_id})\n'
            f'От: {sender_name} ({phone})\n'
            f'Сообщение: «{text}»\n\n'
            f'🧠 Суть: {summary}\n'
            f'📝 Предложенный ответ: «{draft}»'
        )
        buttons = {
            'inline_keyboard': [
                [
                    {
                        'text': '✅ Одобрить и отправить',
                        'callback_data': f'wa_send_draft:{ev_id}',
                    },
                    {
                        'text': '✍️ Дать своё указание',
                        'callback_data': f'wa_custom_reply:{ev_id}',
                    },
                ],
                [
                    {
                        'text': '🔕 Не отвечать',
                        'callback_data': f'wa_ignore:{ev_id}',
                    }
                ],
            ]
        }
        tg_send_text(notify_token, ALLOWED_TG_ID, card, reply_markup=buttons)

  return 'OK', 200


init_db()
threading.Thread(target=register_webhooks, daemon=True).start()

if __name__ == '__main__':
  app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
