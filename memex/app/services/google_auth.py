"""구글 로그인 (OAuth 2.0 기기 코드 방식) + 토큰 보관·자동 갱신.

서버에는 화면이 없으므로 '기기 코드' 방식을 쓴다:
1. 서버가 구글에 코드를 받아 온다 → 사용자에게 "google.com/device 에서 ABCD-EFGH 입력" 안내
2. 사용자가 휴대폰으로 입력하고 [허용]
3. 서버가 기다리다가(polling) 갱신 토큰(refresh token)을 받아 파일에 저장 (권한 600)
이후엔 접속 토큰이 만료돼도 갱신 토큰으로 자동 갱신된다. 사용자가 다시 할 일은 없다.

권한 범위는 ``drive.file`` — Memex 가 만든 파일만 보고 쓸 수 있다 (내 드라이브의 다른 파일은 못 본다).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive.file"
DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class NeedLogin(Exception):
    """구글 연결이 없거나 끊겼다 (다시 로그인 필요)."""


class AuthError(Exception):
    """로그인 과정 실패. 메시지는 사용자에게 보여줄 한국어."""


@dataclass
class DeviceLogin:
    user_code: str  # 사용자가 입력할 코드 (예: ABCD-EFGH)
    verification_url: str  # https://www.google.com/device
    device_code: str
    interval: float
    expires_at: float  # time.monotonic() 기준

    @property
    def expires_in_minutes(self) -> int:
        return max(1, int((self.expires_at - time.monotonic()) // 60))


class GoogleAuth:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_file: Path,
        *,
        http: httpx.AsyncClient,
        sleep=asyncio.sleep,
    ):
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.token_file = Path(token_file)
        self.http = http
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._access_token: str | None = None
        self._access_expires = 0.0

    # ── 토큰 파일 ───────────────────────────────

    def _read(self) -> dict:
        try:
            data = json.loads(self.token_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        # 다른 OAuth 클라이언트로 받은 토큰은 쓸 수 없다
        return data if data.get("client_id") == self.client_id and data.get("refresh_token") else {}

    def _write(self, data: dict) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".part")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # 나만 읽을 수 있게
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.token_file)

    @property
    def connected(self) -> bool:
        return bool(self._read())

    @property
    def account(self) -> str | None:
        return self._read().get("account")

    def set_account(self, account: str | None) -> None:
        data = self._read()
        if data:
            data["account"] = account
            self._write(data)

    def forget(self) -> None:
        self._access_token = None
        self._access_expires = 0.0
        self.token_file.unlink(missing_ok=True)

    # ── 기기 코드 로그인 ────────────────────────

    async def start_device_login(self) -> DeviceLogin:
        try:
            r = await self.http.post(DEVICE_CODE_URL, data={"client_id": self.client_id, "scope": SCOPE})
        except httpx.HTTPError as exc:
            raise AuthError("구글에 연결하지 못했어요. 인터넷 연결을 확인해 주세요.") from exc
        body = _json(r)
        if r.status_code != 200:
            logger.warning("기기 코드 요청 실패: %s %s", r.status_code, body)
            raise AuthError(_explain(body, "구글 로그인 준비에 실패했어요."))
        return DeviceLogin(
            user_code=body["user_code"],
            verification_url=body.get("verification_url") or body.get("verification_uri") or "https://www.google.com/device",
            device_code=body["device_code"],
            interval=float(body.get("interval", 5)),
            expires_at=time.monotonic() + float(body.get("expires_in", 1800)),
        )

    async def wait_for_approval(self, login: DeviceLogin) -> None:
        """사용자가 허용할 때까지 기다렸다가 토큰을 저장한다. 거절·만료면 AuthError."""
        interval = login.interval
        while time.monotonic() < login.expires_at:
            await self._sleep(interval)
            try:
                r = await self.http.post(TOKEN_URL, data={
                    "client_id": self.client_id, "client_secret": self.client_secret,
                    "device_code": login.device_code, "grant_type": DEVICE_GRANT,
                })
            except httpx.HTTPError:
                logger.warning("구글 로그인 확인 중 연결 오류 (다시 시도)", exc_info=True)
                continue
            body = _json(r)
            error = body.get("error")
            if r.status_code == 200 and body.get("refresh_token"):
                self._write({"client_id": self.client_id, "refresh_token": body["refresh_token"],
                             "scope": body.get("scope", SCOPE)})
                self._remember_access(body)
                return
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            if error == "access_denied":
                raise AuthError("구글 연결을 거절했어요.")
            if error == "expired_token":
                break
            raise AuthError(_explain(body, "구글 로그인에 실패했어요."))
        raise AuthError("코드 입력 시간이 지났어요. 다시 시도해 주세요.")

    # ── 접속 토큰 ───────────────────────────────

    def _remember_access(self, body: dict) -> None:
        self._access_token = body.get("access_token")
        self._access_expires = time.monotonic() + float(body.get("expires_in", 3600)) - 120  # 2분 여유

    async def access_token(self, *, force_refresh: bool = False) -> str:
        async with self._lock:
            if self._access_token and not force_refresh and time.monotonic() < self._access_expires:
                return self._access_token
            data = self._read()
            if not data:
                raise NeedLogin("구글 드라이브가 연결되어 있지 않아요.")
            try:
                r = await self.http.post(TOKEN_URL, data={
                    "client_id": self.client_id, "client_secret": self.client_secret,
                    "refresh_token": data["refresh_token"], "grant_type": "refresh_token",
                })
            except httpx.HTTPError as exc:
                raise AuthError("구글에 연결하지 못했어요.") from exc
            body = _json(r)
            if r.status_code == 200 and body.get("access_token"):
                self._remember_access(body)
                return self._access_token  # type: ignore[return-value]
            if body.get("error") in ("invalid_grant", "unauthorized_client", "invalid_client"):
                # 사용자가 권한을 취소했거나, 테스트 모드 앱의 7일 만료 등
                logger.warning("구글 토큰이 더 이상 유효하지 않음: %s", body)
                self.forget()
                raise NeedLogin("구글 드라이브 연결이 끊겼어요. 다시 연결해 주세요.")
            raise AuthError(_explain(body, "구글 인증 갱신에 실패했어요."))

    async def revoke(self) -> None:
        """연결 해제: 구글 쪽 권한도 취소하고 토큰 파일을 지운다."""
        data = self._read()
        if data:
            try:
                await self.http.post(REVOKE_URL, data={"token": data["refresh_token"]})
            except httpx.HTTPError:
                logger.warning("구글 권한 취소 요청 실패 (토큰 파일은 지움)", exc_info=True)
        self.forget()


def _json(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _explain(body: dict, default: str) -> str:
    error = body.get("error")
    if error in ("invalid_client", "unauthorized_client"):
        return ("구글 OAuth 클라이언트 설정이 맞지 않아요. GOOGLE_CLIENT_ID/SECRET 과 "
                "클라이언트 유형('TV 및 입력 제한 기기')을 확인해 주세요.")
    if error == "invalid_scope":
        return "구글 드라이브 권한(drive.file)을 요청할 수 없는 클라이언트예요."
    return f"{default} ({error or '알 수 없는 오류'})"
