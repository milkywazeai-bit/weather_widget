#!/usr/bin/env bash
# 나날(Memex) 서버 설치·업데이트 (Ubuntu 22.04/24.04, root 로 실행). 여러 번 실행해도 안전하다.
#   - 코드: /opt/memex (app, config, main.py …)   데이터: /opt/memex/data (DB·사진·구글 토큰, 절대 지우지 않음)
#   - 전용 계정 memex, systemd 서비스 memex (메모리 상한·낮은 우선순위: 같은 서버의 다른 봇 보호)
#   - 비밀값은 VM 메타데이터(memex-tg, memex-gemini, memex-google-id, memex-google-secret)에서 읽어 .env 에 넣는다
#   - Caddy 에 https://nanal.<IP>.sslip.io 주소를 추가한다 (기존 사이트 설정은 그대로)
#   사용: sudo bash deploy/install.sh            전체 설치
#         sudo bash deploy/install.sh --caddy    Caddy 주소만 다시 확인 (다른 앱이 Caddyfile 을 덮어쓴 경우)
# 출력 중 'MEMEX_' 로 시작하는 줄만 부팅 로그(시리얼 포트)로 보낸다. 비밀값은 절대 출력하지 않는다.
set -uo pipefail
APP=/opt/memex
PORT=8090
MD=http://metadata.google.internal/computeMetadata/v1/instance/attributes
mdget() { curl -fs -H 'Metadata-Flavor: Google' "$MD/$1" 2>/dev/null; }
say() { echo "MEMEX_$*"; }
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행해 주세요"; exit 1; }

public_host() {
  local ip
  ip="$(curl -fs -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip 2>/dev/null)"
  [ -n "$ip" ] || ip="$(curl -fsS4 https://api.ipify.org 2>/dev/null)"
  [ -n "$ip" ] && echo "nanal.$(echo "$ip" | tr . -).sslip.io"
}

ensure_caddy() {
  local host="$1" file=/etc/caddy/Caddyfile
  command -v caddy >/dev/null || { say "CADDY_MISSING (웹 주소 없이 텔레그램만 동작)"; return 0; }
  [ -n "$host" ] || { say "CADDY_NO_IP"; return 0; }
  if grep -q "^$host " "$file" 2>/dev/null; then say "CADDY_OK $host"; return 0; fi
  cp "$file" "$file.memex-bak" 2>/dev/null || true
  cat >> "$file" <<CONF

# ── 나날 (deploy/install.sh 가 추가. 다른 사이트 설정과 무관) ──
$host {
    encode gzip
    request_body {
        max_size 60MB
    }
    header {
        -Server
        Strict-Transport-Security "max-age=31536000"
    }
    reverse_proxy 127.0.0.1:$PORT
}
CONF
  if caddy validate --config "$file" --adapter caddyfile >/dev/null 2>&1; then
    systemctl reload caddy 2>/dev/null || systemctl restart caddy
    say "CADDY_ADDED $host"
  else
    cp "$file.memex-bak" "$file"; say "CADDY_INVALID_REVERTED"
  fi
}

set_env() {  # set_env 키 값 — 값이 비어 있으면 기존 값을 유지
  local key="$1" val="$2" file="$APP/.env"
  [ -n "$val" ] || return 0
  if grep -q "^$key=" "$file"; then
    local tmp; tmp="$(mktemp)"
    awk -v k="$key" -v v="$val" 'BEGIN{FS=OFS="="} $1==k{print k"="v; next} {print}' "$file" > "$tmp" && cat "$tmp" > "$file"; rm -f "$tmp"
  else
    printf '%s=%s\n' "$key" "$val" >> "$file"
  fi
}

HOST_WEB="$(public_host)"
if [ "${1:-}" = "--caddy" ]; then ensure_caddy "$HOST_WEB"; exit 0; fi

say "MEM_BEFORE $(free -m | awk '/Mem:/{print "used="$3"MB avail="$7"MB"}') $(free -m | awk '/Swap:/{print "swap_used="$3"MB"}')"
export DEBIAN_FRONTEND=noninteractive
command -v python3 >/dev/null && python3 -c 'import venv' 2>/dev/null || { apt-get update -qq; apt-get install -y -qq python3 python3-venv >/dev/null; }
say "PYTHON $(python3 --version 2>&1)"

id memex >/dev/null 2>&1 || useradd --system --home "$APP" --shell /usr/sbin/nologin memex
mkdir -p "$APP/data"

# 파이썬 환경 (requirements.txt 가 바뀌었을 때만 다시 설치)
REQ_HASH="$(sha256sum "$APP/requirements.txt" | cut -c1-16)"
if [ ! -x "$APP/.venv/bin/python" ] || [ "$(cat "$APP/.venv/.req-hash" 2>/dev/null)" != "$REQ_HASH" ]; then
  [ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
  # e2-micro 메모리 보호: 캐시 없이, 낮은 우선순위로 설치
  if nice -n 15 "$APP/.venv/bin/pip" install -q --no-cache-dir --upgrade pip >/dev/null 2>&1 \
     && nice -n 15 "$APP/.venv/bin/pip" install -q --no-cache-dir -r "$APP/requirements.txt" > /var/log/memex-pip.log 2>&1; then
    echo "$REQ_HASH" > "$APP/.venv/.req-hash"; say "PIP_OK"
  else
    say "PIP_FAIL"; tail -5 /var/log/memex-pip.log | sed 's/^/MEMEX_PIP /'; exit 1
  fi
else
  say "PIP_SKIP (변경 없음)"
fi

# .env (없으면 만들고, 메타데이터에 값이 있는 항목만 갱신)
umask 077
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
OWNER_ID="$(grep -h '^TELEGRAM_CHAT_ID=' /opt/meritz-bot/.env 2>/dev/null | head -1 | cut -d= -f2 | tr -cd '0-9')"
grep -q '^ALLOWED_TELEGRAM_USER_ID=[0-9]' "$APP/.env" || set_env ALLOWED_TELEGRAM_USER_ID "$OWNER_ID"
set_env TELEGRAM_BOT_TOKEN "$(mdget memex-tg | tr -d '[:space:]')"
set_env GEMINI_API_KEY "$(mdget memex-gemini | tr -d '[:space:]')"
# Gemini 모델: 메타데이터 memex-model 이 있으면 그 값, 없으면 예전 기본값(신규 사용자에게 닫힌 2.5)만 새 기본값으로 바꾼다
set_env GEMINI_MODEL "$(mdget memex-model | tr -d '[:space:]')"
grep -q '^GEMINI_MODEL=gemini-2\.5-flash$' "$APP/.env" && set_env GEMINI_MODEL "$(grep '^GEMINI_MODEL=' "$APP/.env.example" | cut -d= -f2)"
set_env GOOGLE_CLIENT_ID "$(mdget memex-google-id | tr -d '[:space:]')"
set_env GOOGLE_CLIENT_SECRET "$(mdget memex-google-secret | tr -d '[:space:]')"
grep -q '^API_SECRET_KEY=.\{20,\}' "$APP/.env" || set_env API_SECRET_KEY "$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40)"
set_env HOST 127.0.0.1
set_env PORT "$PORT"
set_env DATABASE_PATH "$APP/data/memex.db"
set_env MEDIA_DIR "$APP/data/media"
[ -n "$HOST_WEB" ] && set_env PUBLIC_URL "https://$HOST_WEB"
for k in TELEGRAM_BOT_TOKEN ALLOWED_TELEGRAM_USER_ID GEMINI_API_KEY API_SECRET_KEY GOOGLE_CLIENT_ID; do
  grep -q "^$k=." "$APP/.env" && say "ENV $k=설정됨" || say "ENV $k=비어있음"
done
chown -R memex:memex "$APP"; chmod 700 "$APP/data"; chmod 600 "$APP/.env"

cat > /etc/systemd/system/memex.service <<UNIT
[Unit]
Description=나날 라이프로그 (텔레그램 봇 + 웹)
After=network-online.target
Wants=network-online.target

[Service]
User=memex
Group=memex
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python main.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10
# 같은 서버의 매매 봇들이 우선: 메모리·CPU 를 넘치게 쓰지 않도록
MemoryHigh=250M
MemoryMax=400M
Nice=10
CPUWeight=50
# 보안: 데이터 폴더 말고는 쓰기 금지, 시스템·다른 사용자 파일 접근 금지
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$APP/data
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable memex >/dev/null 2>&1
systemctl restart memex
ensure_caddy "$HOST_WEB"

sleep 20
say "SERVICE $(systemctl is-active memex)"
say "HEALTH_LOCAL $(curl -fs -m 5 http://127.0.0.1:$PORT/healthz || echo fail)"
[ -n "$HOST_WEB" ] && say "HEALTH_HTTPS $(curl -fs -m 20 https://$HOST_WEB/healthz || echo '아직(인증서 발급 중일 수 있음)')"
journalctl -u memex -n 15 --no-pager 2>/dev/null | sed -E 's/(bot[0-9]+:)[A-Za-z0-9_-]+/\1***/g' | sed 's/^/MEMEX_LOG /'
say "MEM_AFTER $(free -m | awk '/Mem:/{print "used="$3"MB avail="$7"MB"}') $(free -m | awk '/Swap:/{print "swap_used="$3"MB"}') memex_rss=$(ps -o rss= -u memex 2>/dev/null | awk '{s+=$1} END{print int(s/1024)"MB"}')"
say "TOP_MEM $(ps -eo rss,comm --sort=-rss | head -8 | awk 'NR>1{printf "%s:%dMB ", $2, $1/1024}')"
[ -n "$HOST_WEB" ] && say "URL https://$HOST_WEB"
