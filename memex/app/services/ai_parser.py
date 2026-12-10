"""Gemini 응답(JSON 문자열)을 해석·정리한다.

원칙: **AI 가 형식을 조금 틀려도 기록은 최대한 살린다.**
- 모르는 카테고리 → 사용 중인 비슷한 카테고리로 맞추고, 그래도 모르면 ``기타/메모``
- 이상한 시각 → 기준 시각(촬영 시각 또는 전송 시각)
- 범위를 벗어난 감정 점수 → null (억지로 감정을 만들지 않음)
- 금액 "12,000원", "1.2만원" → 정수
해석이 아예 불가능한 경우에만 ``AIResponseError`` 를 낸다 (→ 원본은 failed 로 남아 재시도 가능).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from app.db.models import LifeLog, NewLifeLog
from app.services.categories import CategoryRegistry
from app.timeutil import normalize_iso

MAX_TAGS = 6
MAX_SUMMARY_LEN = 300
MAX_ITEM_LEN = 60


_BASE = CategoryRegistry.static_base()


class AIResponseError(ValueError):
    """AI 응답을 해석할 수 없음."""


# ── JSON 추출 ────────────────────────────────────

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def extract_json(text: str | None) -> Any:
    """응답 문자열에서 JSON 을 꺼낸다. ```json 코드블록이나 앞뒤 잡담이 섞여도 처리."""
    if not text or not text.strip():
        raise AIResponseError("AI 응답이 비어 있습니다")
    cleaned = _FENCE_RE.sub("", text.strip()).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise AIResponseError("AI 응답이 올바른 JSON 이 아닙니다")


# ── 필드 정리 ────────────────────────────────────

def normalize_category(value: Any, categories: CategoryRegistry | None = None) -> str:
    return (categories or _BASE).normalize(value)


def _clean_str(value: Any, max_len: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "n/a"}:
        return None
    return text[:max_len]


def normalize_str_list(value: Any, *, max_items: int = 20) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"[,，]", value)
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = _clean_str(item, MAX_ITEM_LEN)
        if text and text not in out:
            out.append(text)
    return out[:max_items]


def normalize_tags(value: Any) -> list[str]:
    tags = []
    for tag in normalize_str_list(value, max_items=50):
        tag = tag.lstrip("#").strip()
        tag = re.sub(r"\s+", "", tag)  # 해시태그는 띄어쓰기 없이
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:MAX_TAGS]


def normalize_mood_score(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != int(number) or not 1 <= number <= 5:
        return None
    return int(number)


_MAN_RE = re.compile(r"^\s*([\d,]+(?:\.\d+)?)\s*만\s*(?:([\d,]+)\s*천)?")
_CHEON_RE = re.compile(r"^\s*([\d,]+(?:\.\d+)?)\s*천")


def normalize_amount(value: Any) -> int | None:
    """금액 → 원 단위 정수. 모르면 None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        amount = int(round(value))
        return amount if amount >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    if m := _MAN_RE.match(text):
        amount = float(m.group(1).replace(",", "")) * 10000
        if m.group(2):
            amount += float(m.group(2).replace(",", "")) * 1000
        return int(round(amount))
    if m := _CHEON_RE.match(text):
        return int(round(float(m.group(1).replace(",", "")) * 1000))
    digits = re.sub(r"[^\d]", "", text.split(".")[0])
    return int(digits) if digits else None


def _fallback_summary(text: str | None, category: str) -> str:
    if text and text.strip():
        one_line = " ".join(text.split())
        return one_line[:100] + ("…" if len(one_line) > 100 else "")
    return f"{category} 기록"


def normalize_entry(
    data: Any,
    *,
    tz: ZoneInfo,
    fallback_time: str,
    fallback_text: str | None = None,
    categories: CategoryRegistry | None = None,
) -> NewLifeLog:
    if not isinstance(data, dict):
        raise AIResponseError("사건 항목이 객체가 아닙니다")
    category = normalize_category(data.get("category"), categories)
    mood_score = normalize_mood_score(data.get("mood_score"))
    return NewLifeLog(
        event_time=normalize_iso(data.get("event_time"), tz, fallback_time),
        category=category,
        ai_summary=_clean_str(data.get("ai_summary"), MAX_SUMMARY_LEN) or _fallback_summary(fallback_text, category),
        sub_tags=normalize_tags(data.get("sub_tags")),
        mood_score=mood_score,
        mood_label=_clean_str(data.get("mood_label"), 20),
        location=_clean_str(data.get("location"), 100),
        people=normalize_str_list(data.get("people")),
        items=normalize_str_list(data.get("items")),
        amount=normalize_amount(data.get("amount")),
    )


# ── 분류 응답 ────────────────────────────────────


@dataclass
class ParsedAnalysis:
    raw_transcript: str | None
    entries: list[NewLifeLog] = field(default_factory=list)


def parse_analysis(
    text: str | None,
    *,
    tz: ZoneInfo,
    fallback_time: str,
    fallback_text: str | None = None,
    categories: CategoryRegistry | None = None,
) -> ParsedAnalysis:
    """분류 응답 → 저장할 기록 목록 (최소 1건)."""
    fallback_category = (categories or _BASE).fallback
    data = extract_json(text)
    if isinstance(data, list):  # entries 배열만 돌려준 경우
        data = {"entries": data}
    if not isinstance(data, dict):
        raise AIResponseError("AI 응답 형식이 올바르지 않습니다")

    transcript = _clean_str(data.get("raw_transcript"), 100_000)
    source_text = transcript or fallback_text
    raw_entries = data.get("entries")
    if isinstance(raw_entries, dict):
        raw_entries = [raw_entries]
    if not isinstance(raw_entries, list):
        raw_entries = []

    entries = [
        normalize_entry(e, tz=tz, fallback_time=fallback_time, fallback_text=source_text, categories=categories)
        for e in raw_entries
        if isinstance(e, dict)
    ]
    if not entries:
        if not (source_text and source_text.strip()):
            raise AIResponseError("AI 가 사건을 하나도 찾지 못했습니다")
        # 원문은 있는데 AI 가 비워 보낸 경우: 원문을 그대로 메모로 남긴다
        entries = [
            NewLifeLog(
                event_time=fallback_time,
                category=fallback_category,
                ai_summary=_fallback_summary(source_text, fallback_category),
            )
        ]
    return ParsedAnalysis(raw_transcript=transcript, entries=entries)


# ── 답장 수정 응답 ───────────────────────────────

# 답장 수정으로 AI 가 바꿀 수 있는 필드 (extra_metadata 는 사람이 말로 고칠 대상이 아님)
AI_EDITABLE_FIELDS = (
    "event_time",
    "category",
    "ai_summary",
    "sub_tags",
    "mood_score",
    "mood_label",
    "location",
    "people",
    "items",
    "amount",
)


@dataclass
class ParsedEdit:
    changes: dict[int, dict[str, Any]]  # life_log id → 바뀐 필드만
    reply: str


def parse_edit(
    text: str | None, *, current: list[LifeLog], tz: ZoneInfo, categories: CategoryRegistry | None = None
) -> ParsedEdit:
    """답장 수정 응답 → 기록별로 **실제로 바뀐 필드만** 추린다."""
    data = extract_json(text)
    if not isinstance(data, dict):
        raise AIResponseError("AI 수정 응답 형식이 올바르지 않습니다")
    reply = _clean_str(data.get("reply"), 300) or "수정했어요."
    edits = data.get("edits") or []
    if not isinstance(edits, list):
        raise AIResponseError("AI 수정 응답의 edits 가 배열이 아닙니다")

    changes: dict[int, dict[str, Any]] = {}
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        try:
            index = int(edit.get("index"))
        except (TypeError, ValueError):
            continue
        if not 1 <= index <= len(current):
            continue
        log = current[index - 1]
        new = normalize_entry(
            edit.get("entry"),
            tz=tz,
            fallback_time=log.event_time,
            fallback_text=log.ai_summary,
            categories=categories,
        )
        diff = {
            name: getattr(new, name)
            for name in AI_EDITABLE_FIELDS
            if getattr(new, name) != getattr(log, name)
        }
        if diff:
            changes.setdefault(log.id, {}).update(diff)
    return ParsedEdit(changes=changes, reply=reply)


# ── 하루 회고 응답 ───────────────────────────────


def parse_daily_summary(text: str | None) -> list[str]:
    data = extract_json(text)
    lines = data.get("lines") if isinstance(data, dict) else data
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list):
        lines = []
    cleaned = [c for c in (_clean_str(line, 200) for line in lines) if c][:3]
    if not cleaned:
        raise AIResponseError("AI 회고 응답이 비어 있습니다")
    return cleaned


# ── 하루 일기 응답 ───────────────────────────────

DIARY_MIN_SENTENCES = 4  # 너무 짧으면 다시 쓰게 한다 (요청은 6~8문장)
DIARY_MAX_PARAGRAPHS = 4
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


def _group(sentences: list[str], groups: int) -> list[str]:
    """문장들을 순서대로 groups 개 문단으로 고르게 나눈다."""
    size, extra = divmod(len(sentences), groups)
    out, i = [], 0
    for g in range(groups):
        n = size + (1 if g < extra else 0)
        if n:
            out.append(" ".join(sentences[i : i + n]))
        i += n
    return out


@dataclass
class ParsedDiary:
    title: str
    paragraphs: list[str]  # 문단 (문단 안은 한 줄로 이어 씀)
    focus: list[str] = field(default_factory=list)  # AI 가 고른 중심 기록 (기록용, 저장 안 함)


def parse_diary(text: str | None) -> ParsedDiary:
    data = extract_json(text)
    if not isinstance(data, dict):
        raise AIResponseError("AI 일기 응답 형식이 올바르지 않습니다")
    raw = data.get("paragraphs")
    if raw is None:
        raw = data.get("lines")  # 예전 형식
    if isinstance(raw, str):
        raw = re.split(r"\n\s*\n", raw)
    if not isinstance(raw, list):
        raw = []
    paragraphs = []
    for item in raw:
        cleaned = _clean_str(" ".join(str(item).split()) if item is not None else None, 600)
        if cleaned:
            paragraphs.append(cleaned)
    sentences = [s for p in paragraphs for s in split_sentences(p)]
    # 마침표 없이 오는 경우도 있어 글자 수로도 본다
    if len(sentences) < DIARY_MIN_SENTENCES and sum(len(p) for p in paragraphs) < 80:
        raise AIResponseError(f"AI 일기가 너무 짧습니다 ({len(sentences)}문장)")
    # 읽기 좋게: 한 덩어리로 오면 2~3문단으로 나누고, 너무 잘게 쪼개 오면 3문단으로 묶는다
    if len(paragraphs) == 1 or len(paragraphs) > DIARY_MAX_PARAGRAPHS:
        paragraphs = _group(sentences, 3 if len(sentences) >= 6 else 2)
    title = (_clean_str(data.get("title"), 40) or "").strip("\"'“”‘’「」〈〉《》 ")
    focus = normalize_str_list(data.get("focus"), max_items=2)
    return ParsedDiary(title=title or "오늘의 일기", paragraphs=paragraphs, focus=focus)


# ── 카테고리 제안 응답 ───────────────────────────


@dataclass
class ParsedSuggestion:
    kind: str  # add | merge
    name: str
    reason: str
    target: str | None = None
    emoji: str | None = None
    description: str | None = None
    match_tags: list[str] = field(default_factory=list)


def parse_category_suggestions(text: str | None) -> list[ParsedSuggestion]:
    """형식이 틀린 항목은 버리고 나머지만 살린다. 제안이 없는 것(빈 배열)은 정상."""
    data = extract_json(text)
    items = data.get("suggestions") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise AIResponseError("카테고리 제안 응답에 suggestions 목록이 없습니다")
    out: list[ParsedSuggestion] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        name = _clean_str(item.get("name"), 20)
        reason = _clean_str(item.get("reason"), 200)
        if kind not in ("add", "merge") or not name or not reason:
            continue
        name = re.sub(r"\s*/\s*", "/", name.lstrip("#"))
        if kind == "merge":
            target = _clean_str(item.get("target"), 20)
            if not target:
                continue
            out.append(ParsedSuggestion(kind="merge", name=name, target=re.sub(r"\s*/\s*", "/", target), reason=reason))
        else:
            tags = normalize_tags(item.get("match_tags"))
            if not tags:
                continue
            emoji = _clean_str(item.get("emoji"), 8) or "🏷️"
            description = _clean_str(item.get("description"), 100) or ", ".join(tags[:4])
            out.append(ParsedSuggestion(kind="add", name=name, reason=reason, emoji=emoji,
                                        description=description, match_tags=tags))
    return out
