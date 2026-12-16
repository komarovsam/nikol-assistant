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
TEXT_MODEL = (
    os.environ.get('GEMINI_MODEL')
    or os.environ.get('GEMINI_TEXT_MODEL')
    or 'gemini-2.5-flash'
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
  if not instance_id:
    return 'https://api.green-api.com'
  return f'https://{instance_id[:4]}.api.greenapi.com'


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

MAIN_SYSTEM_PROMPT = """Ты — Сэм, личный ассистент Семёна Викторовича и управляющий центром связи в Telegram.
Семён управляет тобой через кнопки кабинета, текстом или голосовыми.

Главное правило по WhatsApp:
- Агент WhatsApp НИКОГДА не отвечает людям сам без явной команды Семёна.
- Когда Семён приказывает отправить сообщение или ответ в WhatsApp, ты формируешь команду в конце ответа:
[WA_ACTION: {"phone": "77001234567", "text": "текст для whatsapp", "image_prompt": ""}]

Правила общения:
- пиши живо, чётко, по делу, без канцеляризмов;
- если нужно только нарисовать картинку в Telegram — укажи "phone": "", "image_prompt": "описание";
- если нужно отправить текст/картинку в WhatsApp — заполни "phone" (из контактов, входящих WA или текста Семёна) и "text".
"""


# ==========================================
# 2. БАЗА ДАННЫХ (КАБИНЕТ, ФИНАНСЫ, WA)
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
  if not clean_phone:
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


def log_wa_event(chat_id, sender_name, phone, text, suggested_reply=''):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO wa_events (chat_id, sender_name, phone, message_text,'
      ' suggested_reply) VALUES (?, ?, ?, ?, ?)',
      (chat_id, sender_name, phone, text, suggested_reply),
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
  contacts_line = 'Контакты WA: ' + (
      ', '.join(f'{k}: {v}' for k, v in contacts.items())
      if contacts
      else 'нет'
  )
  recent_wa = get_recent_wa_events(limit=6)
  wa_line = 'Последние входящие WA: ' + (
      '; '.join(f'[{r[5]}] {r[2]} ({r[3] or r[1]}): «{r[4]}»' for r in recent_wa)
      if recent_wa
      else 'нет'
  )

  lines = [contacts_line, wa_line, '', 'Диалог:']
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
        [{'text': '💬 WhatsApp Центр'}, {'text': '💰 Финансы'}],
        [{'text': '📒 Контакты'}, {'text': '⚙️ Настройки и Статус'}],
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

  prompt = f"""Ты — наблюдатель WhatsApp для Семёна. Тебе запрещено отвечать клиенту самому, ты готовишь сводку и черновик для Семёна.
Отправитель: {sender_name} ({phone})
Текст сообщения: {text}

Верни ответ строго в формате JSON без markdown:
{{"summary": "короткая выжимка в 1-2 предложения: кто написал, чего хочет, насколько срочно", "draft": "короткий вежливый черновик ответа от имени Семёна"}}"""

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
  wa_status = 'подключён (режим: только по команде)' if api_base else 'не настроен'
  text = (
      '🎛 Личный кабинет управления\n\n'
      f'• Агент WhatsApp: {wa_status}\n'
      '• Самостоятельные ответы WA: ЗАПРЕЩЕНЫ (ждёт ваших команд)\n\n'
      'Выберите раздел на панели ниже или дайте команду текстом / голосом:'
  )
  tg_send_text(token, chat_id, text, reply_markup=CABINET_KEYBOARD)


def show_wa_center(token, chat_id):
  events = get_recent_wa_events(limit=5)
  if not events:
    lines = ['💬 WhatsApp Центр\n\nВходящих сообщений пока нет.']
  else:
    lines = ['💬 WhatsApp Центр (последние входящие):\n']
    for ev in events:
      ev_id, _, name, phone, msg_txt, status = ev
      mark = '⏳ ждёт решения' if status == 'pending' else f'✅ {status}'
      lines.append(f'#{ev_id} | {name} ({phone})\n«{msg_txt}»\nСтатус: {mark}\n')

  inline = {
      'inline_keyboard': [
          [{'text': '✍️ Написать новое в WhatsApp', 'callback_data': 'wa_new'}],
          [{'text': '🔄 Обновить список', 'callback_data': 'wa_refresh'}],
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
    text = '📒 Контакты WhatsApp\n\nСписок пуст.'
  else:
    items = '\n'.join(f'• {k.capitalize()}: {v}' for k, v in contacts.items())
    text = f'📒 Контакты WhatsApp\n\n{items}'

  inline = {
      'inline_keyboard': [
          [{'text': '➕ Добавить контакт', 'callback_data': 'contact_add'}]
      ]
  }
  tg_send_text(token, chat_id, text, reply_markup=inline)


def show_settings_panel(token, chat_id):
  api_base, _ = _wa_bases()
  text = (
      '⚙️ Настройки и диагностика системы\n\n'
      f'• Модель ИИ: {TEXT_MODEL}\n'
      f'• Ключ Gemini: {"активен" if GEMINI_API_KEY else "НЕ ЗАДАН"}\n'
      f'• Шлюз WhatsApp (Green-API): {"активен" if api_base else "НЕ ЗАДАН"}\n'
      '• Режим WhatsApp-бота: Только пересылка в Telegram + отправка строго'
      ' по вашей команде.'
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

  if data.startswith('wa_send_draft:'):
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
    tg_answer_callback(token, cb_id, 'Жду текст ответа')
    tg_send_text(
        token,
        chat_id,
        f'✍️ Напишите или надиктуйте голосом, что ответить для {ev[2]}:',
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
        '✍️ Напишите в формате:\nНомер или имя контакта — текст сообщения\n'
        'Например: 77001234567 Привет, созвонимся в 18:00',
    )

  elif data == 'wa_refresh':
    tg_answer_callback(token, cb_id, 'Обновлено')
    show_wa_center(token, chat_id)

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
        'Введите контакт в формате: Имя Номер\nНапример: Алексей 77001234567',
    )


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

  # Кнопки и команды главного кабинета сбрасывают режим ожидания ввода
  if user_text in ('/start', '/menu', 'Меню', 'Кабинет'):
    set_user_state(user_id, '', '')
    show_cabinet_home(token, chat_id)
    return
  if user_text == '💬 WhatsApp Центр':
    set_user_state(user_id, '', '')
    show_wa_center(token, chat_id)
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

  # Проверка активного пошагового режима ввода из кнопок кабинета
  mode, target_id = get_user_state(user_id)
  if mode == 'awaiting_wa_reply' and target_id:
    set_user_state(user_id, '', '')
    ev = get_wa_event(int(target_id))
    if ev:
      ok, status = wa_send(ev[1], text=user_text)
      if ok:
        update_wa_event_status(int(target_id), 'отправлено')
        tg_send_text(
            token,
            chat_id,
            f'✅ Отправлено в WhatsApp для {ev[2]}:\n«{user_text}»',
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
          token, chat_id, 'Нужно указать получателя и текст через пробел.'
      )
      return
    recipient, body = parts[0], parts[1]
    contacts = get_all_contacts()
    phone = contacts.get(recipient.lower(), recipient)
    ok, status = wa_send(phone, text=body)
    tg_send_text(
        token,
        chat_id,
        f'{"✅ Отправлено" if ok else "❌ Ошибка"} ({phone}): {status}',
        reply_markup=CABINET_KEYBOARD,
    )
    return

  if mode in ('awaiting_fin_inc', 'awaiting_fin_exp'):
    set_user_state(user_id, '', '')
    parts = user_text.split(maxsplit=1)
    try:
      amt = float(parts[0].replace(',', '.'))
      note = parts[1] if len(parts) > 1 else 'без комментария'
      kind = 'income' if mode == 'awaiting_fin_inc' else 'expense'
      add_finance_record(kind, amt, note)
      show_finance_panel(token, chat_id)
    except Exception:
      tg_send_text(
          token,
          chat_id,
          'Не распознал сумму. Пример: 25000 зарплата',
          reply_markup=CABINET_KEYBOARD,
      )
    return

  if mode == 'awaiting_contact':
    set_user_state(user_id, '', '')
    parts = user_text.split(maxsplit=1)
    if len(parts) == 2 and save_contact(parts[0], parts[1]):
      show_contacts_panel(token, chat_id)
    else:
      tg_send_text(
          token,
          chat_id,
          'Формат: Имя 77001234567',
          reply_markup=CABINET_KEYBOARD,
      )
    return

  # Свободный диалог и голосовые приказы через Gemini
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
            system_instruction=MAIN_SYSTEM_PROMPT,
            temperature=0.75,
        ),
    )
    raw_reply = resp.text or ''
  except Exception as e:
    tg_send_text(token, chat_id, f'Сбой Gemini: {e}')
    return

  match = re.search(r'\[WA_ACTION:\s*(\{.*?\})\s*\]', raw_reply, re.DOTALL)
  visible_reply = re.sub(
      r'\[WA_ACTION:\s*\{.*?\}\s*\]', '', raw_reply, flags=re.DOTALL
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
        visible_reply = f'{visible_reply}\n[WhatsApp: {status_msg}]'.strip()
    except Exception as e:
      visible_reply = f'{visible_reply}\n[Ошибка команды WA: {e}]'.strip()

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
      'wa_autonomous_reply': False,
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
    ev_id = log_wa_event(chat_id, sender_name, phone, text, draft)

    notify_token = AGENT_TG_TOKEN or MAIN_TG_TOKEN
    if notify_token and ALLOWED_TG_ID:
      card = (
          f'📩 Новое в WhatsApp (#{ev_id})\n'
          f'От: {sender_name} ({phone})\n'
          f'Сообщение: «{text}»\n\n'
          f'🧠 Суть: {summary}\n'
          f'📝 Черновик ответа: «{draft}»'
      )
      buttons = {
          'inline_keyboard': [
              [
                  {
                      'text': '✅ Отправить черновик',
                      'callback_data': f'wa_send_draft:{ev_id}',
                  },
                  {
                      'text': '✍️ Свой ответ',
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
```

### Что теперь сделано в `app.py`:
1. **Главное окно-кабинет в Telegram (`/start` или `/menu`):** внизу экрана появляются 4 постоянные кнопки: **«💬 WhatsApp Центр»**, **«💰 Финансы»**, **«📒 Контакты»**, **«⚙️ Настройки и Статус»**.
2. **Полный контроль над WhatsApp:** при каждом входящем сообщении в WhatsApp бот сам **ничего не отправляет**, а присылает вам в Telegram карточку с сутью, черновиком и тремя кнопками под ней: **«✅ Отправить черновик»**, **«✍️ Свой ответ»** (можно наговорить голосом или написать) и **«🔕 Не отвечать»**.
3. **Раздел «💰 Финансы»:** прямо в кабинете можно в два нажатия фиксировать доходы/расходы и видеть текущий баланс.
