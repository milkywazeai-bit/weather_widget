"""환경변수(.env)와 원터치 루틴 버튼 설정을 불러온다.

사용법::

    from app.config import get_settings
    settings = get_settings()
    settings.tz            # ZoneInfo("Asia/Seoul")
    settings.routines      # [Routine(label="☕ 모닝커피", ...), ...]
"""

from __future__ import annotations

import json
import logging
from functools import cached_property, lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.timeutil import get_tz

logger = logging.getLogger(__name__)

# memex/ 폴더. 상대 경로는 모두 이 폴더 기준으로 해석한다
# (어느 폴더에서 실행하든 같은 data/ 를 쓰도록).
BASE_DIR = Path(__file__).resolve().parent.parent


class Routine(BaseModel):
    """원터치 루틴 버튼 1개."""

    label: str = Field(min_length=1, description="버튼에 보이는 글자 (예: ☕ 모닝커피)")
    text: str = Field(min_length=1, description="기록될 문장 (예: 모닝커피 마심)")
    category: str | None = Field(
        default=None, description="지정하면 AI 없이 이 카테고리로 즉시 기록 (없는 카테고리면 AI 분류)"
    )
    tags: list[str] = Field(default_factory=list)

    @field_validator("label", "text")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("빈 값은 허용되지 않습니다")
        return v

    @field_validator("category")
    @classmethod
    def _strip_category(cls, v: str | None) -> str | None:
        # 카테고리 이름이 맞는지는 실행 시 DB 목록으로 확인한다 (목록이 늘거나 줄 수 있으므로).
        # 없는 카테고리면 AI 가 분류한다.
        return v.strip() or None if v is not None else None


def parse_routines_env(value: str) -> list[Routine]:
    """``ROUTINES`` 환경변수 파싱.

    형식: ``버튼글자=기록문장;버튼글자=기록문장``
    ``=`` 가 없으면 버튼 글자를 그대로 기록 문장으로 쓴다.
    """
    routines: list[Routine] = []
    for chunk in value.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        label, sep, text = chunk.partition("=")
        routines.append(Routine(label=label, text=text if sep and text.strip() else label))
    return routines


def load_routines_file(path: Path) -> list[Routine]:
    """``config/routines.json`` 로드. 파일이 없으면 빈 목록."""
    if not path.exists():
        logger.warning("루틴 설정 파일이 없습니다: %s (루틴 버튼 없이 실행)", path)
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path} 는 JSON 배열이어야 합니다")
    return [Routine.model_validate(item) for item in data]


def _resolve(path: Path) -> Path:
    return path if path.is_absolute() else (BASE_DIR / path)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str = ""
    allowed_telegram_user_id: int | None = None

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"

    api_secret_key: str = ""

    timezone: str = "Asia/Seoul"
    database_path: Path = Path("data/memex.db")
    media_dir: Path = Path("data/media")
    routines_path: Path = Path("config/routines.json")
    routines: str = ""  # ROUTINES 환경변수 (원문). 해석 결과는 routine_list

    host: str = "127.0.0.1"
    port: int = 8000
    public_url: str = ""  # 바깥에서 여는 웹 주소 (예: https://nanal.1-2-3-4.sslip.io). /web 명령에서 안내

    # 구글 드라이브 백업 (8.5단계). 둘 다 있어야 켜진다
    google_client_id: str = ""
    google_client_secret: str = ""
    drive_folder_name: str = "나날 백업"
    backup_hour: int = Field(default=4, ge=0, le=23, description="매일 몇 시에 자동 백업할지 (현지 시각)")
    google_token_path: Path | None = None  # 비우면 DB 옆 google_token.json

    # 하루 일기: 매일 이 시각에 전날 일기를 텔레그램으로 보냄. -1 이면 자동 전송 끔 (/diary 는 계속 가능)
    diary_hour: int = Field(default=8, ge=-1, le=23, description="전날 일기를 보낼 시각 (현지 시각, -1=끔)")

    @field_validator("allowed_telegram_user_id", mode="before")
    @classmethod
    def _blank_user_id(cls, v):
        # .env 에 "ALLOWED_TELEGRAM_USER_ID=" 처럼 비워 두면 None
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        get_tz(v)  # 잘못된 이름이면 ValueError
        return v

    @field_validator("gemini_model")
    @classmethod
    def _default_model(cls, v: str) -> str:
        return v.strip() or "gemini-3.5-flash"

    @field_validator("database_path", "media_dir", "routines_path")
    @classmethod
    def _abs_path(cls, v: Path) -> Path:
        return _resolve(v)

    # ── 파생 값 ────────────────────────────────────

    @property
    def tz(self) -> ZoneInfo:
        return get_tz(self.timezone)

    @property
    def telegram_enabled(self) -> bool:
        """봇 토큰과 허용 사용자 ID가 모두 있어야 봇을 켠다.

        허용 ID 없이 봇을 켜면 누구의 메시지든 막아야 하므로 의미가 없고,
        실수로 화이트리스트가 비는 상황을 원천 차단한다.
        """
        return bool(self.telegram_bot_token.strip()) and self.allowed_telegram_user_id is not None

    @property
    def drive_enabled(self) -> bool:
        return bool(self.google_client_id.strip()) and bool(self.google_client_secret.strip())

    @property
    def google_token_file(self) -> Path:
        if self.google_token_path:
            return _resolve(self.google_token_path)
        return self.database_path.parent / "google_token.json"

    @property
    def gemini_enabled(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @property
    def api_enabled(self) -> bool:
        """API 비밀키가 비어 있으면 /api/v1/* 는 전부 거부한다 (안전 기본값)."""
        return bool(self.api_secret_key.strip())

    @cached_property
    def routine_list(self) -> list[Routine]:
        if self.routines.strip():
            return parse_routines_env(self.routines)
        return load_routines_file(self.routines_path)

    def warnings(self) -> list[str]:
        """실행 시 사용자에게 보여줄 설정 경고 (한국어)."""
        msgs: list[str] = []
        if not self.telegram_bot_token.strip():
            msgs.append("TELEGRAM_BOT_TOKEN 이 비어 있어 텔레그램 봇을 끄고 실행합니다.")
        elif self.allowed_telegram_user_id is None:
            msgs.append("ALLOWED_TELEGRAM_USER_ID 가 비어 있어 텔레그램 봇을 끄고 실행합니다.")
        if not self.gemini_enabled:
            msgs.append("GEMINI_API_KEY 가 비어 있어 AI 분류를 할 수 없습니다. 원본만 저장됩니다.")
        if not self.drive_enabled:
            msgs.append("GOOGLE_CLIENT_ID/SECRET 이 비어 있어 구글 드라이브 자동 백업을 끄고 실행합니다.")
        if not self.api_enabled:
            msgs.append("API_SECRET_KEY 가 비어 있어 /api/v1/* 요청을 모두 거부합니다.")
        return msgs


@lru_cache
def get_settings() -> Settings:
    return Settings()
