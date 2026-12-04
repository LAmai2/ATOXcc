# OrderBot – Team MY-43 (404 Sleep Not Found)

A Telegram bot that turns messy food-order chats into a clean order list, kitchen totals and ready-to-send replies.

## Setup (about 15 minutes)

### 1. Get a Telegram bot token
1. In Telegram, search for **@BotFather** (it has a blue tick).
2. Send `/newbot`, then choose a name (e.g. `MakCik Order Bot`) and a username ending in `bot` (e.g. `makcik_order_404_bot`).
3. BotFather sends you a **token**. Keep it secret.

### 2. Get a free Gemini API key
1. Go to https://aistudio.google.com and sign in with Google.
2. Click **Get API key** → **Create API key** and copy it.

### 3. Install and run (Windows)
1. Install Python 3.11+ from https://python.org (tick **"Add Python to PATH"**).
2. Put all these files in one folder, open a terminal in that folder, then run:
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
Open your bot in Telegram, then:
- `/start` – instructions
- `/sample` – loads the demo chat (`sample_chat.txt`)
- `/summary` – AI reads the orders and replies with the order list, kitchen totals and reply messages
- `/clear` – start fresh
- Or forward real messages, paste text, or send a WhatsApp chat export `.txt`

## If something goes wrong
- **Model not found error:** change `GEMINI_MODEL` in `.env` to another model listed at https://ai.google.dev/gemini-api/docs/models
- **Bot doesn't reply:** check that `python bot.py` is still running and the token is correct.

## Optional: use it in a group chat (good for the demo)
1. In BotFather: `/setprivacy` → choose your bot → **Disable** (lets the bot read group messages).
2. Create a group, e.g. "Mak Cik Orders", and add the bot plus your teammates.
3. Teammates send orders as "customers", then type `/summary` in the group.

## Files
- `bot.py` – the bot (AI extracts orders, Python does all the maths)
- `menu.json` – menu and prices; edit freely
- `sample_chat.txt` – fake demo orders in BM, English, Manglish and Chinese

⚠️ Never put `.env` on GitHub. `.gitignore` already excludes it.
