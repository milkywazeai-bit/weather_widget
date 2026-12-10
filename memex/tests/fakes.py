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


class FakeMessenger:
    """텔레그램 대신 보낸/고친 메시지를 기록한다."""

    def __init__(self, *, fail_send: bool = False, fail_edit: bool = False):
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.documents: list[dict[str, Any]] = []
        self.fail_send = fail_send
        self.fail_edit = fail_edit
        self._next_id = 1000

    async def send(self, chat_id, text, *, reply_to=None, reply_markup=None):
        if self.fail_send:
            raise RuntimeError("send 실패")
        self._next_id += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_to": reply_to,
                          "reply_markup": reply_markup, "message_id": self._next_id})
        return self._next_id

    async def edit(self, chat_id, message_id, text, *, reply_markup=None):
        if self.fail_edit:
            raise RuntimeError("edit 실패")
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text,
                            "reply_markup": reply_markup})

    async def send_document(self, chat_id, filename, data, *, caption=None):
        self.documents.append({"chat_id": chat_id, "filename": filename, "data": data, "caption": caption})

    @property
    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent] + [m["text"] for m in self.edited]
