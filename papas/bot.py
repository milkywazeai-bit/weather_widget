"""파파스법 7.0 텔레그램 봇 (+ 같은 프로세스에서 웹 대시보드).

일정 (뉴욕 시간, 서머타임 자동)
  월~금 07:00  아침 주문 (반자동은 승인 요청)   ※ 메리츠 예약 접수 마감 08:30 ET = 22:30 KST(서머타임 21:30)
  월~금 08:25  반자동 승인 마감 → 승인 안 된 주문은 건너뜀
  월~금 16:40  체결 반영 + 일일 보고
  토    07:00  주봉 판정
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import yaml
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import Conflict, NetworkError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .brokers import NY, LiveBroker
from .engine.account import Config, Phase
from .engine.calendar import is_trading_day
from .meritz import MARKET_CODE, MeritzClient
from .report import VERDICT_KO, MODE_KO, account_text, daily_report, orders_text, signal_text
from .runner import Runner
from .web import start_dashboard

BASE = Path(os.environ.get("PAPAS_HOME", Path(__file__).resolve().parent.parent))
log = logging.getLogger("bot")

MAIN_MENU = ReplyKeyboardMarkup([["📊 현황", "📒 기록"], ["⚙️ 모드", "⛔ 비상정지"], ["🌐 대시보드"]],
                                resize_keyboard=True)


# ---------------------------------------------------------------- 설정 --------
def load_config() -> dict:
    with open(BASE / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_runner(cfg: dict) -> Runner:
    exchange = cfg.get("exchange", "AMEX")
    brokers, market = {}, None
    for a in cfg["accounts"]:
        key = os.environ.get(f"{a['key_env']}_APP_KEY", "")
        sec = os.environ.get(f"{a['key_env']}_APP_SECRET", "")
        if key and sec:
            c = MeritzClient(key, sec, cfg.get("symbol", "SOXL"), exchange, os.environ.get("MERITZ_BASE_URL"),
                             name=a["name"])
            brokers[a["name"]] = LiveBroker(c)
            market = market or c
    if market is None:
        raise SystemExit("시세 조회에 쓸 메리츠 앱키가 하나도 없습니다 (.env 의 PAPAS_ACC1_APP_KEY 등)")
    r = Runner(BASE / "data", brokers, market, cfg.get("policy", "soxx"), cfg.get("symbol", "SOXL"),
               MARKET_CODE.get(exchange.upper(), "AX"), cfg.get("signal_symbol", "SOXX"),
               cfg.get("signal_market", "OQ"))
    for a in cfg["accounts"]:
        conf = Config(symbol=cfg.get("symbol", "SOXL"), late_entry=bool(a.get("late_entry", False)),
                      hold_ratio=Decimal(str(a.get("hold_ratio", "0.5"))), fast_fill=bool(a.get("fast_fill", True)))
        rt = r.ensure_account(a["name"], a.get("mode", "paper"), conf)
        if rt.account.phase == Phase.IDLE and not rt.account.stages:
            rt.account.config = conf
            if rt.mode == "paper" and a.get("paper_holdings"):
                rt.account.holdings = int(a["paper_holdings"])
    r.save()
    return r


def setup_logging() -> None:
    (BASE / "logs").mkdir(exist_ok=True)
    fh = TimedRotatingFileHandler(BASE / "logs" / "bot.log", when="midnight", backupCount=90, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=[fh, logging.StreamHandler()])
    logging.getLogger("httpx").setLevel(logging.WARNING)   # 토큰이 URL 에 찍히지 않게


def scrub(text: str) -> str:
    for k, v in os.environ.items():
        if v and len(v) > 8 and (k.endswith(("_APP_KEY", "_APP_SECRET")) or k in ("TELEGRAM_TOKEN", "DASH_PASSWORD")):
            text = text.replace(v, "***")
    return text


def ny_today() -> date:
    return datetime.now(NY).date()


def last_trading_day_before(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


# ---------------------------------------------------------------- 보내기 -------
async def send(ctx: ContextTypes.DEFAULT_TYPE, text: str, markup=None) -> None:
    chat = ctx.bot_data["chat_id"]
    text = scrub(text)
    for i in range(0, len(text), 3800):
        await ctx.bot.send_message(chat, text[i:i + 3800], reply_markup=markup if i + 3800 >= len(text) else None)


def runner(ctx) -> Runner:
    return ctx.bot_data["runner"]


async def call(fn, *a):
    return await asyncio.to_thread(fn, *a)


# ---------------------------------------------------------------- 정기 작업 -----
async def job_morning(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    r, day = runner(ctx), ny_today()
    if not is_trading_day(day):
        return
    await call(r.refresh_candles, day)
    out = await call(r.morning, day)
    for name, orders in out.items():
        rt = r.accounts[name]
        if rt.mode == "semi" and orders:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ 승인", callback_data=f"ap:{name}"),
                                        InlineKeyboardButton("❌ 건너뛰기", callback_data=f"rj:{name}")]])
            await send(ctx, "✋ 승인 요청 (08:25 ET 까지)\n" + orders_text(name, orders), kb)
        elif orders:
            bad = [o for o in orders if o.status in ("failed", "unknown")]
            txt = f"{MODE_KO[rt.mode]} " + orders_text(name, orders)
            if bad:
                txt += "\n⚠️ 실패/응답없음:\n" + "\n".join(f"  · {r.describe(o)} — {o.msg}" for o in bad)
                txt += "\n응답없음은 MTS 예약내역을 확인하세요 (자동 재주문 안 함)."
            await send(ctx, txt)


async def job_deadline(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    r = runner(ctx)
    for name, rt in r.accounts.items():
        if rt.awaiting:
            await call(r.reject, name, list(rt.awaiting))
            await send(ctx, f"⌛ {name}: 승인 마감 — 오늘 주문을 건너뛰었어요. 매도일은 하루 뒤로 밀립니다.")


async def job_evening(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    r, day = runner(ctx), ny_today()
    if not is_trading_day(day):
        return
    await call(r.refresh_candles, day)
    await call(r.evening, day)
    await send(ctx, daily_report(r, day))


async def job_weekly(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    r = runner(ctx)
    week_end = last_trading_day_before(ny_today() + timedelta(days=1))
    await call(r.refresh_candles, week_end)
    info = await call(r.weekly, week_end)
    lines = [f"🗓 주봉 판정 {info['week']}", signal_text(r)]
    for name, v in info["verdicts"].items():
        warn = " ⚠️ SOXX·SOXL 판정이 달라요" if v["disagree"] else ""
        lines.append(f"  {name}: {VERDICT_KO[v['verdict']]} → {PHASE(r, name)}{warn}")
    await send(ctx, "\n".join(lines))


def PHASE(r: Runner, name: str) -> str:
    from .report import PHASE_KO
    return PHASE_KO[r.accounts[name].account.phase.value]


# ---------------------------------------------------------------- 메뉴 --------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message("🌀 파파스법 7.0 풍차 봇\n아래 메뉴에서 선택하세요.", reply_markup=MAIN_MENU)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    r = runner(ctx)
    t = (update.message.text or "").strip()
    if t.startswith("📊"):
        await send(ctx, "\n\n".join([signal_text(r)] + [account_text(rt) for rt in r.accounts.values()]))
    elif t.startswith("📒"):
        p = r.data_dir / "events.jsonl"
        rows = p.read_text(encoding="utf-8").splitlines()[-20:] if p.exists() else []
        import json
        await send(ctx, "📒 최근 기록\n" + "\n".join(
            f"{e['t'][5:16]} {e['account']} {e['text']}" for e in map(json.loads, rows)) if rows else "기록 없음")
    elif t.startswith("⚙️"):
        rows = [[InlineKeyboardButton(f"{n} {MODE_KO[rt.mode]}", callback_data=f"md:{n}")] for n, rt in r.accounts.items()]
        await send(ctx, "모드를 바꿀 계좌를 고르세요.", InlineKeyboardMarkup(rows))
    elif t.startswith("⛔"):
        label = "▶️ 비상정지 해제" if r.halted else "⛔ 비상정지 (주문 중단)"
        await send(ctx, f"현재: {'비상정지 중' if r.halted else '정상'}\n이미 걸린 예약주문은 그대로 둡니다.",
                   InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data="halt:x")]]))
    elif t.startswith("🌐"):
        url = os.environ.get("DASH_URL") or f"http://<서버IP>:{ctx.bot_data['cfg'].get('web', {}).get('port', 8090)}"
        await send(ctx, f"대시보드: {url}\n(아이디 papas, 비밀번호는 .env 의 DASH_PASSWORD)")
    else:
        await update.effective_chat.send_message("메뉴에서 골라 주세요.", reply_markup=MAIN_MENU)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    r = runner(ctx)
    kind, _, arg = q.data.partition(":")
    if kind in ("ap", "rj"):
        rt = r.accounts.get(arg)
        if not rt or not rt.awaiting:
            await q.edit_message_text(q.message.text + "\n\n(이미 처리됨)")
            return
        ids = list(rt.awaiting)
        if kind == "rj":
            await call(r.reject, arg, ids)
            await q.edit_message_text(q.message.text + "\n\n❌ 건너뜀")
            return
        sent = await call(r.send, arg, ids)
        res = "\n".join(f"  · {r.describe(o)} → {'✅' if o.status == 'sent' else '❌ ' + o.msg}" for o in sent)
        await q.edit_message_text(q.message.text + "\n\n✅ 승인 → 전송 결과\n" + res)
    elif kind == "md":
        rows = [[InlineKeyboardButton(MODE_KO[m], callback_data=f"ms:{arg}|{m}") for m in ("paper", "semi", "auto")]]
        await q.edit_message_text(f"{arg}: 바꿀 모드를 고르세요.\n🧪 모의: 실주문 없음 · ✋ 반자동: 매일 승인 · 🤖 자동: 바로 주문",
                                  reply_markup=InlineKeyboardMarkup(rows))
    elif kind == "ms":
        name, mode = arg.split("|")
        if mode == "auto" and not q.data.endswith("!"):
            await q.edit_message_text(f"{name} 을(를) 🤖 자동으로 바꾸면 승인 없이 실제 주문이 나갑니다. 계속할까요?",
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                          "🔴 네, 자동으로", callback_data=f"ms:{name}|auto!")]]))
            return
        mode = mode.rstrip("!")
        if mode != "paper" and name not in r.brokers:
            await q.edit_message_text(f"{name}: 메리츠 앱키가 없어 실전 모드로 바꿀 수 없어요.")
            return
        try:
            await call(r.set_mode, name, mode)
            await q.edit_message_text(f"{name}: {MODE_KO[mode]} 으로 바꿨어요.")
        except ValueError as e:
            await q.edit_message_text(f"{name}: {e}")
    elif kind == "halt":
        r.halted = not r.halted
        await call(r.save)
        r.event("*", "halt", "비상정지" if r.halted else "비상정지 해제")
        await q.edit_message_text("⛔ 비상정지했어요. 새 주문을 보내지 않습니다." if r.halted else "▶️ 해제했어요.")


# ---------------------------------------------------------------- 오류 --------
async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    err = ctx.error
    if isinstance(err, NetworkError):
        log.warning("telegram network error: %s", err)
        return
    if isinstance(err, Conflict):
        log.warning("telegram conflict: %s", err)
        return
    log.error("handler error", exc_info=err)
    try:
        await send(ctx, f"⚠️ 처리 중 오류: {type(err).__name__}: {err}"[:500])
    except Exception:
        log.exception("error notice failed")


async def ignore(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.warning("허용되지 않은 chat 무시: %s", update.effective_chat and update.effective_chat.id)


def wrap(job):
    """정기 작업에서 난 예외도 텔레그램으로 알린다."""
    async def run(ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await job(ctx)
        except Exception as e:
            log.exception("job %s failed", job.__name__)
            try:
                await send(ctx, f"⚠️ {job.__name__} 실패: {type(e).__name__}: {e}"[:500])
            except Exception:
                log.exception("job error notice failed")
    run.__name__ = job.__name__
    return run


# ---------------------------------------------------------------- 실행 --------
def main() -> None:
    load_dotenv(BASE / ".env")
    setup_logging()
    cfg = load_config()
    r = build_runner(cfg)
    chat_id = int(os.environ["TELEGRAM_CHAT_ID"])

    web = cfg.get("web", {})
    if web.get("enabled", True):
        start_dashboard(BASE / "data", web.get("bind", "0.0.0.0"), int(web.get("port", 8090)),
                        os.environ.get("DASH_PASSWORD", ""))

    app = Application.builder().token(os.environ["TELEGRAM_TOKEN"]).build()
    app.bot_data.update(cfg=cfg, runner=r, chat_id=chat_id)
    only_me = filters.Chat(chat_id)
    app.add_handler(CommandHandler(["start", "help", "menu"], cmd_start, filters=only_me))
    app.add_handler(MessageHandler(only_me & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(ap|rj|md|ms|halt):"))
    app.add_handler(MessageHandler(~only_me, ignore))
    app.add_error_handler(on_error)

    wk = (1, 2, 3, 4, 5)            # PTB: 0=일요일 … 6=토요일
    jq = app.job_queue
    jq.run_daily(wrap(job_morning), dtime(7, 0, tzinfo=NY), days=wk, chat_id=chat_id)
    jq.run_daily(wrap(job_deadline), dtime(8, 25, tzinfo=NY), days=wk, chat_id=chat_id)
    jq.run_daily(wrap(job_evening), dtime(16, 40, tzinfo=NY), days=wk, chat_id=chat_id)
    jq.run_daily(wrap(job_weekly), dtime(7, 0, tzinfo=NY), days=(6,), chat_id=chat_id)

    log.info("papas bot start accounts=%s", list(r.accounts))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
