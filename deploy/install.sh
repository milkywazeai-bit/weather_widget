#!/usr/bin/env bash
# 파파스 풍차봇 서버 설치 (Ubuntu/Debian, root). meritz-bot 과 같은 서버에 나란히 설치해도 됩니다.
#   sudo git clone https://github.com/<계정>/papas-bot.git /opt/papas-bot
#   sudo bash /opt/papas-bot/deploy/install.sh
set -euo pipefail
APP_DIR=/opt/papas-bot
APP_USER=papas
[ "$(id -u)" -eq 0 ] || { echo "root 로 실행하세요: sudo bash deploy/install.sh"; exit 1; }
[ -f "$APP_DIR/papas/bot.py" ] || { echo "$APP_DIR 에 코드가 없습니다. 먼저 git clone 하세요."; exit 1; }

echo "▶ 패키지"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git curl >/dev/null
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' || { echo "Python 3.11 이상 필요"; exit 1; }

echo "▶ 실행 계정 $APP_USER"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"

echo "▶ 가상환경"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "▶ 설정 파일"
[ -f "$APP_DIR/config.yaml" ] || cp "$APP_DIR/config.example.yaml" "$APP_DIR/config.yaml"
[ -f "$APP_DIR/.env" ] || cp "$APP_DIR/.env.example" "$APP_DIR/.env"
mkdir -p "$APP_DIR/logs" "$APP_DIR/data"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

echo "▶ systemd"
cp "$APP_DIR/papas-bot.service" /etc/systemd/system/papas-bot.service
systemctl daemon-reload
systemctl enable papas-bot >/dev/null
echo "✅ 설치 완료. 다음: sudo bash $APP_DIR/deploy/setup.sh"
