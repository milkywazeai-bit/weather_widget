"""텔레그램·대시보드에 쓰는 요약 (순수 함수)."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from .engine.account import Phase
from .engine.money import cents
from .engine.stage import StageStatus
from .runner import AccountRuntime, Runner

PHASE_KO = {"idle": "대기(하락장 아님)", "running": "풍차 도는 중", "paused": "5주선 위 · 새 회차 멈춤",
            "exiting": "종료 매수 중 (Make up 100%)", "ended": "끝남"}
MODE_KO = {"paper": "🧪 모의", "semi": "✋ 반자동", "auto": "🤖 자동"}
VERDICT_KO = {"none": "신호 없음", "enter": "진입", "run": "계속(5주선 아래)", "hold": "유지",
              "pause": "멈춤(5주선 위)", "exit": "종료(30주선 돌파)"}
STATUS_KO = {"selling": "매도 중", "buying": "재매수 대기", "done": "완료", "closed": "종료"}


def money(x) -> str:
    return f"${cents(x):,}"


def stage_line(s) -> str:
    if s.status == StageStatus.SELLING:
        n = len({f.day for f in s.fills if f.kind == "sell"})
        return f"  {s.number}회차 {s.lot}주 · 매도 {n}/5일" + (f" · 평균 {cents(s.avg_sell)}" if s.avg_sell else "")
    filled = sum(1 for x in s.slots if x.open_qty == 0)
    head = f"  {s.number}회차 {s.sold_qty}주 · {STATUS_KO[s.status.value]} · 평균 {cents(s.avg_sell)} · 간격 {s.interval * 100:.1f}%"
    nxt = next((x for x in s.slots if x.open_qty > 0), None)
    tail = f"\n     사다리 {filled}/5칸" + (f" · 다음 {nxt.price}×{nxt.open_qty}" if nxt and s.status == StageStatus.BUYING else "")
    tail += f" · 남은 현금 {money(s.cash_left)} · 이익 {money(s.realized_profit)}"
    return head + tail


def account_text(rt: AccountRuntime) -> str:
    a = rt.account
    pos = a.position()
    lines = [f"■ {a.name}  {MODE_KO[rt.mode]} · {PHASE_KO[a.phase.value]}"]
    if a.phase == Phase.IDLE and not a.stages:
        lines.append(f"  보유 {a.holdings}주 · 하락장 진입 신호를 기다리는 중")
        return "\n".join(lines)
    gain = pos["shares"] - a.holdings
    lines.append(f"  주식 {a.holdings}→{pos['shares']}주 ({gain:+d}) · 풍차 현금 {money(pos['cash'])}")
    for s in a.stages:
        if s.status in (StageStatus.SELLING, StageStatus.BUYING) or a.phase in (Phase.EXITING, Phase.ENDED):
            lines.append(stage_line(s))
    done = [s for s in a.stages if s.status == StageStatus.DONE]
    if done:
        lines.append(f"  완료 {len(done)}회차 · 쌓인 차익금 {money(sum((s.cash_left for s in done), Decimal(0)))}")
    if a.pending_starts:
        lines.append("  예정: " + ", ".join(f"{d:%m/%d} {l}주" for d, l in a.pending_starts))
    if a.waiting_lots:
        lines.append(f"  5주선 아래로 내려오면 시작할 물량: {a.waiting_lots}")
    return "\n".join(lines)


def signal_text(r: Runner) -> str:
    if not r.signals:
        return "주봉 판정 기록 없음"
    s = r.signals[-1]
    x, l = s["soxx"], s["soxl"]
    return (f"📈 주봉({s['week']}) SOXX 종가 {x['close']} · 5주선 {x['sma5']} · 30주선 {x['sma30']}\n"
            f"           SOXL 종가 {l['close']} · 5주선 {l['sma5']} · 30주선 {l['sma30']}")


def fills_today(data_dir: Path, day: date, acct: str | None = None) -> list[str]:
    p = Path(data_dir) / "events.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines()[-500:]:
        e = json.loads(line)
        if e["kind"] in ("fill", "other", "missed", "error") and (acct is None or e["account"] == acct):
            if e["t"][:10] == day.isoformat():
                out.append(e["text"])
    return out


def daily_report(r: Runner, day: date) -> str:
    parts = [f"🌀 파파스법 7.0 일일 보고 ({day:%Y-%m-%d} 미국장)", signal_text(r)]
    if r.halted:
        parts.append("⛔ 비상정지 중 — 주문을 보내지 않습니다")
    for name, rt in r.accounts.items():
        parts.append(account_text(rt))
        f = fills_today(r.data_dir, day, name)
        if f:
            parts.append("  오늘: " + "\n        ".join(f[:12]))
    return "\n\n".join(parts)


def orders_text(name: str, orders) -> str:
    if not orders:
        return f"{name}: 오늘 낼 주문 없음"
    return f"{name}: 주문 {len(orders)}건\n" + "\n".join(f"  · {Runner.describe(o)}" for o in orders)
