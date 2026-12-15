import os
import io
import sqlite3
import logging
import tempfile
import asyncio
import httpx
from PIL import Image
from aiohttp import web
from langdetect import detect, DetectorFactory
from deep_translator import GoogleTranslator, MyMemoryTranslator
from gtts import gTTS

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
)
from telegram.constants import ParseMode, ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    InlineQueryHandler,
    ContextTypes,
    filters,
)

# Deterministic language detection
DetectorFactory.seed = 0

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Environment Variables
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
OCR_API_KEY = os.environ.get("OCR_API_KEY", "helloworld")
PORT = int(os.environ.get("PORT", 8080))
DB_PATH = "translator_bot.db"

LANGUAGES = {
    "en": ("🇬🇧 English", "English"),
    "hi": ("🇮🇳 Hindi", "Hindi"),
    "es": ("🇪🇸 Spanish", "Spanish"),
    "ar": ("🇸🇦 Arabic", "Arabic"),
    "fr": ("🇫🇷 French", "French"),
    "ru": ("🇷🇺 Russian", "Russian"),
    "de": ("🇩🇪 German", "German"),
    "ja": ("🇯🇵 Japanese", "Japanese"),
}


# ==========================================
# DATABASE (PERSISTENT USER PREFERENCES)
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            primary_lang TEXT DEFAULT 'auto'
        )
        """
    )
    conn.commit()
    conn.close()


def set_user_lang(user_id: int, lang_code: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        """
        INSERT INTO user_settings (user_id, primary_lang)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET primary_lang = excluded.primary_lang
        """,
        (user_id, lang_code),
    )
    conn.commit()
    conn.close()


def get_user_lang(user_id: int) -> str:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT primary_lang FROM user_settings WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else "auto"


# ==========================================
# TRANSLATION & OCR ENGINE
# ==========================================
def detect_language(text: str) -> str:
    try:
        if len(text.strip()) < 3:
            return "auto"
        return detect(text)
    except Exception:
        return "auto"


def translate_text(text: str, target_lang: str) -> str:
    # Primary: Google Translator
    try:
        translated = GoogleTranslator(source="auto", target=target_lang).translate(text)
        if translated:
            return translated
    except Exception as e:
        logger.warning(f"Google Translate failed: {e}")

    # Fallback: MyMemory Translator
    try:
        src = detect_language(text)
        if src == "auto" or src == target_lang:
            src = "en" if target_lang != "en" else "hi"
        translated = MyMemoryTranslator(source=src, target=target_lang).translate(text)
        if translated:
            return translated
    except Exception as e:
        logger.error(f"MyMemory Translate failed: {e}")

    return "⚠️ Translation service is temporarily busy. Please try again in a moment."


def resolve_target_lang(user_id: int, detected_lang: str) -> str:
    pref = get_user_lang(user_id)
    if pref != "auto":
        return pref
    # Smart auto mode: English -> Hindi, Anything else -> English
    return "hi" if detected_lang == "en" else "en"


async def extract_text_from_image(image_bytes: bytes) -> str:
    """Extracts text from an image using OCR.space API."""
    try:
        img = Image.open(io.BytesIO(image_bytes))
        if img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        compressed_bytes = buf.getvalue()

        async with httpx.AsyncClient(timeout=25.0) as client:
            files = {"file": ("image.jpg", compressed_bytes, "image/jpeg")}
            data = {
                "apikey": OCR_API_KEY,
                "language": "eng",
                "isOverlayRequired": "false",
                "OCREngine": "2",
            }
            resp = await client.post("https://api.ocr.space/parse/image", data=data, files=files)
            result = resp.json()

        if result.get("IsErroredOnProcessing"):
            logger.error(f"OCR Error: {result.get('ErrorMessage')}")
            return ""

        parsed_results = result.get("ParsedResults", [])
        if parsed_results:
            return parsed_results[0].get("ParsedText", "").strip()
    except Exception as e:
        logger.error(f"Image OCR exception: {e}")
    return ""


# ==========================================
# UI HELPERS
# ==========================================
def build_action_keyboard(current_target: str) -> InlineKeyboardMarkup:
    lang_buttons = [
        InlineKeyboardButton(label, callback_data=f"tr|{code}")
        for code, (label, _) in LANGUAGES.items()
        if code != current_target
    ]
    rows = [lang_buttons[i : i + 3] for i in range(0, len(lang_buttons), 3)]
    rows.append(
        [
            InlineKeyboardButton("🔊 Listen", callback_data=f"tts|{current_target}"),
            InlineKeyboardButton("⚙️ Primary Language", callback_data="open_settings"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_settings_keyboard(current_pref: str) -> InlineKeyboardMarkup:
    rows = []
    temp_row = []
    for code, (label, _) in LANGUAGES.items():
        mark = " ✅" if current_pref == code else ""
        temp_row.append(InlineKeyboardButton(f"{label}{mark}", callback_data=f"setlang|{code}"))
        if len(temp_row) == 2:
            rows.append(temp_row)
            temp_row = []
    if temp_row:
        rows.append(temp_row)

    auto_mark = " ✅" if current_pref == "auto" else ""
    rows.append([InlineKeyboardButton(f"🔄 Smart Auto Mode (EN ↔ HI){auto_mark}", callback_data="setlang|auto")])
    return InlineKeyboardMarkup(rows)


def format_translation_card(src_lang: str, target_lang: str, translated: str, source_type: str = "Text") -> str:
    target_label = LANGUAGES.get(target_lang, (f"🌐 {target_lang.upper()}", target_lang))[0]
    src_display = src_lang.upper() if src_lang != "auto" else "AUTO"
    badge = f" [{source_type}]" if source_type != "Text" else ""
    return (
        f"🌐 *{src_display}* ➔ *{target_label}*{badge}\n"
        f"────────────────────\n"
        f"{translated}"
    )


# ==========================================
# COMMANDS
# ==========================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    current_pref = get_user_lang(user.id)
    pref_display = (
        "🔄 Smart Auto (EN ↔ HI)"
        if current_pref == "auto"
        else LANGUAGES.get(current_pref, (current_pref,))[0]
    )

    text = (
        f"👋 *Welcome, {user.first_name}!*\n\n"
        f"🎯 *Current Primary Language:* `{pref_display}`\n\n"
        "Send or forward anything to get an instant translation in your primary language:\n"
        "• 💬 **Text Messages:** Type or paste any text\n"
        "• ↪️ **Forwarded Messages:** Forward from any chat or channel\n"
        "• 🖼️ **Photos & Screenshots:** Send an image to extract and translate text\n"
        "• 👥 **Group Chats:** Reply to any message with `/tr`\n\n"
        "⚙️ Use `/lang` anytime to change your default target language."
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⚙️ Set Primary Language", callback_data="open_settings")]]
        ),
    )


async def lang_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    current_pref = get_user_lang(update.effective_user.id)
    await update.message.reply_text(
        "🎯 *Select Your Primary Language:*\n"
        "_(All incoming texts, forwarded messages, and images will automatically translate into this language)_",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_settings_keyboard(current_pref),
    )


async def tr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    args = context.args
    target_lang = None
    text_to_translate = ""

    if args and args[0].lower() in LANGUAGES:
        target_lang = args[0].lower()
        text_to_translate = " ".join(args[1:])
    else:
        text_to_translate = " ".join(args)

    if not text_to_translate and msg.reply_to_message:
        text_to_translate = msg.reply_to_message.text or msg.reply_to_message.caption or ""

    if not text_to_translate.strip():
        await msg.reply_text(
            "ℹ️ Reply to any message with `/tr` or use:\n`/tr hi Good morning`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
    src_lang = detect_language(text_to_translate)
    if not target_lang:
        target_lang = resolve_target_lang(msg.from_user.id, src_lang)

    translated = await asyncio.to_thread(translate_text, text_to_translate, target_lang)
    await msg.reply_text(
        format_translation_card(src_lang, target_lang, translated),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_action_keyboard(target_lang),
    )


# ==========================================
# MESSAGE & PHOTO HANDLERS (PRIVATE & FORWARD)
# ==========================================
async def handle_text_or_forward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or msg.chat.type != "private":
        return

    text = msg.text or msg.caption or ""
    if not text.strip():
        return

    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)

    is_forwarded = bool(msg.forward_origin)
    src_type = "Forwarded" if is_forwarded else "Text"

    src_lang = detect_language(text)
    target_lang = resolve_target_lang(msg.from_user.id, src_lang)

    translated = await asyncio.to_thread(translate_text, text, target_lang)
    await msg.reply_text(
        format_translation_card(src_lang, target_lang, translated, src_type),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_action_keyboard(target_lang),
        reply_to_message_id=msg.message_id,
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not msg.photo or msg.chat.type != "private":
        return

    status_msg = await msg.reply_text("🔍 *Scanning image for text...*", parse_mode=ParseMode.MARKDOWN)
    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)

    photo_file = await msg.photo[-1].get_file()
    photo_bytes = await photo_file.download_as_bytearray()

    extracted_text = await extract_text_from_image(bytes(photo_bytes))

    if not extracted_text and msg.caption:
        extracted_text = msg.caption.strip()

    if not extracted_text:
        await status_msg.edit_text("⚠️ No readable text found in this image. Please send a clearer photo.")
        return

    src_lang = detect_language(extracted_text)
    target_lang = resolve_target_lang(msg.from_user.id, src_lang)

    translated = await asyncio.to_thread(translate_text, extracted_text, target_lang)
    await status_msg.edit_text(
        format_translation_card(src_lang, target_lang, translated, "Photo OCR"),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=build_action_keyboard(target_lang),
    )


# ==========================================
# CALLBACK BUTTONS HANDLER
# ==========================================
async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data == "open_settings":
        current_pref = get_user_lang(user_id)
        await query.message.reply_text(
            "🎯 *Select Your Primary Language:*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=build_settings_keyboard(current_pref),
        )
        return

    if data.startswith("setlang|"):
        choice = data.split("|")[1]
        set_user_lang(user_id, choice)
        label = "🔄 Smart Auto Mode (EN ↔ HI)" if choice == "auto" else LANGUAGES[choice][0]
        await query.edit_message_text(
            f"✅ Your primary language has been saved as *{label}*.\n"
            "All incoming texts, photos, and forwarded messages will now translate directly into this language.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=build_settings_keyboard(choice),
        )
        return

    original_msg = query.message.reply_to_message
    source_text = ""
    if original_msg and (original_msg.text or original_msg.caption):
        source_text = original_msg.text or original_msg.caption
        if source_text.startswith("/tr"):
            parts = source_text.split(" ", 2)
            source_text = parts[-1] if len(parts) > 1 else ""
    else:
        parts = query.message.text.split("────────────────────\n", 1)
        source_text = parts[1] if len(parts) > 1 else query.message.text

    if data.startswith("tr|"):
        new_target = data.split("|")[1]
        src_lang = detect_language(source_text)
        translated = await asyncio.to_thread(translate_text, source_text, new_target)
        new_card = format_translation_card(src_lang, new_target, translated)

        if new_card != query.message.text:
            await query.edit_message_text(
                new_card,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=build_action_keyboard(new_target),
            )

    elif data.startswith("tts|"):
        lang_code = data.split("|")[1]
        parts = query.message.text.split("────────────────────\n", 1)
        text_to_speak = parts[1] if len(parts) > 1 else source_text

        await context.bot.send_chat_action(chat_id=query.message.chat_id, action=ChatAction.RECORD_VOICE)
        try:
            def make_voice():
                tts = gTTS(text=text_to_speak[:500], lang=lang_code)
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
                tts.save(tmp.name)
                return tmp.name

            audio_path = await asyncio.to_thread(make_voice)
            with open(audio_path, "rb") as f:
                await query.message.reply_voice(
                    voice=f,
                    caption=f"🔊 Pronunciation ({LANGUAGES.get(lang_code, ('', lang_code))[1]})",
                )
            os.remove(audio_path)
        except Exception as e:
            logger.error(f"TTS Error: {e}")
            await query.message.reply_text("⚠️ Audio pronunciation is unavailable for this text.")


# ==========================================
# INLINE MODE (@BotName <text>)
# ==========================================
async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_text = update.inline_query.query.strip()
    if not query_text:
        return

    user_pref = get_user_lang(update.inline_query.from_user.id)
    targets = [user_pref] if user_pref != "auto" else []
    for code in ["en", "hi", "es"]:
        if code not in targets:
            targets.append(code)

    results = []
    for code in targets[:3]:
        translated = await asyncio.to_thread(translate_text, query_text, code)
        lang_label = LANGUAGES.get(code, (code.upper(), code))[0]
        results.append(
            InlineQueryResultArticle(
                id=f"inline_{code}_{hash(query_text)}",
                title=f"Translate to {lang_label}",
                description=translated[:80],
                input_message_content=InputTextMessageContent(translated),
            )
        )

    await update.inline_query.answer(results, cache_time=10)


# ==========================================
# RENDER KEEP-ALIVE SERVER
# ==========================================
async def health_check(request):
    return web.Response(text="Pro Translator Bot Active!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Keep-alive server running on port {PORT}")


async def post_init(application: Application):
    init_db()
    await start_web_server()


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error("BOT_TOKEN missing!")
        return

    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    application.add_handler(CommandHandler("start", start_cmd))
    application.add_handler(CommandHandler("lang", lang_cmd))
    application.add_handler(CommandHandler("tr", tr_cmd))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_text_or_forward))
    application.add_handler(CallbackQueryHandler(handle_callbacks))
    application.add_handler(InlineQueryHandler(inline_query_handler))

    logger.info("Starting Pro Translation Bot...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
