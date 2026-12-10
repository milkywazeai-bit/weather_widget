"""테스트용 가짜 Gemini 클라이언트 (실제 API 키 없이 동작)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any


class FakeModels:
    def __init__(self, responses: list[Any]):
        # 각 항목: str(응답 텍스트) | dict/list(JSON 으로 변환) | Exception(발생시킴)
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if not self.responses:
            raise AssertionError("준비된 가짜 응답이 없습니다")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if not isinstance(item, str):
            item = json.dumps(item, ensure_ascii=False)
        return SimpleNamespace(text=item, parsed=None)


class FakeGeminiClient:
    def __init__(self, *responses: Any):
        self.models = FakeModels(list(responses))
        self.aio = SimpleNamespace(models=self.models)

    @property
    def calls(self):
        return self.models.calls
