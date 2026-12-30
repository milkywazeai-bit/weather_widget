import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heating import (KMA, KST, MODELS, Config, Controller, Forecast, Store, cmd_kma, kma_bases, kma_grid, night_of, parse_kma,
                     parse_models, run_minutes)
from navien import AuthError, Boiler, NavienError, State, build_request, parse_login, signed_path

def forecast(night, temp):
    """`temp` 가 숫자면 밤새 같은 기온, 함수면 21시부터 흐른 시간 → 기온."""
    first = dt.datetime.combine(night, dt.time(21))
    get = temp if callable(temp) else lambda _: temp
    return Forecast({f"{first + dt.timedelta(hours=n):%Y-%m-%dT%H:%M}": get(n) for n in range(13)}, {KMA: get(12)})


DEVICE = {"deviceId": "A1B2C3D4E5F60020", "modelCode": "20", "serviceCode": 100,
          "deviceSeq": 1, "mqttTopicKey": "key"}


class House:
    """앱 예약이 도는 가짜 보일러와 가짜 시계."""

    def __init__(self, start, config, app_lag=0):
        self.time, self.setting, self.mode, self.config = start, 20.0, 5, config
        self.app_lag, self.log, self.opens = dt.timedelta(seconds=app_lag), [], 0
        self.fail = lambda op, t: None  # 예외를 돌려주면 그 동작이 실패한다

    def now(self):
        return self.time

    def sleep(self, seconds):
        after = self.time + dt.timedelta(seconds=seconds)
        events = sorted((t + self.app_lag, v) for s in self.config.occurrences(self.time)
                        for t, v in ((s.start, 40.0), (s.end, 20.0)))
        for at, value in events:
            if self.time < at <= after:
                self._put(at, value)
        self.time = after

    def _put(self, at, value):
        if value != self.setting:
            self.log.append((at.strftime("%H:%M"), value))
        self.setting = value

    def _maybe_fail(self, op):
        if (err := self.fail(op, self.time)) is not None:
            raise err

    def __enter__(self):
        self.opens += 1
        self._maybe_fail("open")
        self.sleep(3)
        return self

    def __exit__(self, *_):
        pass

    def read(self):
        self._maybe_fail("read")
        return State(self.mode, self.setting)

    def set_inside(self, celsius):
        self._maybe_fail(f"set{celsius:g}")
        self._put(self.time, celsius)


class ControllerTest(unittest.TestCase):
    def make(self, low, at="2027-01-10T00:00", app_lag=0, slots=None):
        config = Config({"latitude": 0, "longitude": 0,
                         "slots": slots or [{"start": "00:10", "end": "00:20"},
                                            {"start": "03:00", "end": "03:20"},
                                            {"start": "20:00", "end": "20:40", "preheat": True}]})
        house = House(dt.datetime.fromisoformat(at).replace(tzinfo=KST), config, app_lag)
        self.told = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        return house, self.controller(house, low)

    def controller(self, house, low):
        return Controller(house.config, Store(self.path), lambda: house, lambda _c, night: forecast(night, low),
                          self.told.append, house.now, house.sleep)

    def test_cold_extends(self):
        for temp, off in ((-1, "00:25"), (-7, "00:30"), (-12, "00:35")):
            house, c = self.make(temp)
            c.step()
            self.assertEqual(house.log, [("00:10", 40), ("00:20", 20), ("00:20", 40), (off, 20)])

    def test_each_slot_follows_its_own_hour_and_latest_forecast(self):
        slots = [{"start": f"0{h}:00", "end": f"0{h}:10"} for h in (0, 3, 5, 6)]
        house, c = self.make(lambda n: -n, at="2027-01-10T23:50", slots=slots)  # 0시 -3, 3시 -6, 5시 -8, 6시 -9
        c.step()
        c.step()
        c._get_forecast = lambda _c, night: forecast(night, -15)  # 새벽에 예보가 바뀜
        c.step()

        def down(*_):
            raise NavienError("예보 없음")

        c._get_forecast = down  # 못 받으면 마지막 예보
        c.step()
        lines = [text for _, text in c.store.data["results"]["lines"]]
        self.assertEqual(lines, ["-3℃ 15분", "-6℃ 20분", "-15℃ 25분", "-15℃ 25분"])
        self.assertEqual([at for at, v in house.log if v == 20][1::2], ["00:15", "03:20", "05:25", "06:25"])

    def test_bitter_extends_even_if_app_off_is_late(self):
        house, c = self.make(-12, app_lag=50)
        c.step()
        self.assertEqual(house.log[-1], ("00:35", 20))
        self.assertEqual(house.setting, 20)

    def test_longer_app_slot_is_shortened(self):
        for low in (-0.1, -5):
            house, c = self.make(low, at="2027-01-10T02:00")
            c.step()
            self.assertEqual(house.log, [("03:00", 40), ("03:15", 20)])

    def test_app_slot_of_same_length_is_left_alone(self):
        house, c = self.make(-7, at="2027-01-10T02:00")
        c.step()
        self.assertEqual(house.opens, 0)

    def test_failed_shortening_falls_back_to_app(self):
        house, c = self.make(-1, at="2027-01-10T02:00")
        house.fail = lambda op, t: NavienError("x") if op == "set20" else None
        c.step()
        self.assertEqual(house.log[-1], ("03:20", 20))
        self.assertTrue(any("일찍 끄지 못했습니다" in t for t in self.told))

    def test_late_answer_to_early_off_counts_as_done(self):
        house, c = self.make(-1, at="2027-01-10T02:00")
        real = house.set_inside

        def lost_answer(value):
            real(value)
            raise NavienError("답이 없음")

        house.set_inside = lost_answer
        c.step()
        self.assertEqual(c.store.data["results"]["lines"][0][1], "-1℃ 15분")

    def test_warm_suppresses(self):
        for lag in (0, 60):
            house, c = self.make(6, app_lag=lag)
            c.step()
            self.assertEqual([v for _, v in house.log], [40, 20])
            self.assertLess(house.time.strftime("%H:%M"), "00:13")

    def test_preheat(self):
        for low, opens in ((6, True), (0, False), (-20, False)):
            house, c = self.make(low, at="2027-01-10T19:00")
            c.step()
            self.assertEqual(bool(house.opens), opens)

    def test_above_zero_rests_after_preheat_at_any_hour(self):
        house, c = self.make(lambda n: 3 if n != 6 else -1, at="2027-01-10T19:00")  # 새벽 3시만 영하
        for _ in range(3):
            c.step()
        self.assertEqual(house.log, [("20:00", 40), ("20:40", 20), ("00:10", 40), ("00:10", 20),
                                     ("03:00", 40), ("03:15", 20)])

    def test_manual_setting_is_respected(self):
        for low in (6, -7):
            house, c = self.make(low)
            house._put = lambda at, value: None
            house.setting = 24.0
            c.step()
            self.assertEqual(house.setting, 24)

    def test_powered_off_is_not_turned_on(self):
        house, c = self.make(-12)
        house.mode = 1
        house.set_inside = lambda _: self.fail("명령을 보내면 안 된다")
        c.step()

    def test_off_is_retried_until_it_works(self):
        house, c = self.make(-7)
        end = house.time + dt.timedelta(minutes=40)
        house.fail = lambda op, t: NavienError("x") if op == "set20" and t < end else None
        c.step()
        self.assertEqual(house.setting, 20)
        self.assertTrue(any("끄지 못하고" in t for t in self.told))
        self.assertIsNone(c.store.data["pending_off"])

    def test_unconfirmed_on_is_still_turned_off(self):
        house, c = self.make(-7)
        real = house.set_inside

        def lost_answer(value):
            real(value)
            if value == 40:
                raise NavienError("답이 없음")

        house.set_inside = lost_answer
        c.step()
        self.assertEqual(house.log[-1], ("00:30", 20))

    def test_crash_while_extended_turns_off_after_restart(self):
        house, c = self.make(-7)

        def crash(op, t):
            if op == "open" and t.strftime("%H:%M") == "00:30":
                raise KeyboardInterrupt

        house.fail = crash
        with self.assertRaises(KeyboardInterrupt):
            c.step()
        self.assertEqual(house.setting, 40)
        house.fail = lambda op, t: None
        self.controller(house, -7).finish_pending()
        self.assertEqual(house.setting, 20)

    def test_wrong_password_tries_once_only(self):
        house, c = self.make(-7)
        house.fail = lambda op, t: AuthError("틀림") if op == "open" else None
        for _ in range(4):
            c.step()
        self.assertEqual(house.opens, 1)
        self.assertEqual(sum("로그인 실패" in t for t in self.told), 1)

    def test_app_schedule_not_running_is_reported(self):
        """서버 명령 뒤 앱 예약이 멈추는 일이 생기면 '문제 없음'이라고 하면 안 된다."""
        house, c = self.make(-1, at="2027-01-10T02:00")
        house._put = lambda at, value: None
        c.step()
        self.assertIn("⚠️ 앱 예약이 켜지지 않음", self.told[-1])

    def test_manual_change_is_reported_and_leaves_nothing_pending(self):
        house, c = self.make(-7)
        real = house.set_inside

        def lost_then_manual(value):
            real(value)
            house.setting = 24.0
            raise NavienError("답이 없음")

        house.set_inside = lost_then_manual
        c.step()
        self.assertIsNone(c.store.data["pending_off"])
        self.assertIn("직접 조작", c.store.data["results"]["lines"][0][1])

    def test_no_forecast_leaves_app_alone(self):
        house, c = self.make(-1)

        def broken(*_):
            raise NavienError("예보 없음")

        c._get_forecast = broken
        c.step()
        self.assertEqual(house.opens, 0)
        self.assertEqual(len(self.told), 1)

    def test_steps_do_not_repeat_and_decide_once_per_night(self):
        house, c = self.make(-1, at="2027-01-10T19:00")
        for _ in range(3):
            c.step()
        self.assertEqual(c.store.data["done"][:16], "2027-01-11T03:00")
        self.assertEqual(len(self.told), 2)  # 밤 계획 + 아침 결과
        self.assertEqual(self.told[0].splitlines()[:4], ["오늘 밤 예상 최저 -1℃ (기상청 동네예보 -1)", "· 20:00 예열 → 40분",
                                                         "· 00:10 -1℃ → 15분", "· 03:00 -1℃ → 15분"])
        self.assertEqual(self.told[1].splitlines(), ["밤사이 결과: 문제 없음", "· 20:00 예열 40분 (앱 예약)",
                                                     "· 00:10 -1℃ 15분", "· 03:00 -1℃ 15분"])
        self.assertGreaterEqual(house.time.strftime("%H:%M"), "03:25")

    def test_fallback_is_marked_and_past_hours_are_kept(self):
        house, c = self.make(-1, at="2027-01-10T19:00")
        c.step()
        late = {f"2027-01-11T0{h}:00": -7.0 for h in range(10)}
        c._get_forecast = lambda *_: Forecast(late, {"유럽": -7.0})
        c.step()
        self.assertEqual(c.store.data["forecast"]["temps"]["2027-01-10T21:00"], -1)
        self.assertEqual(c.store.data["results"]["lines"][-1], ["00:10", "(예비 예보) -7℃ 20분"])

    def test_upgrade_in_the_middle_of_a_night(self):
        house, c = self.make(-1, at="2027-01-11T00:05")
        c.store.set(night="2027-01-10", low=-5.2, done="2027-01-10T20:00:00+09:00",
                    results={"night": "2027-01-10", "lines": [["20:00", None]]})
        good = c._get_forecast

        def broken(*_):
            raise NavienError("예보 없음")

        c._get_forecast = broken
        c.step()
        c._get_forecast = good
        c.step()
        self.assertEqual(house.log[-1], ("03:15", 20))
        self.assertIn("· 20:00 앱 예약에 맡김", self.told[-1])

    def test_summary_flags_trouble_and_starts_fresh_each_night(self):
        house, c = self.make(-1, at="2027-01-10T19:00")
        house.fail = lambda op, t: NavienError("x") if t.day == 11 else None
        for _ in range(3):
            c.step()
        self.assertIn("문제가 있었습니다", self.told[-1])
        self.assertEqual(self.told[-1].count("실패"), 2)
        house.fail = lambda op, t: None
        for _ in range(3):
            c.step()
        self.assertEqual(self.told[-1].splitlines(), ["밤사이 결과: 문제 없음", "· 20:00 예열 40분 (앱 예약)",
                                                      "· 00:10 -1℃ 15분", "· 03:00 -1℃ 15분"])


class PureTest(unittest.TestCase):
    def test_bands(self):
        for low, minutes in ((5, 0), (3, 0), (2.9, 10), (0, 10), (-0.1, 15), (-5, 15), (-5.1, 20), (-10, 20), (-10.1, 25)):
            self.assertEqual(run_minutes(low), minutes, low)

    def test_night(self):
        self.assertEqual(night_of(dt.datetime(2027, 1, 10, 21, 30)), night_of(dt.datetime(2027, 1, 11, 7, 10)))

    def test_forecast_is_median_of_models(self):
        start = dt.datetime(2027, 1, 10)
        times = [(start + dt.timedelta(hours=h)).isoformat(timespec="minutes") for h in range(48)]
        hourly = {"time": times}
        for model, temp in zip(MODELS, (-9.0, -4.0, -3.0, -5.0)):
            hourly[f"temperature_2m_{model}"] = [-30.0] * 21 + [temp] * 13 + [-30.0] * 14  # 그 밤 밖은 안 본다
        hourly["temperature_2m_kma_seamless"][25] = -11.0
        f = parse_models({"hourly": hourly}, start.date())
        self.assertEqual((f.low, f.lows["한국"], len(f.temps)), (-4.5, -11.0, 13))
        hourly["temperature_2m_kma_seamless"][30:] = [None] * 18  # 빠진 시각은 나머지 기관으로 정한다
        f = parse_models({"hourly": hourly}, start.date())
        self.assertEqual((f.temps["2027-01-11T05:00"], f.temps["2027-01-11T06:00"]), (-4.5, -4.0))
        self.assertEqual(f.lows["한국"], -11.0)
        with self.assertRaises(ValueError):
            parse_models({"hourly": {"time": times}}, start.date())

    def test_kma(self):
        self.assertEqual(kma_grid(37.5665, 126.978), (60, 127))  # 기상청 표의 서울
        at = lambda text: dt.datetime.fromisoformat("2027-01-" + text).replace(tzinfo=KST)
        for now, base in (("10T21:30", "10T20:00"), ("11T00:10", "10T23:00"), ("11T02:05", "10T23:00"),
                          ("11T02:10", "11T02:00"), ("11T01:20", "10T23:00"), ("11T06:00", "11T05:00")):
            self.assertEqual(kma_bases(at(now))[0], at(base), now)
        item = lambda h: {"category": "TMP", "fcstDate": f"202701{10 + h // 24}", "fcstTime": f"{h % 24:02}00",
                          "fcstValue": str(-(h % 24))}
        body = lambda first, code="00": {"response": {"header": {"resultCode": code}, "body": {"items": {"item": [
            {"category": "SKY", "fcstDate": "20270111", "fcstTime": "0000", "fcstValue": "1"},
            *map(item, range(first, 40))]}}}}
        night = dt.date(2027, 1, 10)
        f = parse_kma(body(24), night, at("11T00:10"))
        self.assertEqual((min(f.temps), max(f.temps), f.low), ("2027-01-11T00:00", "2027-01-11T09:00", -9))
        self.assertEqual(f.at(at("11T07:10")), -7.2)
        for payload in (body(26), body(24, "03")):  # 지금 시각이 없음 · 자료 없음
            with self.assertRaises(ValueError):
                parse_kma(payload, night, at("11T00:10"))

    def test_bad_key_does_not_replace_a_working_one(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"HEATING_DIR": tmp}), \
                patch("heating.notify"), patch("builtins.print"):
            path = Path(tmp) / "kma.key"
            for key, works, kept in (("a", False, "a"), ("b", True, "b"), ("c", False, "b")):
                with patch("getpass.getpass", return_value=key), patch("heating.fetch_kma") as fetch:
                    fetch.side_effect = None if works else NavienError("HTTP 403")
                    fetch.return_value = forecast(night_of(dt.datetime.now(KST) + dt.timedelta(hours=3)), -1)
                    cmd_kma(Config({"latitude": 0, "longitude": 0, "slots": []}))
                self.assertEqual(path.read_text(), kept)

    def test_between_hours(self):
        f = forecast(dt.date(2027, 1, 10), lambda n: -n)
        self.assertEqual(f.at(dt.datetime(2027, 1, 11, 0, 0, tzinfo=KST)), -3)
        self.assertEqual(f.at(dt.datetime(2027, 1, 11, 0, 30, tzinfo=KST)), -3.5)

    def test_protocol(self):
        body = build_request(DEVICE, "cid", ("control", "res", 33554437), 1, "inside-heat", [80.0])
        self.assertEqual(body["payload"]["requestTopic"], "cmd/20/roomcon-A1B2C3D4E5F6/control")
        self.assertEqual(body["payload"]["request"]["param"], [80.0])
        self.assertEqual(body["payload"]["request"]["additionalValue"], "0020")
        self.assertEqual(parse_login('x\n var message = {"accessToken":"t"};')["accessToken"], "t")
        with self.assertRaises(AuthError):
            parse_login('<div id="loginFailPopup" style="display:none;">')
        b = Boiler("", "")
        b.device = DEVICE
        message = {"payload": {"response": {"status": {"operationMode": 5, "insideTemperatureSetting": 80}}}}
        b._on_message("1/smarttok/A1B2C3D4E5F60020", json.dumps(message).encode())
        self.assertEqual(b._state(), State(5, 40.0))

    def test_unexpected_server_answer_is_retryable(self):
        b = Boiler("", "")
        b._login = lambda: {}["authInfo"]
        with self.assertRaises(NavienError):
            b.__enter__()


if __name__ == "__main__":
    unittest.main()
