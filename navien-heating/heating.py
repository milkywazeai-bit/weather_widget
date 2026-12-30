#!/usr/bin/env python3
"""그 시각 예상 기온에 따라 나비엔 앱의 주간예약 가동 시간을 늘리거나 줄이거나 막는다.

앱 예약은 그대로 둔다. 이 프로그램이 멈춰도 보일러는 앱 예약대로 돈다.
"""

from __future__ import annotations

import datetime as dt
import getpass
import json
import logging
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from navien import AuthError, Boiler, NavienError

KST = ZoneInfo("Asia/Seoul")
LOG = logging.getLogger("heating")
LAG = dt.timedelta(seconds=20)       # 앱 예약이 먼저 실행되도록 기다리는 시간
APP_GRACE = dt.timedelta(minutes=3)  # 앱 예약이 늦게 들어오는 것을 봐주는 시간
KMA = "기상청 동네예보"
MODELS = {"kma_seamless": "한국", "ecmwf_ifs025": "유럽", "gfs_seamless": "미국", "ukmo_seamless": "영국"}


@dataclass(frozen=True)
class Slot:
    start: dt.datetime
    end: dt.datetime
    preheat: bool


class Config:
    def __init__(self, raw: dict) -> None:
        self.lat, self.lon = float(raw["latitude"]), float(raw["longitude"])
        self.on, self.off = float(raw.get("on_celsius", 40)), float(raw.get("off_celsius", 20))
        self.slots = []
        for item in raw["slots"]:
            start, end = dt.time.fromisoformat(item["start"]), dt.time.fromisoformat(item["end"])
            if end <= start:
                raise ValueError(f"예약 {item['start']}: 끝이 시작보다 늦어야 합니다.")
            self.slots.append((start, end, bool(item.get("preheat"))))
        self.slots.sort()

    def occurrences(self, now: dt.datetime) -> list[Slot]:
        days = [now.date() + dt.timedelta(days=n) for n in (-1, 0, 1, 2)]
        return [
            Slot(dt.datetime.combine(d, s, KST), dt.datetime.combine(d, e, KST), p)
            for d in days for s, e, p in self.slots
        ]


def run_minutes(temp: float) -> int:
    """그 시각 예상 기온 → 1회 가동 시간(분). 경계값은 덜 추운 쪽에 든다."""
    if temp >= 3:
        return 0
    if temp >= 0:
        return 10
    if temp >= -5:
        return 15
    if temp >= -10:
        return 20
    return 25


def night_of(when: dt.datetime) -> dt.date:
    """정오를 기준으로 나눈 '밤'. 저녁과 이어지는 새벽이 같은 날짜로 묶인다."""
    return (when - dt.timedelta(hours=12)).date()


@dataclass(frozen=True)
class Forecast:
    temps: dict[str, float]  # "2027-01-10T21:00" → 여러 기관의 중간값
    lows: dict[str, float]   # 출처 → 그 밤의 최저

    @property
    def low(self) -> float:
        return min(self.temps.values())

    def at(self, when: dt.datetime) -> float:
        """정시 사이는 직선으로 잇는다."""
        hour = when.replace(minute=0, second=0, microsecond=0, tzinfo=None)
        first = self.temps[f"{hour:%Y-%m-%dT%H:%M}"]
        if not when.minute:
            return first
        second = self.temps[f"{hour + dt.timedelta(hours=1):%Y-%m-%dT%H:%M}"]
        return round(first + (second - first) * when.minute / 60, 1)


def night_hours(night: dt.date) -> list[str]:
    """그날 21시부터 다음 날 09시까지."""
    first = dt.datetime.combine(night, dt.time(21))
    return [f"{first + dt.timedelta(hours=n):%Y-%m-%dT%H:%M}" for n in range(13)]


def parse_models(payload: dict, night: dt.date) -> Forecast:
    """시각마다 값이 있는 기관들의 중간값."""
    hourly, hours = payload["hourly"], night_hours(night)
    found = {}
    for model, name in MODELS.items():
        table = dict(zip(hourly["time"], hourly.get(f"temperature_2m_{model}") or []))
        values = {hour: table[hour] for hour in hours if table.get(hour) is not None}
        if values:
            found[name] = values
    temps = {}
    for hour in hours:
        values = [v[hour] for v in found.values() if hour in v]
        if not values:
            raise ValueError("그 밤의 예보가 부족합니다.")
        temps[hour] = round(statistics.median(values), 1)
    return Forecast(temps, {name: min(values.values()) for name, values in found.items()})


def fetch_models(config: Config, night: dt.date) -> Forecast:
    import requests

    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": config.lat, "longitude": config.lon, "hourly": "temperature_2m",
                "models": ",".join(MODELS), "timezone": "Asia/Seoul",
                "start_date": night.isoformat(),
                "end_date": (night + dt.timedelta(days=1)).isoformat(),
            },
            timeout=30,
        )
        resp.raise_for_status()
        return parse_models(resp.json(), night)
    except (requests.RequestException, ValueError, KeyError, TypeError) as err:
        raise NavienError(f"날씨 예보를 받지 못했습니다: {type(err).__name__}") from err


def kma_grid(lat: float, lon: float) -> tuple[int, int]:
    """위경도 → 기상청 5km 격자 (기상청 활용가이드의 람베르트 정각원추도법)."""
    rad = math.radians
    tan = lambda deg: math.tan(math.pi / 4 + rad(deg) / 2)
    n = math.log(math.cos(rad(30)) / math.cos(rad(60))) / math.log(tan(60) / tan(30))
    scale = 6371.00877 / 5 * tan(30) ** n * math.cos(rad(30)) / n
    radius, angle = scale / tan(lat) ** n, rad(lon - 126) * n
    return (int(radius * math.sin(angle) + 43 + 0.5),
            int(scale / tan(38) ** n - radius * math.cos(angle) + 136 + 0.5))


def kma_bases(now: dt.datetime) -> list[dt.datetime]:
    """이미 나왔을 최근 발표 둘. 02시부터 3시간마다, 10분쯤 뒤에 올라온다."""
    last = (now - dt.timedelta(minutes=10)).replace(minute=0, second=0, microsecond=0)
    last -= dt.timedelta(hours=(last.hour - 2) % 3)
    return [last, last - dt.timedelta(hours=3)]


def parse_kma(payload: dict, night: dt.date, now: dt.datetime) -> Forecast:
    """발표 뒤의 시각만 들어 있으므로, 지금부터 그 밤이 끝날 때까지 다 있는지 본다."""
    header = payload["response"]["header"]
    if header["resultCode"] != "00":
        raise ValueError(f"기상청 응답 {header['resultCode']}")
    table = {}
    for item in payload["response"]["body"]["items"]["item"]:
        if item["category"] == "TMP":
            at = dt.datetime.strptime(item["fcstDate"] + item["fcstTime"], "%Y%m%d%H%M")
            table[f"{at:%Y-%m-%dT%H:%M}"] = float(item["fcstValue"])
    hours = night_hours(night)
    temps = {hour: table[hour] for hour in hours if hour in table and -50 < table[hour] < 50}
    if not temps or any(hour not in temps for hour in hours if hour >= f"{now:%Y-%m-%dT%H:00}"):
        raise ValueError("그 밤의 예보가 부족합니다.")
    return Forecast(temps, {KMA: min(temps.values())})


def fetch_kma(config: Config, night: dt.date, key: str, now: dt.datetime) -> Forecast:
    import requests

    nx, ny = kma_grid(config.lat, config.lon)
    reason = ""
    for base in kma_bases(now):
        try:
            resp = requests.get(
                "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst",
                params={
                    "serviceKey": key, "dataType": "JSON", "numOfRows": 1000, "pageNo": 1,
                    "base_date": f"{base:%Y%m%d}", "base_time": f"{base:%H%M}", "nx": nx, "ny": ny,
                },
                timeout=20,
            )
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            return parse_kma(resp.json(), night, now)
        except requests.RequestException as err:
            reason = type(err).__name__  # 오류 글에는 인증키가 든 주소가 있어 이름만 남긴다
        except (ValueError, KeyError, TypeError) as err:
            reason = "인증키가 아직 안 되거나 틀림" if isinstance(err, requests.JSONDecodeError) else str(err)
    raise NavienError(f"기상청 동네예보를 받지 못했습니다: {reason}")


def fetch_forecast(config: Config, night: dt.date) -> Forecast:
    """기상청 동네예보를 쓰고, 인증키가 없거나 못 받으면 여러 기관의 중간값을 쓴다."""
    path = data_dir() / "kma.key"
    if path.exists():
        try:
            return fetch_kma(config, night, path.read_text().strip(), dt.datetime.now(KST))
        except NavienError as err:
            LOG.warning("%s 예비 예보를 씁니다.", err)
    return fetch_models(config, night)


def plan(slot: Slot, forecast: Forecast) -> int:
    """이 예약을 몇 분 돌릴지. 0 이면 쉰다."""
    if slot.preheat:  # 집을 처음 데우는 예약은 밤 최저기온으로 정하고, 길이는 앱에 적힌 그대로 둔다
        return 0 if forecast.low >= 5 else int((slot.end - slot.start).total_seconds() // 60)
    return run_minutes(forecast.at(slot.start))


def describe(forecast: Forecast, config: Config, after: dt.datetime) -> str:
    """`after` 부터 그 밤이 끝날 때까지의 계획."""
    out = [f"오늘 밤 예상 최저 {forecast.low:g}℃ (" +
           " · ".join(f"{name} {low:g}" for name, low in forecast.lows.items()) + ")"]
    for slot in sorted(config.occurrences(after), key=lambda s: s.start):
        if slot.start >= after and night_of(slot.start) == night_of(after):
            minutes = plan(slot, forecast)
            temp = "예열" if slot.preheat else f"{forecast.at(slot.start):g}℃"
            out.append(f"· {slot.start:%H:%M} {temp} → " + (f"{minutes}분" if minutes else "쉼"))
    return "\n".join([*out, "예약마다 예보를 새로 받아 바뀔 수 있습니다."])


class Store:
    """재시작해도 잊으면 안 되는 것만 파일에 둔다."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def set(self, **values) -> None:
        self.data.update(values)
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data))
        temp.replace(self._path)


def notify(text: str) -> bool:
    LOG.info("알림: %s", text)
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    import requests

    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": f"[보일러] {text}"}, timeout=15).raise_for_status()
        return True
    except requests.RequestException as err:
        LOG.warning("텔레그램 전송 실패: %s", type(err).__name__)  # 주소에 토큰이 있어 내용은 안 남긴다
        return False


class Controller:
    def __init__(self, config, store, open_boiler, get_forecast=fetch_forecast, tell=notify,
                 now=lambda: dt.datetime.now(KST), sleep=time.sleep) -> None:
        self.config, self.store, self._open = config, store, open_boiler
        self._get_forecast, self.tell, self.now, self._sleep = get_forecast, tell, now, sleep

    def sleep_until(self, when: dt.datetime) -> None:
        while (left := (when - self.now()).total_seconds()) > 0:
            self._sleep(min(left, 60))

    def session(self):
        if self.store.data.get("auth_blocked"):
            raise AuthError("로그인이 거절된 뒤로 멈춰 있습니다. setup 을 다시 실행해 주세요.")
        return self._open()

    def _failed(self, err: NavienError) -> None:
        LOG.warning("%s", err)
        if isinstance(err, AuthError):
            if not self.store.data.get("auth_blocked"):
                self.store.set(auth_blocked=True)
                self.tell(f"로그인 실패: {err} 계정 잠김을 막으려고 자동 제어를 멈췄습니다. 앱 예약은 그대로 돕니다.")
            raise err

    # -- 예보 --

    def forecast_for(self, slot: Slot) -> Forecast:
        """예약마다 새로 받는다. 못 받으면 그 밤에 마지막으로 받은 것을 쓴다."""
        night = night_of(slot.start)
        known = self.store.data.get("night") == night.isoformat() and "forecast" in self.store.data
        try:
            forecast = self._get_forecast(self.config, night)
        except NavienError as err:
            if not known:
                raise
            LOG.warning("%s 앞서 받은 예보를 씁니다.", err)
            return Forecast(**self.store.data["forecast"])
        if known:  # 동네예보에는 지난 시각이 없어 앞서 받은 것으로 채운다
            forecast = Forecast({**self.store.data["forecast"]["temps"], **forecast.temps}, forecast.lows)
        self.store.set(night=night.isoformat(), forecast=asdict(forecast))
        if not known:
            text = describe(forecast, self.config, slot.start)
            if self.store.data.get("auth_blocked"):
                text += "\n⚠️ 로그인 문제로 자동 제어가 멈춰 있어 앱 예약대로만 돕니다."
            self.tell(text)
        return forecast

    # -- 예약 한 칸 --

    def handle(self, slot: Slot) -> str:
        """이 예약을 처리하고 한 일을 한 줄로 돌려준다."""
        forecast = self.forecast_for(slot)
        minutes = plan(slot, forecast)
        until = slot.start + dt.timedelta(minutes=minutes)
        label = "예열 " if slot.preheat else f"{forecast.at(slot.start):g}℃ "
        if KMA not in forecast.lows:
            label = "(예비 예보) " + label
        if minutes == 0:
            return label + self.turn_off_early(slot, slot.start + LAG, "쉼")
        if until < slot.end:
            return label + self.turn_off_early(slot, until, f"{minutes}분")
        if until > slot.end:
            return label + self.extend(slot, until, f"{minutes}분")
        return label + f"{minutes}분 (앱 예약)"

    def turn_off_early(self, slot: Slot, at: dt.datetime, done: str) -> str:
        """앱의 끄기 예약보다 먼저 `at` 에 끈다. 따뜻한 날은 켜지자마자 끈다."""
        self.sleep_until(at)
        seen_on = False
        while self.now() < slot.end:
            try:
                with self.session() as boiler:
                    state = boiler.read()
                    if not state.inside or state.setting not in (self.config.on, self.config.off):
                        LOG.info("직접 조작한 상태라 건드리지 않습니다: %s", state)
                        self.store.set(pending_off=None)
                        return "직접 조작한 상태라 그대로 둠"
                    if self.now() >= slot.end:
                        break  # 앱이 스스로 껐을 시각이라 우리가 껐는지 가릴 수 없다
                    if state.setting == self.config.on:
                        seen_on = True
                        boiler.set_inside(self.config.off)
                        LOG.info("%s 가동을 일찍 껐습니다.", f"{slot.start:%H:%M}")
                        return done
                    if seen_on:
                        return done  # 앞서 보낸 명령이 답만 늦었다
                    if self.now() > slot.start + APP_GRACE:
                        return "쉼" if at < slot.start + APP_GRACE else "⚠️ 앱 예약이 켜지지 않음"
            except NavienError as err:
                self._failed(err)
            self._sleep(30)
        self.tell(f"{slot.start:%H:%M} 가동을 일찍 끄지 못했습니다. 앱 예약대로 돌았습니다.")
        return "⚠️ 일찍 끄기 실패"

    def extend(self, slot: Slot, until: dt.datetime, done: str) -> str:
        """추운 날. 앱 예약이 끈 직후 다시 켰다가 `until` 에 끈다."""
        self.sleep_until(slot.end + LAG)
        while self.now() < until - dt.timedelta(minutes=1):
            try:
                with self.session() as boiler:
                    state = boiler.read()
                    if not state.inside or state.setting not in (self.config.on, self.config.off):
                        LOG.info("직접 조작한 상태라 건드리지 않습니다: %s", state)
                        self.store.set(pending_off=None)
                        return "직접 조작한 상태라 그대로 둠"
                    if state.setting == self.config.off:
                        # 켜기 전에 적는다. 도중에 죽어도 다시 켜질 때 끄기부터 한다.
                        self.store.set(pending_off=until.isoformat())
                        boiler.set_inside(self.config.on)
                        LOG.info("%s 까지 연장합니다.", f"{until:%H:%M}")
                        break
                    # 아직 켜져 있다 — 앱의 끄기 예약이 늦는 중이다. 끄기는 우리가 책임진다.
                    self.store.set(pending_off=until.isoformat())
            except NavienError as err:
                self._failed(err)
            self._sleep(20)
        else:
            if not self.store.data.get("pending_off"):
                self.tell(f"{slot.start:%H:%M} 연장에 실패했습니다. 원래 예약만큼만 돌았습니다.")
                return "⚠️ 늘리기 실패"
        return done if self.finish_pending() else "⚠️ 제때 끄지 못함"

    def finish_pending(self) -> bool:
        """켜 둔 것을 끈다. 다음 예약 직전까지 포기하지 않는다. 제때 껐으면 True."""
        pending = self.store.data.get("pending_off")
        if not pending:
            return True
        until = dt.datetime.fromisoformat(pending)
        self.sleep_until(until)
        give_up = min(s.start for s in self.config.occurrences(until) if s.start > until)
        give_up -= dt.timedelta(minutes=1)
        tries = 0
        while self.now() < give_up:
            try:
                with self.session() as boiler:
                    state = boiler.read()
                    if state.inside and state.setting == self.config.on:
                        boiler.set_inside(self.config.off)
                self.store.set(pending_off=None)
                if tries >= 5:
                    self.tell("늦었지만 끄기에 성공했습니다.")
                return tries < 5
            except AuthError as err:
                self.store.set(pending_off=None)
                self.tell("연장한 난방을 끄지 못했습니다. 앱에서 직접 20℃로 내려 주세요!")
                self._failed(err)
            except NavienError as err:
                self._failed(err)
            tries += 1
            if tries == 5:
                self.tell("연장한 난방을 끄지 못하고 있습니다. 계속 시도하지만 앱에서 확인해 주세요!")
            self._sleep(30 if tries < 10 else 300)
        self.store.set(pending_off=None)
        return False

    # -- 아침 결과 --

    def record(self, slot: Slot, result: str) -> None:
        night = night_of(slot.start).isoformat()
        saved = self.store.data.get("results") or {}
        lines = saved.get("lines", []) if saved.get("night") == night else []
        self.store.set(results={"night": night, "lines": [*lines, [f"{slot.start:%H:%M}", result]]})

    def summarize(self) -> None:
        # 예전 버전은 앱에 맡긴 예약을 null 로 적었다
        lines = [(at, text or "앱 예약에 맡김") for at, text in self.store.data["results"]["lines"]]
        bad = any("⚠️" in text for _, text in lines)
        out = ["밤사이 결과: " + ("⚠️ 문제가 있었습니다" if bad else "문제 없음")]
        out += [f"· {at} {text}" for at, text in lines]
        self.tell("\n".join(out))

    # -- 반복 --

    def next_slot(self) -> Slot:
        now, done = self.now(), self.store.data.get("done", "")
        return min(
            (s for s in self.config.occurrences(now)
             if s.end > now and (not done or s.start > dt.datetime.fromisoformat(done))),
            key=lambda s: s.start,
        )

    def step(self) -> None:
        slot = self.next_slot()
        self.sleep_until(slot.start + LAG)
        self.store.set(done=slot.start.isoformat())
        try:
            result = self.handle(slot)
        except AuthError:
            result = "⚠️ 로그인 문제로 앱 예약대로 돎"  # 이미 알렸다
        except NavienError as err:
            result = "⚠️ 처리 실패, 앱 예약대로 돎"
            self.tell(f"{slot.start:%H:%M} 처리 실패: {err} 앱 예약대로 돕니다.")
        self.record(slot, result)
        if night_of(self.next_slot().start) != night_of(slot.start):  # 그 밤의 마지막 예약
            self.sleep_until(slot.end + dt.timedelta(minutes=5))
            self.summarize()

    def run(self) -> None:
        try:
            self.finish_pending()
        except AuthError:
            pass
        while True:
            self.step()


# -- 명령 --------------------------------------------------------------------


def data_dir() -> Path:
    return Path(os.environ.get("HEATING_DIR", Path(__file__).parent))


def load_account() -> tuple[str, str]:
    try:
        raw = json.loads((data_dir() / "account.json").read_text())
    except FileNotFoundError:
        sys.exit("계정이 없습니다. 먼저 setup 을 실행해 주세요.")
    return raw["username"], raw["password"]


def cmd_setup() -> None:
    username = input("나비엔 스마트 아이디: ").strip()
    password = getpass.getpass("비밀번호 (화면에 안 보입니다): ")
    with Boiler(username, password) as boiler:  # 되는 것만 저장한다
        print("로그인 성공. 지금 상태:", boiler.read())
    path = data_dir() / "account.json"
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump({"username": username, "password": password}, file)
    Store(data_dir() / "state.json").set(auth_blocked=False)


def cmd_test() -> None:
    """온도를 1℃ 바꿨다가 되돌린다."""
    with Boiler(*load_account()) as boiler:
        before = boiler.read()
        print("지금:", before)
        if not before.inside:
            sys.exit("실내난방 모드가 아니라 시험하지 않습니다.")
        trial = before.setting + (1 if before.setting < 30 else -1)
        try:
            boiler.set_inside(trial)
            print(f"{trial:g}℃ 로 바뀐 것을 확인했습니다.")
        finally:
            boiler.set_inside(before.setting)
            print(f"{before.setting:g}℃ 로 되돌렸습니다.")


def load_telegram() -> None:
    """systemd 밖에서 실행해도 알림 설정을 읽는다."""
    path = data_dir() / "telegram.env"
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID"):
                os.environ.setdefault(key, value.strip())


def cmd_forecast(config: Config) -> None:
    now = dt.datetime.now(KST)
    print(describe(fetch_forecast(config, night_of(now)), config, now))


def save_key(path: Path, key: str) -> None:
    path.touch(mode=0o600)
    path.write_text(key)


def cmd_kma(config: Config) -> None:
    key = unquote(getpass.getpass("기상청 단기예보 인증키 (화면에 안 보입니다): ").strip())
    if not key:
        sys.exit("입력이 없습니다.")
    path = data_dir() / "kma.key"
    now = dt.datetime.now(KST)
    night = night_of(now + dt.timedelta(hours=3))  # 아침 9시가 넘었으면 다음 밤
    try:
        forecast = fetch_kma(config, night, key, now)
    except NavienError as err:
        if path.exists():  # 되던 키를 안 되는 키로 덮어쓰지 않는다
            text = f"새 인증키가 안 되어 쓰던 키를 그대로 둡니다. {err}"
        else:
            save_key(path, key)
            text = f"인증키를 저장했습니다. 그런데 {err}\n새 인증키는 조금 뒤에 되기도 합니다. 그동안은 예비 예보로 돕니다."
    else:
        save_key(path, key)
        text = "인증키를 저장했고 예보가 잘 받아집니다.\n" + describe(
            forecast, config, max(now, dt.datetime.combine(night, dt.time(12), KST)))
    print(text)
    if not sys.stdin.isatty():  # 터미널이 아니라 다른 프로그램이 넣어 준 것이면 알림으로 답한다
        notify(text)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command not in ("setup", "kma", "status", "test", "forecast", "notify", "run"):
        sys.exit("사용법: heating.py setup | kma | status | test | forecast | notify | run")
    load_telegram()
    try:
        if command == "setup":
            return cmd_setup()
        if command == "status":
            with Boiler(*load_account()) as boiler:
                return print(boiler.read())
        if command == "test":
            return cmd_test()
        if command == "notify":
            return print("보냈습니다." if notify("알림이 연결됐습니다. 밤에는 계획, 아침에는 결과를 보내 드립니다.")
                         else "보내지 못했습니다.")
        config = Config(json.loads((data_dir() / "config.json").read_text()))
        if command == "kma":
            return cmd_kma(config)
        if command == "forecast":
            return cmd_forecast(config)
        account = load_account()
        Controller(config, Store(data_dir() / "state.json"), lambda: Boiler(*account)).run()
    except NavienError as err:
        sys.exit(str(err))


if __name__ == "__main__":
    main()
