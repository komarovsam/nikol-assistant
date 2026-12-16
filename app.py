import base64
import io
import json
import os
import re
import sqlite3
import time
from flask import Flask, jsonify, request
from openai import OpenAI
import requests

app = Flask(__name__)

# ==========================================
# 1. НАСТРОЙКИ И УЗЛЫ ПОДКЛЮЧЕНИЯ
# ==========================================
TELEGRAM_BOT_TOKEN = os.environ.get(
    'TELEGRAM_BOT_TOKEN', '9126753593:AAHjV9JYuP-qAwHK-VyDhhjKPWNch0CxxMQ'
)
OPENAI_API_KEY = os.environ.get(
    'OPENAI_API_KEY',
    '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',
)

# Ограничение доступа в Telegram: укажите ваш числовой Telegram ID в ALLOWED_TELEGRAM_USER_ID,
# чтобы управлять ботом могли только вы.
ALLOWED_TELEGRAM_USER_ID = os.environ.get('ALLOWED_TELEGRAM_USER_ID', '').strip()

# Узел WhatsApp (Green-API или кастомный шлюз):
# Задайте WHATSAPP_API_URL (например https://7103.api.green-api.com),
# WHATSAPP_INSTANCE_ID и WHATSAPP_API_TOKEN (или полный base URL с /waInstance... и токеном)
WHATSAPP_API_URL = os.environ.get('WHATSAPP_API_URL', '').strip().rstrip('/')
WHATSAPP_MEDIA_URL = (
    os.environ.get('WHATSAPP_MEDIA_URL', '').strip().rstrip('/')
)
WHATSAPP_INSTANCE_ID = os.environ.get('WHATSAPP_INSTANCE_ID', '').strip()
WHATSAPP_API_TOKEN = os.environ.get('WHATSAPP_API_TOKEN', '').strip()

DB_PATH = os.environ.get('DB_PATH', 'assistant_hub.db')

client = OpenAI(api_key=OPENAI_API_KEY)
TG_API = f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}'

SYSTEM_PROMPT = """Ты — личный ассистент Семёна (Семёна Викторовича). Твоя голова работает исключительно через Telegram: Семён даёт тебе задачи текстом или голосом, а ты исполняешь их, в том числе работаешь с WhatsApp (отправляешь сообщения, картинки, ведёшь контакты).

Как общаться:
- пиши максимально живо, как живой человек в переписке, без сухости, канцеляризмов и занудной орфографии;
- можно писать разговорно, живыми короткими фразами, не вылизывать каждую запятую, если в живой речи она лишняя;
- обращайся к Семёну уважительно и по-свойски, как привыкли раньше;
- если не хватает номера или контакта для WhatsApp — скажи прямо и коротко, без лишних слов.

Когда нужно выполнить действие в WhatsApp или сгенерировать картинку, в самом конце ответа добавь блок в точном формате (в Telegram этот блок скрывается и обрабатывается кодом):
[WA_ACTION: {"phone": "77001234567", "text": "текст для whatsapp", "image_prompt": "описание картинки или пустая строка", "voice_reply": false}]

Правила для WA_ACTION:
- если картинку рисовать не нужно — "image_prompt": "";
- если нужно только нарисовать картинку для Семёна в Telegram — "phone": "", "image_prompt": "описание";
- если нужно отправить картинку в WhatsApp — укажи "phone", "image_prompt" и при необходимости подпись в "text";
- если Семён просит ответить голосом — поставь "voice_reply": true.
"""


# ==========================================
# 2. БАЗА ДАННЫХ (ИСТОРИЯ И КОНТАКТЫ)
# ==========================================
def init_db():
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute('''
        CREATE TABLE IF NOT EXISTS messages (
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
  conn.commit()
  conn.close()


def save_msg(user_id, role, content):
  if not content:
    return
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      'INSERT INTO messages (user_id, role, content) VALUES (?, ?, ?)',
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


def get_history(user_id, limit=24):
  conn = sqlite3.connect(DB_PATH)
  cur = conn.cursor()
  cur.execute(
      (
          'SELECT role, content FROM messages WHERE user_id = ? ORDER BY id'
          ' DESC LIMIT ?'
      ),
      (str(user_id), limit),
  )
  rows = cur.fetchall()
  conn.close()
  rows.reverse()

  contacts = get_all_contacts()
  contacts_line = (
      '\nСохранённые контакты WhatsApp: '
      + (
          ', '.join(f'{name}: {phone}' for name, phone in contacts.items())
          if contacts
          else 'пока нет'
      )
  )

  msgs = [{'role': 'system', 'content': SYSTEM_PROMPT + contacts_line}]
  for role, content in rows:
    msgs.append({'role': role, 'content': content})
  return msgs


# ==========================================
# 3. УЗЕЛ TELEGRAM (TYPING, ГОЛОС, ФАЙЛЫ)
# ==========================================
def tg_send_typing(chat_id, action='typing'):
  try:
    requests.post(
        f'{TG_API}/sendChatAction',
        json={'chat_id': chat_id, 'action': action},
        timeout=5,
    )
  except Exception as e:
    print(f'[TG typing error] {e}')


def tg_send_text(chat_id, text):
  if not text:
    return
  try:
    requests.post(
        f'{TG_API}/sendMessage',
        json={'chat_id': chat_id, 'text': text},
        timeout=10,
    )
  except Exception as e:
    print(f'[TG sendMessage error] {e}')


def tg_send_photo_bytes(chat_id, img_bytes, caption=''):
  try:
    requests.post(
        f'{TG_API}/sendPhoto',
        data={'chat_id': chat_id, 'caption': (caption or '')[:1024]},
        files={'photo': ('image.png', io.BytesIO(img_bytes), 'image/png')},
        timeout=25,
    )
  except Exception as e:
    print(f'[TG sendPhoto error] {e}')


def tg_send_voice_bytes(chat_id, audio_bytes):
  try:
    requests.post(
        f'{TG_API}/sendVoice',
        files={'voice': ('reply.ogg', io.BytesIO(audio_bytes), 'audio/ogg')},
        timeout=20,
    )
  except Exception as e:
    print(f'[TG sendVoice error] {e}')


def tg_download_voice(file_id):
  info = requests.get(
      f'{TG_API}/getFile', params={'file_id': file_id}, timeout=10
  ).json()
  file_path = info.get('result', {}).get('file_path')
  if not file_path:
    return None
  return requests.get(
      f'https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}',
      timeout=15,
  ).content


# ==========================================
# 4. УЗЕЛ OPENAI (ГОЛОС, ТЕКСТ, КАРТИНКИ)
# ==========================================
def transcribe_voice(ogg_bytes):
  try:
    buf = io.BytesIO(ogg_bytes)
    buf.name = 'voice.ogg'
    res = client.audio.transcriptions.create(model='whisper-1', file=buf)
    return (res.text or '').strip()
  except Exception as e:
    print(f'[Whisper error] {e}')
    return None


def synthesize_voice(text):
  if not text:
    return None
  try:
    clean_text = text[:1500]
    speech = client.audio.speech.create(
        model='tts-1',
        voice='onyx',
        input=clean_text,
        response_format='opus',
    )
    return speech.read()
  except Exception as e:
    print(f'[TTS error] {e}')
    return None


def generate_image_bytes(prompt):
  for model_name in ('gpt-image-2', 'gpt-image-1.5'):
    try:
      img = client.images.generate(
          model=model_name,
          prompt=prompt,
          size='1024x1024',
      )
      b64_data = img.data[0].b64_json
      if b64_data:
        return base64.b64decode(b64_data)
      if getattr(img.data[0], 'url', None):
        return requests.get(img.data[0].url, timeout=25).content
    except Exception as e:
      print(f'[Image gen error {model_name}] {e}')
  return None


def run_llm(messages):
  try:
    resp = client.chat.completions.create(
        model='gpt-4o-mini',
        messages=messages,
        temperature=0.88,
    )
    return resp.choices[0].message.content or ''
  except Exception as e:
    return f'блин тут небольшой сбой с моделью: {e}'


# ==========================================
# 5. УЗЕЛ WHATSAPP (TYPING + ОТПРАВКА)
# ==========================================
def _wa_base_prefix():
  if not WHATSAPP_API_URL or not WHATSAPP_INSTANCE_ID or not WHATSAPP_API_TOKEN:
    return None, None
  api_base = f'{WHATSAPP_API_URL}/waInstance{WHATSAPP_INSTANCE_ID}'
  media_base = (
      f'{WHATSAPP_MEDIA_URL}/waInstance{WHATSAPP_INSTANCE_ID}'
      if WHATSAPP_MEDIA_URL
      else api_base
  )
  return api_base, media_base


def wa_send_with_typing(phone, text='', img_bytes=None, caption=''):
  clean_phone = re.sub(r'\D', '', str(phone or ''))
  if not clean_phone:
    return (
        False,
        'не указан номер в whatsapp (напиши номер или сохрани через /контакт)',
    )

  api_base, media_base = _wa_base_prefix()
  if not api_base:
    return (
        False,
        (
            'узел whatsapp ещё не подключён (пропиши WHATSAPP_API_URL,'
            ' WHATSAPP_INSTANCE_ID и WHATSAPP_API_TOKEN в переменных окружения)'
        ),
    )

  chat_id = f'{clean_phone}@c.us'
  # Длительность статуса «печатает» в миллисекундах (от 1500 до 10000 мс)
  typing_ms = int(min(max(len(text or caption or '') * 45, 2000), 10000))

  try:
    requests.post(
        f'{api_base}/sendTyping/{WHATSAPP_API_TOKEN}',
        json={
            'chatId': chat_id,
            'typingTime': typing_ms,
            'typingType': 'image' if img_bytes else 'text',
        },
        timeout=6,
    )
  except Exception:
    pass

  time.sleep(min(typing_ms / 1000.0, 3.0))

  try:
    if img_bytes:
      r = requests.post(
          f'{media_base}/sendFileByUpload/{WHATSAPP_API_TOKEN}',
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
      return r.ok, 'отправлено в whatsapp' if r.ok else f'ошибка wa: {r.text}'

    if text:
      r = requests.post(
          f'{api_base}/sendMessage/{WHATSAPP_API_TOKEN}',
          json={
              'chatId': chat_id,
              'message': text,
              'typingTime': typing_ms,
          },
          timeout=15,
      )
      return r.ok, 'отправлено в whatsapp' if r.ok else f'ошибка wa: {r.text}'

    return False, 'нет текста или картинки для отправки'
  except Exception as e:
    return False, f'ошибка отправки в whatsapp: {e}'


def parse_wa_action(raw_reply):
  match = re.search(r'\[WA_ACTION:\s*(\{.*?\})\s*\]', raw_reply, re.DOTALL)
  clean_text = re.sub(
      r'\[WA_ACTION:\s*\{.*?\}\s*\]', '', raw_reply, flags=re.DOTALL
  ).strip()
  if not match:
    return clean_text, None
  try:
    action_data = json.loads(match.group(1))
    return clean_text, action_data
  except Exception:
    return clean_text, None


# ==========================================
# 6. ПРОВЕРКА УЗЛОВ И ВЕБХУК TELEGRAM
# ==========================================
@app.route('/', methods=['GET'])
def health():
  api_base, _ = _wa_base_prefix()
  return jsonify({
      'status': 'ok',
      'head': 'telegram',
      'executor': 'whatsapp',
      'restricted_to_user': bool(ALLOWED_TELEGRAM_USER_ID),
      'whatsapp_ready': bool(api_base),
  })


@app.route('/telegram-webhook', methods=['POST'])
def telegram_webhook():
  data = request.get_json(silent=True) or {}
  msg = data.get('message')
  if not msg:
    return 'OK', 200

  chat_id = str(msg.get('chat', {}).get('id', ''))
  user_id = str(msg.get('from', {}).get('id', ''))

  # Голова работает только с вашим Telegram-аккаунтом
  if ALLOWED_TELEGRAM_USER_ID and user_id != ALLOWED_TELEGRAM_USER_ID:
    return 'OK', 200

  tg_send_typing(chat_id, 'typing')

  user_text = ''
  if 'text' in msg:
    user_text = msg['text'].strip()
  elif 'voice' in msg:
    file_id = msg['voice'].get('file_id')
    if file_id:
      ogg_bytes = tg_download_voice(file_id)
      if ogg_bytes:
        user_text = transcribe_voice(ogg_bytes) or ''
        if user_text:
          tg_send_text(chat_id, f'услышал: «{user_text}»')
          tg_send_typing(chat_id, 'typing')

  if not user_text:
    return 'OK', 200

  # Команда сохранения контакта: /контакт имя 77001234567
  if user_text.lower().startswith('/контакт '):
    parts = user_text.split(maxsplit=2)
    if len(parts) == 3 and save_contact(parts[1], parts[2]):
      tg_send_text(chat_id, f'записал {parts[1]} -> {re.sub(r"\\D", "", parts[2])}')
    else:
      tg_send_text(chat_id, 'формат: /контакт имя 77001234567')
    return 'OK', 200

  save_msg(user_id, 'user', user_text)
  history = get_history(user_id)
  raw_reply = run_llm(history)
  visible_reply, wa_action = parse_wa_action(raw_reply)

  img_bytes = None
  wa_phone = ''
  wa_text = ''
  img_prompt = ''
  voice_reply = False

  if wa_action and isinstance(wa_action, dict):
    wa_phone = str(wa_action.get('phone') or '').strip()
    wa_text = str(wa_action.get('text') or '').strip()
    img_prompt = str(wa_action.get('image_prompt') or '').strip()
    voice_reply = bool(wa_action.get('voice_reply'))

    if img_prompt:
      tg_send_typing(chat_id, 'upload_photo')
      img_bytes = generate_image_bytes(img_prompt)
      if img_bytes and not wa_phone:
        tg_send_photo_bytes(
            chat_id, img_bytes, caption=visible_reply or 'готово'
        )

    if wa_phone:
      tg_send_typing(chat_id, 'typing')
      ok, status_msg = wa_send_with_typing(
          wa_phone,
          text=wa_text or visible_reply,
          img_bytes=img_bytes,
          caption=wa_text or visible_reply,
      )
      visible_reply = f'{visible_reply}\n[wa: {status_msg}]'.strip()

  save_msg(user_id, 'assistant', visible_reply)

  if not (img_bytes and not wa_phone):
    if visible_reply:
      tg_send_text(chat_id, visible_reply)
    if voice_reply and visible_reply:
      tg_send_typing(chat_id, 'record_voice')
      audio_out = synthesize_voice(visible_reply)
      if audio_out:
        tg_send_voice_bytes(chat_id, audio_out)

  return 'OK', 200


init_db()

if __name__ == '__main__':
  port = int(os.environ.get('PORT', 5000))
  app.run(host='0.0.0.0', port=port)

if __name__ == "__main__":
    port = int(clean_env(os.getenv("PORT"), "5000") or "5000")
    app.run(host="0.0.0.0", port=port)
