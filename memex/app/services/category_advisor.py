"""AI 카테고리 제안 → 사용자 승인 → 반영.

흐름
1. ``suggest()``: 최근 60일 통계(카테고리별 건수, 태그×카테고리 건수)를 Gemini 에 보내 제안을 받는다.
2. AI 제안을 그대로 믿지 않고 **코드가 다시 검사**한다 (실제 건수, 최대 개수, 거절 이력, 중복).
3. 통과한 것만 ``category_suggestions`` 에 pending 으로 저장 → 텔레그램에 [✅][❌] 버튼으로 보여준다.
4. ``accept()`` 하면 카테고리 추가(또는 병합) + AI 분류 목록 즉시 갱신.
   새 카테고리는 ``move_past()`` 로 과거 기록을 태그 기준으로 옮길 수 있다 (선택).

카테고리 변경은 항상 사용자 승인으로만 일어난다. 이 모듈이 스스로 바꾸는 일은 없다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

from app.constants import FALLBACK_CATEGORY
from app.db.models import Category, CategorySuggestion
from app.db.repository import Repository
from app.services import prompts
from app.services.ai_parser import ParsedSuggestion
from app.services.categories import CategoryRegistry
from app.timeutil import parse_iso, to_iso

logger = logging.getLogger(__name__)

WINDOW_DAYS = 60  # 최근 몇 일의 기록을 보고 제안할지
MIN_ADD_COUNT = 15  # 새 카테고리 근거 최소 건수 (60일)
MAX_MERGE_COUNT = 3  # 병합 제안 대상: 60일 동안 이 건수 이하로만 쓰인 카테고리
MIN_TOTAL_LOGS = 30  # 전체 기록이 이보다 적으면 제안하지 않음 (판단 근거 부족)
MAX_ACTIVE = 12  # 활성 카테고리 최대 개수 (너무 많으면 AI 분류가 흔들림)
MAX_SUGGESTIONS = 3  # 한 번에 최대 제안 수
MAX_NAME_LEN = 12
TOP_TAGS = 80  # AI 에게 보여줄 태그 통계 줄 수


class AdvisorError(Exception):
    """사용자에게 그대로 보여줄 수 있는 한국어 메시지."""


@dataclass
class SuggestRun:
    new: list[CategorySuggestion] = field(default_factory=list)
    total_logs: int = 0
    skipped_reason: str | None = None  # 제안을 아예 만들지 않은 이유 (기록 부족, AI 없음)


@dataclass
class AcceptResult:
    suggestion: CategorySuggestion
    category: Category | None = None  # add 일 때 새 카테고리
    movable_count: int = 0  # add: 옮길 수 있는 과거 기록 수
    moved_count: int = 0  # merge: 실제로 옮겨진 기록 수


class CategoryAdvisor:
    def __init__(
        self,
        repo: Repository,
        registry: CategoryRegistry,
        gemini,  # GeminiService | None
        tz: ZoneInfo,
        *,
        window_days: int = WINDOW_DAYS,
        min_add_count: int = MIN_ADD_COUNT,
        max_merge_count: int = MAX_MERGE_COUNT,
        min_total_logs: int = MIN_TOTAL_LOGS,
        max_active: int = MAX_ACTIVE,
    ):
        self.repo = repo
        self.registry = registry
        self.gemini = gemini
        self.tz = tz
        self.window_days = window_days
        self.min_add_count = min_add_count
        self.max_merge_count = max_merge_count
        self.min_total_logs = min_total_logs
        self.max_active = max_active

    def window_start(self) -> str:
        return to_iso(parse_iso(self.repo.now(), self.tz) - timedelta(days=self.window_days), self.tz)

    # ── 1. 제안 만들기 ──────────────────────────

    async def suggest(self) -> SuggestRun:
        since = self.window_start()
        counts = await self.repo.category_counts(since=since)
        total = sum(counts.values())
        run = SuggestRun(total_logs=total)
        if self.gemini is None:
            run.skipped_reason = "AI 키가 없어 제안을 만들 수 없어요."
            return run
        if total < self.min_total_logs:
            run.skipped_reason = (
                f"최근 {self.window_days}일 기록이 {total}건이라 아직 판단하기 일러요 "
                f"({self.min_total_logs}건부터 제안해요)."
            )
            return run

        await self.registry.refresh()
        history = await self.repo.list_suggestions()
        rejected = [self._label(s) for s in history if s.status == "rejected"]
        room = max(0, self.max_active - len(self.registry.active) - sum(
            1 for s in history if s.status == "pending" and s.kind == "add"))
        prompt = prompts.build_category_suggest_prompt(
            window_days=self.window_days,
            total=total,
            categories=[(c.name, c.description, counts.get(c.name, 0)) for c in self.registry.active],
            tag_stats=(await self.repo.tag_stats(since=since))[:TOP_TAGS],
            rejected=rejected,
            room=room,
        )
        raw = await self.gemini.suggest_categories(
            prompt=prompt, min_count=self.min_add_count, max_suggestions=MAX_SUGGESTIONS
        )

        for item in raw:
            if len(run.new) >= MAX_SUGGESTIONS:
                break
            reason = await self._reject_reason(item, counts, history, room, since)
            if reason:
                logger.info("카테고리 제안 걸러냄 (%s %s): %s", item.kind, item.name, reason)
                continue
            sample = (
                await self.repo.count_logs_with_tags(item.match_tags, since=since)
                if item.kind == "add" else counts.get(item.name, 0)
            )
            saved = await self.repo.add_suggestion(
                kind=item.kind, name=item.name, target=item.target, emoji=item.emoji,
                description=item.description, reason=item.reason, match_tags=item.match_tags, sample_count=sample,
            )
            history.append(saved)
            run.new.append(saved)
            if item.kind == "add":
                room -= 1
        return run

    @staticmethod
    def _label(s: CategorySuggestion | ParsedSuggestion) -> str:
        return f"추가: {s.name}" if s.kind == "add" else f"병합: {s.name} → {s.target}"

    async def _reject_reason(
        self, item: ParsedSuggestion, counts: dict[str, int], history: list[CategorySuggestion], room: int, since: str
    ) -> str | None:
        """AI 제안을 코드로 다시 검사. 문제가 있으면 그 이유, 없으면 None."""
        # 같은 제안이 이미 대기 중이거나, 거절된 적이 있으면 다시 하지 않는다
        for old in history:
            if old.kind == item.kind and old.name == item.name and (item.kind == "add" or old.target == item.target):
                if old.status in ("pending", "rejected"):
                    return f"이미 {old.status}"
        if item.kind == "add":
            if room <= 0:
                return "카테고리 최대 개수"
            if len(item.name) > MAX_NAME_LEN:
                return "이름이 너무 김"
            if self.registry.get(item.name) is not None and self.registry.is_active(item.name):
                return "이미 있는 카테고리"
            if any(s.kind == "add" and s.status == "pending" and set(s.match_tags) & set(item.match_tags)
                   for s in history):
                return "대기 중인 제안과 태그가 겹침"
            count = await self.repo.count_logs_with_tags(item.match_tags, since=since)
            if count < self.min_add_count:
                return f"근거 부족 ({count}건)"
            return None
        # merge
        if item.name == FALLBACK_CATEGORY:
            return "기타/메모는 병합 불가"
        if not self.registry.is_active(item.name) or not self.registry.is_active(item.target):
            return "없는 카테고리"
        if item.name == item.target:
            return "같은 카테고리"
        if counts.get(item.name, 0) > self.max_merge_count:
            return f"아직 자주 쓰임 ({counts.get(item.name, 0)}건)"
        category = self.registry.get(item.name)
        if category is not None and category.created_at and parse_iso(category.created_at, self.tz) > parse_iso(since, self.tz):
            return "만든 지 얼마 안 됨"
        if any(s.kind == "merge" and s.status == "pending" and item.name in (s.name, s.target) for s in history):
            return "대기 중인 병합과 겹침"
        return None

    # ── 2. 승인 / 거절 ──────────────────────────

    async def _pending(self, suggestion_id: int) -> CategorySuggestion:
        suggestion = await self.repo.get_suggestion(suggestion_id)
        if suggestion is None:
            raise AdvisorError("제안을 찾을 수 없어요.")
        if suggestion.status != "pending":
            raise AdvisorError("이미 처리한 제안이에요.")
        return suggestion

    async def accept(self, suggestion_id: int) -> AcceptResult:
        s = await self._pending(suggestion_id)
        await self.registry.refresh()
        try:
            if s.kind == "add":
                if len(self.registry.active) >= self.max_active and not self.registry.get(s.name):
                    raise AdvisorError(f"카테고리는 최대 {self.max_active}개까지예요. 먼저 하나를 합쳐 주세요.")
                category = await self.repo.add_category(
                    name=s.name, emoji=s.emoji or "🏷️", description=s.description or s.name
                )
                await self.repo.decide_suggestion(s.id, "accepted")
                await self.registry.refresh()
                movable = await self.repo.count_logs_with_tags(s.match_tags)
                return AcceptResult(await self.repo.get_suggestion(s.id), category=category, movable_count=movable)
            moved = await self.repo.merge_category(s.name, s.target)
            await self.repo.decide_suggestion(s.id, "accepted", moved_count=moved)
            await self.registry.refresh()
            return AcceptResult(await self.repo.get_suggestion(s.id), moved_count=moved)
        except ValueError as exc:  # 그사이 카테고리가 바뀐 경우 등
            raise AdvisorError(f"반영하지 못했어요: {exc}") from exc

    async def reject(self, suggestion_id: int) -> CategorySuggestion:
        s = await self._pending(suggestion_id)
        await self.repo.decide_suggestion(s.id, "rejected")
        return await self.repo.get_suggestion(s.id)  # type: ignore[return-value]

    async def move_past(self, suggestion_id: int) -> int:
        """승인된 '추가' 제안: 태그가 맞는 과거 기록을 새 카테고리로 옮긴다 (한 번만)."""
        s = await self.repo.get_suggestion(suggestion_id)
        if s is None or s.kind != "add" or s.status != "accepted":
            raise AdvisorError("옮길 수 있는 제안이 아니에요.")
        if s.moved_count is not None:
            raise AdvisorError("이미 처리했어요.")
        if not self.registry.is_active(s.name):
            raise AdvisorError(f"'{s.name}' 카테고리를 지금은 쓰지 않아요.")
        moved = await self.repo.move_logs_by_tags(s.match_tags, s.name)
        await self.repo.set_suggestion_moved(s.id, moved)
        return moved

    async def keep_future_only(self, suggestion_id: int) -> None:
        s = await self.repo.get_suggestion(suggestion_id)
        if s is None or s.kind != "add" or s.status != "accepted":
            raise AdvisorError("처리할 수 있는 제안이 아니에요.")
        if s.moved_count is not None:
            raise AdvisorError("이미 처리했어요.")
        await self.repo.set_suggestion_moved(s.id, 0)

    # ── 3. 현황 ─────────────────────────────────

    async def overview(self) -> tuple[list[tuple[Category, int, int]], list[Category]]:
        """([(사용 중 카테고리, 전체 건수, 최근 60일 건수)], 합쳐진 카테고리 목록)."""
        await self.registry.refresh()
        total = await self.repo.category_counts()
        recent = await self.repo.category_counts(since=self.window_start())
        active = [(c, total.get(c.name, 0), recent.get(c.name, 0)) for c in self.registry.active]
        merged = [c for c in self.registry.all if not c.is_active and c.merged_into]
        return active, merged
