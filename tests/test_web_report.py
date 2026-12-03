import base64
import json
import threading
import urllib.request
from urllib.error import HTTPError

from papas.engine.account import Phase
from papas.report import daily_report
from papas.runner import Runner
from papas.web import start_dashboard

from test_runner import FakeMarket, drive
from test_calendar_signals_account import synthetic_path


def _state(tmp_path):
    bars = synthetic_path()
    m = FakeMarket(bars)
    r = Runner(tmp_path, {}, m)
    rt = r.ensure_account("풍차1", "paper")
    rt.account.holdings = 1000
    days = [b.day for b in bars]
    drive(r, m, days[:240])
    return r, days[239]


def test_daily_report_text(tmp_path):
    r, day = _state(tmp_path)
    txt = daily_report(r, day)
    assert "풍차1" in txt and "주봉" in txt
    assert r.accounts["풍차1"].account.phase != Phase.IDLE


def test_dashboard_requires_password(tmp_path):
    _state(tmp_path)
    srv = start_dashboard(tmp_path, "127.0.0.1", 0, "secret")
    port = srv.server_address[1]
    try:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state")
            raise AssertionError("no auth should fail")
        except HTTPError as e:
            assert e.code == 401
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={
            "Authorization": "Basic " + base64.b64encode(b"papas:secret").decode()})
        d = json.loads(urllib.request.urlopen(req).read())
        acct = d["state"]["accounts"]["풍차1"]
        assert "log" not in acct["engine"] and "synced" not in acct
        assert d["events"]
    finally:
        srv.shutdown()


def test_dashboard_off_without_password(tmp_path):
    assert start_dashboard(tmp_path, "127.0.0.1", 0, "") is None
