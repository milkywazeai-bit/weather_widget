#!/usr/bin/env bash
# 데비안/우분투 서버에 설치한다: sudo bash install.sh   (다시 실행하면 프로그램만 갱신)
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/navien-heating
SVC=navien-heating

[ "$(id -u)" = 0 ] || { echo "sudo 로 실행해 주세요."; exit 1; }
[ -f "$SRC/config.json" ] || [ -f "$DEST/config.json" ] || {
  echo "config.json 이 없습니다. config.example.json 을 복사해 앱 예약과 같게 고쳐 주세요."; exit 1; }

python3 -c 'import ensurepip' 2>/dev/null || { apt-get update && apt-get install -y python3-venv; }
id "$SVC" >/dev/null 2>&1 || useradd --system --home-dir "$DEST" --shell /usr/sbin/nologin "$SVC"
install -d -m 700 -o "$SVC" -g "$SVC" "$DEST"
install -m 644 "$SRC"/{heating.py,navien.py,climate.py,requirements.txt,THIRD_PARTY_LICENSE} "$DEST"
[ ! -f "$SRC/config.json" ] || install -m 600 -o "$SVC" -g "$SVC" "$SRC/config.json" "$DEST"
[ -x "$DEST/.venv/bin/pip" ] || python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/pip" install -q -r "$DEST/requirements.txt"

cat > "/etc/systemd/system/$SVC.service" <<UNIT
[Unit]
Description=Navien heating by forecast
After=network-online.target
Wants=network-online.target

[Service]
User=$SVC
WorkingDirectory=$DEST
EnvironmentFile=-$DEST/telegram.env
ExecStart=$DEST/.venv/bin/python heating.py run
Restart=always
RestartSec=60

[Install]
WantedBy=multi-user.target
UNIT
# 방 온도 기록 (config.json 에 room_device 가 있을 때만). 난방과 따로 돌아 서로 영향을 주지 않는다
if grep -q '"room_device"' "$DEST/config.json"; then
  sed -e 's/^Description=.*/Description=Room climate log/' -e 's/heating.py run/climate.py run/' \
      -e 's/^Restart=/Nice=10\nMemoryMax=150M\nRestart=/' \
      "/etc/systemd/system/$SVC.service" > /etc/systemd/system/room-climate.service
  systemctl daemon-reload
  systemctl enable -q room-climate && systemctl restart room-climate
elif [ -f /etc/systemd/system/room-climate.service ]; then
  systemctl disable -q --now room-climate; rm -f /etc/systemd/system/room-climate.service
fi
cat > "/usr/local/bin/$SVC" <<CMD
#!/bin/bash
# 폴더가 서비스 계정 전용이라, 폴더로 옮기는 것까지 그 계정으로 한다
exec sudo -u $SVC bash -c 'cd $DEST && exec .venv/bin/python heating.py "\$@"' _ "\$@"
CMD
chmod 755 "/usr/local/bin/$SVC"
systemctl daemon-reload
if systemctl is-active -q "$SVC"; then systemctl restart "$SVC"; fi

cat <<MSG
설치했습니다. 이어서 차례로 실행해 주세요.
  1) sudo $SVC setup      계정 입력
  2) sudo $SVC forecast   예보 확인
  3) sudo $SVC test       온도를 1℃ 바꿨다가 되돌리기
  4) sudo systemctl enable --now $SVC   자동 실행 시작
기록: sudo journalctl -u $SVC -f
MSG
