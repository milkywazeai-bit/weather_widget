"""텔레그램 하단 고정 버튼(Reply Keyboard)."""

from __future__ import annotations

from telegram import ReplyKeyboardMarkup

from app.config import Routine

BTN_TODAY = "📊 오늘 요약"
BTN_RECENT = "🔎 최근 5개"


def main_keyboard(routines: list[Routine]) -> ReplyKeyboardMarkup:
    rows: list[list[str]] = [[BTN_TODAY, BTN_RECENT]]
    labels = [r.label for r in routines]
    rows += [labels[i : i + 2] for i in range(0, len(labels), 2)]  # 루틴은 한 줄에 2개
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="무엇이든 적거나, 말하거나, 찍어서 보내세요",
    )
