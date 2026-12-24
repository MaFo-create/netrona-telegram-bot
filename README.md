# Netrona Telegram alert bot

Polls Netrona's public Robinhood Chain API and posts Telegram alerts when new markets, protocol families, pools, or executable routes appear. The first run writes `state.json` silently so existing items are not spammed.

## Setup

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather), copy the bot token, and get your chat ID (message the bot, then open `https://api.telegram.org/bot<token>/getUpdates`).
2. In the GitHub repo, open **Settings → Secrets and variables → Actions** and add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
3. Open **Settings → Actions → General → Workflow permissions**, enable **Read and write permissions**, then run **Poll Netrona** once from the Actions tab (or wait for the 15-minute cron).

Local run:

```bash
pip install requests
set TELEGRAM_BOT_TOKEN=your-token
set TELEGRAM_CHAT_ID=your-chat-id
python netrona_bot.py
```
