"""
OrderBot - Telegram bot that turns messy food-order chats into a clean order list.

How it works:
  1. Send orders to the bot in any form: forwarded/pasted text, a WhatsApp chat
     export (.txt), a screenshot or photo of a chat / handwritten order, or a voice note
  2. Type /summary
  3. AI (Gemini) reads everything and pulls out each order
  4. Python matches items to menu.json, calculates totals, and writes reply
     messages in each customer's own language (BM / English / Chinese)

AI does the understanding; normal code does the maths (so prices are always correct).
"""

import asyncio
import csv
import io
import json
import logging
import os
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------- setup
load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
# Tried in order when the main model is busy (comma-separated in .env)
FALLBACK_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_FALLBACK_MODELS", "gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    ).split(",")
    if m.strip()
]
# Optional: Telegram user IDs allowed to edit the menu (comma-separated). Empty = anyone.
ADMIN_USER_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").replace(" ", "").split(",") if x}

HERE = Path(__file__).parent
MENU_FILE = HERE / "menu.json"
STATE_FILE = HERE / "data" / "state.json"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("orderbot")

ai = genai.Client(api_key=GEMINI_API_KEY)


# ---------------------------------------------------------------- menu
def load_menu() -> dict:
    return json.loads(MENU_FILE.read_text(encoding="utf-8"))


MENU = load_menu()


def prices() -> dict[str, float]:
    return {item["name"]: item["price"] for item in MENU["items"]}


def save_menu() -> None:
    MENU_FILE.write_text(json.dumps(MENU, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def find_menu_item(name: str) -> dict | None:
    key = name.strip().lower()
    for item in MENU["items"]:
        if item["name"].lower() == key or key in (a.lower() for a in item["aliases"]):
            return item
    return None


# ---------------------------------------------------------------- saved state (survives restarts)
# buffers: messages collected per chat; last_orders: the latest /summary result per chat
buffers: dict[int, list[str]] = defaultdict(list)
last_orders: dict[int, list[dict]] = {}


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        for k, v in data.get("buffers", {}).items():
            buffers[int(k)] = v
        last_orders.update({int(k): v for k, v in data.get("last_orders", {}).items()})
        log.info("Restored saved orders for %d chat(s)", len(buffers))
    except Exception:
        log.exception("Could not read %s, starting fresh", STATE_FILE)


def save_state() -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    data = {
        "buffers": {str(k): v for k, v in buffers.items() if v},
        "last_orders": {str(k): v for k, v in last_orders.items()},
    }
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- AI calls
RETRYABLE = {429, 500, 502, 503, 504}  # busy / overloaded / temporary errors


async def ask_gemini(contents, config: types.GenerateContentConfig) -> str:
    """Call Gemini. If a model is busy, retry, then try the backup models."""
    last_error: Exception | None = None
    for model in [GEMINI_MODEL] + [m for m in FALLBACK_MODELS if m != GEMINI_MODEL]:
        for attempt in range(2):
            try:
                response = await ai.aio.models.generate_content(
                    model=model, contents=contents, config=config
                )
                if model != GEMINI_MODEL:
                    log.info("Used backup model %s", model)
                return response.text or ""
            except genai_errors.APIError as e:
                last_error = e
                if e.code not in RETRYABLE:
                    break  # e.g. model not found: no point retrying this one
                log.warning("%s busy (%s), attempt %d", model, e.code, attempt + 1)
                await asyncio.sleep(2)
    raise last_error or RuntimeError("No Gemini model available")


IMAGE_PROMPT = """This image was sent to a Malaysian food stall. It is usually a screenshot of a chat
(WhatsApp, Telegram, Instagram...) or a photo of a handwritten or printed order list.

Transcribe every order-related message, one per line, as "Name: message".
- Use the sender name shown in the screenshot. If no name is visible, use "Customer 1", "Customer 2"...
  For a handwritten list, use the name written next to each order, or "Customer 1"... if none.
- Keep the original language and wording (Malay, English, Manglish, Chinese). Do not translate or fix.
- Include message times in brackets if visible, e.g. "Ali [07:05]: 2 nasi lemak".
- Skip the stall owner's own replies, stickers, and messages unrelated to orders.
Output plain text only. If there are no orders, output exactly: NO_ORDERS"""

AUDIO_PROMPT = """This is a voice note sent to a Malaysian food stall.
Transcribe exactly what is said, in the original language (Malay, English, Manglish, Chinese or a mix).
Do not translate. Output only the transcription. If nothing is said, output exactly: NO_SPEECH"""


async def read_media(data: bytes, mime_type: str, prompt: str) -> str:
    part = types.Part.from_bytes(data=data, mime_type=mime_type)
    text = await ask_gemini([part, prompt], types.GenerateContentConfig(temperature=0))
    return text.strip()


def build_prompt(chat_text: str) -> str:
    menu_lines = "\n".join(
        f'- "{i["name"]}" (RM {i["price"]:.2f}) also called: {", ".join(i["aliases"]) or "-"}'
        for i in MENU["items"]
    )
    return f"""You read food-order chat messages for a Malaysian food stall, "{MENU['shop_name']}".
Customers write in Malay, English, Manglish and Chinese, with typos and short forms.
Some lines came from screenshots or voice notes (marked [photo] or [voice]).

MENU (use these exact names in "menu_item"):
{menu_lines}

RULES
- One entry per customer. Apply later changes from the same customer (e.g. "tukar jadi 3", "add 1 more").
- "+1 same as X" / "same as X" means copy X's order AS IT WAS when that message was sent.
  Ignore changes X makes later (X changing their own order does not change the copier's order).
  Also copy X's pickup_time from that moment, unless the copier gives their own time.
- Add-ons such as extra egg or chicken are separate items ("Extra Telur", "Extra Ayam").
- Put requests like "less spicy", "sambal asing", "no cucumber", "tapau" in "notes".
- pickup_time: 24-hour "HH:MM" (e.g. "12.30" or "12点半" -> "12:30", "1pm" -> "13:00"), or null if not given.
- If the customer cancels, status = "cancelled".
- If an item is NOT on the menu, keep it with menu_item = null, status = "unclear", and explain in "issue".
- If you cannot tell what they want (e.g. "same as yesterday"), status = "unclear" and explain in "issue".
- Otherwise status = "confirmed".
- Never invent items or quantities.
- "issue": short note in English for the stall owner.
- "language": the language the customer mostly wrote in: "ms" (Malay or Malay-heavy Manglish),
  "en" (English or English-heavy Manglish) or "zh" (Chinese).
- "ask_customer": only when status is "unclear": one short, polite question to the customer,
  written in their "language", asking exactly what is needed to confirm the order.

CHAT:
{chat_text}"""


ORDER_SCHEMA = {
    "type": "object",
    "properties": {
        "orders": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "customer": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "menu_item": {"type": "string", "nullable": True},
                                "raw_text": {"type": "string"},
                                "qty": {"type": "integer"},
                                "notes": {"type": "string", "nullable": True},
                            },
                            "required": ["raw_text", "qty"],
                        },
                    },
                    "pickup_time": {"type": "string", "nullable": True},
                    "status": {"type": "string", "enum": ["confirmed", "unclear", "cancelled"]},
                    "issue": {"type": "string", "nullable": True},
                    "language": {"type": "string", "enum": ["ms", "en", "zh"]},
                    "ask_customer": {"type": "string", "nullable": True},
                },
                "required": ["customer", "items", "status"],
            },
        }
    },
    "required": ["orders"],
}


async def extract_orders(chat_text: str) -> list[dict]:
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ORDER_SCHEMA,
        temperature=0,
    )
    return json.loads(await ask_gemini(build_prompt(chat_text), config))["orders"]


# ---------------------------------------------------------------- report (plain Python, no AI)
def money(x: float) -> str:
    return f"RM {x:.2f}"


def order_total(order: dict, price_list: dict[str, float]) -> float:
    return sum(price_list.get(i.get("menu_item") or "", 0) * i["qty"] for i in order["items"])


def item_line(i: dict) -> str:
    name = i.get("menu_item") or f'"{i["raw_text"]}" (not on menu)'
    notes = f" ({i['notes']})" if i.get("notes") else ""
    return f"{i['qty']}x {name}{notes}"


CONFIRM_TEMPLATES = {
    "ms": "Hi {name}! Order anda sudah disahkan: {items}. Jumlah {total}.{when} Terima kasih! 🙏",
    "en": "Hi {name}! Your order is confirmed: {items}. Total {total}.{when} Thank you! 🙏",
    "zh": "{name} 你好！您的订单已确认：{items}。总共 {total}。{when}谢谢！🙏",
}
WHEN_TEMPLATES = {"ms": " Ambil pukul {t}.", "en": " Pickup at {t}.", "zh": "{t} 取餐。"}
UNCLEAR_FALLBACK = {
    "ms": "Hi {name}, maaf, boleh sahkan order anda? Terima kasih!",
    "en": "Hi {name}, sorry, could you confirm your order? Thank you!",
    "zh": "{name} 你好，请问可以确认一下您的订单吗？谢谢！",
}


def build_report(orders: list[dict], price_list: dict[str, float] | None = None) -> list[str]:
    price_list = price_list or prices()
    confirmed = [o for o in orders if o["status"] == "confirmed"]
    unclear = [o for o in orders if o["status"] == "unclear"]
    cancelled = [o for o in orders if o["status"] == "cancelled"]
    confirmed.sort(key=lambda o: o.get("pickup_time") or "99:99")

    # 1. Order list
    lines = [f"📋 ORDERS – {MENU['shop_name']}", ""]
    for o in confirmed:
        when = o.get("pickup_time") or "no time"
        lines.append(f"🕒 {when} · {o['customer']} · {money(order_total(o, price_list))}")
        lines += [f"   • {item_line(i)}" for i in o["items"]]
    if unclear:
        lines += ["", "⚠️ NEED TO CHECK"]
        for o in unclear:
            lines.append(f"   • {o['customer']}: {o.get('issue') or 'unclear order'}")
    if cancelled:
        lines += ["", "❌ CANCELLED: " + ", ".join(o["customer"] for o in cancelled)]

    # 2. Kitchen summary (confirmed orders only)
    cook: dict[str, int] = defaultdict(int)
    for o in confirmed:
        for i in o["items"]:
            if i.get("menu_item"):
                cook[i["menu_item"]] += i["qty"]
    lines += ["", "🍳 KITCHEN – TOTAL TO PREPARE"]
    lines += [f"   {qty} × {name}" for name, qty in sorted(cook.items(), key=lambda x: -x[1])]
    total_sales = sum(order_total(o, price_list) for o in confirmed)
    lines += ["", f"💰 Confirmed sales: {money(total_sales)}  ({len(confirmed)} orders)"]

    # 3. Ready-to-send replies, in each customer's language
    replies = ["💬 REPLIES TO SEND (copy & paste)", ""]
    for o in confirmed:
        lang = o.get("language") if o.get("language") in CONFIRM_TEMPLATES else "ms"
        when = WHEN_TEMPLATES[lang].format(t=o["pickup_time"]) if o.get("pickup_time") else ""
        text = CONFIRM_TEMPLATES[lang].format(
            name=o["customer"],
            items=", ".join(item_line(i) for i in o["items"]),
            total=money(order_total(o, price_list)),
            when=when,
        )
        replies.append(f"➡️ {o['customer']}:\n{text}\n")
    for o in unclear:
        lang = o.get("language") if o.get("language") in UNCLEAR_FALLBACK else "ms"
        text = o.get("ask_customer") or UNCLEAR_FALLBACK[lang].format(name=o["customer"])
        replies.append(f"➡️ {o['customer']}:\n{text}\n")
    return ["\n".join(lines), "\n".join(replies)]


def orders_csv(orders: list[dict], price_list: dict[str, float]) -> bytes:
    """One row per item. utf-8-sig so Excel shows Chinese text correctly."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Pickup time", "Customer", "Status", "Item", "Qty", "Unit price (RM)",
                "Line total (RM)", "Notes", "Issue"])
    for o in sorted(orders, key=lambda o: o.get("pickup_time") or "99:99"):
        items = o["items"] or [{"menu_item": None, "raw_text": "", "qty": 0, "notes": None}]
        for i in items:
            unit = price_list.get(i.get("menu_item") or "")
            w.writerow([
                o.get("pickup_time") or "", o["customer"], o["status"],
                i.get("menu_item") or i.get("raw_text") or "", i["qty"],
                f"{unit:.2f}" if unit is not None else "",
                f"{unit * i['qty']:.2f}" if unit is not None and o["status"] == "confirmed" else "",
                i.get("notes") or "", o.get("issue") or "",
            ])
    return out.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------- menu commands (no AI)
def parse_name_price(args: list[str]) -> tuple[str, float] | None:
    """'/add Nasi Goreng 7' -> ('Nasi Goreng', 7.0)"""
    if len(args) < 2:
        return None
    try:
        price = float(args[-1].replace("RM", "").replace("rm", ""))
    except ValueError:
        return None
    name = " ".join(args[:-1]).strip()
    return (name, price) if name and price >= 0 else None


def can_edit_menu(update: Update) -> bool:
    return not ADMIN_USER_IDS or (update.effective_user and update.effective_user.id in ADMIN_USER_IDS)


# ---------------------------------------------------------------- Telegram handlers
def sender_name(update: Update) -> str:
    """Use the original sender's name for forwarded messages."""
    msg = update.effective_message
    origin = getattr(msg, "forward_origin", None)
    if origin is not None:
        user = getattr(origin, "sender_user", None)
        if user:
            return user.full_name
        if getattr(origin, "sender_user_name", None):
            return origin.sender_user_name
        chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
        if chat:
            return chat.title or "Unknown"
    return update.effective_user.full_name if update.effective_user else "Unknown"


def is_private(update: Update) -> bool:
    return update.effective_chat.type == "private"


async def send_long(update: Update, text: str) -> None:
    for start in range(0, len(text), 4000):
        await update.effective_message.reply_text(text[start : start + 4000])


def add_to_buffer(chat_id: int, text: str) -> int:
    buffers[chat_id].append(text)
    save_state()
    return len(buffers[chat_id])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        f"👋 Hi! I'm the order assistant for {MENU['shop_name']}.\n\n"
        "1️⃣ Send me customer orders in any form:\n"
        "   💬 forward or paste messages\n"
        "   📸 a screenshot of a chat or a photo of a handwritten order\n"
        "   🎤 a voice note\n"
        "   📄 a WhatsApp chat export (.txt)\n"
        "2️⃣ Type /summary for the order list, kitchen totals and replies\n"
        "   (replies come in each customer's language: BM, English or 中文)\n\n"
        "/export – today's orders as an Excel (CSV) file\n"
        "/menu – show menu · /add, /price, /remove – edit menu\n"
        "/show – messages saved so far · /clear – start a new day\n"
        "/sample – load demo orders"
    )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = "\n".join(f"• {i['name']} – {money(i['price'])}" for i in MENU["items"])
    await update.effective_message.reply_text(
        f"📖 {MENU['shop_name']}\n\n{text}\n\n"
        "Edit: /add Nasi Goreng 7 · /price Teh Ais 2.80 · /remove Kopi O"
    )


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_edit_menu(update):
        await update.effective_message.reply_text("Only the stall owner can edit the menu.")
        return
    parsed = parse_name_price(context.args)
    if not parsed:
        await update.effective_message.reply_text("Usage: /add Nasi Goreng 7")
        return
    name, price = parsed
    if find_menu_item(name):
        await update.effective_message.reply_text(f"{name} is already on the menu. Use /price to change it.")
        return
    MENU["items"].append({"name": name, "price": price, "aliases": []})
    save_menu()
    await update.effective_message.reply_text(f"✅ Added {name} – {money(price)}")


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_edit_menu(update):
        await update.effective_message.reply_text("Only the stall owner can edit the menu.")
        return
    parsed = parse_name_price(context.args)
    item = find_menu_item(parsed[0]) if parsed else None
    if not item:
        await update.effective_message.reply_text("Usage: /price Teh Ais 2.80 (item must be on /menu)")
        return
    old = item["price"]
    item["price"] = parsed[1]
    save_menu()
    await update.effective_message.reply_text(f"✅ {item['name']}: {money(old)} → {money(parsed[1])}")


async def remove_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_edit_menu(update):
        await update.effective_message.reply_text("Only the stall owner can edit the menu.")
        return
    item = find_menu_item(" ".join(context.args)) if context.args else None
    if not item:
        await update.effective_message.reply_text("Usage: /remove Kopi O (item must be on /menu)")
        return
    MENU["items"].remove(item)
    save_menu()
    await update.effective_message.reply_text(f"🗑️ Removed {item['name']}")


async def sample(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (HERE / "sample_chat.txt").read_text(encoding="utf-8")
    add_to_buffer(update.effective_chat.id, text)
    await update.effective_message.reply_text(
        f"📥 Loaded demo chat ({len(text.splitlines())} messages). Type /summary."
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buffers[update.effective_chat.id].clear()
    last_orders.pop(update.effective_chat.id, None)
    save_state()
    await update.effective_message.reply_text("🧹 Cleared. Ready for new orders.")


async def show(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buf = buffers[update.effective_chat.id]
    if not buf:
        await update.effective_message.reply_text("Nothing saved yet.")
        return
    await send_long(update, f"🗂️ Saved so far ({len(buf)}):\n\n" + "\n".join(buf))


async def collect_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    n = add_to_buffer(update.effective_chat.id, f"{sender_name(update)}: {msg.text}")
    # Only confirm in private chats, so the bot stays quiet in group chats
    if is_private(update):
        await msg.reply_text(f"✅ Saved ({n}). Send more, or /summary")


async def handle_image(update: Update, data: bytes, mime_type: str) -> None:
    msg = update.effective_message
    if is_private(update):
        await msg.reply_text("📸 Reading the picture...")
    try:
        text = await read_media(data, mime_type, IMAGE_PROMPT)
    except Exception as e:
        log.exception("Image reading failed")
        await msg.reply_text(f"⚠️ Could not read the picture: {e}")
        return
    if not text or "NO_ORDERS" in text:
        await msg.reply_text("🤔 I couldn't find any orders in that picture.")
        return
    lines = [ln for ln in text.splitlines() if ln.strip()]
    block = "\n".join(f"[photo] {ln}" for ln in lines)
    if msg.caption:
        block = f"{sender_name(update)}: {msg.caption}\n{block}"
    add_to_buffer(update.effective_chat.id, block)
    preview = "\n".join(lines[:15]) + ("\n..." if len(lines) > 15 else "")
    await msg.reply_text(f"📸 Read {len(lines)} message(s) from the picture:\n\n{preview}\n\nSend more, or /summary")


async def collect_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    photo = update.effective_message.photo[-1]  # largest size
    data = await (await photo.get_file()).download_as_bytearray()
    await handle_image(update, bytes(data), "image/jpeg")


async def collect_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    media = msg.voice or msg.audio
    mime = getattr(media, "mime_type", None) or "audio/ogg"
    data = await (await media.get_file()).download_as_bytearray()
    try:
        text = await read_media(bytes(data), mime, AUDIO_PROMPT)
    except Exception as e:
        log.exception("Voice reading failed")
        await msg.reply_text(f"⚠️ Could not understand the voice note: {e}")
        return
    if not text or "NO_SPEECH" in text:
        await msg.reply_text("🤔 I couldn't hear an order in that voice note.")
        return
    n = add_to_buffer(update.effective_chat.id, f"{sender_name(update)} [voice]: {text}")
    await msg.reply_text(f"🎤 Heard: \"{text}\"\n✅ Saved ({n}). Send more, or /summary")


async def collect_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.effective_message.document
    mime = doc.mime_type or ""
    data = bytes(await (await doc.get_file()).download_as_bytearray())
    if mime.startswith("image/"):  # screenshot sent as a file
        await handle_image(update, data, mime)
        return
    if not (doc.file_name or "").lower().endswith(".txt"):
        await update.effective_message.reply_text(
            "Please send a .txt chat export, a screenshot, or a voice note."
        )
        return
    text = data.decode("utf-8", errors="ignore")
    add_to_buffer(update.effective_chat.id, text)
    await update.effective_message.reply_text(
        f"📥 Got {doc.file_name} ({len(text.splitlines())} lines). Type /summary."
    )


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    buf = buffers[chat_id]
    if not buf:
        await update.effective_message.reply_text(
            "No orders yet. Send messages, a screenshot or a voice note, or try /sample."
        )
        return
    await update.effective_message.reply_text("🤖 Reading orders...")
    started = time.perf_counter()
    try:
        orders = await extract_orders("\n".join(buf))
    except Exception as e:  # show the error so you can fix it quickly during the hackathon
        log.exception("AI step failed")
        await update.effective_message.reply_text(f"⚠️ AI error: {e}")
        return
    seconds = time.perf_counter() - started
    last_orders[chat_id] = orders
    save_state()
    n_messages = sum(len(b.splitlines()) for b in buf)
    for part in build_report(orders):
        await send_long(update, part)
    await update.effective_message.reply_text(
        f"⏱️ Read {n_messages} message line(s) into {len(orders)} order(s) in {seconds:.1f} s.\n"
        "📄 /export for an Excel file"
    )


async def export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    orders = last_orders.get(update.effective_chat.id)
    if not orders:
        await update.effective_message.reply_text("Run /summary first, then /export.")
        return
    data = orders_csv(orders, prices())
    filename = f"orders_{time.strftime('%Y-%m-%d')}.csv"
    await update.effective_message.reply_document(
        document=io.BytesIO(data), filename=filename,
        caption="📄 Today's orders. Opens in Excel or Google Sheets.",
    )


COMMANDS = [
    ("summary", "Order list, kitchen totals and replies"),
    ("export", "Download today's orders as Excel (CSV)"),
    ("show", "See messages saved so far"),
    ("menu", "Show the menu"),
    ("add", "Add a menu item: /add Nasi Goreng 7"),
    ("price", "Change a price: /price Teh Ais 2.80"),
    ("remove", "Remove a menu item: /remove Kopi O"),
    ("clear", "Start a new day"),
    ("sample", "Load demo orders"),
    ("help", "How to use the bot"),
]


async def post_init(app: Application) -> None:
    # Shows the command menu when users type "/" in Telegram
    await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])


def build_app() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("remove", remove_cmd))
    app.add_handler(CommandHandler("sample", sample))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("show", show))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CommandHandler("export", export))
    app.add_handler(MessageHandler(filters.PHOTO, collect_photo))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, collect_voice))
    app.add_handler(MessageHandler(filters.Document.ALL, collect_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, collect_text))
    return app


def main() -> None:
    if not TELEGRAM_BOT_TOKEN or not GEMINI_API_KEY:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN or GEMINI_API_KEY in your .env file.")
    load_state()
    app = build_app()
    log.info("Bot running with model %s. Press Ctrl+C to stop.", GEMINI_MODEL)
    app.run_polling()


if __name__ == "__main__":
    main()
