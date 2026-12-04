"""
OrderBot - Telegram bot that turns messy food-order chats into a clean order list.

How it works:
  1. Forward / paste order messages to the bot (or send a WhatsApp chat export .txt)
  2. Type /summary
  3. AI (Gemini) reads the messages and pulls out each order
  4. Python matches items to menu.json, calculates totals, and writes reply messages

AI does the understanding; normal code does the maths (so prices are always correct).
"""

import asyncio
import json
import logging
import os
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from telegram import Update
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

HERE = Path(__file__).parent
MENU = json.loads((HERE / "menu.json").read_text(encoding="utf-8"))
PRICES = {item["name"]: item["price"] for item in MENU["items"]}

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("orderbot")

ai = genai.Client(api_key=GEMINI_API_KEY)

# Messages collected per Telegram chat (kept in memory; restart = cleared)
buffers: dict[int, list[str]] = defaultdict(list)


# ---------------------------------------------------------------- AI step
def build_prompt(chat_text: str) -> str:
    menu_lines = "\n".join(
        f'- "{i["name"]}" (RM {i["price"]:.2f}) also called: {", ".join(i["aliases"])}'
        for i in MENU["items"]
    )
    return f"""You read food-order chat messages for a Malaysian food stall, "{MENU['shop_name']}".
Customers write in Malay, English, Manglish and Chinese, with typos and short forms.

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
                },
                "required": ["customer", "items", "status"],
            },
        }
    },
    "required": ["orders"],
}


RETRYABLE = {429, 500, 502, 503, 504}  # busy / overloaded / temporary errors


async def extract_orders(chat_text: str) -> list[dict]:
    """Ask Gemini to read the chat. If a model is busy, retry, then try the backup models."""
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ORDER_SCHEMA,
        temperature=0,
    )
    last_error: Exception | None = None
    for model in [GEMINI_MODEL] + [m for m in FALLBACK_MODELS if m != GEMINI_MODEL]:
        for attempt in range(2):
            try:
                response = await ai.aio.models.generate_content(
                    model=model, contents=build_prompt(chat_text), config=config
                )
                if model != GEMINI_MODEL:
                    log.info("Used backup model %s", model)
                return json.loads(response.text)["orders"]
            except genai_errors.APIError as e:
                last_error = e
                if e.code not in RETRYABLE:
                    break  # e.g. model not found: no point retrying this one
                log.warning("%s busy (%s), attempt %d", model, e.code, attempt + 1)
                await asyncio.sleep(2)
    raise last_error or RuntimeError("No Gemini model available")


# ---------------------------------------------------------------- report (plain Python, no AI)
def money(x: float) -> str:
    return f"RM {x:.2f}"


def order_total(order: dict) -> float:
    return sum(PRICES.get(i.get("menu_item") or "", 0) * i["qty"] for i in order["items"])


def item_line(i: dict) -> str:
    name = i.get("menu_item") or f'"{i["raw_text"]}" (not on menu)'
    notes = f" ({i['notes']})" if i.get("notes") else ""
    return f"{i['qty']}x {name}{notes}"


def build_report(orders: list[dict]) -> list[str]:
    confirmed = [o for o in orders if o["status"] == "confirmed"]
    unclear = [o for o in orders if o["status"] == "unclear"]
    cancelled = [o for o in orders if o["status"] == "cancelled"]
    confirmed.sort(key=lambda o: o.get("pickup_time") or "99:99")

    # 1. Order list
    lines = [f"📋 ORDERS – {MENU['shop_name']}", ""]
    for o in confirmed:
        when = o.get("pickup_time") or "no time"
        lines.append(f"🕒 {when} · {o['customer']} · {money(order_total(o))}")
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
    total_sales = sum(order_total(o) for o in confirmed)
    lines += ["", f"💰 Confirmed sales: {money(total_sales)}  ({len(confirmed)} orders)"]

    # 3. Ready-to-send replies
    replies = ["💬 REPLIES TO SEND (copy & paste)", ""]
    for o in confirmed:
        items = ", ".join(item_line(i) for i in o["items"])
        when = f" Ambil pukul {o['pickup_time']}." if o.get("pickup_time") else ""
        replies.append(
            f"➡️ {o['customer']}:\nHi {o['customer']}! Order confirmed: {items}. "
            f"Total {money(order_total(o))}.{when} Terima kasih! 🙏\n"
        )
    for o in unclear:
        replies.append(
            f"➡️ {o['customer']}:\nHi {o['customer']}, sorry, boleh confirm order? "
            f"({o.get('issue') or 'kurang jelas'}) Terima kasih!\n"
        )
    return ["\n".join(lines), "\n".join(replies)]


# ---------------------------------------------------------------- Telegram handlers
def sender_name(update: Update) -> str:
    """Use the original sender's name for forwarded messages."""
    msg = update.effective_message
    origin = getattr(msg, "forward_origin", None)
    if origin is not None:
        user = getattr(origin, "sender_user", None)
        if user:
            return user.full_name
        for attr in ("sender_user_name",):
            if getattr(origin, attr, None):
                return getattr(origin, attr)
        chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
        if chat:
            return chat.title or "Unknown"
    return update.effective_user.full_name if update.effective_user else "Unknown"


async def send_long(update: Update, text: str) -> None:
    for start in range(0, len(text), 4000):
        await update.effective_message.reply_text(text[start : start + 4000])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        f"👋 Hi! I'm the order assistant for {MENU['shop_name']}.\n\n"
        "1️⃣ Forward or paste customer order messages to me\n"
        "   (or send a WhatsApp chat export .txt)\n"
        "2️⃣ Type /summary to get the order list, kitchen totals and replies\n\n"
        "/sample – load demo orders\n/menu – show menu\n/clear – start a new day"
    )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = "\n".join(f"• {i['name']} – {money(i['price'])}" for i in MENU["items"])
    await update.effective_message.reply_text(f"📖 {MENU['shop_name']}\n\n{text}")


async def sample(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (HERE / "sample_chat.txt").read_text(encoding="utf-8")
    buffers[update.effective_chat.id].append(text)
    await update.effective_message.reply_text(
        f"📥 Loaded demo chat ({len(text.splitlines())} messages). Type /summary."
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buffers[update.effective_chat.id].clear()
    await update.effective_message.reply_text("🧹 Cleared. Ready for new orders.")


async def collect_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    buf = buffers[update.effective_chat.id]
    buf.append(f"{sender_name(update)}: {msg.text}")
    # Only confirm in private chats, so the bot stays quiet in group chats
    if update.effective_chat.type == "private":
        await msg.reply_text(f"✅ Saved ({len(buf)}). Send more, or /summary")


async def collect_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.effective_message.document
    if not doc.file_name.lower().endswith(".txt"):
        await update.effective_message.reply_text("Please send a .txt chat export.")
        return
    data = await (await doc.get_file()).download_as_bytearray()
    text = data.decode("utf-8", errors="ignore")
    buffers[update.effective_chat.id].append(text)
    await update.effective_message.reply_text(
        f"📥 Got {doc.file_name} ({len(text.splitlines())} lines). Type /summary."
    )


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buf = buffers[update.effective_chat.id]
    if not buf:
        await update.effective_message.reply_text("No orders yet. Forward some, or try /sample.")
        return
    await update.effective_message.reply_text("🤖 Reading orders...")
    try:
        orders = await extract_orders("\n".join(buf))
    except Exception as e:  # show the error so you can fix it quickly during the hackathon
        log.exception("AI step failed")
        await update.effective_message.reply_text(f"⚠️ AI error: {e}")
        return
    for part in build_report(orders):
        await send_long(update, part)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN or not GEMINI_API_KEY:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN or GEMINI_API_KEY in your .env file.")
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("sample", sample))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(MessageHandler(filters.Document.ALL, collect_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, collect_text))
    log.info("Bot running with model %s. Press Ctrl+C to stop.", GEMINI_MODEL)
    app.run_polling()


if __name__ == "__main__":
    main()
