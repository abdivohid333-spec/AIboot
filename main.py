import asyncio
import json
import logging
import os
import random
import re
from collections import defaultdict
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from google import genai
from google.genai import types as genai_types
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
)

# ================= ENVIRONMENT SOZLAMALARI =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("API_ID", "0").strip()
API_HASH = os.getenv("API_HASH", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "9029802828").strip()

API_ID = int(API_ID_RAW) if API_ID_RAW.isdigit() else 0
ADMIN_IDS = {int(x.strip()) for x in ADMIN_IDS_RAW.split(",") if x.strip().isdigit()}

START_SALOM_1 = "Salom, men hozir bandman, o'rnimga AI javob beradi."
START_SALOM_2 = "Savolingizni bering, men tayyorman?"

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
]
DATA_FILE = "accounts_data.json"
MAX_MEDIA_BYTES = 18 * 1024 * 1024
# ==========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

if not BOT_TOKEN or not API_ID or not API_HASH or not GEMINI_API_KEY:
    raise RuntimeError(
        "Muhit o'zgaruvchilari to'liq emas! Render Environment bo'limida "
        "BOT_TOKEN, API_ID, API_HASH va GEMINI_API_KEY ni kiriting."
    )

ai_client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

db_data: dict = {}
active_clients: dict[str, TelegramClient] = {}
greeted_users: set[tuple[str, int]] = set()
chat_histories: dict[tuple[str, int], list[str]] = defaultdict(list)


class ConnectAccountState(StatesGroup):
    waiting_phone = State()
    confirm_phone = State()
    waiting_code = State()
    waiting_password = State()


class UserEditState(StatesGroup):
    waiting_msg1 = State()
    waiting_msg2 = State()


class AdminEditState(StatesGroup):
    waiting_msg1 = State()
    waiting_msg2 = State()
    waiting_add_channel = State()
    waiting_broadcast_content = State()
    confirm_broadcast = State()


def load_db():
    global db_data
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                db_data = raw if isinstance(raw, dict) else {}
        except Exception as e:
            logging.error(f"Bazani o'qishda xatolik: {e}")
            db_data = {}
    else:
        db_data = {}

    db_data.setdefault("users", {})
    db_data.setdefault("channels", [])
    db_data.setdefault("global_greetings", {
        "msg1": START_SALOM_1,
        "msg2": START_SALOM_2,
    })

    if not isinstance(db_data["users"], dict):
        db_data["users"] = {}
    if not isinstance(db_data["channels"], list):
        db_data["channels"] = []
    if not isinstance(db_data["global_greetings"], dict):
        db_data["global_greetings"] = {"msg1": START_SALOM_1, "msg2": START_SALOM_2}

    db_data["global_greetings"].setdefault("msg1", START_SALOM_1)
    db_data["global_greetings"].setdefault("msg2", START_SALOM_2)


def save_db():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(db_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Bazani saqlashda xatolik: {e}")


def get_global_greetings() -> tuple[str, str]:
    load_db()
    g = db_data.get("global_greetings", {})
    m1 = (g.get("msg1") or START_SALOM_1).strip()
    m2 = (g.get("msg2") or START_SALOM_2).strip()
    return m1, m2


def get_user_record(user_id: int) -> dict:
    load_db()
    uid_str = str(user_id)
    rec = db_data["users"].get(uid_str)
    if not isinstance(rec, dict):
        rec = {
            "paused": False,
            "ai_enabled": True,
            "accounts": [],
            "greetings": {"msg1": None, "msg2": None},
        }
        db_data["users"][uid_str] = rec
        save_db()
    rec.setdefault("paused", False)
    rec.setdefault("ai_enabled", True)
    rec.setdefault("accounts", [])
    if not isinstance(rec.get("greetings"), dict):
        rec["greetings"] = {"msg1": None, "msg2": None}
    rec["greetings"].setdefault("msg1", None)
    rec["greetings"].setdefault("msg2", None)
    return rec


def get_user_greetings(user_id: int) -> tuple[str, str]:
    gm1, gm2 = get_global_greetings()
    rec = get_user_record(user_id)
    ug = rec.get("greetings", {})
    um1 = (ug.get("msg1") or "").strip()
    um2 = (ug.get("msg2") or "").strip()
    return (um1 if um1 else gm1), (um2 if um2 else gm2)


def is_ai_actively_running(rec: dict) -> bool:
    return bool(rec.get("ai_enabled", True)) and not bool(rec.get("paused", False))


def format_phone_display(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("998"):
        return f"+998 {digits[3:5]} {digits[5:8]} {digits[8:10]} {digits[10:12]}"
    return phone


def get_profile_name(acc_info: dict, me_obj=None) -> str:
    if me_obj is not None:
        parts = [getattr(me_obj, "first_name", "") or "", getattr(me_obj, "last_name", "") or ""]
        full = " ".join(p.strip() for p in parts if p and p.strip()).strip()
        if full:
            return full
        if getattr(me_obj, "username", None):
            return f"@{me_obj.username}"
    parts_saved = [acc_info.get("first_name") or "", acc_info.get("last_name") or ""]
    full_saved = " ".join(p.strip() for p in parts_saved if p and p.strip()).strip()
    if full_saved:
        return full_saved
    if acc_info.get("username"):
        return f"@{acc_info['username']}"
    return "Foydalanuvchi"


def main_menu_kb(user_id: int) -> ReplyKeyboardMarkup:
    rec = get_user_record(user_id)
    is_paused = bool(rec.get("paused", False))
    ai_on = bool(rec.get("ai_enabled", True))

    pause_btn = "▶️ AI Davom" if is_paused else "⏸ AI Pauza"
    ai_badge_btn = "🟢 AI: ON" if ai_on else "🔴 AI: OFF"

    rows = [
        [KeyboardButton(text="➕ Accountni ulash")],
        [KeyboardButton(text="🔗 Accountlarim"), KeyboardButton(text=pause_btn)],
        [KeyboardButton(text="🤖 AI Holat"), KeyboardButton(text=ai_badge_btn)],
        [KeyboardButton(text="⚙️ Sozlamalar")],
    ]
    if user_id in ADMIN_IDS:
        rows.append([KeyboardButton(text="🛡 Admin Panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def settings_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ 1-xabarni o'zgartirish", callback_data="usr:edit_m1")],
            [InlineKeyboardButton(text="✏️ 2-xabarni o'zgartirish", callback_data="usr:edit_m2")],
            [InlineKeyboardButton(text="🔄 Standart xabarlarga qaytarish", callback_data="usr:reset_msgs")],
        ]
    )


def phone_step_reply_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Telefon raqamni ulashish", request_contact=True)],
            [KeyboardButton(text="❌ Bekor qilish")],
        ],
        resize_keyboard=True,
    )


def phone_step_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📱 Raqamni yuborish", callback_data="send_phone_prompt")],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_flow")],
        ]
    )


def confirm_phone_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Tasdiqlash", callback_data="confirm_phone_yes")],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_flow")],
        ]
    )


def step_action_inline_kb(confirm_cb: str = "step_confirm") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=confirm_cb)],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_flow")],
        ]
    )


def ai_status_inline_kb(ai_on: bool) -> InlineKeyboardMarkup:
    on_txt = "✅ ON" if ai_on else "ON"
    off_txt = "OFF" if ai_on else "✅ OFF"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=on_txt, callback_data="set_ai_status:on"),
                InlineKeyboardButton(text=off_txt, callback_data="set_ai_status:off"),
            ]
        ]
    )


def admin_panel_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ 1-xabarni o'zgartirish", callback_data="adm:edit_m1")],
            [InlineKeyboardButton(text="✏️ 2-xabarni o'zgartirish", callback_data="adm:edit_m2")],
            [InlineKeyboardButton(text="📢 Majburiy kanallar", callback_data="adm:channels")],
            [InlineKeyboardButton(text="📨 Foydalanuvchilarga xabar", callback_data="adm:broadcast")],
        ]
    )


def admin_channels_inline_kb() -> InlineKeyboardMarkup:
    load_db()
    channels = [c for c in db_data.get("channels", []) if isinstance(c, dict)]
    rows = [[InlineKeyboardButton(text="➕ Kanal qo'shish", callback_data="adm:add_ch")]]
    for ch in channels:
        label = ch.get("username") or str(ch.get("title") or ch.get("chat_id"))
        if label and not str(label).startswith("@") and ch.get("username"):
            label = f"@{ch['username']}"
        cid = ch.get("chat_id")
        rows.append(
            [InlineKeyboardButton(text=f"🗑 O'chirish: {str(label)[:24]}", callback_data=f"adm:del_ch:{cid}")]
        )
    rows.append([InlineKeyboardButton(text="🔙 Orqaga", callback_data="adm:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def broadcast_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Yuborish", callback_data="adm:bc_send")],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_flow")],
        ]
    )


async def check_channel_subscriptions(user_id: int) -> list[dict]:
    if user_id in ADMIN_IDS:
        return []
    load_db()
    channels = [c for c in db_data.get("channels", []) if isinstance(c, dict)]
    missing = []
    for ch in channels:
        target = ch.get("chat_id") or ch.get("username")
        if not target:
            continue
        try:
            member = await bot.get_chat_member(chat_id=target, user_id=user_id)
            status = getattr(member, "status", "")
            if status in {"left", "kicked"}:
                missing.append(ch)
            elif status == "restricted" and not getattr(member, "is_member", False):
                missing.append(ch)
        except Exception:
            missing.append(ch)
    return missing


def sub_required_inline_kb(missing_channels: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="recheck_sub")]]
    for ch in missing_channels:
        uname = (ch.get("username") or "").lstrip("@")
        url = ch.get("url") or (f"https://t.me/{uname}" if uname else None)
        btn_label = f"📢 @{uname}" if uname else f"📢 {ch.get('title') or 'Kanal'}"
        if url:
            rows.append([InlineKeyboardButton(text=btn_label, url=url)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def ensure_subscribed(event_obj: types.Message | types.CallbackQuery) -> bool:
    user_id = event_obj.from_user.id
    missing = await check_channel_subscriptions(user_id)
    if not missing:
        return True

    lines = [
        "╔═══════════════════╗",
        "    🔒 OBUNA KERAK",
        "╚═══════════════════╝",
        "",
        "Botdan foydalanish uchun",
        "quyidagi kanallarga obuna",
        "bo'ling:",
        "",
    ]
    emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    for idx, ch in enumerate(missing):
        prefix = emojis[idx] if idx < len(emojis) else f"{idx + 1}."
        uname = (ch.get("username") or "").lstrip("@")
        disp = f"@{uname}" if uname else (ch.get("title") or str(ch.get("chat_id")))
        lines.append(f"{prefix} {disp}")
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━")

    text = "\n".join(lines)
    kb = sub_required_inline_kb(missing)
    if isinstance(event_obj, types.CallbackQuery):
        try:
            await event_obj.message.answer(text, reply_markup=kb)
        except Exception:
            pass
    else:
        await event_obj.answer(text, reply_markup=kb)
    return False


def build_start_screen(ism: str) -> str:
    return (
        "╔═══════════════════╗\n"
        "    🤖 AI BOT ✨\n"
        "    Shaxsiy yordamchi\n"
        "╚═══════════════════╝\n\n"
        f"👋 Salom, {ism}!\n\n"
        "Men sizning shaxsiy AI\n"
        "yordamchingizman.\n\n"
        "🔗 Telegram akkauntingizni\n"
        "ulang — AI avtomatik\n"
        "javob beradi.\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "📌 QOIDALAR\n\n"
        "💬 Faqat lichka (shaxsiy)\n"
        "🚫 Guruh, kanal, botga yo'q\n"
        "👋 Avval 2 ta salom, so'ng AI\n"
        "🛡 Faqat sizning nomingizdan\n"
        "🖼 Rasm, video, ovoz — hammasiga\n"
        "   javob beradi\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "╔═══════════════════╗\n"
        "      👇 ULASH 👇\n"
        "╚═══════════════════╝"
    )


async def extract_event_media_payload(event: events.NewMessage.Event) -> tuple[str, list[genai_types.Part], str]:
    text = (event.raw_text or "").strip()
    parts: list[genai_types.Part] = []
    history_summary = text

    if event.photo:
        raw_bytes = await event.download_media(file=bytes)
        if raw_bytes and len(raw_bytes) <= MAX_MEDIA_BYTES:
            parts.append(genai_types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg"))
            prompt_txt = f"Suhbatdosh rasm yubordi. {text}".strip()
            history_summary = f"[Rasm] {text}".strip()
            return prompt_txt, parts, history_summary

    if event.video or event.video_note:
        raw_bytes = await event.download_media(file=bytes)
        if raw_bytes and len(raw_bytes) <= MAX_MEDIA_BYTES:
            mime = "video/mp4"
            if event.document and getattr(event.document, "mime_type", None):
                mime = event.document.mime_type
            parts.append(genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime))
            prompt_txt = f"Suhbatdosh video yubordi. {text}".strip()
            history_summary = f"[Video] {text}".strip()
            return prompt_txt, parts, history_summary

    if event.voice or event.audio:
        raw_bytes = await event.download_media(file=bytes)
        if raw_bytes and len(raw_bytes) <= MAX_MEDIA_BYTES:
            mime = "audio/ogg"
            if event.document and getattr(event.document, "mime_type", None):
                mime = event.document.mime_type
            parts.append(genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime))
            prompt_txt = f"Suhbatdosh ovozli xabar yubordi. {text}".strip()
            history_summary = f"[Ovozli xabar] {text}".strip()
            return prompt_txt, parts, history_summary

    if event.sticker:
        emo = ""
        if event.document and getattr(event.document, "attributes", None):
            for attr in event.document.attributes:
                if isinstance(attr, DocumentAttributeSticker):
                    emo = attr.alt or ""
                    break
        alt = text or emo or "stiker"
        prompt_txt = f"Suhbatdosh '{alt}' stikerini yubordi."
        history_summary = f"[Stiker: {alt}]"
        return prompt_txt, parts, history_summary

    if event.document:
        fname = "fayl"
        mime = getattr(event.document, "mime_type", None) or "application/octet-stream"
        for attr in getattr(event.document, "attributes", []) or []:
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                fname = attr.file_name
            elif isinstance(attr, DocumentAttributeAudio):
                mime = mime if mime != "application/octet-stream" else "audio/mpeg"
            elif isinstance(attr, DocumentAttributeVideo):
                mime = mime if mime != "application/octet-stream" else "video/mp4"

        raw_bytes = await event.download_media(file=bytes)
        supported_doc_mimes = {
            "application/pdf",
            "text/plain",
            "text/csv",
            "text/markdown",
        }
        if raw_bytes and len(raw_bytes) <= MAX_MEDIA_BYTES and (
            mime in supported_doc_mimes
            or mime.startswith("image/")
            or mime.startswith("video/")
            or mime.startswith("audio/")
        ):
            parts.append(genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime))
            prompt_txt = f"Suhbatdosh '{fname}' faylini yubordi. {text}".strip()
            history_summary = f"[Fayl: {fname}] {text}".strip()
            return prompt_txt, parts, history_summary

        prompt_txt = f"Suhbatdosh '{fname}' faylini yubordi. {text}".strip()
        history_summary = f"[Fayl: {fname}] {text}".strip()
        return prompt_txt, parts, history_summary

    if text:
        return text, parts, text

    return "Suhbatdosh xabar yubordi.", parts, "[Xabar]"


async def generate_ai_reply(
    client_key: str,
    sender_id: int,
    user_prompt: str,
    media_parts: list[genai_types.Part],
    history_summary: str,
    profile_name: str,
) -> str:
    hist_key = (client_key, sender_id)
    history = chat_histories[hist_key][-10:]
    history_block = "\n".join(history) if history else "Hozircha yoq"

    system_instruction = (
        f"Sen {profile_name}ning shaxsiy Telegram akkauntida yordamchi AI san. "
        f"O'zingni {profile_name}ning yordamchisi deb tanishtir, lekin buni tabiiy va jonli odamdek gapir. "
        f"O'zbek tilida, samimiy, erkin va qisqa-tushunarli suhbatlash. "
        f"Hech qanday mavzu yoki javob cheklovisiz, har qanday savol, gap yoki media xabarga "
        f"real odamdek erkin javob ber. "
        f"Agar {profile_name} haqida so'rasa, {profile_name} hozir band ekanini va "
        f"online bo'lsa o'zi javob berishini tabiiy ayt."
    )

    full_text_prompt = (
        f"Oldingi suhbat:\n{history_block}\n\n"
        f"Suhbatdosh: {user_prompt}\n"
        f"Javob:"
    )

    content_parts: list[genai_types.Part] = [*media_parts, genai_types.Part.from_text(text=full_text_prompt)]
    contents = [genai_types.Content(role="user", parts=content_parts)]

    for model_name in GEMINI_MODELS:
        try:
            response = await ai_client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=genai_types.GenerateContentConfig(
                    system_instruction=system_instruction,
                ),
            )
            reply_text = (getattr(response, "text", None) or "").strip()
            if reply_text:
                chat_histories[hist_key].append(f"Suhbatdosh: {history_summary}")
                chat_histories[hist_key].append(f"AI: {reply_text}")
                return reply_text
        except Exception as e:
            logging.error(f"Gemini xato | model={model_name} | client={client_key} | sabab={e}")

    dynamic_fallbacks = [
        f"Men {profile_name}ning yordamchisiman. '{history_summary}' haqida yozibsiz — hozircha shu yerdaman, yana bir bor yozib ko'ring.",
        f"{profile_name}ning yordamchisi sifatida javob beryapman. Hozircha aloqa biroz kechikyapti, savolingizni yana yuborsangiz mamnuniyat bilan javob beraman.",
        f"Xabaringizni oldim ('{history_summary}'). Men {profile_name}ning yordamchisiman, bir ozdan keyin yana yozsangiz batafsilroq suhbatlashamiz.",
    ]
    chosen = random.choice(dynamic_fallbacks)
    chat_histories[hist_key].append(f"Suhbatdosh: {history_summary}")
    chat_histories[hist_key].append(f"AI: {chosen}")
    return chosen


async def stop_single_userbot(owner_id: int, phone: str):
    client_key = f"{owner_id}:{phone}"
    old_client = active_clients.pop(client_key, None)
    if old_client is not None:
        try:
            if old_client.is_connected():
                await old_client.disconnect()
        except Exception:
            pass


async def start_single_userbot(owner_id: int, acc_info: dict):
    phone = acc_info["phone"]
    session_str = acc_info["session"]
    client_key = f"{owner_id}:{phone}"

    await stop_single_userbot(owner_id, phone)

    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)

    @client.on(events.NewMessage(incoming=True))
    async def on_new_message(event: events.NewMessage.Event):
        if not event.is_private:
            return

        rec = get_user_record(owner_id)
        if not is_ai_actively_running(rec):
            return

        sender = await event.get_sender()
        if sender is None:
            return
        if getattr(sender, "bot", False):
            return
        if sender.__class__.__name__ != "User":
            return

        me = await client.get_me()
        if me and sender.id == me.id:
            return

        has_content = bool(
            (event.raw_text or "").strip()
            or event.photo
            or event.video
            or event.video_note
            or event.voice
            or event.audio
            or event.sticker
            or event.document
        )
        if not has_content:
            return

        profile_name = get_profile_name(acc_info, me)

        try:
            greet_key = (client_key, sender.id)
            if greet_key not in greeted_users:
                greeted_users.add(greet_key)
                m1, m2 = get_user_greetings(owner_id)

                async with client.action(event.chat_id, "typing"):
                    await asyncio.sleep(1.0)
                    await event.reply(m1)

                async with client.action(event.chat_id, "typing"):
                    await asyncio.sleep(1.0)
                    await event.reply(m2)
                return

            async with client.action(event.chat_id, "typing"):
                user_prompt, media_parts, hist_summary = await extract_event_media_payload(event)
                ai_reply = await generate_ai_reply(
                    client_key=client_key,
                    sender_id=sender.id,
                    user_prompt=user_prompt,
                    media_parts=media_parts,
                    history_summary=hist_summary,
                    profile_name=profile_name,
                )
                await asyncio.sleep(0.4)
                await event.reply(ai_reply)

        except Exception as e:
            logging.error(f"Userbot xatolik ({client_key}): {e}")

    await client.connect()
    active_clients[client_key] = client
    asyncio.create_task(client.run_until_disconnected())
    logging.info(f"Userbot ishga tushdi: {client_key}")


async def restore_all_userbots():
    load_db()
    for owner_str, rec in db_data.get("users", {}).items():
        if not owner_str.isdigit() or not isinstance(rec, dict):
            continue
        owner_id = int(owner_str)
        for acc in rec.get("accounts", []):
            if not isinstance(acc, dict) or not acc.get("phone") or not acc.get("session"):
                continue
            try:
                await start_single_userbot(owner_id, acc)
            except Exception as e:
                logging.error(f"Tiklashda xato ({owner_id} - {acc.get('phone')}): {e}")


async def cleanup_temp_client(state: FSMContext):
    data = await state.get_data()
    temp_client: TelegramClient | None = data.get("temp_client")
    if temp_client and temp_client.is_connected():
        try:
            await temp_client.disconnect()
        except Exception:
            pass


@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await cleanup_temp_client(state)
    await state.clear()
    user_id = message.from_user.id
    get_user_record(user_id)

    if not await ensure_subscribed(message):
        return

    ism = (message.from_user.first_name or "Do'stim").strip()
    await message.answer(build_start_screen(ism), reply_markup=main_menu_kb(user_id))


@dp.callback_query(F.data == "recheck_sub")
async def recheck_sub_cb(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    if await ensure_subscribed(callback):
        try:
            await callback.message.delete()
        except Exception:
            pass
        ism = (callback.from_user.first_name or "Do'stim").strip()
        await callback.message.answer(build_start_screen(ism), reply_markup=main_menu_kb(user_id))
    await callback.answer()


@dp.callback_query(F.data == "cancel_flow")
async def cancel_flow_cb(callback: types.CallbackQuery, state: FSMContext):
    await cleanup_temp_client(state)
    await state.clear()
    try:
        await callback.message.edit_text("❌ Bekor qilindi.")
    except Exception:
        pass
    await callback.message.answer("Asosiy menyu:", reply_markup=main_menu_kb(callback.from_user.id))
    await callback.answer()


@dp.message(F.text == "❌ Bekor qilish")
async def cancel_reply_btn(message: types.Message, state: FSMContext):
    await cleanup_temp_client(state)
    await state.clear()
    await message.answer("❌ Bekor qilindi.", reply_markup=main_menu_kb(message.from_user.id))


@dp.message(F.text == "➕ Accountni ulash")
async def start_connect_account(message: types.Message, state: FSMContext):
    if not await ensure_subscribed(message):
        return
    await cleanup_temp_client(state)
    await state.clear()
    await state.set_state(ConnectAccountState.waiting_phone)

    text = (
        "✈️ TELEGRAM RAQAMNI YUBORISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Quyidagi tugma orqali\n"
        "raqamingizni yuboring\n"
        "yoki qo'lda kiriting:\n\n"
        "Format:\n"
        "+998 90 123 45 67\n\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    await message.answer(text, reply_markup=phone_step_inline_kb())
    await message.answer("Raqamni yuboring:", reply_markup=phone_step_reply_kb())


@dp.callback_query(ConnectAccountState.waiting_phone, F.data == "send_phone_prompt")
async def send_phone_prompt_cb(callback: types.CallbackQuery):
    await callback.answer("Raqamni +998901234567 formatda yozing yoki pastdagi tugmani bosing.")


@dp.message(ConnectAccountState.waiting_phone, F.contact)
async def process_phone_contact(message: types.Message, state: FSMContext):
    raw_phone = (message.contact.phone_number or "").strip()
    phone = raw_phone if raw_phone.startswith("+") else f"+{raw_phone}"
    phone = re.sub(r"\s+", "", phone)
    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 8:
        await message.answer("⚠️ Raqam noto'g'ri. Masalan: +998901234567", reply_markup=phone_step_reply_kb())
        return

    await state.update_data(phone=phone)
    await state.set_state(ConnectAccountState.confirm_phone)
    await message.answer("Raqam qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"📱 Raqam: {format_phone_display(phone)}\n\nTasdiqlash uchun tugmani bosing:",
        reply_markup=confirm_phone_inline_kb(),
    )


@dp.message(ConnectAccountState.waiting_phone)
async def process_phone_text(message: types.Message, state: FSMContext):
    phone = re.sub(r"\s+", "", (message.text or "").strip())
    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 8:
        await message.answer(
            "⚠️ Format noto'g'ri. Masalan: +998 90 123 45 67",
            reply_markup=phone_step_reply_kb(),
        )
        return

    await state.update_data(phone=phone)
    await state.set_state(ConnectAccountState.confirm_phone)
    await message.answer("Raqam qabul qilindi.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        f"📱 Raqam: {format_phone_display(phone)}\n\nTasdiqlash uchun tugmani bosing:",
        reply_markup=confirm_phone_inline_kb(),
    )


@dp.callback_query(ConnectAccountState.confirm_phone, F.data == "confirm_phone_yes")
async def confirm_phone_yes_cb(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    phone = data.get("phone")
    if not phone:
        await state.clear()
        await callback.message.answer("Asosiy menyu:", reply_markup=main_menu_kb(callback.from_user.id))
        await callback.answer()
        return

    await callback.answer("Kod yuborilmoqda...")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
    except Exception as e:
        await client.disconnect()
        await state.clear()
        try:
            await callback.message.edit_text(f"❌ Kod yuborishda xato: {e}")
        except Exception:
            pass
        await callback.message.answer("Asosiy menyu:", reply_markup=main_menu_kb(callback.from_user.id))
        return

    await state.update_data(phone_code_hash=sent.phone_code_hash, temp_client=client)
    await state.set_state(ConnectAccountState.waiting_code)

    code_text = (
        "🔐 TASDIQLASH KODI\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Telegramga kelgan kodni\n"
        "kiriting:\n\n"
        "Masalan: 12345\n\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    try:
        await callback.message.edit_text(code_text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(code_text, reply_markup=step_action_inline_kb("code_hint"))


@dp.callback_query(F.data == "code_hint")
async def code_hint_cb(callback: types.CallbackQuery):
    await callback.answer("Telegramga kelgan kodni xabar qilib yozib yuboring.", show_alert=True)


@dp.message(ConnectAccountState.waiting_code)
async def process_code(message: types.Message, state: FSMContext):
    code = re.sub(r"[\s\-]", "", (message.text or "").strip())
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")
    client: TelegramClient | None = data.get("temp_client")

    if not client:
        await state.clear()
        await message.answer("⚠️ Sessiya vaqti tugadi. Qaytadan urinib ko'ring.", reply_markup=main_menu_kb(message.from_user.id))
        return

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        await state.set_state(ConnectAccountState.waiting_password)
        pwd_text = (
            "🔑 IKKI BOSQICHLI PAROL\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Akkauntning 2FA parolini\n"
            "kiriting:\n\n"
            "🔒 (xavfsiz, o'chiriladi)\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
        await message.answer(pwd_text, reply_markup=step_action_inline_kb("pwd_hint"))
        return
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await message.answer(f"❌ Kod tasdiqlanmadi: {e}", reply_markup=main_menu_kb(message.from_user.id))
        return

    await finalize_account_connection(message, state, client, phone)


@dp.callback_query(F.data == "pwd_hint")
async def pwd_hint_cb(callback: types.CallbackQuery):
    await callback.answer("2FA parolingizni xabar ko'rinishida yuboring.", show_alert=True)


@dp.message(ConnectAccountState.waiting_password)
async def process_2fa_password(message: types.Message, state: FSMContext):
    password = message.text or ""
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    phone = data.get("phone")
    client: TelegramClient | None = data.get("temp_client")

    if not client:
        await state.clear()
        await message.answer("⚠️ Sessiya topilmadi. Qaytadan urinib ko'ring.", reply_markup=main_menu_kb(message.from_user.id))
        return

    try:
        await client.sign_in(password=password)
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await message.answer(f"❌ Parol xato: {e}", reply_markup=main_menu_kb(message.from_user.id))
        return

    await finalize_account_connection(message, state, client, phone)


async def finalize_account_connection(
    message: types.Message,
    state: FSMContext,
    client: TelegramClient,
    phone: str,
):
    me = await client.get_me()
    session_str = client.session.save()
    await client.disconnect()
    await state.clear()

    user_id = message.from_user.id
    rec = get_user_record(user_id)
    rec["ai_enabled"] = True
    rec["paused"] = False

    new_acc = {
        "phone": phone,
        "session": session_str,
        "user_id": me.id if me else None,
        "username": me.username if me else None,
        "first_name": me.first_name if me else "",
        "last_name": me.last_name if me else "",
    }

    updated = False
    for idx, existing in enumerate(rec["accounts"]):
        if existing.get("phone") == phone:
            rec["accounts"][idx] = new_acc
            updated = True
            break
    if not updated:
        rec["accounts"].append(new_acc)

    save_db()
    await start_single_userbot(user_id, new_acc)

    display_name = get_profile_name(new_acc, me)
    success_text = (
        "╔═══════════════════╗\n"
        "    ✅ MUVAFFAQIYAT!\n"
        "╚═══════════════════╝\n\n"
        f"📱 Raqam:  {format_phone_display(phone)}\n"
        f"👤 Ism:    {display_name}\n"
        "🟢 AI:     Faollashtirildi\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Endi sizga yozgan odamlarga\n"
        "AI avtomatik javob beradi.\n\n"
        "Asosiy menyu pastda 👇"
    )
    await message.answer(success_text, reply_markup=main_menu_kb(user_id))


@dp.message(F.text == "🔗 Accountlarim")
async def list_own_accounts(message: types.Message):
    if not await ensure_subscribed(message):
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    accs = rec.get("accounts", [])

    if not accs:
        empty_text = (
            "🔗 ULANGAN ACCOUNTLARIM\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "😕 Hozircha ulangan\n"
            "   account yo'q.\n\n"
            "➕ \"Accountni ulash\"\n"
            "   tugmasini bosing."
        )
        await message.answer(empty_text, reply_markup=main_menu_kb(user_id))
        return

    status_badge = "🟢 Faol" if is_ai_actively_running(rec) else "🔴 Faol emas"
    num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]
    lines = ["🔗 ULANGAN ACCOUNTLARIM", "━━━━━━━━━━━━━━━━━━", ""]
    btn_rows = []

    for idx, acc in enumerate(accs):
        num_str = num_emojis[idx] if idx < len(num_emojis) else f"{idx + 1}."
        ph = acc.get("phone", "")
        uname = f"@{acc['username']}" if acc.get("username") else "username yo'q"
        lines.append(f"{num_str} {format_phone_display(ph)}")
        lines.append(f"     {uname}")
        lines.append(f"     {status_badge}")
        lines.append("")
        btn_rows.append(
            [InlineKeyboardButton(text=f"🗑 O'chirish: {ph[:13]}", callback_data=f"del_own_acc:{ph}")]
        )

    lines.append("━━━━━━━━━━━━━━━━━━")
    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=btn_rows),
    )


@dp.callback_query(F.data.startswith("del_own_acc:"))
async def delete_own_account_cb(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    phone = callback.data.split(":", 1)[1]
    rec = get_user_record(user_id)

    before = len(rec["accounts"])
    rec["accounts"] = [a for a in rec["accounts"] if a.get("phone") != phone]
    if len(rec["accounts"]) < before:
        save_db()
        await stop_single_userbot(user_id, phone)
        try:
            await callback.message.edit_text(f"🗑 {format_phone_display(phone)} account o'chirildi.")
        except Exception:
            pass
    else:
        await callback.answer("Account topilmadi", show_alert=True)
    await callback.answer()


@dp.message(F.text == "⏸ AI Pauza")
async def pause_ai_btn(message: types.Message):
    if not await ensure_subscribed(message):
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    rec["paused"] = True
    save_db()

    text = (
        "⏸ AI PAUZA QILINDI.\n\n"
        "Endi AI avtomatik javob\n"
        "bermaydi.\n\n"
        "Qayta yoqish uchun\n"
        "\"▶️ AI Davom\"\n"
        "tugmasini bosing."
    )
    await message.answer(text, reply_markup=main_menu_kb(user_id))


@dp.message(F.text == "▶️ AI Davom")
async def resume_ai_btn(message: types.Message):
    if not await ensure_subscribed(message):
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    rec["paused"] = False
    rec["ai_enabled"] = True
    save_db()

    text = (
        "▶️ AI DAVOM ETTIRILDI!\n\n"
        "Endi AI yana avtomatik\n"
        "javob beradi."
    )
    await message.answer(text, reply_markup=main_menu_kb(user_id))


@dp.message(F.text.in_({"🤖 AI Holat", "🟢 AI: ON", "🔴 AI: OFF"}))
async def show_ai_status_screen(message: types.Message):
    if not await ensure_subscribed(message):
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    ai_on = bool(rec.get("ai_enabled", True)) and not bool(rec.get("paused", False))

    if ai_on:
        text = (
            "🤖 AI HOLATI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Hozirgi holat:\n"
            "🟢 ON — Faol\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
    else:
        text = (
            "🤖 AI HOLATI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Hozirgi holat:\n"
            "🔴 OFF — O'chirilgan\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
    await message.answer(text, reply_markup=ai_status_inline_kb(ai_on))


@dp.callback_query(F.data.startswith("set_ai_status:"))
async def set_ai_status_cb(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    mode = callback.data.split(":", 1)[1]
    rec = get_user_record(user_id)

    if mode == "on":
        rec["ai_enabled"] = True
        rec["paused"] = False
        save_db()
        new_text = (
            "🤖 AI HOLATI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Hozirgi holat:\n"
            "🟢 ON — Faol\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
        kb = ai_status_inline_kb(True)
    else:
        rec["ai_enabled"] = False
        save_db()
        new_text = (
            "🤖 AI HOLATI\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Hozirgi holat:\n"
            "🔴 OFF — O'chirilgan\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
        kb = ai_status_inline_kb(False)

    try:
        await callback.message.edit_text(new_text, reply_markup=kb)
    except Exception:
        pass
    await callback.message.answer("Menyu yangilandi:", reply_markup=main_menu_kb(user_id))
    await callback.answer()


@dp.message(F.text == "⚙️ Sozlamalar")
async def show_settings_screen(message: types.Message):
    if not await ensure_subscribed(message):
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    m1, m2 = get_user_greetings(user_id)

    ai_on = bool(rec.get("ai_enabled", True))
    ai_holat_str = "🟢 ON" if ai_on else "🔴 OFF"
    pauza_str = "Pauzada" if rec.get("paused") else "Faol"
    acc_count = len(rec.get("accounts", []))

    text = (
        "⚙️ SOZLAMALAR\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"🤖 AI holati:       {ai_holat_str}\n"
        f"⏸ Pauza:            {pauza_str}\n"
        f"🔗 Accountlar:      {acc_count} ta\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "💬 XABARLAR\n\n"
        f"1️⃣ \"{m1}\"\n\n"
        f"2️⃣ \"{m2}\"\n\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    await message.answer(text, reply_markup=settings_inline_kb())


@dp.callback_query(F.data == "usr:edit_m1")
async def user_edit_m1_cb(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    m1, _ = get_user_greetings(user_id)
    await state.set_state(UserEditState.waiting_msg1)
    text = (
        "✏️ 1-XABARNI O'ZGARTIRISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Hozirgi matn:\n"
        "┌────────────────────────────────┐\n"
        f"│ \"{m1}\"\n"
        "└────────────────────────────────┘\n\n"
        "Yangi 1-xabarni yuboring 👇"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(UserEditState.waiting_msg1)
async def user_save_m1(message: types.Message, state: FSMContext):
    new_m1 = (message.text or "").strip()
    if not new_m1:
        await message.answer("⚠️ Matn bo'sh bo'lmasligi kerak.", reply_markup=step_action_inline_kb("code_hint"))
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    rec["greetings"]["msg1"] = new_m1
    save_db()
    await state.clear()
    await message.answer(
        f"✅ 1-xabar yangilandi!\n\nYangi matn:\n\"{new_m1}\"",
        reply_markup=main_menu_kb(user_id),
    )


@dp.callback_query(F.data == "usr:edit_m2")
async def user_edit_m2_cb(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    _, m2 = get_user_greetings(user_id)
    await state.set_state(UserEditState.waiting_msg2)
    text = (
        "✏️ 2-XABARNI O'ZGARTIRISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Hozirgi matn:\n"
        "┌────────────────────────────────┐\n"
        f"│ \"{m2}\"\n"
        "└────────────────────────────────┘\n\n"
        "Yangi 2-xabarni yuboring 👇"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(UserEditState.waiting_msg2)
async def user_save_m2(message: types.Message, state: FSMContext):
    new_m2 = (message.text or "").strip()
    if not new_m2:
        await message.answer("⚠️ Matn bo'sh bo'lmasligi kerak.", reply_markup=step_action_inline_kb("code_hint"))
        return
    user_id = message.from_user.id
    rec = get_user_record(user_id)
    rec["greetings"]["msg2"] = new_m2
    save_db()
    await state.clear()
    await message.answer(
        f"✅ 2-xabar yangilandi!\n\nYangi matn:\n\"{new_m2}\"",
        reply_markup=main_menu_kb(user_id),
    )


@dp.callback_query(F.data == "usr:reset_msgs")
async def user_reset_msgs_cb(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    rec = get_user_record(user_id)
    rec["greetings"] = {"msg1": None, "msg2": None}
    save_db()
    m1, m2 = get_user_greetings(user_id)
    try:
        await callback.message.edit_text(
            f"✅ Standart xabarlarga qaytarildi!\n\n1️⃣ \"{m1}\"\n2️⃣ \"{m2}\"",
            reply_markup=settings_inline_kb(),
        )
    except Exception:
        await callback.message.answer(
            f"✅ Standart xabarlarga qaytarildi!\n\n1️⃣ \"{m1}\"\n2️⃣ \"{m2}\"",
            reply_markup=main_menu_kb(user_id),
        )
    await callback.answer()


# ================= ADMIN PANEL =================
@dp.message(F.text == "🛡 Admin Panel")
async def open_admin_panel(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Bu bo'lim faqat admin uchun.", reply_markup=main_menu_kb(message.from_user.id))
        return
    await state.clear()
    panel_text = (
        "╔═══════════════════╗\n"
        "    🛡 ADMIN PANEL\n"
        "╚═══════════════════╝\n\n"
        "Faqat siz ko'rasiz.\n\n"
        "Kerakli bo'limni tanlang 👇"
    )
    await message.answer(panel_text, reply_markup=admin_panel_inline_kb())


@dp.callback_query(F.data == "adm:back")
async def admin_back_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    await state.clear()
    panel_text = (
        "╔═══════════════════╗\n"
        "    🛡 ADMIN PANEL\n"
        "╚═══════════════════╝\n\n"
        "Faqat siz ko'rasiz.\n\n"
        "Kerakli bo'limni tanlang 👇"
    )
    try:
        await callback.message.edit_text(panel_text, reply_markup=admin_panel_inline_kb())
    except Exception:
        pass
    await callback.answer()


@dp.callback_query(F.data == "adm:edit_m1")
async def admin_edit_m1_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    m1, _ = get_global_greetings()
    await state.set_state(AdminEditState.waiting_msg1)
    text = (
        "✏️ 1-XABARNI O'ZGARTIRISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Hozirgi matn:\n"
        "┌────────────────────────────────┐\n"
        f"│ \"{m1}\"\n"
        "└────────────────────────────────┘\n\n"
        "Yangi matnni yuboring 👇"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(AdminEditState.waiting_msg1)
async def admin_save_m1(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    new_m1 = (message.text or "").strip()
    if not new_m1:
        await message.answer("⚠️ Matn bo'sh bo'lmasligi kerak.", reply_markup=step_action_inline_kb("code_hint"))
        return
    load_db()
    db_data["global_greetings"]["msg1"] = new_m1
    save_db()
    await state.clear()
    await message.answer(
        f"✅ 1-xabar yangilandi!\n\nYangi matn:\n\"{new_m1}\"",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@dp.callback_query(F.data == "adm:edit_m2")
async def admin_edit_m2_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    _, m2 = get_global_greetings()
    await state.set_state(AdminEditState.waiting_msg2)
    text = (
        "✏️ 2-XABARNI O'ZGARTIRISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Hozirgi matn:\n"
        "┌────────────────────────────────┐\n"
        f"│ \"{m2}\"\n"
        "└────────────────────────────────┘\n\n"
        "Yangi matnni yuboring 👇"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(AdminEditState.waiting_msg2)
async def admin_save_m2(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    new_m2 = (message.text or "").strip()
    if not new_m2:
        await message.answer("⚠️ Matn bo'sh bo'lmasligi kerak.", reply_markup=step_action_inline_kb("code_hint"))
        return
    load_db()
    db_data["global_greetings"]["msg2"] = new_m2
    save_db()
    await state.clear()
    await message.answer(
        f"✅ 2-xabar yangilandi!\n\nYangi matn:\n\"{new_m2}\"",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@dp.callback_query(F.data == "adm:channels")
async def admin_channels_cb(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    load_db()
    channels = [c for c in db_data.get("channels", []) if isinstance(c, dict)]
    if not channels:
        text = (
            "📢 MAJBURIY KANALLAR\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "😕 Hozircha kanal\n"
            "qo'shilmagan.\n\n"
            "━━━━━━━━━━━━━━━━━━"
        )
    else:
        lines = ["📢 MAJBURIY KANALLAR", "━━━━━━━━━━━━━━━━━━", "", "Hozirgi ro'yxat:", ""]
        for idx, ch in enumerate(channels, 1):
            uname = f"@{ch['username']}" if ch.get("username") else str(ch.get("title") or ch.get("chat_id"))
            lines.append(f"{idx}. {uname:<16} 🟢")
        lines.extend(["", "━━━━━━━━━━━━━━━━━━"])
        text = "\n".join(lines)

    try:
        await callback.message.edit_text(text, reply_markup=admin_channels_inline_kb())
    except Exception:
        await callback.message.answer(text, reply_markup=admin_channels_inline_kb())
    await callback.answer()


@dp.callback_query(F.data == "adm:add_ch")
async def admin_add_channel_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    await state.set_state(AdminEditState.waiting_add_channel)
    text = (
        "📢 KANAL QO'SHISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Kanal username yoki ID:\n\n"
        "• @mychannel\n"
        "• -1001234567890\n\n"
        "Yuboring 👇"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(AdminEditState.waiting_add_channel)
async def admin_add_channel_save(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    raw = (message.text or "").strip()
    target: int | str = int(raw) if raw.lstrip("-").isdigit() else (raw if raw.startswith("@") else f"@{raw}")

    try:
        chat = await bot.get_chat(target)
    except Exception as e:
        await message.answer(f"❌ Kanal topilmadi yoki bot kanalga qo'shilmagan: {e}", reply_markup=step_action_inline_kb("code_hint"))
        return

    load_db()
    uname = getattr(chat, "username", None)
    entry = {
        "chat_id": chat.id,
        "title": getattr(chat, "title", str(target)),
        "username": uname,
        "url": f"https://t.me/{uname}" if uname else None,
    }
    if not any(c.get("chat_id") == chat.id for c in db_data["channels"] if isinstance(c, dict)):
        db_data["channels"].append(entry)
        save_db()

    await state.clear()
    disp = f"@{uname}" if uname else (entry["title"] or str(chat.id))
    await message.answer(f"✅ Kanal qo'shildi:\n{disp}", reply_markup=admin_channels_inline_kb())


@dp.callback_query(F.data.startswith("adm:del_ch:"))
async def admin_del_channel_cb(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    cid_str = callback.data.split(":", 2)[2]
    load_db()
    before = len(db_data["channels"])
    db_data["channels"] = [
        c for c in db_data["channels"] if not (isinstance(c, dict) and str(c.get("chat_id")) == cid_str)
    ]
    if len(db_data["channels"]) < before:
        save_db()
    await admin_channels_cb(callback)


@dp.callback_query(F.data == "adm:broadcast")
async def admin_broadcast_start_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return
    await state.set_state(AdminEditState.waiting_broadcast_content)
    text = (
        "📨 XABAR YUBORISH\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Barcha foydalanuvchilarga\n"
        "yuboriladigan xabarni\n"
        "kiriting:\n\n"
        "(Qo'llab-quvvatlanadi:\n"
        "matn, rasm, video)\n\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "⚠️ Bu amalni qaytarib\n"
        "bo'lmaydi!"
    )
    try:
        await callback.message.edit_text(text, reply_markup=step_action_inline_kb("code_hint"))
    except Exception:
        await callback.message.answer(text, reply_markup=step_action_inline_kb("code_hint"))
    await callback.answer()


@dp.message(AdminEditState.waiting_broadcast_content)
async def admin_broadcast_preview(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return

    bc_type = "text"
    bc_text = (message.caption or message.text or "").strip()
    bc_file_id = None

    if message.photo:
        bc_type = "photo"
        bc_file_id = message.photo[-1].file_id
    elif message.video:
        bc_type = "video"
        bc_file_id = message.video.file_id
    elif not bc_text:
        await message.answer("⚠️ Matn, rasm yoki video yuboring.", reply_markup=step_action_inline_kb("code_hint"))
        return

    await state.update_data(bc_type=bc_type, bc_text=bc_text, bc_file_id=bc_file_id)
    await state.set_state(AdminEditState.confirm_broadcast)

    preview_body = bc_text or f"[{bc_type.upper()}]"
    preview_text = (
        "Quyidagi xabar yuboriladi:\n\n"
        "┌────────────────────────────────┐\n"
        f"│ {preview_body}\n"
        "└────────────────────────────────┘"
    )
    await message.answer(preview_text, reply_markup=broadcast_confirm_kb())


@dp.callback_query(AdminEditState.confirm_broadcast, F.data == "adm:bc_send")
async def admin_broadcast_execute_cb(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return

    data = await state.get_data()
    bc_type = data.get("bc_type", "text")
    bc_text = data.get("bc_text", "")
    bc_file_id = data.get("bc_file_id")
    await state.clear()
    await callback.answer("Yuborilmoqda...")

    load_db()
    user_ids = [int(uid) for uid in db_data.get("users", {}).keys() if uid.isdigit()]
    total = len(user_ids)
    sent_ok = 0
    sent_fail = 0

    for uid in user_ids:
        try:
            if bc_type == "photo" and bc_file_id:
                await bot.send_photo(chat_id=uid, photo=bc_file_id, caption=bc_text or None)
            elif bc_type == "video" and bc_file_id:
                await bot.send_video(chat_id=uid, video=bc_file_id, caption=bc_text or None)
            else:
                await bot.send_message(chat_id=uid, text=bc_text)
            sent_ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            sent_fail += 1

    result_text = (
        "✅ XABAR YUBORILDI\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"📨 Jami:      {total}\n"
        f"✅ Yetdi:     {sent_ok}\n"
        f"❌ Xato:      {sent_fail}\n\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    try:
        await callback.message.edit_text(result_text)
    except Exception:
        await callback.message.answer(result_text)
    await callback.message.answer("Asosiy menyu:", reply_markup=main_menu_kb(callback.from_user.id))


async def start_health_server():
    app = web.Application()

    async def health_handler(request):
        return web.Response(text="OK")

    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_head("/", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info(f"Health server ishga tushdi: port {port}")


async def main():
    load_db()
    await start_health_server()
    await restore_all_userbots()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
