import os
import traceback
from flask import Flask, request

import tech_news_bot

app = Flask(__name__)


@app.get("/")
def home():
    return "Tech News Telegram AI Bot is running.", 200


@app.get("/health")
def health():
    return "OK", 200


@app.get("/run-news")
def run_news():
    cron_secret = os.getenv("CRON_SECRET", "").strip()

    if cron_secret:
        incoming_secret = request.args.get("key", "").strip()
        if incoming_secret != cron_secret:
            return "Forbidden", 403

    try:
        tech_news_bot.main()
        return "Job executed.", 200
    except Exception as e:
        traceback.print_exc()
        return f"Job failed: {e}", 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "80"))
    app.run(host="0.0.0.0", port=port)
