import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from heating import KST, Config, Controller, Store, night_low, night_of, run_minutes
from navien import AuthError, Boiler, NavienError, State, build_request, parse_login, signed_path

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
        config = Config({"latitude": 0, "longitude": 0, "mild_from": "03:00",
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
        return Controller(house.config, Store(self.path), lambda: house, lambda *_: low,
                          self.told.append, house.now, house.sleep)

    def test_mild_leaves_app_alone(self):
        house, c = self.make(-1)
        c.step()
        self.assertEqual(house.opens, 0)

    def test_cold_extends_to_15(self):
        house, c = self.make(-7)
        c.step()
        self.assertEqual(house.log, [("00:10", 40), ("00:20", 20), ("00:20", 40), ("00:25", 20)])

    def test_bitter_extends_to_20_even_if_app_off_is_late(self):
        house, c = self.make(-12, app_lag=50)
        c.step()
        self.assertEqual(house.log[-1], ("00:30", 20))
        self.assertEqual(house.setting, 20)

    def test_longer_app_slot_is_shortened(self):
        for low, off in ((0, "03:10"), (-7, "03:15")):
            house, c = self.make(low, at="2027-01-10T02:00")
            c.step()
            self.assertEqual(house.log, [("03:00", 40), (off, 20)])

    def test_longer_app_slot_kept_when_bitter(self):
        house, c = self.make(-12, at="2027-01-10T02:00")
        c.step()
        self.assertEqual(house.opens, 0)

    def test_failed_shortening_falls_back_to_app(self):
        house, c = self.make(0, at="2027-01-10T02:00")
        house.fail = lambda op, t: NavienError("x") if op == "set20" else None
        c.step()
        self.assertEqual(house.log[-1], ("03:20", 20))
        self.assertTrue(any("일찍 끄지 못했습니다" in t for t in self.told))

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

    def test_mild_night_rests_between_preheat_and_resume(self):
        slots = [{"start": "20:00", "end": "20:40", "preheat": True}, {"start": "23:00", "end": "23:10"},
                 {"start": "00:10", "end": "00:20"}, {"start": "03:00", "end": "03:10"},
                 {"start": "04:00", "end": "04:20"}]
        for low in (0, 4.9):
            house, c = self.make(low, at="2027-01-10T19:00", slots=slots)
            for _ in range(5):
                c.step()
            on = [at for at, v in house.log if v == 40]
            off = [at for at, v in house.log if v == 20]
            self.assertEqual(on, ["20:00", "23:00", "00:10", "03:00", "04:00"])
            self.assertEqual(off, ["20:40", "23:00", "00:10", "03:10", "04:10"])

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
        self.assertEqual(house.log[-1], ("00:25", 20))

    def test_crash_while_extended_turns_off_after_restart(self):
        house, c = self.make(-7)

        def crash(op, t):
            if op == "open" and t.strftime("%H:%M") == "00:25":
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

        c._get_low = broken
        c.step()
        self.assertEqual(house.opens, 0)
        self.assertEqual(len(self.told), 1)

    def test_steps_do_not_repeat_and_decide_once_per_night(self):
        house, c = self.make(-1, at="2027-01-10T19:00")
        for _ in range(3):
            c.step()
        self.assertEqual(c.store.data["done"][:16], "2027-01-11T03:00")
        self.assertEqual(len(self.told), 2)  # 밤 계획 + 아침 결과
        self.assertIn("예열 뒤 1회 10분", self.told[0])
        self.assertEqual(self.told[1], "밤사이 결과: 문제 없음\n· 03:00 10분으로 줄임\n· 나머지 2번은 앱 예약에 맡김")
        self.assertGreaterEqual(house.time.strftime("%H:%M"), "03:25")

    def test_summary_flags_trouble_and_starts_fresh_each_night(self):
        house, c = self.make(-7, at="2027-01-10T19:00")
        house.fail = lambda op, t: NavienError("x") if t.day == 11 else None
        for _ in range(3):
            c.step()
        self.assertIn("문제가 있었습니다", self.told[-1])
        self.assertEqual(self.told[-1].count("실패"), 2)
        house.fail = lambda op, t: None
        for _ in range(3):
            c.step()
        self.assertEqual(self.told[-1].splitlines(), ["밤사이 결과: 문제 없음", "· 00:10 15분으로 늘림",
                                                      "· 03:00 15분으로 줄임", "· 나머지 1번은 앱 예약에 맡김"])


class PureTest(unittest.TestCase):
    def test_bands(self):
        for low, minutes in ((5, 0), (4.9, 10), (0, 10), (-5, 10), (-5.1, 15), (-10, 15), (-10.1, 20)):
            self.assertEqual(run_minutes(low), minutes, low)

    def test_night(self):
        self.assertEqual(night_of(dt.datetime(2027, 1, 10, 21, 30)), night_of(dt.datetime(2027, 1, 11, 7, 10)))
        start = dt.datetime(2027, 1, 10)
        times = [(start + dt.timedelta(hours=h)).isoformat(timespec="minutes") for h in range(48)]
        temps = [0.0] * 48
        temps[5], temps[30], temps[40] = -20.0, -6.5, -15.0  # 전날 새벽 · 그 밤 · 다음 날 낮
        payload = {"hourly": {"time": times, "temperature_2m": temps}}
        self.assertEqual(night_low(payload, start.date()), -6.5)
        payload["hourly"]["temperature_2m"] = [None] * 48
        with self.assertRaises(ValueError):
            night_low(payload, start.date())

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
