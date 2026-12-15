#!/usr/bin/env bash
# התקנה על השרת (כ-root): sudo ./install.sh
set -euo pipefail
[ "$EUID" -eq 0 ] || { echo "run as root"; exit 1; }
cd "$(dirname "$0")"
install -d /opt/serverwatch /etc/serverwatch /var/lib/serverwatch
install -m 755 serverwatch.py /opt/serverwatch/serverwatch.py
[ -f /etc/serverwatch/config.json ] || install -m 644 config.example.json /etc/serverwatch/config.json
if [ ! -f /etc/serverwatch/env ]; then
  cat > /etc/serverwatch/env <<'ENV'
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
# ANTHROPIC_API_KEY=
ENV
  chmod 600 /etc/serverwatch/env
  echo "מלא את הטוקן וה-chat id ב-/etc/serverwatch/env ואת השירותים ב-config.json, ואז: systemctl enable --now serverwatch"
fi
install -m 644 serverwatch.service /etc/systemd/system/serverwatch.service
systemctl daemon-reload
