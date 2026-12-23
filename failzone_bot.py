# -*- coding: utf-8 -*-
"""FailZoneBot: Reddit video posts -> Russian caption -> Telegram channel.

2026-12 rewrite: Reddit's OAuth app used by the old version is rejected with
HTTP 401 and the unauthenticated Reddit listing endpoints are blocked (403).
Posts now come from SocialTap's public Reddit API, which also supplies a
video post's media metadata.  Telegram still goes through a local proxy
(Clash Verge mixed port by default).

The polling loop never marks a post as processed unless it was really sent
(or a video with the same bytes was already sent).  Failed sends stay in a
persistent pending queue and are retried with backoff.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse

import aiofiles
import requests
import yt_dlp
from deep_translator import GoogleTranslator, MyMemoryTranslator
from telegram import Bot
from telegram.error import TelegramError
from telegram.request import HTTPXRequest

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        RotatingFileHandler(
            "bot.log", maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
    ],
)
# httpx logs full request URLs, which contain the Telegram bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

try:
    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)
except FileNotFoundError:
    print("Ошибка: файл config.json не найден!")
    logging.error("Файл config.json не найден")
    raise SystemExit(1)
except json.JSONDecodeError as e:
    print(f"Ошибка: неверный формат config.json - {e}")
    logging.error("Неверный формат config.json: %s", e)
    raise SystemExit(1)

TELEGRAM_TOKEN = config["telegram"]["token"]
TELEGRAM_CHAT_ID = config["telegram"]["chat_id"]
PROCESSED_FILE = config.get("processed_file", "processed_videos.txt")
SUBREDDITS = config["subreddits"]
PENDING_FILE = config.get("pending_file", "pending_posts.json")

proxy_url = config["telegram"].get("proxy")
# Same local proxy for yt-dlp and for translation, unless overridden.
YTDLP_PROXY = config.get("ytdlp", {}).get("proxy", proxy_url)

# ---- tunables (all optional in config.json) -------------------------------
POLL_INTERVAL_SECONDS = int(config.get("poll_interval_seconds", 900))
# Keyless SocialTap allows 25 counted requests/day per address.  A cached
# answer (up to max_age old) does not count, so poll often but request a fresh
# list at most once an hour -> max 24 counted requests/day.
SOCIALTAP_MAX_AGE_SECONDS = int(config.get("socialtap_max_age_seconds", 3600))
MAX_POST_AGE_MINUTES = int(config.get("max_post_age_minutes", 180))
MAX_STARTUP_POSTS = int(config.get("max_startup_posts", 3))
SEND_RETRY_ATTEMPTS = int(config.get("send_retry_attempts", 2))
PENDING_MAX_ATTEMPTS = int(config.get("pending_max_attempts", 10))
SOCIALTAP_API_KEY = (
    config.get("socialtap", {}).get("api_key") or os.environ.get("SOCIALTAP_API_KEY")
)
SOCIALTAP_URL = "https://socialtap.dev/v1/reddit/subreddit_posts"

# ---- translation preferences (optional config) ----------------------------
# Free AI translation: Pollinations text API (no key needed, ~45 s between
# anonymous requests, 100 requests/day).  If a DeepSeek API key is supplied
# (translation.deepseek_api_key in config.json or DEEPSEEK_API_KEY env), that
# is tried first.  Google Translate and MyMemory stay as fallbacks.
_TRANSLATION_CFG = config.get("translation") or {}
AI_TRANSLATION_ENABLED = bool(_TRANSLATION_CFG.get("ai_enabled", True))
POLLINATIONS_URL = _TRANSLATION_CFG.get(
    "pollinations_url", "https://text.pollinations.ai/openai"
)
POLLINATIONS_MODEL = _TRANSLATION_CFG.get("pollinations_model", "openai")
POLLINATIONS_API_KEY = (
    _TRANSLATION_CFG.get("pollinations_api_key")
    or os.environ.get("POLLINATIONS_API_KEY")
    or ""
).strip()
DEEPSEEK_API_KEY = (
    _TRANSLATION_CFG.get("deepseek_api_key")
    or os.environ.get("DEEPSEEK_API_KEY")
    or ""
).strip()
DEEPSEEK_BASE_URL = (
    _TRANSLATION_CFG.get("deepseek_base_url")
    or os.environ.get("DEEPSEEK_BASE_URL")
    or "https://api.deepseek.com"
).rstrip("/")
DEEPSEEK_MODEL = (
    _TRANSLATION_CFG.get("deepseek_model")
    or os.environ.get("DEEPSEEK_MODEL")
    or "deepseek-chat"
)
TRANSLATION_BACKEND_TIMEOUT = float(config.get("translation_backend_timeout_seconds", 35))
TRANSLATION_RATE_LIMIT_WAIT = float(
    _TRANSLATION_CFG.get("rate_limit_wait_seconds", 75)
)

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}

logging.info("Запуск бота...")
logging.info("Прокси Telegram: %s", proxy_url or "НЕ ИСПОЛЬЗУЕТСЯ")
logging.info("Прокси yt-dlp/перевода: %s", YTDLP_PROXY or "НЕ ИСПОЛЬЗУЕТСЯ")
logging.info(
    "Источник постов: SocialTap Reddit API (%s)",
    "с API-ключом" if SOCIALTAP_API_KEY else "бесплатный keyless-режим",
)
logging.info(
    "Перевод: AI=%s, Pollinations=%s, DeepSeek=%s",
    "вкл" if AI_TRANSLATION_ENABLED else "выкл",
    POLLINATIONS_MODEL if AI_TRANSLATION_ENABLED else "-",
    "с ключом" if DEEPSEEK_API_KEY else "без ключа",
)

request = HTTPXRequest(
    proxy=proxy_url,
    connect_timeout=20,
    read_timeout=120,
    write_timeout=600,
    media_write_timeout=600,
)
bot = Bot(token=TELEGRAM_TOKEN, request=request)

# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
processed_hashes = set()
processed_urls_by_sub = {}
pending_posts = {}
translation_cache = {}
worker_wakeup = None  # asyncio.Event, created in main()


def load_processed_urls():
    processed = {}
    if os.path.exists(PROCESSED_FILE):
        with open(PROCESSED_FILE, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.strip().split("|||")
                if len(parts) == 3:
                    sub, url, video_hash = parts
                    processed.setdefault(sub, {})[url] = video_hash
                    processed_hashes.add(video_hash)
    return processed


def save_processed_url(subreddit, url, video_hash):
    with open(PROCESSED_FILE, "a", encoding="utf-8") as f:
        f.write(f"{subreddit}|||{url}|||{video_hash}\n")


def load_global_processed():
    global processed_hashes
    if os.path.exists("global_processed.json"):
        try:
            with open("global_processed.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            processed_hashes.update(data.get("hashes", []))
        except Exception as e:
            logging.error("Не удалось прочитать global_processed.json: %s", e)


def save_global_processed():
    tmp = "global_processed.json.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"hashes": list(processed_hashes)}, f)
    os.replace(tmp, "global_processed.json")


def mark_processed(subreddit, url, video_hash):
    processed_hashes.add(video_hash)
    processed_urls_by_sub.setdefault(subreddit, {})[url] = video_hash
    save_processed_url(subreddit, url, video_hash)
    save_global_processed()


def load_pending():
    global pending_posts
    if os.path.exists(PENDING_FILE):
        try:
            with open(PENDING_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                pending_posts = data
        except Exception as e:
            logging.error("Не удалось прочитать %s: %s", PENDING_FILE, e)
            pending_posts = {}


def save_pending():
    tmp = PENDING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pending_posts, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PENDING_FILE)


processed_urls_by_sub = load_processed_urls()
load_global_processed()


# --------------------------------------------------------------------------
# yt-dlp logging bridge
# --------------------------------------------------------------------------
class YtdlpToLoggingHandler:
    def debug(self, msg):
        if msg.startswith("[debug] "):
            logging.debug("[yt-dlp] %s", msg)
        else:
            logging.info("[yt-dlp] %s", msg)

    def info(self, msg):
        logging.info("[yt-dlp] %s", msg)

    def warning(self, msg):
        logging.warning("[yt-dlp] %s", msg)

    def error(self, msg):
        if "Deprecated Feature" in msg:
            return
        logging.error("[yt-dlp] %s", msg)


async def compute_file_hash(file_path):
    hash_md5 = hashlib.md5()
    async with aiofiles.open(file_path, "rb") as f:
        while chunk := await f.read(8192):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


# --------------------------------------------------------------------------
# Translation
# --------------------------------------------------------------------------
def expand_wcgw(text):
    m = re.search(r"\bWCP?GW\b", text, flags=re.IGNORECASE)
    if not m:
        return text
    full = (
        "What could possibly go wrong"
        if "P" in m.group(0).upper()
        else "What could go wrong"
    )
    rest = re.sub(r"\bWCP?GW\b[\s:,.\-–—]*", "", text, flags=re.IGNORECASE).strip()
    if not re.search(r"\w", rest):
        return full
    return f"{full}: {rest}"


def _gtx_translate(text, proxy=None):
    r = requests.get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "en", "tl": "ru", "dt": "t", "q": text},
        proxies={"http": proxy, "https": proxy} if proxy else None,
        timeout=15,
    )
    r.raise_for_status()
    return "".join(part[0] for part in r.json()[0] if part and part[0])


class TranslationRateLimited(Exception):
    def __init__(self, provider, retry_after=60):
        super().__init__(f"{provider}: rate limited, retry after {retry_after}s")
        self.retry_after = float(retry_after)


TRANSLATION_SYSTEM_PROMPT = (
    "Ты — профессиональный переводчик заголовков Reddit для русскоязычного "
    "Telegram-канала с забавными видео (r/whatcouldgowrong). Переводи на "
    "естественный, живой русский язык, точно передавая смысл, тон и юмор, а не "
    "отдельные слова. Учитывай сленг и контекст: grounded = ребёнок наказан "
    "родителями и лишён привилегий; crashout = эмоциональный срыв/истерика; "
    "pec surgery = операция на грудных мышцах. WCGW/WCPGW уже раскрыты в "
    "'What could go wrong' / 'What could possibly go wrong'. Имена, бренды, числа "
    "и факты не искажай. Верни ТОЛЬКО перевод одной строкой, без кавычек, "
    "пояснений и разметки."
)

# A few style examples noticeably improve the small free model on Reddit slang.
TRANSLATION_EXAMPLES = [
    (
        "What could go wrong: parking in a stranger’s driveway to watch football?",
        "Что могло пойти не так: парковка на чужой подъездной дорожке ради футбола?",
    ),
    ("Valid crashout?", "Это что, оправданный срыв?"),
    ("He is about to get grounded for so much time.", "Его ждёт очень долгое наказание."),
    ("Pec surgery gone wrong", "Неудачная операция на грудных мышцах"),
    (
        "WCGW securing a mattress on top of car using caution tape ⚠️",
        "Что могло пойти не так: крепление матраса на крыше машины "
        "предупреждающей лентой ⚠️",
    ),
]


def _translation_messages(text):
    messages = [{"role": "system", "content": TRANSLATION_SYSTEM_PROMPT}]
    for source, target in TRANSLATION_EXAMPLES:
        messages.append({"role": "user", "content": source})
        messages.append({"role": "assistant", "content": target})
    messages.append({"role": "user", "content": text})
    return messages


def _retry_after_seconds(response, default=60):
    try:
        value = response.headers.get("Retry-After") or response.headers.get("retry-after")
        if value:
            return max(5.0, min(float(value), 2 * 3600.0))
    except Exception:
        pass
    return float(default)


def _extract_llm_content(data):
    """Pull the assistant text out of an OpenAI-compatible chat response."""
    choices = data.get("choices") or []
    if not choices:
        raise ValueError("LLM response has no choices")
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(
            (part.get("text") or "") if isinstance(part, dict) else str(part)
            for part in content
        )
    return content or ""


def _pollinations_translate(text):
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "FailZoneBot/2.0 (personal non-commercial Reddit->Telegram bot)",
    }
    if POLLINATIONS_API_KEY:
        headers["Authorization"] = f"Bearer {POLLINATIONS_API_KEY}"
    payload = {
        "model": POLLINATIONS_MODEL,
        "messages": _translation_messages(text),
        "temperature": 0.2,
        "max_tokens": 350,
    }
    r = requests.post(
        POLLINATIONS_URL, headers=headers, json=payload, timeout=(10, 40)
    )
    if r.status_code in (402, 429, 503):
        raise TranslationRateLimited("Pollinations", _retry_after_seconds(r, 60))
    if r.status_code >= 400:
        raise requests.HTTPError(
            f"Pollinations HTTP {r.status_code}: {r.text[:200]}", response=r
        )
    return _extract_llm_content(r.json())


def _deepseek_translate(text):
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DeepSeek API key is not configured")
    r = requests.post(
        f"{DEEPSEEK_BASE_URL}/chat/completions",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "FailZoneBot/2.0",
        },
        json={
            "model": DEEPSEEK_MODEL,
            "messages": _translation_messages(text),
            "temperature": 0.2,
            "max_tokens": 350,
            "stream": False,
        },
        timeout=(10, 45),
    )
    if r.status_code in (402, 429, 503):
        raise TranslationRateLimited("DeepSeek", _retry_after_seconds(r, 60))
    if r.status_code >= 400:
        raise requests.HTTPError(
            f"DeepSeek HTTP {r.status_code}: {r.text[:200]}", response=r
        )
    return _extract_llm_content(r.json())


def _clean_translation(text):
    s = str(text or "").strip()
    s = re.sub(r"^```[A-Za-z]*\s*", "", s).replace("```", "")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.strip("\"'`“”«»„‟ ")
    s = re.sub(r"^(?:Перевод|Translation)\s*[:\-—]\s*", "", s, flags=re.IGNORECASE)
    s = s.strip("*_`\"'“”«»„‟ ")
    return re.sub(r"\s+", " ", s).strip()


def _is_valid_translation(source, translated):
    if not translated or len(translated) < 2:
        return False
    if len(translated) > max(200, len(source) * 4 + 120):
        return False
    if not re.search(r"[А-Яа-яЁё]", translated):
        return False
    low = translated.lower()
    if re.match(r"^(sorry|i can'?t|i cannot|i am an ai|as an ai|я не могу|извините)", low):
        return False
    if translated.strip().lower() == source.strip().lower():
        return False
    return True


def _build_translation_backends():
    backends = []
    if DEEPSEEK_API_KEY:
        backends.append(("DeepSeek API", _deepseek_translate))
    if AI_TRANSLATION_ENABLED:
        backends.append((f"Pollinations AI ({POLLINATIONS_MODEL})", _pollinations_translate))
    routes = [None] + ([YTDLP_PROXY] if YTDLP_PROXY else [])
    for proxy in routes:
        route = "через прокси" if proxy else "напрямую"
        proxies = {"http": proxy, "https": proxy} if proxy else None
        backends.append((f"Google gtx, {route}", lambda t, p=proxy: _gtx_translate(t, p)))
        backends.append(
            (
                f"Google /m, {route}",
                GoogleTranslator(source="en", target="ru", proxies=proxies).translate,
            )
        )
    backends.append(("MyMemory", MyMemoryTranslator(source="english", target="russian").translate))
    return backends


translation_backends = _build_translation_backends()
logging.info("Цепочка перевода: %s", " -> ".join(name for name, _ in translation_backends))
BACKEND_COOLDOWN_SECONDS = 30 * 60
_backend_blocked_until = {}


async def translate_to_russian(text):
    """Translate a title; never fail the post because translation failed."""
    text = expand_wcgw(text)
    if text in translation_cache:
        logging.info("Перевод из кэша: %s -> %s", text, translation_cache[text])
        return translation_cache[text]

    for name, backend in translation_backends:
        blocked_until = _backend_blocked_until.get(name, 0)
        if blocked_until > time.time():
            remaining = blocked_until - time.time()
            if remaining > TRANSLATION_RATE_LIMIT_WAIT:
                continue
            logging.info(
                "Перевод (%s): жду %.0f с до следующей бесплатной попытки", name, remaining
            )
            await asyncio.sleep(remaining + 1)

        for attempt in (1, 2):
            try:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(backend, text), timeout=TRANSLATION_BACKEND_TIMEOUT
                )
                translated = _clean_translation(raw)
                if _is_valid_translation(text, translated):
                    translation_cache[text] = translated
                    logging.info("Перевод успешный (%s): %s -> %s", name, text, translated)
                    return translated
                logging.warning(
                    "Перевод (%s) отклонён для %r: %r", name, text, str(raw)[:180]
                )
                break
            except TranslationRateLimited as e:
                wait = max(10.0, min(e.retry_after, 6 * 3600.0))
                if attempt == 1 and wait <= TRANSLATION_RATE_LIMIT_WAIT:
                    logging.info(
                        "Перевод (%s) упёрся в лимит; жду %.0f с и повторяю", name, wait
                    )
                    await asyncio.sleep(wait + 1)
                    continue
                _backend_blocked_until[name] = time.time() + wait
                logging.warning(
                    "Перевод (%s) упёрся в лимит; повтор через %d с: %s", name, int(wait), e
                )
                break
            except Exception as e:
                logging.warning(
                    "Перевод не удался (%s) для %r: %s: %s", name, text, type(e).__name__, e
                )
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (401, 403):
                    _backend_blocked_until[name] = time.time() + 6 * 3600
                    logging.warning(
                        "Способ перевода %r отключён на 6 ч (HTTP %s)", name, status
                    )
                elif (
                    status in (402, 429, 503)
                    or "429" in str(e)
                    or "too many requests" in str(e).lower()
                    or type(e).__name__ == "TooManyRequests"
                ):
                    _backend_blocked_until[name] = time.time() + BACKEND_COOLDOWN_SECONDS
                    logging.warning(
                        "Способ перевода %r отключён на %d мин (ответ 429)",
                        name,
                        BACKEND_COOLDOWN_SECONDS // 60,
                    )
                break

    logging.error("Перевод не удался ни одним способом, оставляем оригинал: %r", text)
    return text


# --------------------------------------------------------------------------
# SocialTap feed -> FeedPost
# --------------------------------------------------------------------------
@dataclass
class FeedPost:
    id: str
    title: str
    url: str  # v.redd.it/<video id> or the YouTube link; also the processed key
    subreddit: str = ""
    created_utc: float = 0.0
    media_urls: list = field(default_factory=list)
    permalink: str = ""

    async def load(self):
        return self


def _parse_iso_utc(value):
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _extract_reddit_video_id(media_url):
    if not media_url:
        return None
    m = re.search(r"packaged-media\.redd\.it/([A-Za-z0-9]+)/", media_url)
    if not m:
        m = re.search(r"v\.redd\.it/([A-Za-z0-9]+)", media_url)
    return m.group(1) if m else None


def item_to_post(item, subreddit):
    """Convert one SocialTap Reddit post into a FeedPost, or None if not video."""
    if not isinstance(item, dict):
        return None
    pr = ((item.get("platform_specific") or {}).get("reddit") or {})
    domain = (pr.get("domain") or "").lower()
    link = item.get("link_url") or pr.get("link_url") or ""
    media = item.get("media") or []
    media_urls = [
        m.get("url")
        for m in media
        if isinstance(m, dict) and m.get("url") and (m.get("type") in ("video", "gif", None))
    ]

    target = None
    if domain == "v.redd.it" or (
        not link and media_urls and all(_extract_reddit_video_id(u) for u in media_urls)
    ):
        vid = None
        for murl in media_urls:
            vid = _extract_reddit_video_id(murl)
            if vid:
                break
        if vid:
            target = f"https://v.redd.it/{vid}"
    if not target and link:
        host = (urlparse(link).netloc or "").lower()
        if host in YOUTUBE_HOSTS:
            target = link
    if not target:
        return None

    post_id = str(item.get("id") or "")
    if post_id.startswith("t3_"):
        post_id = post_id[3:]
    if not post_id:
        return None

    return FeedPost(
        id=post_id,
        title=item.get("title") or "",
        url=target,
        subreddit=subreddit,
        created_utc=_parse_iso_utc(item.get("published_at")),
        media_urls=media_urls,
        permalink=item.get("url") or "",
    )


def fetch_socialtap_posts(subreddit, max_age_seconds):
    """Fetch the newest page of a subreddit through SocialTap.

    Returns a list of raw post dicts, or None when the request failed.
    Safe to call from a worker thread.
    """
    params = {
        "url": f"https://www.reddit.com/r/{subreddit}/",
        "sort": "newest",
        "limit": 25,
        "max_age": int(max_age_seconds),
    }
    headers = {
        "Accept": "application/json",
        "User-Agent": "FailZoneBot/2.0 (personal non-commercial subreddit feed)",
    }
    if SOCIALTAP_API_KEY:
        headers["x-api-key"] = SOCIALTAP_API_KEY

    try:
        r = requests.get(SOCIALTAP_URL, params=params, headers=headers, timeout=(10, 45))
    except Exception as e:
        logging.error("SocialTap: сетевая ошибка для r/%s: %s: %s", subreddit, type(e).__name__, e)
        return None

    if r.status_code != 200:
        detail = ""
        try:
            body = r.json()
            err = body.get("error")
            if isinstance(err, dict):
                detail = f"{err.get('code')}: {err.get('message')}"
                if err.get("details"):
                    detail += f" {err.get('details')}"
            else:
                detail = str(err or body)[:400]
        except Exception:
            detail = r.text[:300]
        if r.status_code == 401:
            logging.warning(
                "SocialTap HTTP 401 для r/%s (бесплатный дневной лимит исчерпан или нужен ключ): %s",
                subreddit,
                detail,
            )
        else:
            logging.error("SocialTap HTTP %s для r/%s: %s", r.status_code, subreddit, detail)
        return None

    try:
        data = r.json()
    except Exception as e:
        logging.error("SocialTap вернул не JSON для r/%s: %s", subreddit, e)
        return None

    meta = data.get("meta") or {}
    warnings = meta.get("warnings") or []
    quota_note = ""
    for w in warnings:
        if not isinstance(w, dict):
            continue
        code = w.get("code") or ""
        msg = w.get("message") or ""
        if code == "keyless_trial":
            m = re.search(r"(\d+)\s+requests left", msg)
            quota_note = f", осталось keyless-запросов сегодня: {m.group(1)}" if m else ""
        else:
            logging.warning("SocialTap warning %s: %s", code, msg[:300])

    posts = data.get("data") or []
    logging.info(
        "SocialTap r/%s: получено %d постов (cached=%s, запрос занял %sms%s)",
        subreddit,
        len(posts),
        meta.get("is_cached"),
        meta.get("latency_ms"),
        quota_note,
    )
    return posts


# --------------------------------------------------------------------------
# Pending queue
# --------------------------------------------------------------------------
def enqueue_post(post, subreddit):
    state = processed_urls_by_sub.setdefault(subreddit, {})
    if post.url in state:
        logging.info("Видео уже обработано в %s: %s (%s)", subreddit, post.title, post.url)
        return False
    if post.url in pending_posts:
        return False

    pending_posts[post.url] = {
        "post": asdict(post),
        "subreddit": subreddit,
        "attempts": 0,
        "next_attempt": time.time(),
        "added_at": time.time(),
        "gave_up": False,
    }
    save_pending()
    if worker_wakeup is not None:
        worker_wakeup.set()
    return True


# --------------------------------------------------------------------------
# Download and send
# --------------------------------------------------------------------------
@contextlib.contextmanager
def temp_file_manager(filename):
    try:
        yield filename
    finally:
        if filename and os.path.exists(filename):
            try:
                os.remove(filename)
            except OSError:
                logging.warning("Не удалось удалить временный файл %s", filename)


def get_reddit_manifest_urls(post, url):
    """Manifests / direct media URLs to try for a v.redd.it video."""
    media = getattr(post, "media", None) or getattr(post, "secure_media", None)
    if not media:
        parents = getattr(post, "crosspost_parent_list", None) or []
        if parents:
            try:
                media = parents[0].get("media") or parents[0].get("secure_media")
            except Exception:
                media = None
    rv = (media or {}).get("reddit_video") or {}
    base = url.rstrip("/")
    candidates = [
        rv.get("dash_url"),
        rv.get("hls_url"),
        f"{base}/DASHPlaylist.mpd",
        f"{base}/HLSPlaylist.m3u8",
    ]
    candidates.extend(getattr(post, "media_urls", []) or [])
    result = []
    for u in candidates:
        if u and u not in result:
            result.append(u)
    return result


async def download_reddit_video(post, url, max_attempts=2):
    output_file = f"output_video_{int(time.time() * 1000)}.mp4"
    base_opts = {
        "format": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
        "outtmpl": output_file,
        "merge_output_format": "mp4",
        "retries": 5,
        "fragment_retries": 5,
        "ignoreerrors": False,
        "logger": YtdlpToLoggingHandler(),
    }
    routes = [None, YTDLP_PROXY] if YTDLP_PROXY else [None]
    targets = get_reddit_manifest_urls(post, url)
    last_error = None

    for attempt in range(max_attempts):
        for target in targets:
            for proxy in routes:
                try:
                    with yt_dlp.YoutubeDL({**base_opts, "proxy": proxy}) as ydl:
                        ydl.download([target])
                    if os.path.exists(output_file):
                        logging.info(
                            "Видео скачано (%s): %s <- %s",
                            "через прокси" if proxy else "напрямую",
                            getattr(post, "title", "?"),
                            target[:120],
                        )
                        return output_file
                except Exception as e:
                    last_error = str(e)
                    logging.warning(
                        "Попытка %d/%d, %s, %s: %s",
                        attempt + 1,
                        max_attempts,
                        "прокси" if proxy else "напрямую",
                        target[:120],
                        str(e)[:300],
                    )
        if attempt < max_attempts - 1:
            await asyncio.sleep(5)

    logging.error("Не удалось скачать %s. Последняя ошибка: %s", url, last_error)
    return None


async def send_video_with_retry(file_path, caption, title):
    last_error = None
    for attempt in range(1, SEND_RETRY_ATTEMPTS + 1):
        try:
            with open(file_path, "rb") as f:
                await bot.send_video(
                    chat_id=TELEGRAM_CHAT_ID,
                    video=f,
                    caption=caption,
                    supports_streaming=True,
                    read_timeout=120,
                    write_timeout=600,
                )
            return True
        except TelegramError as e:
            last_error = e
            logging.error(
                "Ошибка Telegram при отправке (попытка %d/%d): %s",
                attempt,
                SEND_RETRY_ATTEMPTS,
                e,
            )
        except Exception as e:
            last_error = e
            logging.error(
                "Ошибка отправки видео (попытка %d/%d): %s: %s",
                attempt,
                SEND_RETRY_ATTEMPTS,
                type(e).__name__,
                e,
            )
        if attempt < SEND_RETRY_ATTEMPTS:
            await asyncio.sleep(5 * attempt)
    logging.error("Не удалось отправить видео %r: %s", title, last_error)
    return False


async def download_and_send_video(post, subreddit):
    """Download, translate and send one post. Returns True only if sent/duplicate."""
    url = post.url
    state = processed_urls_by_sub.setdefault(subreddit, {})
    if url in state:
        logging.info("Видео уже обработано в %s: %s (%s)", subreddit, post.title, url)
        return True

    try:
        await post.load()
    except Exception as e:
        logging.warning("post.load() не удался для %s: %s", url, e)

    output_file_temp = None
    try:
        host = (urlparse(url).netloc or "").lower()
        if host == "v.redd.it":
            output_file_temp = await download_reddit_video(post, url)
        elif host in YOUTUBE_HOSTS:
            output_file_temp = f"youtube_temp_{int(time.time() * 1000)}.mp4"
            ydl_opts = {
                "format": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
                "outtmpl": output_file_temp,
                "merge_output_format": "mp4",
                "retries": 5,
                "retry_sleep": 5,
                "cookiefile": os.path.join(BASE_DIR, "cookies.txt"),
                "ignoreerrors": False,
                "logger": YtdlpToLoggingHandler(),
                "proxy": YTDLP_PROXY,
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
            except Exception as e:
                logging.error("Не удалось скачать YouTube видео %s: %s", url, e)
                output_file_temp = None
        else:
            logging.warning("URL не распознан как видео: %s", url)
            return False

        if not output_file_temp or not os.path.exists(output_file_temp):
            logging.warning("Не удалось скачать видео: %s (%s)", post.title, url)
            return False

        video_hash = await compute_file_hash(output_file_temp)
        logging.info("Хэш видео: %s для %s (%s)", video_hash, post.title, url)
        if video_hash in processed_hashes:
            logging.info(
                "Видео уже отправлено ранее (хэш %s): %s (%s) — помечаю URL обработанным",
                video_hash,
                post.title,
                url,
            )
            mark_processed(subreddit, url, video_hash)
            return True

        caption = await translate_to_russian(post.title)
        if len(caption) > 900:
            caption = caption[:899].rstrip() + "…"
        short_source_link = f"https://redd.it/{post.id}"
        caption_with_source = f"{caption} (Источник: {short_source_link})"
        logging.info("Начинаем отправку видео в Telegram: %s (%s)", post.title, url)

        ok = await send_video_with_retry(output_file_temp, caption_with_source, post.title)
        if not ok:
            return False

        logging.info("Видео успешно отправлено: %s -> %s", post.title, caption_with_source)
        mark_processed(subreddit, url, video_hash)
        return True
    except Exception as e:
        logging.exception("Общая ошибка обработки видео %s: %s", url, e)
        return False
    finally:
        if output_file_temp and os.path.exists(output_file_temp):
            try:
                os.remove(output_file_temp)
            except OSError:
                logging.warning("Не удалось удалить временный файл %s", output_file_temp)


# --------------------------------------------------------------------------
# Workers
# --------------------------------------------------------------------------
async def pending_worker():
    """Send queued posts; retry failures with exponential backoff."""
    global worker_wakeup
    while True:
        try:
            now = time.time()
            due = []
            changed = False
            for url, item in list(pending_posts.items()):
                sub = item.get("subreddit", "")
                if url in processed_urls_by_sub.get(sub, {}):
                    pending_posts.pop(url, None)
                    changed = True
                    continue
                if item.get("gave_up"):
                    continue
                if float(item.get("next_attempt", 0)) <= now:
                    due.append((float(item.get("next_attempt", 0)), float(item.get("added_at", 0)), url))
            if changed:
                save_pending()

            if not due:
                waits = [
                    max(0.0, float(i.get("next_attempt", 0)) - time.time())
                    for i in pending_posts.values()
                    if not i.get("gave_up")
                ]
                wait = min(waits) if waits else 5.0
                wait = min(max(wait, 0.5), 15.0)
                try:
                    await asyncio.wait_for(worker_wakeup.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                worker_wakeup.clear()
                continue

            due.sort()
            url = due[0][2]
            item = pending_posts.get(url)
            if not item:
                continue
            sub = item.get("subreddit", "")
            post_data = item.get("post") or {}
            try:
                post = FeedPost(**post_data)
            except Exception as e:
                logging.error("Битая запись в очереди для %s: %s", url, e)
                pending_posts.pop(url, None)
                save_pending()
                continue

            logging.info(
                "Из очереди: %s (%s), попытка %d",
                post.title,
                url,
                int(item.get("attempts", 0)) + 1,
            )
            try:
                ok = await download_and_send_video(post, sub)
            except Exception as e:
                logging.exception("Ошибка обработки поста из очереди %s: %s", url, e)
                ok = False

            if ok:
                pending_posts.pop(url, None)
                save_pending()
            else:
                item["attempts"] = int(item.get("attempts", 0)) + 1
                if item["attempts"] >= PENDING_MAX_ATTEMPTS:
                    item["gave_up"] = True
                    logging.error(
                        "Пост %s не отправлен после %d попыток; оставляю в %s как gave_up",
                        url,
                        item["attempts"],
                        PENDING_FILE,
                    )
                else:
                    delay = min(3600, 60 * (2 ** (item["attempts"] - 1)))
                    item["next_attempt"] = time.time() + delay
                    logging.warning(
                        "Пост %s не отправлен (попытка %d); повтор через %d с",
                        url,
                        item["attempts"],
                        delay,
                    )
                save_pending()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.exception("Неожиданная ошибка в pending_worker: %s", e)
            await asyncio.sleep(10)


async def poll_subreddits():
    """Discover new video posts and put them in the persistent pending queue."""
    first_success = set()
    while True:
        started = time.time()
        for sub in SUBREDDITS:
            first = sub not in first_success
            max_age = min(300, SOCIALTAP_MAX_AGE_SECONDS) if first else SOCIALTAP_MAX_AGE_SECONDS
            try:
                items = await asyncio.to_thread(fetch_socialtap_posts, sub, max_age)
            except Exception as e:
                logging.exception("Ошибка запроса ленты r/%s: %s", sub, e)
                items = None
            if items is None:
                continue
            first_success.add(sub)
            now = time.time()
            window = MAX_POST_AGE_MINUTES * 60
            fresh = []
            for item in items:
                post = item_to_post(item, sub)
                if not post:
                    continue
                if post.created_utc <= 0 or post.created_utc > now + 600:
                    continue
                if now - post.created_utc > window:
                    continue
                fresh.append(post)

            unseen = []
            seen_urls = set()
            for post in fresh:
                if post.url in seen_urls:
                    continue
                seen_urls.add(post.url)
                if post.url in processed_urls_by_sub.get(sub, {}):
                    continue
                if post.url in pending_posts:
                    continue
                unseen.append(post)

            if first:
                unseen.sort(key=lambda p: p.created_utc, reverse=True)
                skipped = max(0, len(unseen) - MAX_STARTUP_POSTS)
                chosen = unseen[:MAX_STARTUP_POSTS]
                chosen.sort(key=lambda p: p.created_utc)
                if skipped:
                    logging.info(
                        "r/%s: пропущено %d старых необработанных видео-постов (беру только %d самых свежих)",
                        sub,
                        skipped,
                        MAX_STARTUP_POSTS,
                    )
            else:
                chosen = sorted(unseen, key=lambda p: p.created_utc)

            if not chosen:
                logging.info(
                    "r/%s: новых видео-постов нет (в ленте %d, в окне %d мин — %d)",
                    sub,
                    len(items),
                    MAX_POST_AGE_MINUTES,
                    len(fresh),
                )
                continue

            added = 0
            for post in chosen:
                if enqueue_post(post, sub):
                    added += 1
                    logging.info("В очередь добавлен пост r/%s: %s (%s)", sub, post.title, post.url)
            logging.info("r/%s: добавлено в очередь %d из %d подходящих", sub, added, len(chosen))

        elapsed = time.time() - started
        await asyncio.sleep(max(10, POLL_INTERVAL_SECONDS - elapsed))


async def sync_with_telegram_channel(chat_id):
    """Hash videos already present in the channel so they are not re-posted.

    Best effort: failures never stop the bot.
    """
    logging.info("Синхронизация с Telegram-каналом %s через get_updates...", chat_id)
    try:
        chat = await asyncio.wait_for(bot.get_chat(chat_id), timeout=30)
        numeric_id = chat.id
        updates = await asyncio.wait_for(bot.get_updates(timeout=0, limit=100), timeout=60)
    except Exception as e:
        logging.error("Ошибка при синхронизации с Telegram (getChat/getUpdates): %s", e)
        logging.warning("Синхронизация пропущена. Бот продолжит работу.")
        return

    last_update_id = None
    for update in updates:
        last_update_id = max(last_update_id or 0, update.update_id)
        try:
            message = getattr(update, "channel_post", None)
            if not message or getattr(message, "video", None) is None:
                continue
            if getattr(message.chat, "id", None) != numeric_id:
                continue
            file_path = f"temp_sync_{message.message_id}.mp4"
            try:
                tg_file = await message.video.get_file()
                await tg_file.download_to_drive(custom_path=file_path)
                video_hash = await compute_file_hash(file_path)
                if video_hash in processed_hashes:
                    logging.info("Видео из Telegram уже известно (хэш %s)", video_hash)
                    continue
                for sub in SUBREDDITS:
                    processed_urls_by_sub.setdefault(sub, {})[
                        f"telegram_{video_hash}"
                    ] = video_hash
                    save_processed_url(sub, f"telegram_{video_hash}", video_hash)
                processed_hashes.add(video_hash)
                save_global_processed()
                logging.info("Добавлен хэш видео из Telegram: %s", video_hash)
            finally:
                if os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except OSError:
                        pass
        except Exception as e:
            logging.error("Ошибка обработки обновления %s из Telegram: %s", update.update_id, e)

    if last_update_id is not None:
        try:
            await asyncio.wait_for(
                bot.get_updates(offset=last_update_id + 1, timeout=0, limit=1), timeout=30
            )
        except Exception:
            pass


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def check_proxy_reachable():
    if not proxy_url:
        return
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname
        port = parsed.port or (1080 if parsed.scheme.startswith("socks") else 8080)
        with socket.create_connection((host, port), timeout=3):
            pass
        logging.info("Локальный прокси %s:%s доступен", host, port)
    except Exception as e:
        logging.error(
            "ПРОКСИ %s НЕДОСТУПЕН (%s). Telegram не сможет отправлять посты, пока не будет "
            "запущен Clash Verge / другой прокси. Посты останутся в очереди и будут отправлены позже.",
            proxy_url,
            e,
        )


_single_instance_handle = None


def acquire_single_instance():
    """Prevent a second bot process from double-posting to the channel."""
    global _single_instance_handle
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, False, "Local\\FailZoneBot_SingleInstance_v1")
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _single_instance_handle = handle
        return True

    # POSIX (VPS): an advisory lock on a file in the app directory.
    import fcntl

    lock_path = os.path.join(BASE_DIR, ".failzonebot.lock")
    lock_file = open(lock_path, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return False
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(f"{os.getpid()}\n")
    lock_file.flush()
    _single_instance_handle = lock_file
    return True


async def main():
    global worker_wakeup
    if not acquire_single_instance():
        logging.error("Другой экземпляр FailZoneBot уже запущен — выхожу, чтобы не дублировать посты.")
        return
    worker_wakeup = asyncio.Event()
    check_proxy_reachable()
    load_pending()
    if pending_posts:
        logging.info("Загружено из очереди: %d постов", len(pending_posts))

    await bot.initialize()
    try:
        try:
            chat = await asyncio.wait_for(bot.get_chat(TELEGRAM_CHAT_ID), timeout=30)
            logging.info(
                "Telegram канал доступен: %s (id=%s)", getattr(chat, "username", None), chat.id
            )
        except Exception as e:
            logging.error(
                "Не удалось проверить канал %s через прокси: %s. Продолжаю; отправка будет повторяться.",
                TELEGRAM_CHAT_ID,
                e,
            )

        sync_task = asyncio.create_task(sync_with_telegram_channel(TELEGRAM_CHAT_ID))
        worker_task = asyncio.create_task(pending_worker())
        poll_task = asyncio.create_task(poll_subreddits())
        try:
            await asyncio.gather(worker_task, poll_task)
        finally:
            sync_task.cancel()
            for task in (sync_task, worker_task, poll_task):
                if not task.done():
                    task.cancel()
                with contextlib.suppress(BaseException):
                    await task
    finally:
        await bot.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот остановлен (KeyboardInterrupt)")
