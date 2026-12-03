#!/usr/bin/env bash
# 설치 마법사: 텔레그램 봇 · 메리츠 앱키 3쌍 · 대시보드 비밀번호 → .env 작성 → 연결 확인(조회만) → 시작
#   sudo bash /opt/papas-bot/deploy/setup.sh
set -euo pipefail
APP_DIR=/opt/papas-bot
cd "$APP_DIR"
[ "$(id -u)" -eq 0 ] || { echo "root 로 실행하세요"; exit 1; }
PY="$APP_DIR/.venv/bin/python"
[ -x "$PY" ] || { echo "먼저 sudo bash deploy/install.sh"; exit 1; }
ask() { local v; read -r -p "$1" v; echo "$v"; }
ask_secret() { local v; read -r -s -p "$1" v; echo >&2; echo "$v"; }

echo "━━━ 1/3 텔레그램 봇 (meritz-bot 과 다른 새 봇!) ━━━"
echo "@BotFather → /newbot 으로 만든 새 봇의 토큰을 붙여넣으세요."
while :; do
  TG_TOKEN=$(ask_secret "봇 토큰 (안 보임): ")
  NAME=$(curl -fsS "https://api.telegram.org/bot${TG_TOKEN}/getMe" 2>/dev/null \
         | "$PY" -c 'import sys,json;print(json.load(sys.stdin)["result"]["username"])' 2>/dev/null || true)
  [ -n "$NAME" ] && { echo "✅ @$NAME"; break; }
  echo "❌ 토큰이 맞지 않습니다."
done
echo "텔레그램에서 @$NAME 에게 아무 메시지나 보내세요."
CHAT_ID=""
for i in $(seq 1 60); do
  CHAT_ID=$(curl -fsS "https://api.telegram.org/bot${TG_TOKEN}/getUpdates" 2>/dev/null | "$PY" -c 'import sys,json
r=json.load(sys.stdin).get("result",[]); ids=[u["message"]["chat"]["id"] for u in r if "message" in u]
print(ids[-1] if ids else "")' 2>/dev/null || true)
  [ -n "$CHAT_ID" ] && break; printf "."; sleep 3
done
echo; [ -n "$CHAT_ID" ] || CHAT_ID=$(ask "chat_id 직접 입력 (@userinfobot): ")
echo "✅ chat_id $CHAT_ID"

echo "━━━ 2/3 메리츠 앱키 (파파스 전용 계좌 3개, 계좌마다 1세트) ━━━"
declare -A KEY SEC
for n in 1 2 3; do
  KEY[$n]=$(ask_secret "풍차${n} App Key (안 보임, 없으면 엔터): ")
  SEC[$n]=$(ask_secret "풍차${n} App Secret (안 보임): ")
done

echo "━━━ 3/3 대시보드 ━━━"
DASH=$(ask_secret "대시보드 비밀번호 (아이디 papas, 안 보임): ")
IP=$(curl -fsS -H "Metadata-Flavor: Google" \
     http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null || true)

umask 077
cat > .env <<ENV
TELEGRAM_TOKEN=${TG_TOKEN}
TELEGRAM_CHAT_ID=${CHAT_ID}
PAPAS_ACC1_APP_KEY=${KEY[1]}
PAPAS_ACC1_APP_SECRET=${SEC[1]}
PAPAS_ACC2_APP_KEY=${KEY[2]}
PAPAS_ACC2_APP_SECRET=${SEC[2]}
PAPAS_ACC3_APP_KEY=${KEY[3]}
PAPAS_ACC3_APP_SECRET=${SEC[3]}
DASH_PASSWORD=${DASH}
${IP:+DASH_URL=http://${IP}:8090}
ENV
chown papas:papas .env config.yaml; chmod 600 .env

echo "▶ 메리츠 연결 확인 (조회만, 주문 없음)"
sudo -u papas PAPAS_HOME="$APP_DIR" "$PY" - <<'PYEOF' || true
import os, sys; sys.path.insert(0, ".")
from dotenv import load_dotenv; load_dotenv(".env")
import yaml
from papas.meritz import MeritzClient
cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
for a in cfg["accounts"]:
    k, s = os.environ.get(a["key_env"] + "_APP_KEY"), os.environ.get(a["key_env"] + "_APP_SECRET")
    if not (k and s):
        print(f"  {a['name']}: 앱키 없음 → 모의(paper)로만 사용"); continue
    try:
        c = MeritzClient(k, s, cfg["symbol"], cfg["exchange"])
        print(f"  {a['name']}: ✅ USD 주문가능 ${c.cash_usd():,.2f} · {cfg['symbol']} {c.holding_qty()}주")
    except Exception as e:
        print(f"  {a['name']}: ❌ {e}")
PYEOF

systemctl restart papas-bot; sleep 3
if systemctl is-active --quiet papas-bot; then
  echo "✅ 봇이 켜졌습니다. 모든 계좌는 🧪 모의 모드로 시작합니다."
  echo "   텔레그램 @$NAME 에 /start · 대시보드 ${IP:+http://$IP:8090}"
  echo "   ※ Google Cloud 방화벽에서 tcp:8090 을 내 IP 에만 열어야 대시보드가 보입니다."
else
  echo "❌ 시작 실패:"; journalctl -u papas-bot -n 30 --no-pager
fi
