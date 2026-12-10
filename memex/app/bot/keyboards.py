"""텔레그램 버튼: 하단 고정 버튼(Reply Keyboard)과 확인 메시지 아래 인라인 버튼."""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from app.config import Routine
from app.db.models import Category, CategorySuggestion, LifeLog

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


# ── 확인 메시지 아래 인라인 버튼 ─────────────────
# 버튼 데이터는 64바이트 제한이 있어 짧게: c=카테고리 고르기, s=카테고리 설정(기록id:카테고리id), d=삭제,
# u=되돌리기, b=취소


def result_keyboard(logs: list[LifeLog]) -> InlineKeyboardMarkup | None:
    """기록 1건이면 [📂 카테고리 변경][🗑️ 삭제], 여러 건이면 번호별로 한 줄씩."""
    if not logs:
        return None
    rows = []
    single = len(logs) == 1
    for i, log in enumerate(logs, start=1):
        n = "" if single else f" {i}"
        if log.is_deleted:
            rows.append([InlineKeyboardButton(f"↩️{n} 되돌리기", callback_data=f"u:{log.id}")])
        else:
            rows.append([
                InlineKeyboardButton(f"📂{n} 카테고리 변경", callback_data=f"c:{log.id}"),
                InlineKeyboardButton(f"🗑️{n} 삭제", callback_data=f"d:{log.id}"),
            ])
    return InlineKeyboardMarkup(rows)


def category_keyboard(log: LifeLog, categories: list[Category]) -> InlineKeyboardMarkup:
    """사용 중인 카테고리 전체 (현재 카테고리는 ✔ 표시) + 취소."""
    buttons = [
        InlineKeyboardButton(
            f"{'✔ ' if c.name == log.category else ''}{c.emoji} {c.name}",
            callback_data=f"s:{log.id}:{c.id}",
        )
        for c in categories
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("↩️ 취소", callback_data=f"b:{log.id}")])
    return InlineKeyboardMarkup(rows)


def parse_callback(data: str | None) -> tuple[str, int, int | None] | None:
    """'s:12:3' → ('s', 12, 3). 형식이 틀리면 None."""
    if not data:
        return None
    parts = data.split(":")
    if parts[0] not in {"c", "s", "d", "u", "b"} or len(parts) not in (2, 3):
        return None
    try:
        log_id = int(parts[1])
        extra = int(parts[2]) if len(parts) == 3 else None
    except ValueError:
        return None
    if parts[0] == "s" and extra is None:
        return None
    if parts[0] != "s" and extra is not None:
        return None
    return parts[0], log_id, extra


# ── 카테고리 제안 버튼 (g:동작:제안id) ───────────
# a=추가/합치기 승인, r=거절, m=과거 기록 옮기기, f=앞으로만

SUGGESTION_ACTIONS = {"a", "r", "m", "f"}


def suggestion_keyboard(suggestion: CategorySuggestion) -> InlineKeyboardMarkup:
    yes = "✅ 추가" if suggestion.kind == "add" else "✅ 합치기"
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(yes, callback_data=f"g:a:{suggestion.id}"),
        InlineKeyboardButton("❌ 거절", callback_data=f"g:r:{suggestion.id}"),
    ]])


def move_past_keyboard(suggestion: CategorySuggestion) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 옮기기", callback_data=f"g:m:{suggestion.id}"),
        InlineKeyboardButton("🆕 앞으로만", callback_data=f"g:f:{suggestion.id}"),
    ]])


def parse_suggestion_callback(data: str | None) -> tuple[str, int] | None:
    """'g:a:3' → ('a', 3)."""
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != "g" or parts[1] not in SUGGESTION_ACTIONS:
        return None
    try:
        return parts[1], int(parts[2])
    except ValueError:
        return None


# ── 일기 ─────────────────────────────────────────
# y:r:YYYY-MM-DD = 이 날 일기 다시 쓰기


def diary_keyboard(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 다시 쓰기", callback_data=f"y:r:{day}")]])


def parse_diary_callback(data: str | None) -> str | None:
    """'y:r:2026-12-09' → '2026-12-09'. 형식이 틀리면 None."""
    from datetime import date

    parts = (data or "").split(":")
    if len(parts) != 3 or parts[:2] != ["y", "r"]:
        return None
    try:
        return date.fromisoformat(parts[2]).isoformat()
    except ValueError:
        return None
