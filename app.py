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
# 1. НАСТРОЙКИ (НОВЫЙ ТОКЕН ВШИТ + ПОДДЕРЖКА ENV)
# ==========================================
DEFAULT_NEW_TOKEN = '9105804705:AAFLNy78kzhg4DIc7x20oT1mE05x-gsb1RI'
PUBLIC_BASE_URL = os.environ.get(
    'RENDER_EXTERNAL_URL', 'https://nikol-assistant.onrender.com'
).strip().rstrip('/')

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
  prefix = instance_id[:4]
  return f'https://{prefix}.api.greenapi.com'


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

MAIN_SYSTEM_PROMPT = """Ты — Сэм, личный ассистент Семёна (Семёна Викторовича). Твоя голова работает исключительно через Telegram: Семён даёт тебе задачи текстом или голосом, а ты исполняешь их, в том числе можешь отправлять сообщения, картинки, следить за входящими и вести контакты в WhatsApp.

Как общаться:
- пиши максимально живо, как живой человек в переписке, без сухости, канцеляризмов и занудной орфографии;
- пиши разговорно, живыми короткими фразами;
- обращайся к Семёну уважительно и по-свойски, как привыкли раньше;
- если не хватает номера или контакта для WhatsApp — скажи прямо и коротко.

Когда нужно выполнить действие в WhatsApp или сгенерировать картинку, в самом конце ответа добавь блок в точном формате (в Telegram этот блок скрывается и обрабатывается кодом):
[WA_ACTION: {"phone": "77001234567", "text": "текст для whatsapp", "image_prompt": "описание картинки или пустая строка"}]

Правила для WA_ACTION:
- если картинку рисовать не нужно — "image_prompt": "";
- если нужно только сгенерировать картинку для Семёна в Telegram — "phone": "", "image_prompt": "описание";
- если нужно отправить картинку в WhatsApp — укажи "phone", "image_prompt" и при необходимости подпись в "text";
- для отправки в WhatsApp можно брать номер или chat_id из сохранённых контактов или из последних входящих сообщений WhatsApp.
"""


# ==========================================
# 2. ЕДИНАЯ БАЗА ДАННЫХ (SQLITE)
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
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
  cur.execute('''
        CREATE TABLE IF NOT EXISTS agent_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT,
            content TEXT
        )
    ''')
  conn.commit()
  conn.close()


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
  cur.execute('SELECT alias, phone FROM wa_contacts')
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


def log_wa_event(chat_id, sender_name, phone, text):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO wa_events (chat_id, sender_name, phone, message_text)'
      ' VALUES (?, ?, ?, ?)',
      (chat_id, sender_name, phone, text),
  )
  conn.commit()
  conn.close()


def get_recent_wa_events(limit=15):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT chat_id, sender_name, phone, message_text, created_at FROM'
      ' wa_events ORDER BY id DESC LIMIT ?',
      (limit,),
  )
  rows = cur.fetchall()
  conn.close()
  rows.reverse()
  return rows


def build_main_prompt(user_id, new_user_text):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT role, content FROM main_messages WHERE user_id = ? ORDER BY id'
      ' DESC LIMIT 20',
      (str(user_id),),
  )
  rows = cur.fetchall()
  conn.close()
  rows.reverse()

  contacts = get_all_contacts()
  contacts_line = 'Сохранённые контакты WhatsApp: ' + (
      ', '.join(f'{name}: {phone}' for name, phone in contacts.items())
      if contacts
      else 'пока нет'
  )

  recent_wa = get_recent_wa_events(limit=10)
  wa_line = 'Последние входящие в WhatsApp: ' + (
      '; '.join(
          f'{r[1]} ({r[2] or r[0]}): «{r[3]}»' for r in recent_wa
      )
      if recent_wa
      else 'пока нет'
  )

  lines = [contacts_line, wa_line, '', 'История переписки:']
  for role, content in rows:
    who = 'Семён' if role == 'user' else 'Сэм'
    lines.append(f'{who}: {content}')
  lines.append(f'Семён: {new_user_text}')
  lines.append('Сэм:')
  return '\n'.join(lines)


def save_agent_msg(role, content):
  if not content:
    return
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO agent_messages (role, content) VALUES (?, ?)',
      (role, content),
  )
  conn.commit()
  conn.close()


def get_agent_history(limit=12):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'SELECT role, content FROM agent_messages ORDER BY id DESC LIMIT ?',
      (limit,),
  )
  rows = cur.fetchall()
  conn.close()
  rows.reverse()
  return rows


# ==========================================
# 3. УТИЛИТЫ TELEGRAM + АВТОВЕБХУК
# ==========================================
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


def tg_send_text(token, chat_id, text):
  if not token or not chat_id or not text:
    return
  try:
    requests.post(
        f'https://api.telegram.org/bot{token}/sendMessage',
        json={'chat_id': chat_id, 'text': text[:4000]},
        timeout=10,
    )
  except Exception as e:
    print(f'[TG sendMessage error] {e}')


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
# 4. УТИЛИТЫ GEMINI (ГОЛОС, ТЕКСТ, КАРТИНКИ)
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
                'Распознай речь из этого голосового сообщения максимально точно'
                ' и верни только расшифрованный текст без пояснений и'
                ' кавычек.'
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
    candidates = getattr(resp, 'candidates', None) or []
    for cand in candidates:
      content = getattr(cand, 'content', None)
      parts = getattr(content, 'parts', None) or []
      for part in parts:
        inline_data = getattr(part, 'inline_data', None)
        if inline_data and getattr(inline_data, 'data', None):
          raw = inline_data.data
          if isinstance(raw, bytes):
            return raw
          if isinstance(raw, str):
            return base64.b64decode(raw)
  except Exception as e:
    print(f'[Gemini image error] {e}')
  return None


# ==========================================
# 5. УЗЕЛ WHATSAPP (TYPING + ОТПРАВКА)
# ==========================================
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
    return False, 'не указан получатель в WhatsApp'

  if '@' not in target_str:
    digits = re.sub(r'\D', '', target_str)
    if not digits:
      return False, 'некорректный номер телефона'
    chat_id = f'{digits}@c.us'
  else:
    chat_id = target_str

  api_base, media_base = _wa_bases()
  if not api_base:
    return (
        False,
        'узел WhatsApp не настроен (проверь GREEN_API_ID_INSTANCE /'
        ' GREEN_API_TOKEN_INSTANCE)',
    )

  typing_ms = int(min(max(len(text or caption or '') * 45, 2000), 9000))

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
      return r.ok, 'отправлено в WhatsApp' if r.ok else f'ошибка WA: {r.text}'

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
      return r.ok, 'отправлено в WhatsApp' if r.ok else f'ошибка WA: {r.text}'

    return False, 'пустое сообщение'
  except Exception as e:
    return False, f'ошибка сети WA: {e}'


# ==========================================
# 6. МОЗГИ АГЕНТА WHATSAPP (АНАЛИЗ + КОМАНДЫ)
# ==========================================
def analyze_incoming_wa(sender_name, phone, chat_id, text):
  if not client:
    return f'Новое в WA ({sender_name} / {phone}): {text}'

  recent = get_recent_wa_events(limit=6)
  context_lines = [f'[{r[4]}] {r[1]} ({r[2]}): {r[3]}' for r in recent]

  prompt = f"""Ты — ИИ-агент наблюдения за WhatsApp для Семёна.
Пришло новое сообщение в WhatsApp:
Отправитель: {sender_name}
Телефон / ChatID: {phone} ({chat_id})
Текст: {text}

Недавний контекст переписок:
{chr(10).join(context_lines)}

Сделай короткую, живую выжимку для Семёна в Telegram:
1. Кто написал и в чём суть (1-2 предложения без воды).
2. Насколько срочно / важно.
3. Короткий вариант ответа, который можно сразу отправить.
Пиши по-свойски, живо и без канцеляризмов."""

  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.6),
    )
    return (resp.text or '').strip()
  except Exception as e:
    return f'От {sender_name} ({phone}): {text}\n(ошибка анализа: {e})'


def run_wa_agent_command(user_text):
  if not client:
    return 'не задан GEMINI_API_KEY'

  events = get_recent_wa_events(limit=15)
  events_str = (
      '\n'.join(
          f'- chat_id: {e[0]} | имя: {e[1]} | тел: {e[2]} | текст: {e[3]}'
          f' ({e[4]})'
          for e in events
      )
      or 'пока входящих сообщений не зафиксировано'
  )

  contacts = get_all_contacts()
  contacts_str = (
      ', '.join(f'{k}: {v}' for k, v in contacts.items()) or 'пока нет'
  )

  history = get_agent_history(limit=10)
  hist_str = '\n'.join(f'{r}: {c}' for r, c in history)

  system_prompt = """Ты — ИИ-агент управления WhatsApp для Семёна. Ты разбираешь, что происходит в WhatsApp, и выполняешь указания Семёна из Telegram.
Общайся живо, по-человечески, коротко, без канцеляризмов и занудства.

Если Семён даёт указание написать или ответить кому-то в WhatsApp (например: "ответь ему...", "напиши Алексею...", "отправь предложенный вариант"), добавь в самом конце ответа JSON-блок:
[SEND_WA: {"chat_id": "77001234567@c.us", "text": "точный текст сообщения для отправки"}]

Правила:
- бери chat_id из списка последних событий WhatsApp, из сохранённых контактов или из номера, который назвал Семён;
- если непонятно, кому именно отправлять, уточни у Семёна и НЕ добавляй блок [SEND_WA];
- если Семён просто спрашивает "что там в ватсапе?" или "разбери переписку", сделай понятную сводку без блока [SEND_WA]."""

  full_prompt = f"""Сохранённые контакты: {contacts_str}

Последние события в WhatsApp:
{events_str}

История диалога с Семёном:
{hist_str}

Семён: {user_text}
Агент:"""

  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt, temperature=0.7
        ),
    )
    raw = (resp.text or '').strip()
  except Exception as e:
    return f'сбой gemini: {e}'

  match = re.search(r'\[SEND_WA:\s*(\{.*?\})\s*\]', raw, re.DOTALL)
  visible = re.sub(
      r'\[SEND_WA:\s*\{.*?\}\s*\]', '', raw, flags=re.DOTALL
  ).strip()

  if match:
    try:
      cmd = json.loads(match.group(1))
      _, status = wa_send(cmd.get('chat_id', ''), text=cmd.get('text', ''))
      visible = f'{visible}\n[WhatsApp: {status}]'.strip()
    except Exception as e:
      visible = f'{visible}\n[Ошибка разбора команды WA: {e}]'.strip()

  return visible


# ==========================================
# 7. МАРШРУТЫ (HEALTH + 3 ВЕБХУКА)
# ==========================================
@app.route('/', methods=['GET'])
def health():
  api_base, _ = _wa_bases()
  return jsonify({
      'status': 'ok',
      'engine': 'gemini',
      'model': TEXT_MODEL,
      'main_bot_sam_ready': bool(MAIN_TG_TOKEN),
      'wa_agent_bot_ready': bool(AGENT_TG_TOKEN),
      'gemini_key_set': bool(GEMINI_API_KEY),
      'restricted_to_user': bool(ALLOWED_TG_ID),
      'whatsapp_ready': bool(api_base),
  })


@app.route('/telegram-webhook', methods=['POST'])
def main_telegram_webhook():
  data = request.get_json(silent=True) or {}
  msg = data.get('message')
  if not msg:
    return 'OK', 200

  chat_id = str(msg.get('chat', {}).get('id', ''))
  user_id = str(msg.get('from', {}).get('id', ''))

  if ALLOWED_TG_ID and user_id != ALLOWED_TG_ID:
    return 'OK', 200

  tg_typing(MAIN_TG_TOKEN, chat_id, 'typing')

  user_text = ''
  if 'text' in msg:
    user_text = msg['text'].strip()
  elif 'voice' in msg:
    ogg = tg_download_voice(MAIN_TG_TOKEN, msg['voice'].get('file_id'))
    if ogg:
      user_text = transcribe_voice(ogg) or ''
      if user_text:
        tg_send_text(MAIN_TG_TOKEN, chat_id, f'услышал: «{user_text}»')
        tg_typing(MAIN_TG_TOKEN, chat_id, 'typing')

  if not user_text:
    return 'OK', 200

  if user_text.lower().startswith('/контакт '):
    parts = user_text.split(maxsplit=2)
    if len(parts) == 3 and save_contact(parts[1], parts[2]):
      clean_num = re.sub(r'\D', '', parts[2])
      tg_send_text(
          MAIN_TG_TOKEN,
          chat_id,
          f'записал {parts[1]} -> {clean_num}',
      )
    else:
      tg_send_text(MAIN_TG_TOKEN, chat_id, 'формат: /контакт имя 77001234567')
    return 'OK', 200

  full_prompt = build_main_prompt(user_id, user_text)
  save_main_msg(user_id, 'user', user_text)

  if not client:
    tg_send_text(MAIN_TG_TOKEN, chat_id, 'не задан GEMINI_API_KEY в Render')
    return 'OK', 200

  try:
    resp = client.models.generate_content(
        model=TEXT_MODEL,
        contents=full_prompt,
        config=types.GenerateContentConfig(
            system_instruction=MAIN_SYSTEM_PROMPT,
            temperature=0.88,
        ),
    )
    raw_reply = resp.text or ''
  except Exception as e:
    tg_send_text(MAIN_TG_TOKEN, chat_id, f'сбой gemini: {e}')
    return 'OK', 200

  match = re.search(r'\[WA_ACTION:\s*(\{.*?\})\s*\]', raw_reply, re.DOTALL)
  visible_reply = re.sub(
      r'\[WA_ACTION:\s*\{.*?\}\s*\]', '', raw_reply, flags=re.DOTALL
  ).strip()
  wa_action = None
  if match:
    try:
      wa_action = json.loads(match.group(1))
    except Exception:
      wa_action = None

  img_bytes = None
  wa_phone = ''
  if wa_action and isinstance(wa_action, dict):
    wa_phone = str(wa_action.get('phone') or '').strip()
    wa_text = str(wa_action.get('text') or '').strip()
    img_prompt = str(wa_action.get('image_prompt') or '').strip()

    if img_prompt:
      tg_typing(MAIN_TG_TOKEN, chat_id, 'upload_photo')
      img_bytes = generate_image_bytes(img_prompt)
      if img_bytes and not wa_phone:
        tg_send_photo(
            MAIN_TG_TOKEN,
            chat_id,
            img_bytes,
            caption=visible_reply or 'готово',
        )
      elif not img_bytes and not wa_phone:
        visible_reply = f'{visible_reply}\nне вышло нарисовать картинку'.strip()

    if wa_phone:
      tg_typing(MAIN_TG_TOKEN, chat_id, 'typing')
      _, status_msg = wa_send(
          wa_phone,
          text=wa_text or visible_reply,
          img_bytes=img_bytes,
          caption=wa_text or visible_reply,
      )
      visible_reply = f'{visible_reply}\n[wa: {status_msg}]'.strip()

  save_main_msg(user_id, 'assistant', visible_reply)
  if not (img_bytes and not wa_phone) and visible_reply:
    tg_send_text(MAIN_TG_TOKEN, chat_id, visible_reply)

  return 'OK', 200


@app.route('/wa-agent-webhook', methods=['POST'])
def wa_agent_telegram_webhook():
  data = request.get_json(silent=True) or {}
  msg = data.get('message')
  if not msg:
    return 'OK', 200

  chat_id = str(msg.get('chat', {}).get('id', ''))
  user_id = str(msg.get('from', {}).get('id', ''))

  if ALLOWED_TG_ID and user_id != ALLOWED_TG_ID:
    return 'OK', 200

  tg_typing(AGENT_TG_TOKEN, chat_id, 'typing')

  user_text = ''
  if 'text' in msg:
    user_text = msg['text'].strip()
  elif 'voice' in msg:
    ogg = tg_download_voice(AGENT_TG_TOKEN, msg['voice'].get('file_id'))
    if ogg:
      user_text = transcribe_voice(ogg) or ''
      if user_text:
        tg_send_text(AGENT_TG_TOKEN, chat_id, f'услышал: «{user_text}»')
        tg_typing(AGENT_TG_TOKEN, chat_id, 'typing')

  if not user_text:
    return 'OK', 200

  save_agent_msg('user', user_text)
  reply = run_wa_agent_command(user_text)
  save_agent_msg('assistant', reply)
  tg_send_text(AGENT_TG_TOKEN, chat_id, reply)

  return 'OK', 200


@app.route('/whatsapp/webhook', methods=['POST'])
def whatsapp_webhook():
  payload = request.get_json(silent=True) or {}
  webhook_type = payload.get('typeWebhook', '')

  if webhook_type != 'incomingMessageReceived':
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
  text = ''
  if type_msg == 'textMessage':
    text = (msg_data.get('textMessageData') or {}).get('textMessage', '')
  elif type_msg == 'extendedTextMessage':
    text = (msg_data.get('extendedTextMessageData') or {}).get('text', '')
  else:
    text = f'[вложение: {type_msg}]'

  if text:
    log_wa_event(chat_id, sender_name, phone, text)
    summary = analyze_incoming_wa(sender_name, phone, chat_id, text)
    target_bot_token = AGENT_TG_TOKEN or MAIN_TG_TOKEN
    if target_bot_token and ALLOWED_TG_ID:
      tg_send_text(
          target_bot_token,
          ALLOWED_TG_ID,
          f'📩 WhatsApp | {sender_name}\n\n{summary}',
      )

  return 'OK', 200


init_db()
threading.Thread(target=register_webhooks, daemon=True).start()

if __name__ == '__main__':
  app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
