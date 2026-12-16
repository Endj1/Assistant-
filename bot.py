import os
import re
import json
import time
import base64
import threading
from collections import OrderedDict
from html import unescape
from xml.etree import ElementTree

import requests
from flask import Flask, request

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Настройки и переменные окружения
# ---------------------------------------------------------------------------
TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET")  # опционально, для защиты вебхука

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
GROQ_API = "https://api.groq.com/openai/v1/chat/completions"
GROQ_TRANSCRIBE_API = "https://api.groq.com/openai/v1/audio/transcriptions"

GROQ_MODEL = "openai/gpt-oss-120b"
GROQ_VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"
GROQ_WHISPER_MODEL = "whisper-large-v3-turbo"

# Единая HTTP-сессия для ускорения SSL-соединений
http = requests.Session()
http.headers.update({"User-Agent": "Mozilla/5.0 (compatible; TelegramAssistantBot/2.0)"})

SYSTEM_PROMPT = (
    "Ты — дружелюбный помощник, который отвечает на сообщения в Telegram "
    "от имени владельца аккаунта. Отвечай кратко, вежливо и по делу."
)

# Кнопки главного меню
BTN_REMIND = "⏰ Напоминание"
BTN_WEATHER = "🌤 Погода"
BTN_MUSIC = "🎵 Поиск музыки"
BTN_CONVERT = "🔄 Конвертер"
BTN_QR = "📱 QR-код"
BTN_CLEAR = "🧹 Новый диалог"

STYLES = {
    "style_none": "",
    "style_realism": "photorealistic, highly detailed, professional photography, natural lighting, 8k",
    "style_anime": "anime style, vibrant colors, clean lines, studio quality anime art",
    "style_watercolor": "watercolor painting, soft brush strokes, artistic, delicate colors",
}

# ---------------------------------------------------------------------------
# Память процесса с защитой от переполнения RAM
# ---------------------------------------------------------------------------
MAX_HISTORY_MESSAGES = 6
MAX_CACHED_CHATS = 500
MAX_CACHED_PROMPTS = 300

chat_history = OrderedDict()        # chat_id -> list[dict]
last_image_prompts = OrderedDict()  # chat_id -> str (для кнопки "Перерисовать" / смены стиля)
processed_updates = OrderedDict()   # update_id -> True (защита от повторных вебхуков)

state_lock = threading.Lock()
awaiting_image_prompt = {}  # chat_id -> style_key
awaiting_weather = set()
awaiting_music = set()
awaiting_reminder = set()
awaiting_qr = set()

reminders = []
reminders_lock = threading.Lock()

known_users = set()
stats = {"messages": 0, "images": 0}


def save_chat_history(chat_id, history):
    chat_history[chat_id] = history[-MAX_HISTORY_MESSAGES:]
    chat_history.move_to_end(chat_id)
    while len(chat_history) > MAX_CACHED_CHATS:
        chat_history.popitem(last=False)


def save_last_prompt(chat_id, prompt):
    last_image_prompts[chat_id] = prompt
    last_image_prompts.move_to_end(chat_id)
    while len(last_image_prompts) > MAX_CACHED_PROMPTS:
        last_image_prompts.popitem(last=False)


def clear_user_states(chat_id):
    with state_lock:
        awaiting_image_prompt.pop(chat_id, None)
        awaiting_weather.discard(chat_id)
        awaiting_reminder.discard(chat_id)
        awaiting_qr.discard(chat_id)
        awaiting_music.discard(chat_id)


# ---------------------------------------------------------------------------
# Вспомогательные функции Telegram
# ---------------------------------------------------------------------------
def main_keyboard():
    return {
        "keyboard": [
            [{"text": BTN_WEATHER}, {"text": BTN_MUSIC}],
            [{"text": BTN_REMIND}, {"text": BTN_CONVERT}],
            [{"text": BTN_QR}, {"text": BTN_CLEAR}],
        ],
        "resize_keyboard": True,
    }


def send_chat_action(chat_id, action="typing"):
    """Показывает статус 'печатает...', 'отправляет фото...' и т.д."""
    try:
        http.post(
            f"{TELEGRAM_API}/sendChatAction",
            json={"chat_id": chat_id, "action": action},
            timeout=5,
        )
    except Exception:
        pass


def send_message(chat_id, text, with_keyboard=False, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text[:4096]}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    elif with_keyboard:
        payload["reply_markup"] = main_keyboard()
    try:
        http.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=15)
    except Exception as e:
        print("Ошибка sendMessage:", e)


def send_photo(chat_id, photo_url, caption="", reply_markup=None):
    payload = {
        "chat_id": chat_id,
        "photo": photo_url,
        "caption": caption[:1000],
        "reply_markup": reply_markup or main_keyboard(),
    }
    resp = http.post(f"{TELEGRAM_API}/sendPhoto", json=payload, timeout=60)
    resp.raise_for_status()


def send_audio(chat_id, audio_url, caption="", title="", performer=""):
    payload = {
        "chat_id": chat_id,
        "audio": audio_url,
        "caption": caption[:1000],
        "reply_markup": main_keyboard(),
    }
    if title:
        payload["title"] = title
    if performer:
        payload["performer"] = performer
    resp = http.post(f"{TELEGRAM_API}/sendAudio", json=payload, timeout=60)
    resp.raise_for_status()


def answer_callback(callback_id, text=""):
    try:
        http.post(
            f"{TELEGRAM_API}/answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": text},
            timeout=10,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# ИИ-чат (Groq)
# ---------------------------------------------------------------------------
def ask_ai(chat_id, user_text, system=SYSTEM_PROMPT, remember=True, max_tokens=600):
    history = list(chat_history.get(chat_id, [])) if remember else []
    history.append({"role": "user", "content": user_text})
    history = history[-MAX_HISTORY_MESSAGES:]

    messages = [{"role": "system", "content": system}] + history

    resp = http.post(
        GROQ_API,
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        json={
            "model": GROQ_MODEL,
            "messages": messages,
            "temperature": 0.7,
            "max_tokens": max_tokens,
        },
        timeout=30,
    )
    resp.raise_for_status()
    reply = resp.json()["choices"][0]["message"]["content"].strip()

    if remember:
        history.append({"role": "assistant", "content": reply})
        save_chat_history(chat_id, history)
    return reply


# ---------------------------------------------------------------------------
# Генерация картинок (Pollinations + улучшение промпта + кнопки стилей)
# ---------------------------------------------------------------------------
def image_actions_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Ещё вариант", "callback_data": "img_redo:style_none"},
                {"text": "📸 Реализм", "callback_data": "img_redo:style_realism"},
            ],
            [
                {"text": "🎨 Аниме", "callback_data": "img_redo:style_anime"},
                {"text": "🖌 Акварель", "callback_data": "img_redo:style_watercolor"},
            ],
        ]
    }


def image_style_choice_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "✨ Авто", "callback_data": "img_style:auto"},
                {"text": "📸 Реализм", "callback_data": "img_style:style_realism"},
            ],
            [
                {"text": "🎨 Аниме", "callback_data": "img_style:style_anime"},
                {"text": "🖌 Акварель", "callback_data": "img_style:style_watercolor"},
            ],
        ]
    }


def enhance_image_prompt(raw_prompt: str, style_suffix: str) -> str:
    instruction = (
        "You rewrite short user requests into a single detailed English prompt for an AI image "
        "generator. Add concrete visual details (composition, lighting, mood, colors) in 1-2 "
        "sentences. Reply with ONLY the improved prompt, nothing else, no quotes."
    )
    try:
        enhanced = ask_ai(chat_id=-1, user_text=raw_prompt, system=instruction, remember=False, max_tokens=200)
        enhanced = enhanced.strip().strip('"')
    except Exception as e:
        print("Ошибка улучшения промпта:", e)
        enhanced = raw_prompt
    if style_suffix:
        enhanced = f"{enhanced}, {style_suffix}"
    return enhanced


def generate_image_url(prompt: str) -> str:
    encoded = requests.utils.quote(prompt)
    seed = int(time.time() * 1000) % 1000000
    return (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width=1024&height=1024&model=flux&nologo=true&enhance=true&seed={seed}"
    )


def detect_style(text: str) -> str:
    low = text.lower()
    if "аниме" in low:
        return "style_anime"
    if "акварел" in low:
        return "style_watercolor"
    if "реалист" in low or "фотореалист" in low:
        return "style_realism"
    return "style_none"


def handle_image_generation(chat_id, raw_prompt, style_key):
    save_last_prompt(chat_id, raw_prompt)
    style_suffix = STYLES.get(style_key, "")
    send_chat_action(chat_id, "upload_photo")
    try:
        final_prompt = enhance_image_prompt(raw_prompt, style_suffix)
        photo_url = generate_image_url(final_prompt)
        send_photo(chat_id, photo_url, caption=f"🎨 {raw_prompt}", reply_markup=image_actions_keyboard())
        stats["images"] += 1
    except Exception as e:
        send_message(chat_id, "Не удалось создать картинку, попробуйте ещё раз.", with_keyboard=True)
        print("Ошибка генерации картинки:", e)


# ---------------------------------------------------------------------------
# Анализ картинок (Groq Vision)
# ---------------------------------------------------------------------------
def download_telegram_photo_b64(file_id: str) -> str:
    file_info = http.get(f"{TELEGRAM_API}/getFile", params={"file_id": file_id}, timeout=15).json()
    file_path = file_info["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
    img_resp = http.get(file_url, timeout=30)
    img_resp.raise_for_status()
    return base64.b64encode(img_resp.content).decode()


def analyze_image(b64_image: str, question: str) -> str:
    resp = http.post(
        GROQ_API,
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        json={
            "model": GROQ_VISION_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_image}"}},
                    ],
                }
            ],
            "max_tokens": 700,
        },
        timeout=45,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()


def handle_photo_message(chat_id, file_id, caption):
    send_chat_action(chat_id, "typing")
    question = (
        caption.strip()
        if caption
        else "Опиши, что изображено на этой картинке, подробно и на русском языке."
    )
    try:
        b64_image = download_telegram_photo_b64(file_id)
        answer = analyze_image(b64_image, question)
        send_message(chat_id, answer, with_keyboard=True)
    except Exception as e:
        send_message(chat_id, "Не удалось обработать картинку, попробуйте ещё раз.", with_keyboard=True)
        print("Ошибка анализа картинки:", e)


# ---------------------------------------------------------------------------
# Пересказ статей по URL (бесплатно, без внешних парсеров)
# ---------------------------------------------------------------------------
def summarize_url(chat_id, url: str):
    send_chat_action(chat_id, "typing")
    try:
        resp = http.get(url, timeout=15)
        resp.raise_for_status()
        html = resp.text

        # Удаляем скрипты, стили и HTML-теги
        html = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", html, flags=re.DOTALL | re.IGNORECASE)
        text = unescape(re.sub(r"<[^>]+>", " ", html))
        text = re.sub(r"\s+", " ", text).strip()

        if len(text) < 200:
            send_message(chat_id, "Не удалось извлечь текст со страницы (возможно, сайт защищён от парсинга).", with_keyboard=True)
            return

        snippet = text[:7000]
        instruction = (
            "Сделай краткую, структурированную выжимку текста со страницы на русском языке "
            "(4-6 коротких пунктов с главной сутью). Без лишних вступлений."
        )
        summary = ask_ai(chat_id=-3, user_text=snippet, system=instruction, remember=False, max_tokens=650)
        send_message(chat_id, f"📄 Краткое содержание:\n\n{summary}", with_keyboard=True)
    except Exception as e:
        print("Ошибка пересказа ссылки:", e)
        send_message(chat_id, "Не удалось открыть или прочитать эту ссылку.", with_keyboard=True)


# ---------------------------------------------------------------------------
# Погода (wttr.in)
# ---------------------------------------------------------------------------
def get_weather(city: str) -> str:
    resp = http.get(
        f"https://wttr.in/{requests.utils.quote(city)}",
        params={"format": "3", "lang": "ru", "M": ""},
        headers={"User-Agent": "curl/8.0"},
        timeout=15,
    )
    text = resp.text.strip()
    if not text or "Unknown location" in text or resp.status_code != 200:
        return f"Не нашёл город «{city}», проверьте название или попробуйте позже."
    return f"🌤 Погода: {text}"


# ---------------------------------------------------------------------------
# Конвертер валют и единиц измерения
# ---------------------------------------------------------------------------
CURRENCY_ALIASES = {
    "usd": "USD", "доллар": "USD", "доллара": "USD", "долларов": "USD", "доллары": "USD", "баксов": "USD", "баксы": "USD", "$": "USD",
    "eur": "EUR", "евро": "EUR", "€": "EUR",
    "rub": "RUB", "руб": "RUB", "рубль": "RUB", "рубля": "RUB", "рублей": "RUB", "рубли": "RUB", "₽": "RUB",
    "gbp": "GBP", "фунт": "GBP", "фунта": "GBP", "фунтов": "GBP", "фунты": "GBP",
    "jpy": "JPY", "иена": "JPY", "йена": "JPY", "иен": "JPY", "иены": "JPY",
    "cny": "CNY", "юань": "CNY", "юаня": "CNY", "юаней": "CNY", "юани": "CNY",
    "chf": "CHF", "франк": "CHF", "франка": "CHF", "франков": "CHF", "франки": "CHF",
    "kzt": "KZT", "тенге": "KZT",
    "uah": "UAH", "гривна": "UAH", "гривны": "UAH", "гривен": "UAH",
    "try": "TRY", "лира": "TRY", "лиры": "TRY", "лир": "TRY",
}

UNIT_CATEGORIES = {
    "length": {
        "km": 1000, "км": 1000, "m": 1, "м": 1, "cm": 0.01, "см": 0.01, "mm": 0.001, "мм": 0.001,
        "mile": 1609.34, "miles": 1609.34, "миля": 1609.34, "мили": 1609.34, "милю": 1609.34,
        "ft": 0.3048, "foot": 0.3048, "фут": 0.3048, "футов": 0.3048, "фута": 0.3048,
        "in": 0.0254, "inch": 0.0254, "дюйм": 0.0254, "дюйма": 0.0254, "дюймов": 0.0254,
        "yd": 0.9144, "yard": 0.9144, "ярд": 0.9144, "ярда": 0.9144, "ярдов": 0.9144,
    },
    "weight": {
        "kg": 1, "кг": 1, "g": 0.001, "г": 0.001, "гр": 0.001, "грамм": 0.001, "граммов": 0.001, "граммы": 0.001,
        "lb": 0.453592, "lbs": 0.453592, "фунт": 0.453592, "фунта": 0.453592, "фунтов": 0.453592, "фунты": 0.453592,
        "oz": 0.0283495, "унция": 0.0283495, "унций": 0.0283495, "унции": 0.0283495,
        "тонна": 1000, "тонны": 1000, "тонн": 1000, "t": 1000,
    },
    "volume": {
        "l": 1, "л": 1, "литр": 1, "литра": 1, "литров": 1,
        "ml": 0.001, "мл": 0.001,
        "gal": 3.78541, "галлон": 3.78541, "галлона": 3.78541, "галлонов": 3.78541,
    },
}


def normalize_token(tok: str) -> str:
    return tok.strip().lower().rstrip(".,!?")


def convert_units(amount: float, from_tok: str, to_tok: str):
    f, t = normalize_token(from_tok), normalize_token(to_tok)
    temp_c = {"c", "°c", "цельсий", "цельсия"}
    temp_f = {"f", "°f", "фаренгейт", "фаренгейта"}
    if f in temp_c and t in temp_f:
        return amount * 9 / 5 + 32
    if f in temp_f and t in temp_c:
        return (amount - 32) * 5 / 9

    for factors in UNIT_CATEGORIES.values():
        if f in factors and t in factors:
            return amount * factors[f] / factors[t]
    return None


def convert_currency(amount: float, from_tok: str, to_tok: str):
    f_code = CURRENCY_ALIASES.get(normalize_token(from_tok))
    t_code = CURRENCY_ALIASES.get(normalize_token(to_tok))
    if not f_code or not t_code:
        return None
    data = http.get(f"https://open.er-api.com/v6/latest/{f_code}", timeout=15).json()
    rate = (data.get("rates") or {}).get(t_code)
    if rate is None:
        return None
    return amount * rate


# ---------------------------------------------------------------------------
# QR-код
# ---------------------------------------------------------------------------
def generate_qr_url(text: str) -> str:
    encoded = requests.utils.quote(text)
    return f"https://api.qrserver.com/v1/create-qr-code/?size=400x400&data={encoded}"


# ---------------------------------------------------------------------------
# Голосовые сообщения (Groq Whisper)
# ---------------------------------------------------------------------------
def download_telegram_file_bytes(file_id: str) -> bytes:
    file_info = http.get(f"{TELEGRAM_API}/getFile", params={"file_id": file_id}, timeout=15).json()
    file_path = file_info["result"]["file_path"]
    file_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
    resp = http.get(file_url, timeout=30)
    resp.raise_for_status()
    return resp.content


def transcribe_voice(file_id: str) -> str:
    audio_bytes = download_telegram_file_bytes(file_id)
    resp = http.post(
        GROQ_TRANSCRIBE_API,
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        files={"file": ("voice.ogg", audio_bytes, "audio/ogg")},
        data={"model": GROQ_WHISPER_MODEL, "response_format": "json"},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json().get("text", "").strip()


# ---------------------------------------------------------------------------
# Поиск музыки (Deezer + выбор трека через Inline-кнопки)
# ---------------------------------------------------------------------------
def search_music(query: str, limit: int = 5):
    resp = http.get("https://api.deezer.com/search", params={"q": query, "limit": limit}, timeout=15)
    resp.raise_for_status()
    return resp.json().get("data", [])


def send_track_by_id(chat_id, track_id: str):
    send_chat_action(chat_id, "upload_audio")
    try:
        resp = http.get(f"https://api.deezer.com/track/{track_id}", timeout=15)
        resp.raise_for_status()
        track = resp.json()
        title = track.get("title", "")
        artist = track.get("artist", {}).get("name", "")
        preview = track.get("preview")
        link = track.get("link", "")
        caption = f"🎵 {artist} — {title}\n🎧 Слушать полностью: {link}"

        if preview:
            send_audio(chat_id, preview, caption=caption, title=title, performer=artist)
        else:
            send_message(chat_id, caption, with_keyboard=True)
    except Exception as e:
        print("Ошибка отправки трека:", e)
        send_message(chat_id, "Не удалось загрузить этот трек.", with_keyboard=True)


def handle_music_request(chat_id, query):
    send_chat_action(chat_id, "typing")
    try:
        results = search_music(query, limit=5)
    except Exception as e:
        send_message(chat_id, "Не удалось найти музыку, попробуйте позже.", with_keyboard=True)
        print("Ошибка поиска музыки:", e)
        return

    if not results:
        send_message(chat_id, f"Не нашёл «{query}», попробуйте написать иначе.", with_keyboard=True)
        return

    # Если найден ровно 1 трек — сразу отправляем его
    if len(results) == 1:
        send_track_by_id(chat_id, str(results[0]["id"]))
        return

    # Иначе показываем список до 5 треков кнопками
    buttons = []
    for t in results[:5]:
        artist = t.get("artist", {}).get("name", "Неизвестен")
        title = t.get("title", "Без названия")
        label = f"▶️ {artist} — {title}"[:60]
        buttons.append([{"text": label, "callback_data": f"track:{t['id']}"}])

    send_message(
        chat_id,
        f"🎶 Нашёл по запросу «{query}». Выберите трек:",
        reply_markup={"inline_keyboard": buttons},
    )


# ---------------------------------------------------------------------------
# Веб-поиск (Google News RSS)
# ---------------------------------------------------------------------------
def web_search_google_news(query: str, max_results: int = 5):
    resp = http.get(
        "https://news.google.com/rss/search",
        params={"q": query, "hl": "ru", "gl": "RU", "ceid": "RU:ru"},
        timeout=15,
    )
    resp.raise_for_status()

    root = ElementTree.fromstring(resp.content)
    items = root.findall(".//item")[:max_results]

    results = []
    for item in items:
        title = unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        source = item.findtext("source")
        snippet = f"источник: {source}" if source else ""
        results.append({"title": title, "snippet": snippet, "url": link})
    return results


def answer_with_web_search(chat_id, query):
    send_chat_action(chat_id, "typing")
    try:
        results = web_search_google_news(query)
    except Exception as e:
        print("Ошибка веб-поиска:", e)
        results = []

    if not results:
        send_message(chat_id, "Не удалось найти свежую информацию по запросу, попробуйте переформулировать.", with_keyboard=True)
        return

    context_lines = [f"- {r['title']} ({r['snippet']})" if r["snippet"] else f"- {r['title']}" for r in results]
    context_text = "\n".join(context_lines)

    instruction = (
        "Ты отвечаешь на вопрос пользователя, опираясь ТОЛЬКО на результаты поиска новостей ниже. "
        "Отвечай кратко и по делу на русском языке, простым текстом, без ссылок и без markdown-разметки. "
        "Можешь упомянуть название издания-источника, если оно есть в данных. "
        "Если в результатах нет ответа на вопрос, честно скажи, что не нашёл точной информации."
    )
    prompt = f"Результаты поиска по запросу «{query}»:\n{context_text}\n\nВопрос пользователя: {query}"

    try:
        answer = ask_ai(chat_id=-2, user_text=prompt, system=instruction, remember=False)
    except Exception as e:
        print("Ошибка формирования ответа по поиску:", e)
        answer = context_text

    send_message(chat_id, answer, with_keyboard=True)


# ---------------------------------------------------------------------------
# Напоминания (поддержка простого формата и естественного языка через Groq)
# ---------------------------------------------------------------------------
def parse_reminder_smart(text: str):
    # 1. Быстрый локальный парсинг: "30 позвонить маме"
    match = re.match(r"^\s*(\d+)\s+(.+)$", text)
    if match:
        return int(match.group(1)), match.group(2).strip()

    # 2. Умный парсинг через Groq: "через 2 часа выпить таблетку", "через полчаса проверить духовку"
    instruction = (
        "Извлеки из текста пользователя количество минут до напоминания и сам текст напоминания. "
        "Ответь СТРОГО валидным JSON без markdown: {\"minutes\": число_целое, \"text\": \"суть_напоминания\"}. "
        "Если время не указано или непонятно, верни {\"minutes\": 0, \"text\": \"\"}."
    )
    try:
        raw = ask_ai(chat_id=-4, user_text=text, system=instruction, remember=False, max_tokens=100)
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip()).strip()
        data = json.loads(raw)
        minutes = int(data.get("minutes", 0))
        body = str(data.get("text", "")).strip()
        if minutes > 0 and body:
            return minutes, body
    except Exception as e:
        print("Ошибка умного парсинга напоминания:", e)

    return None


def reminder_worker():
    while True:
        now = time.time()
        due = []
        with reminders_lock:
            still_pending = []
            for r in reminders:
                if r["due_ts"] <= now:
                    due.append(r)
                else:
                    still_pending.append(r)
            reminders[:] = still_pending
        for r in due:
            send_message(r["chat_id"], f"⏰ Напоминание: {r['text']}", with_keyboard=True)
        time.sleep(15)


threading.Thread(target=reminder_worker, daemon=True).start()


# ---------------------------------------------------------------------------
# Обработка Inline-кнопок (Callback Queries)
# ---------------------------------------------------------------------------
def handle_callback_query(callback_query):
    cb_id = callback_query.get("id")
    data = callback_query.get("data", "")
    message = callback_query.get("message") or {}
    chat_id = message.get("chat", {}).get("id")

    if not chat_id:
        answer_callback(cb_id)
        return

    # Выбор трека из списка Deezer
    if data.startswith("track:"):
        track_id = data.split(":", 1)[1]
        answer_callback(cb_id, "Загружаю трек...")
        send_track_by_id(chat_id, track_id)
        return

    # Перерисовать последнюю картинку в выбранном стиле
    if data.startswith("img_redo:"):
        style_key = data.split(":", 1)[1]
        last_prompt = last_image_prompts.get(chat_id)
        if not last_prompt:
            answer_callback(cb_id, "Не нашёл прошлый запрос, напишите новый.")
            return
        answer_callback(cb_id, "Рисую новый вариант...")
        handle_image_generation(chat_id, last_prompt, style_key)
        return

    # Выбор стиля перед вводом описания картинки
    if data.startswith("img_style:"):
        style_key = data.split(":", 1)[1]
        with state_lock:
            awaiting_image_prompt[chat_id] = style_key
        answer_callback(cb_id)
        send_message(chat_id, "Опишите, что нужно нарисовать:")
        return

    answer_callback(cb_id)


# ---------------------------------------------------------------------------
# Основной асинхронный роутер обновлений
# ---------------------------------------------------------------------------
def process_update(update: dict):
    try:
        if "callback_query" in update:
            handle_callback_query(update["callback_query"])
            return

        message = update.get("message")
        if not message:
            return

        chat_id = message["chat"]["id"]
        known_users.add(chat_id)
        stats["messages"] += 1

        # Фото
        if "photo" in message:
            largest = message["photo"][-1]
            caption = message.get("caption", "")
            handle_photo_message(chat_id, largest["file_id"], caption)
            return

        # Голосовое сообщение
        if "voice" in message:
            send_chat_action(chat_id, "typing")
            try:
                recognized = transcribe_voice(message["voice"]["file_id"])
            except Exception as e:
                send_message(chat_id, "Не удалось распознать голосовое сообщение, попробуйте ещё раз.", with_keyboard=True)
                print("Ошибка распознавания голоса:", e)
                return
            if not recognized:
                send_message(chat_id, "Не удалось разобрать речь, попробуйте сказать чётче.", with_keyboard=True)
                return
            process_text_message(chat_id, recognized, voice_note=True)
            return

        if "text" not in message:
            return

        user_text = message["text"].strip()
        process_text_message(chat_id, user_text)

    except Exception as e:
        print("Необработанная ошибка в process_update:", e)


def process_text_message(chat_id, user_text, voice_note=False):
    if voice_note:
        send_message(chat_id, f"🎤 Распознано: «{user_text}»")

    # --- Админ-команды ---
    if user_text == "/whoami":
        send_message(chat_id, f"Ваш chat_id: {chat_id}")
        return

    if user_text == "/stats" and ADMIN_CHAT_ID and str(chat_id) == str(ADMIN_CHAT_ID):
        send_message(
            chat_id,
            "📊 Статистика бота:\n"
            f"👥 Пользователей: {len(known_users)}\n"
            f"💬 Сообщений обработано: {stats['messages']}\n"
            f"🎨 Картинок сгенерировано: {stats['images']}\n"
            f"⏰ Активных напоминаний: {len(reminders)}",
        )
        return

    if user_text.startswith("/broadcast") and ADMIN_CHAT_ID and str(chat_id) == str(ADMIN_CHAT_ID):
        text = user_text[len("/broadcast"):].strip()
        if not text:
            send_message(chat_id, "Напишите текст рассылки после команды:\n/broadcast Добавил новую функцию!")
        else:
            sent, failed = 0, 0
            for uid in list(known_users):
                try:
                    send_message(uid, f"📢 {text}")
                    sent += 1
                    time.sleep(0.05)  # защита от лимита Telegram 30 сообщ/сек
                except Exception:
                    failed += 1
            send_message(chat_id, f"Рассылка завершена. Успешно: {sent}, ошибок: {failed}")
        return

    # --- Сброс состояний при нажатии кнопок меню ---
    if user_text in (BTN_WEATHER, BTN_MUSIC, BTN_CONVERT, BTN_QR, BTN_REMIND, BTN_CLEAR):
        clear_user_states(chat_id)

    # --- Очистка контекста диалога ---
    if user_text in ("/clear", BTN_CLEAR):
        chat_history.pop(chat_id, None)
        send_message(chat_id, "🧹 История диалога очищена. О чём поговорим?", with_keyboard=True)
        return

    # --- /start ---
    if user_text == "/start":
        clear_user_states(chat_id)
        send_message(
            chat_id,
            "Привет! Я ИИ-помощник. Пишите или отправляйте голосовые сообщения.\n\n"
            "🎨 **Картинки:** напишите «нарисуй ...» или команду /image\n"
            "🖼 **Фото:** пришлите картинку — опишу или отвечу на вопрос по ней\n"
            "📄 **Ссылки:** скиньте ссылку на статью — сделаю краткую выжимку\n"
            "💱 **Конвертер:** «100 USD в рубли», «5 км в мили», «20 C в F»\n"
            "🌐 **Новости/поиск:** «найди ...» или «поищи ...»\n"
            "🎵 **Музыка:** «включи ...» или через кнопку меню\n"
            "⏰ **Напоминания:** «напомни через 20 минут ...» или через кнопку",
            with_keyboard=True,
        )
        return

    # --- Команда /image ---
    if user_text.startswith("/image"):
        prompt = user_text[len("/image"):].strip()
        if not prompt:
            send_message(chat_id, "Выберите стиль или сразу напишите описание:", reply_markup=image_style_choice_keyboard())
        else:
            handle_image_generation(chat_id, prompt, detect_style(prompt))
        return

    # --- Ожидание описания картинки ---
    with state_lock:
        pending_style = awaiting_image_prompt.pop(chat_id, None)
    if pending_style is not None:
        style_key = detect_style(user_text) if pending_style == "auto" else pending_style
        handle_image_generation(chat_id, user_text, style_key)
        return

    # --- Погода ---
    if user_text == BTN_WEATHER:
        with state_lock:
            awaiting_weather.add(chat_id)
        send_message(chat_id, "Напишите название города:")
        return

    with state_lock:
        is_weather = chat_id in awaiting_weather
        if is_weather:
            awaiting_weather.discard(chat_id)
    if is_weather:
        send_chat_action(chat_id, "typing")
        try:
            send_message(chat_id, get_weather(user_text), with_keyboard=True)
        except Exception as e:
            send_message(chat_id, "Не удалось получить погоду, попробуйте позже.", with_keyboard=True)
            print("Ошибка погоды:", e)
        return

    # --- Музыка ---
    if user_text == BTN_MUSIC:
        with state_lock:
            awaiting_music.add(chat_id)
        send_message(chat_id, "Напишите название трека или исполнителя:")
        return

    with state_lock:
        is_music = chat_id in awaiting_music
        if is_music:
            awaiting_music.discard(chat_id)
    if is_music:
        handle_music_request(chat_id, user_text)
        return

    # --- Конвертер ---
    if user_text == BTN_CONVERT:
        send_message(
            chat_id,
            "Просто напишите, что перевести, например:\n"
            "• 100 USD в рубли\n• 5 км в мили\n• 20 C в F\n• 2 кг в фунты",
            with_keyboard=True,
        )
        return

    convert_match = re.match(
        r"^\s*([\d]+(?:[.,]\d+)?)\s*([^\s\d]+)\s+(?:в|to|->)\s+([^\s\d]+)\s*$",
        user_text,
        flags=re.IGNORECASE,
    )
    if convert_match:
        amount = float(convert_match.group(1).replace(",", "."))
        from_unit, to_unit = convert_match.group(2), convert_match.group(3)
        result = None
        try:
            result = convert_currency(amount, from_unit, to_unit)
            if result is None:
                result = convert_units(amount, from_unit, to_unit)
        except Exception as e:
            print("Ошибка конвертера:", e)

        if result is not None:
            send_message(chat_id, f"🔄 {amount:g} {from_unit} = {result:.2f} {to_unit}", with_keyboard=True)
            return

    # --- QR-код ---
    if user_text == BTN_QR:
        with state_lock:
            awaiting_qr.add(chat_id)
        send_message(chat_id, "Напишите текст или ссылку для QR-кода:")
        return

    with state_lock:
        is_qr = chat_id in awaiting_qr
        if is_qr:
            awaiting_qr.discard(chat_id)
    if is_qr:
        send_chat_action(chat_id, "upload_photo")
        try:
            qr_url = generate_qr_url(user_text)
            send_photo(chat_id, qr_url, caption=f"📱 {user_text}")
        except Exception as e:
            send_message(chat_id, "Не удалось создать QR-код, попробуйте ещё раз.", with_keyboard=True)
            print("Ошибка QR-кода:", e)
        return

    # --- Напоминания (кнопка или фраза "напомни ...") ---
    if user_text == BTN_REMIND:
        with state_lock:
            awaiting_reminder.add(chat_id)
        send_message(chat_id, "Напишите через сколько минут и о чём напомнить.\nНапример: «30 позвонить маме» или «через 2 часа выключить плиту»")
        return

    with state_lock:
        is_remind = chat_id in awaiting_reminder
        if is_remind:
            awaiting_reminder.discard(chat_id)
    if is_remind or re.match(r"^напомни\s+", user_text, flags=re.IGNORECASE):
        send_chat_action(chat_id, "typing")
        clean_text = re.sub(r"^напомни\s+", "", user_text, flags=re.IGNORECASE)
        parsed = parse_reminder_smart(clean_text)
        if not parsed:
            send_message(
                chat_id,
                "Не понял время. Напишите, например: «30 позвонить маме» или «через 1 час оплатить интернет»",
                with_keyboard=True,
            )
        else:
            minutes, body = parsed
            with reminders_lock:
                reminders.append({"chat_id": chat_id, "due_ts": time.time() + minutes * 60, "text": body})
            send_message(chat_id, f"⏰ Хорошо, напомню через {minutes} мин: «{body}»", with_keyboard=True)
        return

    # --- Поиск музыки по тексту ---
    music_match = re.match(r"^(?:включи|поставь)\s+(.+)$", user_text, flags=re.IGNORECASE) or re.match(
        r"^найди\s+(?:музыку|песню|трек)\s+(.+)$", user_text, flags=re.IGNORECASE
    )
    if music_match:
        handle_music_request(chat_id, music_match.group(1).strip())
        return

    # --- Пересказ ссылки (если сообщение состоит из URL) ---
    url_match = re.match(r"^(https?://\S+)$", user_text)
    if url_match:
        summarize_url(chat_id, url_match.group(1))
        return

    # --- Мероприятия/афиша и веб-поиск ---
    if re.search(r"мероприят|афиш|куда сходить|куда пойти", user_text, flags=re.IGNORECASE):
        answer_with_web_search(chat_id, user_text)
        return

    search_match = re.match(
        r"^(?:найди|поищи|загугли|погугли|search)\s+(.+)$",
        user_text,
        flags=re.IGNORECASE,
    )
    if search_match:
        answer_with_web_search(chat_id, search_match.group(1).strip())
        return

    # --- Генерация картинки по естественному запросу ---
    draw_match = re.search(
        r"(нарисуй|нарисовать|сгенерируй\s+картинку|создай\s+картинку)\s*(.*)",
        user_text,
        flags=re.IGNORECASE,
    )
    if draw_match:
        description = draw_match.group(2).strip(" .,:;!?")
        if description:
            handle_image_generation(chat_id, description, detect_style(description))
        else:
            send_message(chat_id, "Выберите стиль или сразу напишите, что нарисовать:", reply_markup=image_style_choice_keyboard())
            with state_lock:
                awaiting_image_prompt[chat_id] = "auto"
        return

    # --- Обычный диалог с ИИ ---
    send_chat_action(chat_id, "typing")
    try:
        reply = ask_ai(chat_id, user_text)
    except Exception as e:
        reply = "Извините, сейчас не могу ответить. Попробуйте позже."
        print("Ошибка Groq:", e)
    send_message(chat_id, reply, with_keyboard=True)


# ---------------------------------------------------------------------------
# Flask-роуты
# ---------------------------------------------------------------------------
@app.route("/webhook", methods=["POST"])
def webhook():
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return "forbidden", 403

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")

    # Защита от повторной доставки одного и того же update_id со стороны Telegram
    if update_id is not None:
        with state_lock:
            if update_id in processed_updates:
                return "ok"
            processed_updates[update_id] = True
            while len(processed_updates) > 1000:
                processed_updates.popitem(last=False)

    threading.Thread(target=process_update, args=(update,), daemon=True).start()
    return "ok"


@app.route("/", methods=["GET"])
def health():
    return "Bot is running"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
