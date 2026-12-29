#!/usr/bin/env python3
"""스마트싱스 기기의 온도·습도를 10분마다 기록한다. 읽기만 하고 난방에는 쓰지 않는다.

`connect` 에 개인 토큰(24시간짜리)을 넣으면 바로 기록을 시작하고, 계속 쓸 연결을 허용하는 링크를 알림으로 보낸다.
링크에서 허용하면 그 뒤로는 서버가 스스로 토큰을 갱신한다.
"""

from __future__ import annotations

import csv
import datetime as dt
import getpass
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from heating import KST, Store, data_dir, load_telegram, notify

LOG = logging.getLogger("climate")
API = "https://api.smartthings.com"
SCOPE = "r:devices:*"
PORT = 8099
EVERY = 10  # 분
REPORT_HOURS = (8, 21)


class SmartThingsError(Exception):
    pass


class Rejected(SmartThingsError):
    """토큰이 거절됨. 다시 해도 소용없다."""


def request(method: str, path: str, **kwargs) -> dict:
    import requests

    try:
        resp = requests.request(method, API + path, timeout=20, **kwargs)
    except requests.RequestException as err:
        raise SmartThingsError(type(err).__name__) from None
    if resp.status_code in (400, 401, 403):
        raise Rejected(f"{path.split('?')[0]} HTTP {resp.status_code}")
    if not resp.ok:
        raise SmartThingsError(f"HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise SmartThingsError("답이 JSON 이 아님") from None


class SmartThings:
    def __init__(self, store: Store, call=request, now=time.time) -> None:
        self.store, self._call, self._now = store, call, now
        self._lock = threading.Lock()

    def reload(self) -> dict:
        """connect 는 다른 프로세스에서 쓰므로 쓰기 전에 늘 파일부터 다시 읽는다."""
        self.store = Store(self.store._path)
        return self.store.data

    def save(self, **values) -> None:
        with self._lock:
            self.reload()
            self.store.set(**values)

    # -- 연결 --

    def connect(self, token: str, label: str, redirect: str) -> str:
        """개인 토큰으로 기기를 찾고 앱을 등록한다. 사용자가 허용할 주소를 돌려준다."""
        auth = {"headers": {"Authorization": f"Bearer {token}"}}
        devices = self._call("GET", "/v1/devices", **auth)["items"]
        same = [d for d in devices if (d.get("label") or d.get("name") or "").replace(" ", "") == label.replace(" ", "")]
        if len(same) != 1:
            names = ", ".join(str(d.get("label") or d.get("name")) for d in devices)
            raise SmartThingsError(f"'{label}' 기기가 {len(same)}개입니다. 보이는 기기: {names or '없음'}")
        self.store.set(device=same[0]["deviceId"], access=token, refresh=None, expires=None, told=False)
        if self.store.data.get("redirect") != redirect or not self.store.data.get("client_id"):
            made = self._call("POST", "/v1/smartapps", json={
                "appName": f"room-log-{secrets.token_hex(6)}", "displayName": "room log",
                "description": "room temperature log", "singleInstance": True, "appType": "API_ONLY",
                "classifications": ["CONNECTED_SERVICE"], "apiOnly": {}, "principalType": "LOCATION",
                "oauth": {"clientName": "room log", "scope": [SCOPE], "redirectUris": [redirect]},
            }, **auth)
            self.store.set(client_id=made["oauthClientId"], client_secret=made["oauthClientSecret"], redirect=redirect)
        state = secrets.token_urlsafe(24)
        self.store.set(state=state)
        return f"{API}/oauth/authorize?" + urlencode({
            "client_id": self.store.data["client_id"], "response_type": "code", "redirect_uri": redirect,
            "scope": SCOPE, "state": state})

    def allowed(self, code: str, state: str) -> bool:
        """사용자가 허용한 뒤 돌아온 요청. `state` 는 한 번만 쓴다."""
        with self._lock:
            want = self.reload().get("state")
            if not want or not hmac.compare_digest(want.encode(), state.encode()):
                return False
            self.store.set(state=None)
            self._token(grant_type="authorization_code", code=code, redirect_uri=self.store.data["redirect"])
            return True

    def _token(self, **form) -> None:
        d = self.store.data
        got = self._call("POST", "/oauth/token", data={"client_id": d["client_id"], **form},
                         auth=(d["client_id"], d["client_secret"]))
        self.store.set(access=got["access_token"], refresh=got["refresh_token"], told=False,
                       expires=self._now() + int(got.get("expires_in", 86400)))

    # -- 읽기 --

    def read(self) -> dict:
        with self._lock:
            d = self.reload()
            if d.get("refresh") and self._now() > d["expires"] - 3600:
                self._token(grant_type="refresh_token", refresh_token=d["refresh"])
            status = self._call("GET", f"/v1/devices/{d['device']}/status",
                                headers={"Authorization": f"Bearer {self.store.data['access']}"})
        main = status["components"]["main"]
        get = lambda capability, name: main.get(capability, {}).get(name) or {}
        temp = get("temperatureMeasurement", "temperature")
        humidity = get("relativeHumidityMeasurement", "humidity")
        return {"temp": temp.get("value"), "temp_at": local(temp.get("timestamp")),
                "humidity": humidity.get("value"), "humidity_at": local(humidity.get("timestamp")),
                "power": get("switch", "switch").get("value")}


def local(stamp: str | None) -> str:
    """스마트싱스가 준 측정 시각(UTC) → 한국 시각."""
    if not stamp:
        return ""
    return f"{dt.datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone(KST):%Y-%m-%dT%H:%M}"


FIELDS = ("at", "temp", "humidity", "power", "temp_at", "humidity_at")


def append(path: Path, row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="") as file:
        writer = csv.DictWriter(file, FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def report(path: Path, since: dt.datetime, until: dt.datetime) -> str | None:
    """시간마다 첫 기록 하나씩. 값이 언제 잰 것인지도 붙인다."""
    if not path.exists():
        return None
    hours: dict[str, dict] = {}
    with path.open(newline="") as file:
        for row in csv.DictReader(file):
            if f"{since:%Y-%m-%dT%H:%M}" <= row["at"] < f"{until:%Y-%m-%dT%H:%M}":
                hours.setdefault(row["at"][:13], row)
    if not hours:
        return None
    out = ["안방 온도 기록 (시각 · 온도 · 습도 · 온도가 마지막으로 바뀐 때)"]
    for row in hours.values():
        out.append(f"· {row['at'][11:]} {row['temp'] or '?'}℃ {row['humidity'] or '?'}% ({row['temp_at'][11:] or '모름'})"
                   + (" 에어컨 켜짐" if row["power"] == "on" else ""))
    return "\n".join(out)


class Recorder:
    def __init__(self, things: SmartThings, path: Path, tell=notify) -> None:
        self.things, self.path, self.tell = things, path, tell
        self._last: tuple | None = None

    def tick(self, now: dt.datetime) -> None:
        """자주 불러도 10분에 한 번(또는 새로 연결된 직후)만 읽는다."""
        with self.things._lock:
            data = self.things.reload()
        if not data.get("access"):
            return
        turn = (now.date(), now.hour, now.minute // EVERY, data["access"])
        if turn != self._last:
            self._last = turn
            self._record(now)
            self._last = (*turn[:3], self.things.store.data["access"])  # 갱신된 토큰으로 두 번 읽지 않는다
        slot = f"{now:%Y-%m-%d} {now.hour}"
        if now.hour in REPORT_HOURS and data.get("reported") != slot:
            self.things.save(reported=slot)
            if text := report(self.path, now - dt.timedelta(hours=13 if now.hour == 21 else 11), now):
                self.tell(text)

    def _record(self, now: dt.datetime) -> None:
        try:
            row = {"at": f"{now:%Y-%m-%dT%H:%M}", **self.things.read()}
        except Rejected as err:
            LOG.warning("스마트싱스 거절: %s", err)
            if not self.things.store.data.get("told"):
                self.things.save(told=True)
                self.tell("안방 온도 기록이 멈췄습니다. 스마트싱스 연결이 끊겼습니다. 다시 연결해야 합니다.")
            return
        except (SmartThingsError, KeyError, TypeError, ValueError) as err:
            LOG.warning("안방 온도를 읽지 못함: %s", err if isinstance(err, SmartThingsError) else type(err).__name__)
            return
        append(self.path, row)
        LOG.info("안방 %s℃ %s%% 전원 %s (온도 %s, 습도 %s 측정)",
                 row["temp"], row["humidity"], row["power"], row["temp_at"], row["humidity_at"])


def serve(things: SmartThings, tell=notify, port: int = PORT) -> ThreadingHTTPServer:
    """허용한 뒤 돌아오는 주소. Caddy 가 https 로 받아 넘겨준다."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            code, state = query.get("code", [""])[0], query.get("state", [""])[0]
            if url.path != "/callback" or not code or not state:
                return self._answer(404, "없는 주소입니다.")
            try:
                if not things.allowed(code, state):
                    return self._answer(403, "이미 썼거나 잘못된 링크입니다.")
            except (SmartThingsError, KeyError, TypeError, ValueError) as err:
                LOG.warning("연결 실패: %s", err if isinstance(err, SmartThingsError) else type(err).__name__)
                return self._answer(502, "연결하지 못했습니다. 처음부터 다시 해 주세요.")
            tell("스마트싱스 연결이 끝났습니다. 이제 안방 온도를 계속 기록합니다.")
            self._answer(200, "연결됐습니다. 이 창은 닫으셔도 됩니다.")

        def _answer(self, status: int, text: str) -> None:
            body = f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><p>{text}".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_) -> None:  # 주소에 든 코드를 기록에 남기지 않는다
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def open_store() -> Store:
    path = data_dir() / "smartthings.json"
    if not path.exists():
        path.touch(mode=0o600)
        path.write_text("{}")
    return Store(path)


def cmd_connect(config: dict) -> None:
    token = getpass.getpass("스마트싱스 개인 토큰 (화면에 안 보입니다): ").strip()
    try:
        link = SmartThings(open_store()).connect(token, config["room_device"], config["room_redirect"])
    except (SmartThingsError, KeyError, TypeError) as err:
        text = f"스마트싱스 연결 실패: {err if isinstance(err, SmartThingsError) else '모르는 답 ' + type(err).__name__}"
    else:
        text = ("안방 온도 기록을 시작했습니다. 지금 연결은 하루만 됩니다.\n"
                "계속 기록하려면 아래 링크를 눌러 삼성 계정으로 로그인하고 허용해 주세요.\n" + link)
    LOG.info("%s", text.split("https://")[0].strip())  # 링크는 남기지 않는다
    print(text)
    if not sys.stdin.isatty():
        notify(text)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command not in ("connect", "run"):
        sys.exit("사용법: climate.py connect | run")
    load_telegram()
    os.umask(0o077)
    if command == "connect":
        return cmd_connect(json.loads((data_dir() / "config.json").read_text()))
    recorder = Recorder(SmartThings(open_store()), data_dir() / "room.csv")
    serve(recorder.things)
    while True:
        recorder.tick(dt.datetime.now(KST))
        time.sleep(20)


if __name__ == "__main__":
    main()
