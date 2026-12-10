"""HTTP API 인증: 모든 /api/v1/* 요청은 ``X-API-Key`` 헤더가 API_SECRET_KEY 와 같아야 한다."""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request, status
from fastapi.security import APIKeyHeader

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def require_api_key(request: Request) -> None:
    settings = request.app.state.services.settings
    expected = settings.api_secret_key.strip()
    if not expected:
        # 비밀키를 설정하지 않았으면 누구에게도 열지 않는다 (안전 기본값)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API_SECRET_KEY 가 설정되지 않아 API 를 사용할 수 없어요.",
        )
    provided = await api_key_header(request) or ""
    # 길이·내용 비교 시간을 일정하게 해서 키를 추측하는 공격을 막는다
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="API 키가 없거나 올바르지 않아요.",
            headers={"WWW-Authenticate": "X-API-Key"},
        )
