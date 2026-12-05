import asyncio
import json
import logging
import os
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
)
from google import genai
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

# ================= ENVIRONMENT SOZLAMALARI =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("API_ID", "0").strip()
API_HASH = os.getenv("API_HASH", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "9029802828").strip()

API_ID = int(API_ID_RAW) if API_ID_RAW.isdigit() else 0
ADMIN_IDS = {int(x.strip()) for x in ADMIN_IDS_RAW.split(",") if x.strip().isdigit()}

FIRST_REPLY_1 = "Salom men hozir bantman urnimga AI javoberadi."
FIRST_REPLY_2 = "Savlingizni bering men tayyorman?"

AI_SYSTEM_PROMPT = (
    "Sen foydalanuvchining shaxsiy Telegram akkauntida yordamchi AI san. "
    "Suhbatdoshga o'zbek tilida, samimiy, qisqa va tushunarli javob ber. "
    "Faqat shaxsiy suhbat savollariga javob ber; guruh, kanal yoki bot mavzulariga aralashma."
)

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]
DATA_FILE = "accounts_data.json"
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

accounts_db: dict = {}
active_clients: dict[str, TelegramClient] = {}
greeted_users: set[tuple[str, int]] = set()
chat_histories: dict[tuple[str, int], list[str]] = defaultdict(list)


class ConnectAccountState(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()


def load_db():
    global accounts_db
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                accounts_db = data if isinstance(data, dict) else {}
        except Exception as e:
            logging.error(f"Bazani o'qishda xatolik: {e}")
            accounts_db = {}
    else:
        accounts_db = {}


def save_db():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(accounts_db, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Bazani saqlashda xatolik: {e}")


def get_owner_record(user_id: int) -> dict:
    key = str(user_id)
    if key not in accounts_db or not isinstance(accounts_db[key], dict):
        accounts_db[key] = {"paused": False, "accounts": []}
        save_db()
    accounts_db[key].setdefault("paused", False)
    accounts_db[key].setdefault("accounts", [])
    return accounts_db[key]


def main_menu_kb(user_id: int) -> ReplyKeyboardMarkup:
    rec = get_owner_record(user_id)
    pause_btn = "▶️ AI Davom ettirish" if rec.get("paused") else "⏸ AI vaqtincha pauza qilish"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Account ni ulash")],
            [KeyboardButton(text="🔗 Ulangan Account larim"), KeyboardButton(text=pause_btn)],
            [KeyboardButton(text="⚙️ Sozlamalar")],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="cancel_connect")]
        ]
    )


async def generate_ai_reply(client_key: str, sender_id: int, incoming_text: str) -> str:
    hist_key = (client_key, sender_id)
    history = chat_histories[hist_key][-8:]
    history_block = "\n".join(history) if history else "Hozircha yoq"

    prompt = (
        f"{AI_SYSTEM_PROMPT}\n\n"
        f"Oldingi suhbat:\n{history_block}\n\n"
        f"Yangi xabar: {incoming_text}\n"
        f"Javob:"
    )

    last_error: Exception | None = None
    for model_name in GEMINI_MODELS:
        try:
            response = await ai_client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            reply_text = (getattr(response, "text", None) or "").strip()
            if reply_text:
                chat_histories[hist_key].append(f"Foydalanuvchi: {incoming_text}")
                chat_histories[hist_key].append(f"AI: {reply_text}")
                return reply_text
        except Exception as e:
            last_error = e
            logging.warning(f"Model {model_name} xatolik ({client_key}): {e}")

    if last_error:
        logging.error(f"Gemini barcha modellarda xatolik ({client_key}): {last_error}")
    return "Kechirasiz, hozir javob bera olmadim."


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

        rec = get_owner_record(owner_id)
        if rec.get("paused", False):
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

        text = (event.raw_text or "").strip()
        if not text:
            return

        try:
            greet_key = (client_key, sender.id)
            if greet_key not in greeted_users:
                greeted_users.add(greet_key)

                async with client.action(event.chat_id, "typing"):
                    await asyncio.sleep(1.0)
                    await event.reply(FIRST_REPLY_1)

                async with client.action(event.chat_id, "typing"):
                    await asyncio.sleep(1.0)
                    await event.reply(FIRST_REPLY_2)
                return

            async with client.action(event.chat_id, "typing"):
                ai_reply = await generate_ai_reply(client_key, sender.id, text)
                await asyncio.sleep(0.5)
                await event.reply(ai_reply)

        except Exception as e:
            logging.error(f"Userbot xatolik ({client_key}): {e}")

    await client.connect()
    active_clients[client_key] = client
    asyncio.create_task(client.run_until_disconnected())
    logging.info(f"Userbot ishga tushdi: {client_key}")


async def restore_all_userbots():
    for owner_str, rec in accounts_db.items():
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


@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    temp_data = await state.get_data()
    temp_client: TelegramClient | None = temp_data.get("temp_client")
    if temp_client and temp_client.is_connected():
        try:
            await temp_client.disconnect()
        except Exception:
            pass
    await state.clear()

    user_id = message.from_user.id
    get_owner_record(user_id)

    welcome_text = (
        "🤖 <b>AI botga xush kelibsiz!</b>\n\n"
        "Shaxsiy Telegram akkauntingizni ulang — sizga yozgan odamlarga AI avtomatik javob beradi.\n\n"
        "📌 <b>Qoidalar:</b>\n"
        "• Faqat shaxsiy (lichka) user akkauntlarga javob beradi.\n"
        "• Guruh, kanal va botlarga javob bermaydi.\n"
        "• Yangi suhbatdoshga avval 2 ta salomlashuv xabarini yuboradi, keyin AI javobga o'tadi."
    )
    await message.answer(welcome_text, parse_mode="HTML", reply_markup=main_menu_kb(user_id))


@dp.callback_query(F.data == "cancel_connect")
async def cancel_connect_cb(callback: types.CallbackQuery, state: FSMContext):
    temp_data = await state.get_data()
    temp_client: TelegramClient | None = temp_data.get("temp_client")
    if temp_client and temp_client.is_connected():
        try:
            await temp_client.disconnect()
        except Exception:
            pass
    await state.clear()
    await callback.message.edit_text("❌ Akkaunt ulash bekor qilindi.")
    await callback.message.answer("Asosiy menyu:", reply_markup=main_menu_kb(callback.from_user.id))
    await callback.answer()


@dp.message(F.text == "➕ Account ni ulash")
async def start_connect_account(message: types.Message, state: FSMContext):
    temp_data = await state.get_data()
    temp_client: TelegramClient | None = temp_data.get("temp_client")
    if temp_client and temp_client.is_connected():
        try:
            await temp_client.disconnect()
        except Exception:
            pass
    await state.clear()
    await state.set_state(ConnectAccountState.waiting_phone)
    await message.answer(
        "📱 <b>Account ni ulash (1/3 bosqich)</b>\n\n"
        "Telefon raqamingizni xalqaro formatda yuboring.\n"
        "Masalan: <code>+998901234567</code>",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


@dp.message(ConnectAccountState.waiting_phone)
async def process_phone(message: types.Message, state: FSMContext):
    phone = (message.text or "").strip().replace(" ", "")
    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 8:
        await message.answer(
            "⚠️ Telefon raqam noto'g'ri formatda. Masalan: <code>+998901234567</code> ko'rinishida yuboring.",
            parse_mode="HTML",
            reply_markup=cancel_kb(),
        )
        return

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await message.answer(
            f"❌ Kod yuborishda xatolik: <code>{e}</code>",
            parse_mode="HTML",
            reply_markup=main_menu_kb(message.from_user.id),
        )
        return

    await state.update_data(
        phone=phone,
        phone_code_hash=sent.phone_code_hash,
        temp_client=client,
    )
    await state.set_state(ConnectAccountState.waiting_code)
    await message.answer(
        "🔐 <b>Tasdiqlash kodi (2/3 bosqich)</b>\n\n"
        "Telegramga kelgan kodni bo'shliq bilan kiriting (masalan: <code>1 2 3 4 5</code>):",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


@dp.message(ConnectAccountState.waiting_code)
async def process_code(message: types.Message, state: FSMContext):
    code = (message.text or "").replace(" ", "").replace("-", "").strip()
    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")
    client: TelegramClient | None = data.get("temp_client")

    if not client:
        await state.clear()
        await message.answer(
            "⚠️ Sessiya vaqti tugadi. Qaytadan <b>➕ Account ni ulash</b> tugmasini bosing.",
            parse_mode="HTML",
            reply_markup=main_menu_kb(message.from_user.id),
        )
        return

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
    except SessionPasswordNeededError:
        await state.set_state(ConnectAccountState.waiting_password)
        await message.answer(
            "🔑 <b>Ikki bosqichli parol (3/3 bosqich)</b>\n\n"
            "Akkauntning 2FA parolini kiriting:",
            parse_mode="HTML",
            reply_markup=cancel_kb(),
        )
        return
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await message.answer(
            f"❌ Kodni tasdiqlashda xato: <code>{e}</code>",
            parse_mode="HTML",
            reply_markup=main_menu_kb(message.from_user.id),
        )
        return

    await finalize_account_connection(message, state, client, phone)


@dp.message(ConnectAccountState.waiting_password)
async def process_2fa_password(message: types.Message, state: FSMContext):
    password = message.text or ""
    data = await state.get_data()
    phone = data.get("phone")
    client: TelegramClient | None = data.get("temp_client")

    if not client:
        await state.clear()
        await message.answer(
            "⚠️ Sessiya topilmadi. Qaytadan urinib ko'ring.",
            reply_markup=main_menu_kb(message.from_user.id),
        )
        return

    try:
        await client.sign_in(password=password)
    except Exception as e:
        await client.disconnect()
        await state.clear()
        await message.answer(
            f"❌ Parol noto'g'ri yoki xato yuz berdi: <code>{e}</code>",
            parse_mode="HTML",
            reply_markup=main_menu_kb(message.from_user.id),
        )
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
    rec = get_owner_record(user_id)

    new_acc = {
        "phone": phone,
        "session": session_str,
        "user_id": me.id if me else None,
        "username": me.username if me else None,
        "first_name": me.first_name if me else "",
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

    await message.answer(
        f"✅ <b>Account muvaffaqiyatli ulandi!</b>\n"
        f"• Raqam: <code>{phone}</code>\n"
        f"• Ism: {new_acc['first_name']}\n"
        f"• AI avto-javob ishga tushdi.",
        parse_mode="HTML",
        reply_markup=main_menu_kb(user_id),
    )


@dp.message(F.text == "🔗 Ulangan Account larim")
async def list_connected_accounts(message: types.Message):
    user_id = message.from_user.id
    rec = get_owner_record(user_id)
    own_accs = rec.get("accounts", [])

    lines = ["🔗 <b>Sizning ulangan Account laringiz:</b>"]
    inline_buttons = []

    if not own_accs:
        lines.append("• Hozircha ulangan account yo'q.")
    else:
        for i, acc in enumerate(own_accs, 1):
            uname = f"@{acc['username']}" if acc.get("username") else "username yo'q"
            lines.append(
                f"{i}. <code>{acc['phone']}</code> ({uname}, ID: <code>{acc.get('user_id')}</code>)"
            )
            inline_buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"🗑 O'chirish: {acc['phone']}",
                        callback_data=f"del_acc:{acc['phone']}",
                    )
                ]
            )

    if user_id in ADMIN_IDS:
        lines.append("\n🛡 <b>ADMIN — Barcha ulangan Account lar:</b>")
        total_all = 0
        for owner_str, o_rec in accounts_db.items():
            if not isinstance(o_rec, dict):
                continue
            o_accs = o_rec.get("accounts", [])
            if o_accs:
                p_status = "⏸ Pauzada" if o_rec.get("paused") else "▶️ Faol"
                lines.append(f"\n👤 Egasi ID: <code>{owner_str}</code> ({p_status})")
                for idx, acc in enumerate(o_accs, 1):
                    total_all += 1
                    uname = f"@{acc['username']}" if acc.get("username") else "username yo'q"
                    lines.append(f"  {idx}) <code>{acc['phone']}</code> ({uname})")
        if total_all == 0:
            lines.append("• Tizimda hech kimning ulangan accounti yo'q.")

    kb = InlineKeyboardMarkup(inline_keyboard=inline_buttons) if inline_buttons else None
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("del_acc:"))
async def delete_account_cb(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    phone = callback.data.split(":", 1)[1]
    rec = get_owner_record(user_id)

    before = len(rec["accounts"])
    rec["accounts"] = [a for a in rec["accounts"] if a.get("phone") != phone]
    if len(rec["accounts"]) < before:
        save_db()
        await stop_single_userbot(user_id, phone)
        await callback.message.edit_text(f"🗑 <code>{phone}</code> accounti o'chirildi.", parse_mode="HTML")
    else:
        await callback.message.edit_text("⚠️ Account topilmadi.")
    await callback.answer()


@dp.message(F.text.in_({"⏸ AI vaqtincha pauza qilish", "▶️ AI Davom ettirish"}))
async def toggle_pause(message: types.Message):
    user_id = message.from_user.id
    rec = get_owner_record(user_id)
    rec["paused"] = not rec.get("paused", False)
    save_db()

    if rec["paused"]:
        msg = "⏸ <b>AI vaqtincha pauza qilindi.</b>"
    else:
        msg = "▶️ <b>AI davom ettirildi!</b>"

    await message.answer(msg, parse_mode="HTML", reply_markup=main_menu_kb(user_id))


@dp.message(F.text == "⚙️ Sozlamalar")
async def show_settings(message: types.Message):
    user_id = message.from_user.id
    rec = get_owner_record(user_id)
    status_txt = "⏸ Pauzada" if rec.get("paused") else "▶️ Faol"
    acc_count = len(rec.get("accounts", []))

    text = (
        "⚙️ <b>Sozlamalar va holat</b>\n\n"
        f"• Holat: <b>{status_txt}</b>\n"
        f"• Ulangan accountlar: <b>{acc_count}</b>\n"
        f"• 1-xabar: <code>{FIRST_REPLY_1}</code>\n"
        f"• 2-xabar: <code>{FIRST_REPLY_2}</code>\n"
        "• Qamrov: <b>Faqat shaxsiy (lichka) user accountlar</b>"
    )
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb(user_id))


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
