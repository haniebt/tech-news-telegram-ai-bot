import os
import re
import json
import time
import hashlib
import sqlite3
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, urlunparse

import feedparser
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv(override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
MAX_ARTICLES = int(os.getenv("MAX_ARTICLES", "7"))
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "72"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "1"))
DB_PATH = os.getenv("DB_PATH", "seen_articles.sqlite3")

DEFAULT_FEEDS = [
    "https://techcrunch.com/feed/",
    "https://www.theverge.com/rss/index.xml",
    "https://www.wired.com/feed/rss",
    "https://www.wired.com/feed/tag/ai/latest/rss",
    "https://arstechnica.com/feed/",
    "https://news.mit.edu/rss/topic/artificial-intelligence2",
    "https://venturebeat.com/category/ai/feed/",
    "https://www.producthunt.com/feed",
    "https://hnrss.org/frontpage",
]

feeds_env = os.getenv("RSS_FEEDS", "").strip()
RSS_FEEDS = [x.strip() for x in feeds_env.split(",") if x.strip()] or DEFAULT_FEEDS

KEYWORDS = {
    "ai": 3,
    "artificial intelligence": 3,
    "openai": 4,
    "anthropic": 4,
    "google deepmind": 4,
    "gemini": 3,
    "chatgpt": 4,
    "llm": 3,
    "agent": 3,
    "agents": 3,
    "model": 2,
    "product": 3,
    "startup": 2,
    "saas": 2,
    "developer": 2,
    "cloud": 2,
    "security": 2,
    "privacy": 2,
    "chip": 2,
    "nvidia": 3,
    "apple": 2,
    "microsoft": 2,
    "meta": 2,
    "regulation": 2,
    "funding": 1,
    "launch": 2,
    "release": 2,
    "feature": 2,
}


def require_env() -> None:
    missing = []
    if not OPENAI_API_KEY:
        missing.append("OPENAI_API_KEY")
    if not TELEGRAM_BOT_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not TELEGRAM_CHAT_ID:
        missing.append("TELEGRAM_CHAT_ID")
    if missing:
        raise SystemExit(f"Missing required env vars: {', '.join(missing)}")


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    cleaned = parsed._replace(query="", fragment="")
    return urlunparse(cleaned).rstrip("/")


def hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def init_db() -> sqlite3.Connection:
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_articles (
            article_hash TEXT PRIMARY KEY,
            url TEXT,
            title TEXT,
            sent_at TEXT
        )
        """
    )
    conn.commit()
    return conn


def is_seen(conn: sqlite3.Connection, article_hash: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sent_articles WHERE article_hash = ? LIMIT 1", (article_hash,)
    ).fetchone()
    return row is not None


def mark_seen(conn: sqlite3.Connection, items: list[dict]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO sent_articles(article_hash, url, title, sent_at) VALUES (?, ?, ?, ?)",
        [(item["hash"], item["url"], item["title"], now) for item in items],
    )
    conn.commit()


def parse_published(entry) -> datetime:
    if getattr(entry, "published_parsed", None):
        return datetime.fromtimestamp(time.mktime(entry.published_parsed), tz=timezone.utc)
    if getattr(entry, "updated_parsed", None):
        return datetime.fromtimestamp(time.mktime(entry.updated_parsed), tz=timezone.utc)
    return datetime.now(timezone.utc)


def strip_html(value: str) -> str:
    if not value:
        return ""
    soup = BeautifulSoup(value, "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def score_item(title: str, summary: str) -> int:
    text = f"{title} {summary}".lower()
    score = 0
    for keyword, weight in KEYWORDS.items():
        if keyword in text:
            score += weight
    return score


def fetch_feed(feed_url: str):
    logging.info("Reading feed: %s", feed_url)
    try:
        response = requests.get(
            feed_url,
            timeout=25,
            headers={"User-Agent": "Mozilla/5.0 TechNewsTelegramAIBot/1.0"},
        )
        response.raise_for_status()
        return feedparser.parse(response.text)
    except Exception as e:
        logging.warning("Feed failed: %s | %s", feed_url, e)
        return feedparser.parse("")


def fetch_feed_items(conn: sqlite3.Connection) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    items = []

    for feed_url in RSS_FEEDS:
        parsed = fetch_feed(feed_url)
        source = parsed.feed.get("title", urlparse(feed_url).netloc)

        for entry in parsed.entries[:20]:
            title = strip_html(entry.get("title", ""))
            url = normalize_url(entry.get("link", ""))
            summary = strip_html(entry.get("summary", entry.get("description", "")))
            published = parse_published(entry)
            if not title or not url or published < cutoff:
                continue

            article_hash = hash_key(url or title)
            if is_seen(conn, article_hash):
                continue

            score = score_item(title, summary)
            if score < MIN_SCORE:
                continue

            items.append(
                {
                    "hash": article_hash,
                    "source": source,
                    "title": title,
                    "url": url,
                    "summary": summary[:700],
                    "published": published.isoformat(),
                    "score": score,
                }
            )

    items.sort(key=lambda x: (x["score"], x["published"]), reverse=True)
    return items[:MAX_ARTICLES]


def extract_article_text(url: str, max_chars: int = 2500) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; PersonalTechNewsBot/1.0)"
    }
    try:
        response = requests.get(url, timeout=18, headers=headers)
        if response.status_code >= 400:
            return ""
        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav"]):
            tag.decompose()
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        text = "\n".join([p for p in paragraphs if len(p) > 50])
        return re.sub(r"\s+", " ", text).strip()[:max_chars]
    except Exception as e:
        logging.warning("Could not extract article text from %s: %s", url, e)
        return ""


def enrich_items(items: list[dict]) -> list[dict]:
    enriched = []
    for item in items:
        body = extract_article_text(item["url"])
        item["body_excerpt"] = body or item["summary"]
        enriched.append(item)
    return enriched


def generate_telegram_post(items: list[dict]) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    payload = json.dumps(items, ensure_ascii=False, indent=2)

    client = OpenAI(api_key=OPENAI_API_KEY)
    prompt = f"""
تو یک دبیر خبر تکنولوژی و پروداکت هستی. از خبرهای زیر یک پست تلگرام فارسی بساز.

قواعد سخت:
- کپی یا ترجمه کامل مقاله ممنوع؛ فقط خلاصه تحلیلی بنویس.
- فارسی روان، حرفه‌ای، کوتاه و تلگرامی.
- روی پیامد محصولی، مارکت، AI و کسب‌وکار تمرکز کن؛ نه ترجمه خشک خبر.
- اغراق، ایموجی زیاد، تیتر زرد و کلی‌گویی ممنوع.
- برای هر خبر لینک منبع را نگه دار.
- نهایتاً ۳۵۰۰ کاراکتر.

ساختار خروجی:
عنوان: «خبرنامه امروز تکنولوژی و AI | {today}»
یک خلاصه ۲ خطی از تصویر کلی بازار.
سپس برای هر خبر:
1) تیتر فارسی کوتاه
- اصل خبر: ...
- چرا مهم است: ...
- منبع: URL
آخر پست: ۳ تا ۵ هشتگ فارسی/انگلیسی مرتبط.

داده خبرها:
{payload}
""".strip()

    response = client.responses.create(
        model=OPENAI_MODEL,
        input=prompt,
        store=False,
        max_output_tokens=1800,
    )
    return response.output_text.strip()


def split_telegram_message(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    current = ""
    for paragraph in text.split("\n"):
        if len(current) + len(paragraph) + 1 > limit:
            chunks.append(current.strip())
            current = paragraph
        else:
            current += "\n" + paragraph
    if current.strip():
        chunks.append(current.strip())
    return chunks


def send_telegram_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = split_telegram_message(text)
    for i, chunk in enumerate(chunks, start=1):
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "disable_web_page_preview": False,
        }
        last_error = None
        for attempt in range(1, 6):
            try:
                response = requests.post(url, json=payload, timeout=60)
                if response.status_code < 400:
                    logging.info("Sent Telegram chunk %s/%s", i, len(chunks))
                    break
                last_error = f"Telegram error {response.status_code}: {response.text}"
                logging.warning("%s", last_error)
            except requests.RequestException as e:
                last_error = str(e)
                logging.warning("Telegram request failed: %s", last_error)
            time.sleep(attempt * 5)
        else:
            raise RuntimeError(f"Telegram failed after retries: {last_error}")


def main() -> None:
    require_env()
    conn = init_db()
    items = fetch_feed_items(conn)
    if not items:
        logging.info("No new relevant articles found. Nothing sent.")
        return

    items = enrich_items(items)
    post = generate_telegram_post(items)
    send_telegram_message(post)
    mark_seen(conn, items)
    logging.info("Done. Sent %s articles.", len(items))


if __name__ == "__main__":
    main()
