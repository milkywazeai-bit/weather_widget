import json

import pytest
from pydantic import ValidationError

from app.config import (
    BASE_DIR,
    Routine,
    Settings,
    load_routines_file,
    parse_routines_env,
)

ENV_KEYS = [
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_TELEGRAM_USER_ID",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "API_SECRET_KEY",
    "TIMEZONE",
    "DATABASE_PATH",
    "MEDIA_DIR",
    "ROUTINES_PATH",
    "ROUTINES",
    "HOST",
    "PORT",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """컨테이너/PC의 실제 환경변수가 테스트에 섞이지 않도록 비운다."""
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def make(**kwargs) -> Settings:
    # 실제 .env 파일은 읽지 않는다
    return Settings(_env_file=None, **kwargs)


def test_defaults():
    s = make()
    assert s.gemini_model == "gemini-2.5-flash"
    assert s.timezone == "Asia/Seoul"
    assert str(s.tz) == "Asia/Seoul"
    assert s.database_path == BASE_DIR / "data" / "memex.db"
    assert s.media_dir == BASE_DIR / "data" / "media"
    assert s.port == 8000
    assert not s.telegram_enabled
    assert not s.gemini_enabled
    assert not s.api_enabled
    assert not s.drive_enabled
    assert s.drive_folder_name == "Memex 백업" and s.backup_hour == 4


def test_reads_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", "987654321")
    monkeypatch.setenv("GEMINI_API_KEY", "g-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-pro")
    monkeypatch.setenv("API_SECRET_KEY", "secret")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("BACKUP_HOUR", "3")
    s = make()
    assert s.allowed_telegram_user_id == 987654321
    assert s.telegram_enabled
    assert s.gemini_enabled
    assert s.api_enabled
    assert s.gemini_model == "gemini-2.5-pro"
    assert s.database_path == tmp_path / "x.db"  # 절대 경로는 그대로
    assert s.drive_enabled and s.backup_hour == 3
    assert s.google_token_file == tmp_path / "google_token.json"  # DB 옆
    assert s.warnings() == []


def test_reads_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("API_SECRET_KEY=from-file\nALLOWED_TELEGRAM_USER_ID=\nGEMINI_MODEL=\n", encoding="utf-8")
    s = Settings(_env_file=env)
    assert s.api_secret_key == "from-file"
    assert s.allowed_telegram_user_id is None  # 빈 값 → None
    assert s.gemini_model == "gemini-2.5-flash"  # 빈 값 → 기본 모델


def test_bot_disabled_without_whitelist():
    """토큰만 있고 허용 ID가 없으면 봇을 켜지 않는다 (화이트리스트 공백 방지)."""
    s = make(telegram_bot_token="123:abc")
    assert not s.telegram_enabled
    assert any("ALLOWED_TELEGRAM_USER_ID" in w for w in s.warnings())


def test_invalid_timezone_rejected():
    with pytest.raises(ValidationError):
        make(timezone="Mars/Olympus")


def test_invalid_user_id_rejected():
    with pytest.raises(ValidationError):
        make(allowed_telegram_user_id="내아이디")


# ── 루틴 ────────────────────────────────────────


def test_default_routines_file_is_valid():
    routines = load_routines_file(BASE_DIR / "config" / "routines.json")
    assert routines, "기본 루틴이 최소 1개는 있어야 한다"
    assert all(isinstance(r, Routine) for r in routines)


def test_routines_from_file(tmp_path):
    path = tmp_path / "routines.json"
    path.write_text(
        json.dumps([{"label": "🚶 산책", "text": "산책함", "category": "운동/신체"}], ensure_ascii=False),
        encoding="utf-8",
    )
    s = make(routines_path=path)
    assert [r.label for r in s.routine_list] == ["🚶 산책"]
    assert s.routine_list[0].category == "운동/신체"


def test_routines_missing_file_is_empty(tmp_path):
    s = make(routines_path=tmp_path / "없음.json")
    assert s.routine_list == []


def test_routines_env_overrides_file(tmp_path):
    path = tmp_path / "routines.json"
    path.write_text(json.dumps([{"label": "파일", "text": "파일"}]), encoding="utf-8")
    s = make(routines_path=path, routines="☕ 모닝커피=모닝커피 마심; 💊 영양제 =영양제 먹음 ;")
    assert [(r.label, r.text) for r in s.routine_list] == [
        ("☕ 모닝커피", "모닝커피 마심"),
        ("💊 영양제", "영양제 먹음"),
    ]


def test_parse_routines_env_without_text():
    assert [(r.label, r.text) for r in parse_routines_env("🧘 명상")] == [("🧘 명상", "🧘 명상")]
    assert [(r.label, r.text) for r in parse_routines_env("🧘 명상=")] == [("🧘 명상", "🧘 명상")]
    assert parse_routines_env(" ; ; ") == []


def test_routine_category_checked_at_runtime():
    """카테고리는 DB 에서 늘거나 줄기 때문에 설정 단계에서는 막지 않는다 (없으면 실행 시 AI 분류)."""
    assert Routine(label="x", text="x", category=" 골프 ").category == "골프"
    assert Routine(label="x", text="x", category="  ").category is None


def test_routines_file_must_be_list(tmp_path):
    path = tmp_path / "routines.json"
    path.write_text('{"label": "x"}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_routines_file(path)
