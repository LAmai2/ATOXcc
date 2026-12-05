# OrderBot – Team MY-43 (404 Sleep Not Found)

A Telegram bot for small Malaysian food sellers. It turns messy chat orders (text, screenshots, voice notes) into a clean order list, kitchen totals, bills and ready-to-send replies in each customer's language.

**AI reads, code calculates:** Gemini understands mixed BM / English / Manglish / Chinese messages, pictures and voice notes. Plain Python does all the prices and totals, so the maths is always correct.

## Features

| Send the bot... | It does... |
|---|---|
| Forwarded or pasted messages | Saves them for the day's summary |
| 📸 A screenshot of a chat, or a photo of a handwritten order | Reads every order message in the picture |
| 🎤 A voice note ("Mak cik, nak dua nasi lemak...") | Writes down what was said and saves it |
| 📄 A WhatsApp chat export (.txt) | Loads the whole chat |
| `/summary` | Order list by pickup time, kitchen totals, sales, unclear-order flags, and a reply for each customer in BM, English or Chinese |
| `/export` | Excel-ready CSV of the orders |
| `/add Nasi Goreng 7` · `/price Teh Ais 2.80` · `/remove Kopi O` | Edits the menu from Telegram, no code needed |
| `/show` · `/clear` · `/sample` · `/menu` | See saved messages · start a new day · load demo orders · show the menu |

Saved messages and the last summary are kept in `data/state.json`, so restarting the bot doesn't lose orders.
If one Gemini model is busy, the bot retries and switches to backup models automatically.

## Setup (about 15 minutes)

### 1. Get a Telegram bot token
1. In Telegram, search for **@BotFather** (it has a blue tick).
2. Send `/newbot`, then choose a name and a username ending in `bot`.
3. BotFather sends you a **token**. Keep it secret.

### 2. Get a free Gemini API key
Go to https://aistudio.google.com → **Get API key** → **Create API key**.

### 3. Install and run (Windows)
1. Install Python 3.11+ from https://python.org (tick **"Add Python to PATH"**).
2. Open a terminal in this folder and run:
   ```
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to a new file named `.env` and paste your token and key into it.
4. Start the bot:
   ```
   python bot.py
   ```
   Keep this window open. The bot only works while it's running.

### 4. Test it
In Telegram, open your bot and try:
- `/sample` then `/summary`
- Send `demo/sample_chat_screenshot.png` as a photo, then `/summary`
- Record a voice note: "Mak cik, nak dua nasi lemak tambah telur, ambil pukul dua belas"
- `/export`

## If something goes wrong
- **Model not found error:** change `GEMINI_MODEL` in `.env` to a model listed in Google AI Studio.
- **Bot doesn't reply:** check that `python bot.py` is still running and the token is correct.
- **Photo or voice error:** check that your Gemini model supports images and audio (Flash models do).

## Use it in a group chat (good for the demo)
1. In BotFather: `/setprivacy` → choose your bot → **Disable** (lets the bot read group messages).
2. Create a group, add the bot and your teammates.
3. Teammates send orders as "customers" (text, photos, voice notes), then type `/summary` in the group.

## Files
- `bot.py` – the bot
- `menu.json` – menu and prices (also editable with /add, /price, /remove)
- `sample_chat.txt` – fake demo orders in BM, English, Manglish and Chinese
- `demo/sample_chat_screenshot.png` – fake chat screenshot to test photo reading
- `data/state.json` – saved orders (created automatically, not uploaded to GitHub)

⚠️ Never put `.env` on GitHub. `.gitignore` already excludes it and `data/`.

## Credits
Built at the ATOX × TAMAPUSC Malaysia AI Hackathon 2026 with Google Gemini API, python-telegram-bot and Claude Code. A starter template was prepared on 4 Dec 2026; everything else was built during the event.
