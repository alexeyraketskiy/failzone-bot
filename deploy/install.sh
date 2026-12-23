#!/usr/bin/env bash
# Install/update FailZoneBot in an isolated environment on the VPS.
#
# Isolation:
#   * dedicated system user/group: failzonebot (not root)
#   * own directory, venv, state, logs and static ffmpeg under /opt/failzone-bot
#   * own systemd unit: failzone-bot.service (enabled, started only with --start)
#   * opens no ports (outgoing HTTPS only)
#   * never modifies /opt/carpool-bot, /opt/carpool-bot-src, x-ui, xray, nginx,
#     ufw/fail2ban, or system Python packages
#
# Usage (from any directory, as root):
#   bash /opt/failzone-bot/deploy/install.sh            # install/update, do not start
#   bash /opt/failzone-bot/deploy/install.sh --start    # install/update and (re)start
set -euo pipefail

APP_DIR="/opt/failzone-bot"
SVC_NAME="failzone-bot"
SVC_USER="failzonebot"
FFMPEG_URL="${FFMPEG_URL:-https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz}"
START_NOW=0
if [ "${1:-}" = "--start" ]; then START_NOW=1; fi

log()  { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"
[ -f "$APP_DIR/failzone_bot.py" ] || die "$APP_DIR/failzone_bot.py not found"
[ -f "$APP_DIR/config.json" ] || die "$APP_DIR/config.json not found"
[ -f "$APP_DIR/requirements-vps.txt" ] || die "$APP_DIR/requirements-vps.txt not found"

log "1/7 Python + venv"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
python3 - <<'PY'
import sys
print("Python", sys.version.split()[0])
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10+ required")
PY
if [ ! -x "$APP_DIR/venv/bin/pip" ]; then
  rm -rf "$APP_DIR/venv"
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install --quiet --disable-pip-version-check --no-cache-dir --upgrade pip
"$APP_DIR/venv/bin/pip" install --quiet --disable-pip-version-check --no-cache-dir -r "$APP_DIR/requirements-vps.txt"
"$APP_DIR/venv/bin/python" -c "import telegram, deep_translator, yt_dlp, aiofiles, requests; print('deps OK, PTB', telegram.__version__, 'yt-dlp', yt_dlp.version.__version__)"

log "2/7 dedicated system user"
if ! id -u "$SVC_USER" >/dev/null 2>&1; then
  useradd --system --user-group --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SVC_USER"
  echo "created system user $SVC_USER"
else
  echo "system user $SVC_USER already exists"
fi

log "3/7 private static ffmpeg (no apt/global changes)"
mkdir -p "$APP_DIR/bin"
if [ ! -x "$APP_DIR/bin/ffmpeg" ] || [ ! -x "$APP_DIR/bin/ffprobe" ]; then
  TMP_FF="$(mktemp -d /tmp/failzone-ffmpeg.XXXXXX)"
  cleanup_ff() { rm -rf "$TMP_FF"; }
  trap cleanup_ff EXIT
  curl -fsSL --retry 3 --connect-timeout 15 "$FFMPEG_URL" -o "$TMP_FF/ffmpeg.tar.xz"
  # The base Ubuntu image has no xz binary; Python's stdlib can read .tar.xz.
  "$APP_DIR/venv/bin/python" - "$TMP_FF/ffmpeg.tar.xz" "$TMP_FF" <<'PY'
import sys, tarfile
with tarfile.open(sys.argv[1], "r:xz") as archive:
    archive.extractall(sys.argv[2], filter="data")
PY
  FF_DIR="$(find "$TMP_FF" -maxdepth 1 -type d -name 'ffmpeg-*-static' | head -1)"
  [ -n "$FF_DIR" ] || die "ffmpeg archive layout not recognised"
  install -m 0755 "$FF_DIR/ffmpeg" "$APP_DIR/bin/ffmpeg"
  install -m 0755 "$FF_DIR/ffprobe" "$APP_DIR/bin/ffprobe"
  rm -rf "$TMP_FF"
  trap - EXIT
fi
"$APP_DIR/bin/ffmpeg" -version | head -1

log "4/7 state files"
# Create missing state files without touching existing processing history.
[ -f "$APP_DIR/pending_posts.json" ] || printf '{}\n' > "$APP_DIR/pending_posts.json"
[ -f "$APP_DIR/global_processed.json" ] || printf '{"hashes": []}\n' > "$APP_DIR/global_processed.json"
[ -f "$APP_DIR/processed_videos.txt" ] || : > "$APP_DIR/processed_videos.txt"
mkdir -p "$APP_DIR/backups"

log "5/7 permissions (own files only)"
chown -R "$SVC_USER:$SVC_USER" "$APP_DIR"
chmod 750 "$APP_DIR"
chmod -R u+rwX,go-rwx "$APP_DIR"
chmod 600 "$APP_DIR/config.json" "$APP_DIR/cookies.txt" 2>/dev/null || true
chmod 600 "$APP_DIR/pending_posts.json" "$APP_DIR/global_processed.json" "$APP_DIR/processed_videos.txt"

log "6/7 systemd unit"
install -m 0644 "$APP_DIR/deploy/failzone-bot.service" "/etc/systemd/system/$SVC_NAME.service"
systemctl daemon-reload
systemctl enable "$SVC_NAME" >/dev/null
echo "unit $SVC_NAME installed and enabled"

log "7/7 status (existing services untouched)"
echo -n "failzone-bot: "; systemctl is-active "$SVC_NAME" 2>/dev/null || true
echo -n "carpool-bot:  "; systemctl is-active carpool-bot 2>/dev/null || true
echo -n "x-ui:         "; systemctl is-active x-ui 2>/dev/null || true
echo -n "nginx:        "; systemctl is-active nginx 2>/dev/null || true
echo -n "fail2ban:     "; systemctl is-active fail2ban 2>/dev/null || true
BOT_PID="$(systemctl show -p MainPID --value "$SVC_NAME" 2>/dev/null || echo 0)"
if [ -n "$BOT_PID" ] && [ "$BOT_PID" != "0" ] && ss -ltnp 2>/dev/null | grep -q "pid=$BOT_PID,"; then
  warn "failzone-bot unexpectedly listens on a port:"
  ss -ltnp | grep "pid=$BOT_PID," || true
else
  echo "failzone-bot opens no listening ports"
fi

if [ "$START_NOW" -eq 1 ]; then
  log "starting/restarting $SVC_NAME"
  systemctl restart "$SVC_NAME"
  sleep 5
  systemctl is-active --quiet "$SVC_NAME" || { journalctl -u "$SVC_NAME" -n 40 --no-pager || true; die "service failed to start"; }
  systemctl --no-pager --lines=10 status "$SVC_NAME" || true
else
  cat <<EOF

Installed. Service is enabled but NOT started by this run.
Start it when ready:   systemctl start $SVC_NAME
Logs:                  journalctl -u $SVC_NAME -f
Bot log:               tail -Fn 100 $APP_DIR/bot.log
EOF
fi
