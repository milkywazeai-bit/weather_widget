"""카테고리 목록 (DB categories 표의 메모리 사본) + 이름 정리.

- 기본 7개로 시작하고, AI 제안을 사용자가 승인하면 늘어나거나(추가) 줄어든다(병합).
- 병합된 카테고리 이름이 들어오면 합쳐진 곳으로 안내한다 (예: '취미/문화' → '여가').
- AI 가 비슷한 말('운동', '쇼핑')로 답해도 사용 중인 카테고리로 맞춘다. 모르면 '기타/메모'.
"""

from __future__ import annotations

import re
from typing import Any

from app.constants import BASE_CATEGORIES, FALLBACK_CATEGORY
from app.db.models import Category

# 흔한 표현 → 기본 카테고리 이름 (기본 카테고리가 병합됐으면 병합된 곳으로 따라간다)
ALIASES: dict[str, str] = {
    "음식": "식사",
    "식단": "식사",
    "외식": "식사",
    "건강": "운동/신체",
    "수면": "운동/신체",
    "감정": "감정/생각",
    "회고": "감정/생각",
    "업무": "일정/업무",
    "쇼핑": "소비/장소",
    "지출": "소비/장소",
    "여행": "소비/장소",
    "취미": "취미/문화",
    "독서": "취미/문화",
    "메모": "기타/메모",
}


def base_categories() -> list[Category]:
    return [
        Category(id=i + 1, name=name, emoji=emoji, description=desc, sort_order=i, is_base=True)
        for i, (name, emoji, desc) in enumerate(BASE_CATEGORIES)
    ]


class CategoryRegistry:
    def __init__(self, repo: Any = None, categories: list[Category] | None = None):
        self._repo = repo
        self._all: list[Category] = list(categories) if categories is not None else base_categories()

    @classmethod
    def static_base(cls) -> CategoryRegistry:
        """DB 없이 기본 7개만 (테스트·기본값용)."""
        return cls()

    async def refresh(self) -> None:
        """DB 에서 다시 읽기 (카테고리를 추가·병합한 뒤 호출)."""
        if self._repo is not None:
            self._all = await self._repo.list_categories(include_inactive=True)

    # ── 조회 ────────────────────────────────────

    @property
    def all(self) -> list[Category]:
        return list(self._all)

    @property
    def active(self) -> list[Category]:
        return [c for c in self._all if c.is_active]

    @property
    def names(self) -> list[str]:
        return [c.name for c in self.active]

    @property
    def fallback(self) -> str:
        return FALLBACK_CATEGORY

    def get(self, name: str) -> Category | None:
        return next((c for c in self._all if c.name == name), None)

    def by_id(self, category_id: int) -> Category | None:
        return next((c for c in self._all if c.id == category_id), None)

    def is_active(self, name: str | None) -> bool:
        return bool(name) and any(c.name == name for c in self.active)

    def emoji(self, name: str) -> str:
        category = self.get(name)
        return category.emoji if category else "•"

    def resolve(self, name: str | None) -> str | None:
        """사용 중이면 그대로, 병합돼 숨겨졌으면 합쳐진 곳. 모르면 None."""
        seen: set[str] = set()
        while name and name not in seen:
            seen.add(name)
            category = self.get(name)
            if category is None:
                return None
            if category.is_active:
                return category.name
            name = category.merged_into
        return None

    # ── AI 응답 정리 ────────────────────────────

    def normalize(self, value: Any) -> str:
        """AI 가 준 카테고리 값 → 사용 중인 카테고리 이름 (모르면 '기타/메모')."""
        if not isinstance(value, str):
            return self.fallback
        text = re.sub(r"\s*/\s*", "/", value.strip())
        if resolved := self.resolve(text):
            return resolved
        if text in ALIASES and (resolved := self.resolve(ALIASES[text])):
            return resolved
        # '운동' → '운동/신체' 처럼 이름의 한 부분과 같으면
        for part in [text, *text.split("/")]:
            for category in self.active:
                if part and part in category.name.split("/"):
                    return category.name
            if part in ALIASES and (resolved := self.resolve(ALIASES[part])):
                return resolved
        return self.fallback

    def guide(self) -> str:
        """AI 프롬프트용 카테고리 설명 목록."""
        return "\n".join(f"{i}. {c.name}: {c.description}" for i, c in enumerate(self.active, start=1))
