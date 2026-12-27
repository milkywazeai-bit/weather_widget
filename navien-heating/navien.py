"""나비엔 스마트 서버를 거쳐 NR-6x 보일러의 실내난방 온도를 읽고 바꾼다.

비공식이다. 요청 형식은 MIT 라이선스 프로젝트 navien_smart_ha
(https://github.com/ripe-avocado/navien_smart_ha, Copyright (c) 2026 Eui Young Jung)를
참고했다. 전문은 THIRD_PARTY_LICENSE 에 있다.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass

API = "https://nskr.naviensmartcontrol.com/api/v2.0"
LOGIN = "https://member.naviensmartcontrol.com"
IOT_HOST = "nskr-iot.naviensmartcontrol.com"
REGION = "ap-northeast-2"
USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2_1 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 APP_NAVIENSMART_IOS"
)
TIMEOUT = 30
SERVICE_BOILER = 100
MODEL_NR6X = "20"
MODE_INSIDE = 5
REQ_STATUS = ("status", "res", 16777219)
REQ_CONTROL = ("control", "res", 33554437)  # inside-heat


class NavienError(Exception):
    """다시 시도해 볼 만한 실패."""


class AuthError(NavienError):
    """로그인 거절. 5회 틀리면 계정이 잠기므로 자동으로 다시 시도하면 안 된다."""


@dataclass(frozen=True)
class State:
    mode: int
    setting: float

    @property
    def inside(self) -> bool:
        return self.mode == MODE_INSIDE


def parse_login(html: str) -> dict:
    if 'id="loginFailPopup" style="display:none;"' in html:
        raise AuthError("아이디 또는 비밀번호가 올바르지 않습니다.")
    if "passwordChg" in html:
        raise AuthError("비밀번호 변경 안내가 떴습니다. 앱에서 먼저 처리해 주세요.")
    for line in html.splitlines():
        if "var message = " in line:
            try:
                return json.loads(line[line.find("{") : line.rfind("}") + 1])
            except json.JSONDecodeError:
                continue
    raise AuthError("로그인 응답에서 토큰을 찾지 못했습니다.")


def signed_path(aws: dict, now: dt.datetime) -> str:
    """AWS IoT WebSocket SigV4 사전서명. 보안 토큰은 서명 뒤에 붙인다."""

    def enc(value: str) -> str:
        return urllib.parse.quote(value, safe="-_.~")

    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{day}/{REGION}/iotdevicegateway/aws4_request"
    query = "&".join(
        f"{enc(k)}={enc(v)}"
        for k, v in sorted(
            {
                "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
                "X-Amz-Credential": f"{aws['accessKeyId']}/{scope}",
                "X-Amz-Date": stamp,
                "X-Amz-SignedHeaders": "host",
            }.items()
        )
    )
    empty = hashlib.sha256(b"").hexdigest()
    canonical = f"GET\n/mqtt\n{query}\nhost:{IOT_HOST}\n\nhost\n{empty}"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = f"AWS4{aws['secretKey']}".encode()
    for part in (day, REGION, "iotdevicegateway", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    token = urllib.parse.quote(aws["sessionToken"], safe="")
    return f"/mqtt?{query}&X-Amz-Signature={signature}&X-Amz-Security-Token={token}"


def build_request(device: dict, client_id: str, request: tuple, now_ms: int,
                  mode: str | None = None, param: list | None = None) -> dict:
    name, response, command = request
    device_id, code = device["deviceId"], device["modelCode"]
    inner = {
        "macAddress": device_id[:12],
        "registerAt": str(now_ms),
        "additionalValue": device_id[12:16],
    }
    if mode is not None:
        inner["mode"] = mode
    inner.update(param=param or [], paramStr="", command=command, deviceType=int(code))
    return {
        "serviceCode": device["serviceCode"],
        "payload": {
            "protocolVersion": 1,
            "sessionID": str(now_ms),
            "clientID": f"mobile-{client_id}",
            "requestTopic": f"cmd/{code}/roomcon-{device_id[:12]}/{name}",
            "responseTopic": f"cmd/{code}/{device.get('mqttTopicKey')}/mobile-{client_id}/{response}",
            "request": inner,
        },
    }


class Boiler:
    """`with Boiler(id, pw) as b:` 한 번에 로그인부터 연결까지 한다.

    계정당 세션이 하나뿐이라 이때 휴대폰 앱이 로그아웃된다. 그래서 필요할 때만 연다.
    """

    def __init__(self, username: str, password: str) -> None:
        self._username, self._password = username, password
        self._mqtt = None
        self._status: dict = {}
        self._changed = threading.Condition()

    def __enter__(self) -> Boiler:
        try:
            self._login()
            self._connect()
        except (KeyError, IndexError, TypeError, ValueError, OSError) as err:
            self.__exit__()
            raise NavienError(f"서버 응답이 예상과 다릅니다: {type(err).__name__}") from err
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        if self._mqtt is not None:
            self._mqtt.disconnect()
            self._mqtt.loop_stop()
            self._mqtt = None

    # -- 로그인 --

    def _login(self) -> None:
        import requests

        self._http = requests.Session()
        self._http.headers["User-Agent"] = USER_AGENT
        try:
            resp = self._http.post(
                f"{LOGIN}/member/login",
                data={"username": self._username, "password": self._password},
                headers={"Origin": LOGIN, "Referer": f"{LOGIN}/member/login"},
                timeout=TIMEOUT,
            )
        except requests.RequestException as err:
            raise NavienError(f"로그인 서버에 연결하지 못했습니다: {type(err).__name__}") from err
        if resp.status_code >= 400:  # 서버 장애 · 접속 차단. 비밀번호 문제가 아니다
            raise NavienError(f"로그인 서버 오류 (HTTP {resp.status_code})")
        login = parse_login(resp.text)
        self._token = login["accessToken"]
        data = self._call("POST", "/users/secured-sign-in",
                          body={"userId": login["loginId"], "accountSeq": login["userSeq"]})
        self._user_seq, self._aws = data["userInfo"]["userSeq"], data["authInfo"]
        found = []
        for home in data.get("home") or []:
            listing = self._call("GET", "/devices", home=home["homeSeq"])
            found += [
                (home["homeSeq"], d) for d in listing.get("devices") or []
                if d.get("serviceCode") == SERVICE_BOILER and str(d.get("modelCode")) == MODEL_NR6X
            ]
        if len(found) != 1:
            raise NavienError(f"NR-6x 보일러가 정확히 1대여야 하는데 {len(found)}대입니다.")
        self._home, self.device = found[0]

    def _call(self, method: str, path: str, home: int | None = None, body: dict | None = None) -> dict:
        import requests

        params = None if home is None else {"homeSeq": home, "userSeq": self._user_seq}
        try:
            resp = self._http.request(method, API + path, params=params, json=body,
                                      headers={"Authorization": self._token}, timeout=TIMEOUT)
            payload = resp.json()
        except (requests.RequestException, ValueError) as err:
            raise NavienError(f"{path} 요청 실패: {type(err).__name__}") from err
        if not isinstance(payload, dict) or payload.get("code") != 200:
            code = payload.get("code") if isinstance(payload, dict) else "?"
            raise NavienError(f"{path} 실패 (code={code})")
        return payload.get("data") or {}

    # -- 상태 수신 --

    def _connect(self) -> None:
        import paho.mqtt.client as mqtt

        self._client_id = f"{uuid.uuid4()}-U{self._user_seq}"
        ready = threading.Event()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=self._client_id, transport="websockets")

        def on_connect(c, _u, _f, reason, _p):
            if not reason.is_failure:
                c.subscribe(f"{self._home}/smarttok/#")

        client.on_connect = on_connect
        client.on_subscribe = lambda *_: ready.set()
        client.on_message = lambda _c, _u, m: self._on_message(m.topic, m.payload)
        client.tls_set()
        client.ws_set_options(path=signed_path(self._aws, dt.datetime.now(dt.timezone.utc)))
        try:
            client.connect(IOT_HOST, 443, keepalive=60)
        except Exception as err:
            raise NavienError(f"상태 서버에 연결하지 못했습니다: {type(err).__name__}") from err
        self._mqtt = client
        client.loop_start()
        if not ready.wait(20):
            raise NavienError("상태 서버가 응답하지 않습니다.")

    def _on_message(self, topic: str, payload: bytes) -> None:
        if self.device["deviceId"] not in topic:
            return
        try:
            status = json.loads(payload)["payload"]["response"]["status"]
        except (ValueError, KeyError, TypeError):
            return
        if isinstance(status, dict):
            with self._changed:
                self._status.update(status)
                self._changed.notify_all()

    def _state(self) -> State | None:
        mode, raw = self._status.get("operationMode"), self._status.get("insideTemperatureSetting")
        return None if mode is None or raw is None else State(int(mode), float(raw) / 2)

    # -- 쓰는 쪽 --

    def _send(self, request: tuple, mode: str | None = None, param: list | None = None) -> None:
        body = build_request(self.device, self._client_id, request, int(time.time() * 1000), mode, param)
        self._call("POST", f"/devices/{self.device['deviceSeq']}/control", home=self._home, body=body)

    def read(self, wait: float = 20) -> State:
        """보일러에 새로 물어본다. 앞서 받은 값은 버리고 답을 기다린다."""
        with self._changed:
            self._status.clear()
        self._send(REQ_STATUS)
        with self._changed:
            if not self._changed.wait_for(lambda: self._state() is not None, wait):
                raise NavienError("보일러가 상태를 알려주지 않습니다 (전원·와이파이 확인).")
            return self._state()

    def set_inside(self, celsius: float) -> None:
        """실내난방 온도를 바꾸고, 보일러에 다시 물어 실제로 바뀐 것까지 확인한다."""
        self._send(REQ_CONTROL, "inside-heat", [float(round(celsius * 2))])  # NR-6x 는 ℃×2
        for _ in range(3):
            time.sleep(3)
            state = self.read()
            if state.inside and state.setting == celsius:
                return
        raise NavienError(f"{celsius:g}℃ 명령을 보냈지만 바뀌지 않았습니다.")
