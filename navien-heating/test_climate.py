import datetime as dt
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from climate import Recorder, Rejected, SmartThings, SmartThingsError, report, serve
from heating import KST, Store

BACK = "https://st.example/callback"


class Cloud:
    """스마트싱스 흉내. 갱신 토큰은 한 번 쓰면 못 쓴다."""

    def __init__(self):
        self.calls, self.temp, self.good, self.refresh, self.apps = [], 22, "pat", None, 0

    def __call__(self, method, path, **kw):
        self.calls.append(path)
        if path == "/oauth/token":
            form = kw["data"]
            assert kw["auth"] == ("cid", "sec")
            if form["grant_type"] == "refresh_token" and form["refresh_token"] != self.refresh:
                raise Rejected("refresh")
            n = len(self.calls)
            self.good, self.refresh = f"a{n}", f"r{n}"
            return {"access_token": self.good, "refresh_token": self.refresh, "expires_in": 86399}
        if kw["headers"]["Authorization"] != f"Bearer {self.good}":
            raise Rejected("401")
        if path == "/v1/devices":
            return {"items": [{"deviceId": "d1", "label": "안방 에어컨"}, {"deviceId": "d2", "label": "TV"}]}
        if path == "/v1/smartapps":
            self.apps += 1
            assert kw["json"]["oauth"]["redirectUris"] == [BACK]
            return {"app": {}, "oauthClientId": "cid", "oauthClientSecret": "sec"}
        return {"components": {"main": {
            "temperatureMeasurement": {"temperature": {"value": self.temp, "timestamp": "2027-01-10T08:51:00.000Z"}},
            "relativeHumidityMeasurement": {"humidity": {"value": 27, "timestamp": "2027-01-10T08:00:00Z"}},
            "switch": {"switch": {"value": "off"}}}}}


class ClimateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cloud, self.clock, self.told = Cloud(), 1000.0, []
        self.things = SmartThings(Store(self.dir / "st.json"), self.cloud, lambda: self.clock)
        self.recorder = Recorder(self.things, self.dir / "room.csv", self.told.append)

    def connect(self):  # 실제로는 다른 프로세스
        other = SmartThings(Store(self.dir / "st.json"), self.cloud, lambda: self.clock)
        return parse_qs(urlsplit(other.connect("pat", "안방에어컨", BACK)).query)

    def rows(self):
        path = self.dir / "room.csv"
        return path.read_text().splitlines()[1:] if path.exists() else []

    def at(self, text):
        return dt.datetime.fromisoformat("2027-01-10T" + text).replace(tzinfo=KST)

    def test_records_every_ten_minutes_once_connected(self):
        self.recorder.tick(self.at("17:50"))
        self.assertEqual(self.rows(), [])
        self.connect()
        for minute in ("17:51", "17:52", "17:59", "18:00", "18:09"):
            self.recorder.tick(self.at(minute))
        self.assertEqual(self.rows(), ["2027-01-10T17:51,22,27,off,2027-01-10T17:51,2027-01-10T17:00",
                                       "2027-01-10T18:00,22,27,off,2027-01-10T17:51,2027-01-10T17:00"])

    def test_allow_link_then_tokens_rotate(self):
        query = self.connect()
        server = serve(self.things, self.told.append, port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/callback?code=c&state="

        def status(url):
            try:
                return urllib.request.urlopen(url).status
            except urllib.error.HTTPError as err:
                err.close()
                return err.code

        self.assertEqual(status(base + "wrong"), 403)
        self.assertIsNone(self.things.store.data["refresh"])
        self.assertEqual(status(base + query["state"][0]), 200)
        self.assertEqual(status(base + query["state"][0]), 403)
        self.assertEqual(status(base.replace("callback", "x")), 404)
        for day in range(3):  # 하루마다 갱신
            self.clock += 86000
            self.recorder.tick(self.at("18:00") + dt.timedelta(days=day))
        self.assertEqual(self.cloud.calls.count("/oauth/token"), 4)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(len(self.told), 1)

    def test_reconnect_reuses_app(self):
        self.connect()
        self.connect()
        self.assertEqual(self.cloud.apps, 1)

    def test_unknown_device_lists_names(self):
        with self.assertRaisesRegex(SmartThingsError, "안방 에어컨, TV"):
            self.things.connect("pat", "거실", BACK)

    def test_expired_token_is_told_once(self):
        self.connect()
        self.cloud.good = "other"
        for minute in ("17:51", "18:00", "18:10"):
            self.recorder.tick(self.at(minute))
        self.assertEqual(len(self.told), 1)
        self.assertEqual(self.rows(), [])

    def test_report(self):
        self.connect()
        for hour in (18, 19, 20, 21):
            self.recorder.tick(self.at(f"{hour}:00"))
            self.recorder.tick(self.at(f"{hour}:10"))
        self.assertEqual(len(self.told), 1)
        self.assertEqual(self.told[0].splitlines()[1:3], ["· 18:00 22℃ 27% (17:51)", "· 19:00 22℃ 27% (17:51)"])
        self.assertIsNone(report(self.dir / "room.csv", self.at("01:00"), self.at("02:00")))


if __name__ == "__main__":
    unittest.main()
