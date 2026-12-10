"""구글 드라이브 REST API (v3) 최소 기능: 폴더 찾기·만들기, 파일 올리기·덮어쓰기, 목록, 지우기.

별도 구글 라이브러리 없이 httpx 로 직접 부른다 (의존성 최소화).
- 접속 토큰이 만료(401)되면 한 번 갱신해서 다시 시도
- 일시적 오류(429, 5xx, 연결 끊김)는 잠시 쉬었다가 최대 3번까지
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import httpx

from app.services.google_auth import GoogleAuth

logger = logging.getLogger(__name__)

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
RETRY_STATUS = {429, 500, 502, 503, 504}


class DriveError(Exception):
    """드라이브 요청 실패. 메시지는 사용자에게 보여줄 한국어."""


def _q(value: str) -> str:
    """검색식 문자열 안전 처리."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class DriveClient:
    def __init__(self, http: httpx.AsyncClient, auth: GoogleAuth, *, attempts: int = 3, sleep=asyncio.sleep):
        self.http = http
        self.auth = auth
        self.attempts = attempts
        self._sleep = sleep

    async def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        base_headers = kw.pop("headers", {})
        refreshed = force = False
        last: Exception | None = None
        attempt = 0
        while attempt < self.attempts:
            attempt += 1
            token = await self.auth.access_token(force_refresh=force)
            force = False
            headers = {**base_headers, "Authorization": f"Bearer {token}"}
            try:
                r = await self.http.request(method, url, headers=headers, **kw)
            except httpx.HTTPError as exc:
                last = exc
                if attempt < self.attempts:
                    await self._sleep(2 ** attempt)
                continue
            if r.status_code == 401 and not refreshed:  # 접속 토큰 만료 → 한 번만 갱신 후 재시도
                refreshed = force = True
                attempt -= 1
                continue
            if r.status_code in RETRY_STATUS and attempt < self.attempts:
                await self._sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise DriveError(_explain(r))
            return r
        raise DriveError("구글 드라이브에 연결하지 못했어요.") from last

    # ── 찾기 · 폴더 ─────────────────────────────

    async def find(self, name: str, parent: str, *, folder: bool = False) -> str | None:
        q = f"name = '{_q(name)}' and '{_q(parent)}' in parents and trashed = false"
        q += f" and mimeType {'=' if folder else '!='} '{FOLDER_MIME}'"
        r = await self._request("GET", f"{API}/files", params={"q": q, "fields": "files(id,name)", "pageSize": 10})
        files = r.json().get("files", [])
        return files[0]["id"] if files else None

    async def ensure_folder(self, name: str, parent: str = "root") -> str:
        found = await self.find(name, parent, folder=True)
        if found:
            return found
        r = await self._request(
            "POST", f"{API}/files", params={"fields": "id"},
            json={"name": name, "mimeType": FOLDER_MIME, "parents": [parent]},
        )
        return r.json()["id"]

    async def list_files(self, parent: str) -> list[dict]:
        """폴더 안 파일 목록 [{id, name, size}] (폴더 제외)."""
        out: list[dict] = []
        token = None
        while True:
            params = {
                "q": f"'{_q(parent)}' in parents and trashed = false and mimeType != '{FOLDER_MIME}'",
                "fields": "nextPageToken, files(id,name,size)", "pageSize": 1000,
            }
            if token:
                params["pageToken"] = token
            body = (await self._request("GET", f"{API}/files", params=params)).json()
            out += body.get("files", [])
            token = body.get("nextPageToken")
            if not token:
                return out

    # ── 올리기 ──────────────────────────────────

    async def upload(
        self, name: str, parent: str, content: bytes | Path, *, mime: str, file_id: str | None = None
    ) -> str:
        """새로 올리거나(file_id 없음) 기존 파일 내용을 바꾼다. 드라이브 파일 id 를 돌려준다.

        재개 가능 업로드(resumable) 방식: 큰 사진·음성도 같은 방법으로 올린다.
        """
        data = content.read_bytes() if isinstance(content, Path) else content
        if file_id:
            method, url, meta = "PATCH", f"{UPLOAD}/files/{file_id}", {"name": name}
        else:
            method, url, meta = "POST", f"{UPLOAD}/files", {"name": name, "parents": [parent]}
        try:
            start = await self._request(
                method, url, params={"uploadType": "resumable", "fields": "id"}, json=meta,
                headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(len(data))},
            )
        except DriveError:
            if file_id:  # 드라이브에서 지워진 파일이면 새로 만든다
                logger.info("드라이브 파일 %s 를 덮어쓰지 못해 새로 올림", file_id)
                return await self.upload(name, parent, data, mime=mime)
            raise
        location = start.headers.get("Location") or start.headers.get("location")
        if not location:
            raise DriveError("구글 드라이브 업로드 주소를 받지 못했어요.")
        r = await self._request("PUT", location, content=data, headers={"Content-Type": mime})
        return r.json()["id"]

    async def delete(self, file_id: str) -> None:
        await self._request("DELETE", f"{API}/files/{file_id}")

    async def account(self) -> str | None:
        """연결된 구글 계정 이메일 (표시용)."""
        try:
            r = await self._request("GET", f"{API}/about", params={"fields": "user(emailAddress)"})
            return r.json().get("user", {}).get("emailAddress")
        except DriveError:
            return None


def _explain(r: httpx.Response) -> str:
    try:
        error = r.json().get("error", {})
        reason = (error.get("errors") or [{}])[0].get("reason") or error.get("status") or ""
        message = error.get("message", "")
    except (ValueError, AttributeError):
        reason, message = "", r.text[:200]
    logger.warning("드라이브 오류 %s: %s %s", r.status_code, reason, message)
    if reason in ("storageQuotaExceeded", "quotaExceeded"):
        return "구글 드라이브 저장 공간이 가득 찼어요."
    if r.status_code == 403 and "accessNotConfigured" in (reason + message):
        return "구글 클라우드 프로젝트에서 'Google Drive API' 를 사용 설정해 주세요."
    if r.status_code == 404:
        return "드라이브에서 파일을 찾지 못했어요."
    return f"구글 드라이브 오류 ({r.status_code} {reason})".strip()
