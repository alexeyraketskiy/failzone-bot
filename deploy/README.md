# FailZoneBot on the VPS (isolated)

Deployment target: `/opt/failzone-bot` on an Ubuntu 24.04 VPS.
The bot runs as the dedicated system user `failzonebot` under its own systemd
unit `failzone-bot.service`. It opens **no listening ports** and only makes
outbound HTTPS requests (SocialTap, Reddit media, Telegram, translation).

## Isolation guarantees

| What | How |
|---|---|
| Process | dedicated `failzonebot` user, not root |
| Files | everything under `/opt/failzone-bot` (own venv, state, logs) |
| ffmpeg | private static binaries in `/opt/failzone-bot/bin` — no apt package |
| Service | own `failzone-bot.service`; no shared units |
| Other bots / VPN | carpool-bot, x-ui, xray, nginx, fail2ban, ufw are not touched |
| Network | only outgoing connections; no firewall changes |
| Resources | `Nice=10`, `CPUWeight=50`, `MemoryMax=700M`, `UMask=0077` |
| systemd sandbox | `ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, `NoNewPrivileges=true`, `ReadWritePaths=/opt/failzone-bot` |

## Files on VPS

- `failzone_bot.py` — bot code
- `config.json` — token/channel/settings (mode 600; `proxy: null` on the VPS)
- `cookies.txt` — YouTube cookies for yt-dlp (mode 600)
- `requirements-vps.txt` — pinned Python dependencies
- `venv/` — private virtual environment
- `bin/ffmpeg`, `bin/ffprobe` — private static ffmpeg build
- `bot.log` — rotating bot log (10 MB × 3, UTF-8)
- `pending_posts.json` — persistent retry queue
- `processed_videos.txt`, `global_processed.json` — dedupe history
- `deploy/failzone-bot.service`, `deploy/install.sh`

## Operations

```bash
systemctl status failzone-bot --no-pager
journalctl -u failzone-bot -n 100 --no-pager
systemctl restart failzone-bot
systemctl stop failzone-bot
tail -Fn 100 /opt/failzone-bot/bot.log
```

Update code/config: upload the changed files into `/opt/failzone-bot`, then:

```bash
bash /opt/failzone-bot/deploy/install.sh --start
```

The installer is idempotent and never touches carpool-bot, x-ui, xray or nginx.

## Russian title translation

The bot translates titles with this fallback chain:

1. DeepSeek API — only if `translation.deepseek_api_key` (or env
   `DEEPSEEK_API_KEY`) is configured;
2. free Pollinations AI (`text.pollinations.ai/openai`, model `openai`,
   no key) with a glossary/style prompt;
3. Google Translate free endpoints (direct; through `ytdlp.proxy` if set);
4. MyMemory.

The free Pollinations tier allows roughly one text request per 45 seconds and
100/day per IP. The bot waits for `Retry-After` (up to 75 s, from
`translation.rate_limit_wait_seconds`) and retries once, which matters when
several clips are queued at startup. Results are validated (must contain
Cyrillic and not be an error/refusal) before being used. If every backend
fails, the clip is still posted with the original English title.

To enable optional DeepSeek translation, add a key to `/opt/failzone-bot/config.json`
(mode 600) under `translation.deepseek_api_key`, or create
`/etc/systemd/system/failzone-bot.service.d/deepseek.conf` containing:

```ini
[Service]
Environment=DEEPSEEK_API_KEY=sk-...
```

Then run `systemctl daemon-reload && systemctl restart failzone-bot`.
Never commit `config.json` or API keys; they are git-ignored.

## Important: only one copy may run

The bot's dedupe state is stored in the app directory. Running the Windows copy
and the VPS copy at the same time would make both post the same new Reddit
videos. Keep the Windows copy stopped while `failzone-bot.service` is active.

## Migration notes (2026-12-23)

- The VPS has direct access to Telegram, SocialTap, Reddit media and PyPI, so
  the VPS config uses `proxy: null` for Telegram/yt-dlp/translation.
- Processing history was copied from the Windows install, so no historic posts
  were replayed when the VPS service first started.
- The SocialTap keyless free tier allows 25 counted requests/day; the bot asks
  for fresh data at most hourly (polling every 15 min, cached answers are free).
