# FailZoneBot

Reddit video clips from `r/whatcouldgowrong` and `r/CrazyFuckingVideos` -> Russian caption -> Telegram channel.

The bot runs on a small isolated VPS service and keeps a persistent retry queue.
It never marks a post as processed until the video was really posted (or the
same video was already posted before).

## Features

- **Post sources:** configurable via `subreddits` — currently
  `whatcouldgowrong` and `CrazyFuckingVideos`. Reads SocialTap's Reddit API
  (keyless free tier, 25 counted requests/day per IP). The bot polls every 15
  minutes but asks for a fresh list only every ~2.25 hours per source
  (`socialtap_max_age_seconds: 8100`); cached SocialTap answers do not count
  against the quota, so both sources together use at most ~22 counted
  requests/day (about 11 per subreddit).
- **Media:** yt-dlp downloads the best <=720p video + audio from Reddit's DASH
  manifest; ffmpeg merges them. YouTube link posts are supported through
  yt-dlp + `cookies.txt`.
- **Deduplication:** MD5 of the video file (`global_processed.json`) plus a
  URL history (`processed_videos.txt`). Both are copied between hosts during
  migration.
- **Persistent retry queue:** `pending_posts.json`. Failed downloads/sends stay
  queued and retry with exponential backoff (up to 10 attempts).
- **Russian titles:** see below.
- **Single instance:** Windows mutex / Linux file lock. Two copies on different
  machines or VPS hosts cannot see each other's lock, so run only one copy.
- **Rotation:** `bot.log` rotates at 10 MB (3 backups), UTF-8.

## Title translation

The caption is built from the post title + `(Источник: https://redd.it/<id>)`.
Before translating, `WCGW` / `WCPGW` is expanded to the full English phrase.
The translation chain is configurable and falls back automatically:

1. **DeepSeek API** (optional, if `translation.deepseek_api_key` or
   `DEEPSEEK_API_KEY` is set) — high-quality LLM translation.
2. **Pollinations AI** (free, no key needed) — OpenAI-compatible
   `text.pollinations.ai/openai`, currently serving `openai` (Nemotron 3.5
   Lightning). The prompt includes a short glossary and style examples for
   Reddit slang (`grounded`, `crashout`, `pec surgery`, ...). The free tier
   permits one request per ~45 s and 100/day per IP; the bot waits for the
   `Retry-After` window (up to `translation.rate_limit_wait_seconds`, 75 s)
   and retries once so queued clips get AI translations too.
3. **Google Translate** via the free `gtx` JSON endpoint and `deep-translator`
   (direct, plus through `ytdlp.proxy` when configured).
4. **MyMemory** translation memory.

Every result is cleaned (quotes/markdown/labels stripped) and validated: it
must contain Cyrillic, must not be an empty/error/refusal answer, and must not
be the untranslated English title. Bad results are rejected and the next
backend is tried. If all fail, the original (expanded) English title is used
so the clip is still posted. Successful translations are cached in memory.

> DeepSeek is optional. The bot does not embed any API key. Free Pollinations
> works with no signup; a DeepSeek/OpenAI-compatible key only improves quality
> and removes the 45 s free-tier wait.

## Files

| File | Purpose |
|---|---|
| `failzone_bot.py` | the bot (feed polling, queue, download, translation, Telegram send) |
| `config.example.json` | secret-free config template |
| `requirements-vps.txt` | pinned Python deps used by the VPS installer |
| `deploy/install.sh` | isolated installer for `/opt/failzone-bot` |
| `deploy/failzone-bot.service` | hardened systemd unit |
| `deploy/README.md` | VPS operations / migration notes |
| `start_bot.bat` | Windows launcher (warns when the bot is supposed to live on the VPS) |
| `start_bot.local.bat` | previous Windows launcher for local backup use |

Ignored runtime/private files: `config.json`, `cookies.txt`, logs, state JSON
and `processed_videos.txt`.

## Local setup (Windows)

```powershell
cd C:\Channels\FailZoneBot
# use the existing venv or create one:
myenv\Scripts\python.exe -m pip install -r requirements-vps.txt

Copy-Item config.example.json config.json   # then fill token/chat_id/proxy
myenv\Scripts\python.exe failzone_bot.py
```

For local use in a region where Telegram is blocked, set both
`telegram.proxy` and `ytdlp.proxy` to e.g. `http://127.0.0.1:7897`
(Clash Verge mixed port). On the VPS direct connections work, so both are
`null`.

## VPS deployment

On the VPS it runs as service `failzone-bot.service`, dedicated user
`failzonebot`, directory `/opt/failzone-bot`, own venv + private static ffmpeg.
It opens no ports and touches no other bots/VPN. Replace the example host with
your own server address in the commands below.

```bash
# on the VPS, after uploading updated files to /opt/failzone-bot
bash /opt/failzone-bot/deploy/install.sh --start

# normal operations
systemctl status failzone-bot --no-pager
journalctl -u failzone-bot -n 100 --no-pager
tail -Fn 100 /opt/failzone-bot/bot.log
```

Full details: [deploy/README.md](deploy/README.md).

## Optional keys

```jsonc
// config.json
"translation": {
  "deepseek_api_key": "sk-...",      // optional; or env DEEPSEEK_API_KEY
  "deepseek_model": "deepseek-chat",
  "deepseek_base_url": "https://api.deepseek.com"
}
```

Use a dedicated API key with a spend limit. Keys live only in the ignored
`config.json` (mode 600 on the VPS) or environment variables.
