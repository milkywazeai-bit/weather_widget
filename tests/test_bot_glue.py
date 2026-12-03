"""Smoke test of the Telegram glue with a fake bot (no network)."""
import asyncio
from datetime import date
from types import SimpleNamespace

import papas.bot as bot
from papas.brokers import LiveBroker
from papas.runner import Runner

from test_runner import FakeHTTP, FakeMarket
from test_calendar_signals_account import synthetic_path


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, reply_markup=None):
        self.sent.append((text, reply_markup))


class FakeQuery:
    def __init__(self, data, text="msg"):
        self.data, self.message, self.edits = data, SimpleNamespace(text=text), []

    async def answer(self):
        pass

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append(text)


def test_jobs_and_buttons(tmp_path, monkeypatch):
    bars = synthetic_path()
    market = FakeMarket(bars)
    r = Runner(tmp_path, {"A": LiveBroker(FakeHTTP())}, market)
    rt = r.ensure_account("A", "semi")
    rt.account.holdings = 1000
    ctx = SimpleNamespace(bot=FakeBot(), bot_data={"runner": r, "chat_id": 1, "cfg": {}})
    days = [b.day for b in bars]
    approved = False
    for i, day in enumerate(days[:250]):
        market.today = day
        monkeypatch.setattr(bot, "ny_today", lambda d=day: d)
        asyncio.run(bot.job_morning(ctx))
        if rt.awaiting and not approved:
            q = FakeQuery(f"ap:A")
            asyncio.run(bot.on_button(SimpleNamespace(callback_query=q), ctx))
            assert "승인" in q.edits[-1]
            approved = True
        asyncio.run(bot.job_deadline(ctx))
        asyncio.run(bot.job_evening(ctx))
        if days[i + 1].isocalendar()[:2] != day.isocalendar()[:2]:
            monkeypatch.setattr(bot, "ny_today", lambda d=day: date.fromordinal(d.toordinal() + 1))
            asyncio.run(bot.job_weekly(ctx))
    texts = [t for t, _ in ctx.bot.sent]
    assert approved
    assert any("승인 요청" in t for t in texts)
    assert any("일일 보고" in t for t in texts)
    assert any("주봉 판정" in t for t in texts)
    assert any("승인 마감" in t for t in texts)
    # mode switch to auto asks for confirmation first
    q = FakeQuery("ms:A|auto")
    asyncio.run(bot.on_button(SimpleNamespace(callback_query=q), ctx))
    assert "계속할까요" in q.edits[-1] and r.accounts["A"].mode == "semi"
    q = FakeQuery("ms:A|auto!")
    asyncio.run(bot.on_button(SimpleNamespace(callback_query=q), ctx))
    assert r.accounts["A"].mode == "auto"
