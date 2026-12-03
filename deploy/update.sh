#!/usr/bin/env bash
# 최신 코드 받아서 재시작:  sudo bash /opt/papas-bot/deploy/update.sh
set -euo pipefail
APP_DIR=/opt/papas-bot
cd "$APP_DIR"
git -c safe.directory="$APP_DIR" pull --ff-only
chown -R papas:papas "$APP_DIR"
sudo -u papas "$APP_DIR/.venv/bin/pip" install -q -r requirements.txt
systemctl restart papas-bot
echo "✅ 업데이트 완료"; systemctl --no-pager status papas-bot | head -5
