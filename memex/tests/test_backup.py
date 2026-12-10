"""8.5단계: 구글 드라이브 백업 (가짜 구글로 로그인·업로드·정리·오류 처리 확인)."""

import asyncio
import os
import sqlite3
from datetime import datetime, timedelta

import httpx
import pytest

from app.bot.logic import BotLogic
from app.db.models import NewLifeLog
from app.services.backup_service import BackupError, BackupService, format_report, size_label
from app.services.google_auth import AuthError, GoogleAuth, NeedLogin
from app.services.media_storage import MediaStorage
from app.services.scheduler import DailyTask
from app.timeutil import today
from tests.conftest import KST
from tests.fake_google import FakeGoogle
from tests.fakes import FakeMessenger


async def no_sleep(_):
    return None


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
async def http(google):
    async with google.client() as client:
        yield client


@pytest.fixture
def media(tmp_path):
    return MediaStorage(tmp_path / "media")


@pytest.fixture
def make_backup(repo, db, http, media, tmp_path):
    def make(**kw):
        auth = GoogleAuth("cid", "csecret", tmp_path / "google_token.json", http=http, sleep=no_sleep)
        return BackupService(repo=repo, db=db, media_dir=media.media_dir, auth=auth, http=http, tz=KST,
                             drive_sleep=no_sleep, **kw)
    return make


@pytest.fixture
def backup(make_backup):
    return make_backup()


async def connect(backup):
    await backup.start_login()
    await backup._login_task
    assert backup.connected


async def add_log(repo, summary="점심 칼국수", event_time="2026-12-10T12:15:00+09:00", media_paths=()):
    raw = await repo.create_raw_input(source="telegram", input_type="text", recorded_at=event_time, raw_text=summary,
                                      media_paths=list(media_paths))
    (log,) = await repo.save_life_logs(raw.id, [NewLifeLog(
        event_time=event_time, category="식사", ai_summary=summary, sub_tags=["점심"], media_paths=list(media_paths))])
    return log


def photo(media, name_bytes=b"jpeg-bytes", when=datetime(2026, 12, 10, 12, 0)):
    return media.save_bytes(name_bytes, when=when, ext=".jpg")


# ── 연결 (기기 코드 로그인) ─────────────────────


async def test_device_login_saves_token_privately(backup, google, tmp_path):
    results = []

    async def on_done(account, error):
        results.append((account, error))

    login = await backup.start_login(on_done)
    assert (login.user_code, login.verification_url) == ("ABCD-EFGH", "https://www.google.com/device")
    assert login.expires_in_minutes in (29, 30)
    await backup._login_task
    assert results == [("me@example.com", None)]
    assert backup.connected and backup.auth.account == "me@example.com"
    token = tmp_path / "google_token.json"
    assert oct(os.stat(token).st_mode & 0o777) == "0o600"  # 나만 읽기
    assert "rt-1" in token.read_text()
    assert await backup.repo.get_state("drive_account") == "me@example.com"


@pytest.mark.parametrize("script, message", [
    (["access_denied"], "거절"),
    (["authorization_pending", "expired_token"], "시간이 지났어요"),
])
async def test_device_login_failures(backup, google, script, message):
    google.device_script = script
    results = []

    async def on_done(account, error):
        results.append(error)

    await backup.start_login(on_done)
    await backup._login_task
    (error,) = results
    assert isinstance(error, AuthError) and message in str(error)
    assert not backup.connected


async def test_device_login_slow_down(backup, google, make_backup):
    google.device_script = ["slow_down", "authorization_pending", "ok"]
    sleeps = []

    async def record(sec):
        sleeps.append(sec)

    backup.auth._sleep = record
    await connect(backup)
    assert sleeps == [5, 10, 10]  # slow_down 이면 5초 더 천천히


async def test_bad_client_config_explained(backup, google):
    google.device_code_error = "invalid_client"
    with pytest.raises(AuthError, match="TV 및 입력 제한 기기"):
        await backup.start_login()


async def test_token_from_other_client_ignored(backup, tmp_path):
    (tmp_path / "google_token.json").write_text('{"client_id": "other", "refresh_token": "x"}')
    assert not backup.connected


# ── 백업 ────────────────────────────────────────


async def test_run_requires_connection(backup):
    with pytest.raises(NeedLogin):
        await backup.run()


async def test_full_backup(backup, google, repo, media):
    p1 = photo(media, b"photo-1")
    p2 = photo(media, b"photo-2", when=datetime(2026, 11, 3, 9, 0))
    await add_log(repo, media_paths=[p1])
    await add_log(repo, "11월 기록", event_time="2026-11-03T09:00:00+09:00", media_paths=[p2])
    (media.media_dir / "2026" / "12" / "half.jpg.part").write_bytes(b"x")  # 쓰다 만 파일은 제외
    await connect(backup)

    report = await backup.run()
    day = today(KST).isoformat()
    tree = google.tree()["Memex 백업"]
    assert list(tree["DB"]) == [f"memex_{day}.db"]
    assert tree["사진·음성"]["2026"]["12"] == {p1.rsplit("/", 1)[1]: b"photo-1"}
    assert tree["사진·음성"]["2026"]["11"] == {p2.rsplit("/", 1)[1]: b"photo-2"}
    md = tree["기록(읽기용)"]
    assert set(md) == {"2026-11.md", "2026-12.md"}
    assert "# Memex 기록 2026년 12월" in md["2026-12.md"].decode() and "점심 칼국수" in md["2026-12.md"].decode()
    assert "11월 기록" not in md["2026-12.md"].decode()

    assert (report.media_uploaded, report.media_total, report.media_failed) == (2, 2, 0)
    assert report.months_updated == ["2026-11", "2026-12"]
    assert report.db_bytes == len(tree["DB"][f"memex_{day}.db"]) and report.account == "me@example.com"


async def test_db_snapshot_is_restorable(backup, google, repo, tmp_path):
    await add_log(repo, "복원 확인용")
    await connect(backup)
    await backup.run()
    (data,) = google.tree()["Memex 백업"]["DB"].values()
    restored = tmp_path / "restored.db"
    restored.write_bytes(data)
    with sqlite3.connect(restored) as conn:
        assert conn.execute("SELECT ai_summary FROM life_logs").fetchall() == [("복원 확인용",)]
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


async def test_second_run_uploads_only_changes(backup, google, repo, media):
    log = await add_log(repo, media_paths=[photo(media)])
    await connect(backup)
    await backup.run()
    files_before = {f.id: f.name for f in google.files.values()}

    again = await backup.run()
    assert (again.media_uploaded, again.months_updated) == (0, [])
    assert {f.id: f.name for f in google.files.values()} == files_before  # DB 는 같은 파일 덮어쓰기

    await repo.update_life_log(log.id, ai_summary="점심 바지락칼국수")
    photo(media, b"new", when=datetime(2026, 12, 10, 13, 0))
    third = await backup.run()
    assert third.months_updated == ["2026-12"] and third.media_uploaded == 1
    md = google.tree()["Memex 백업"]["기록(읽기용)"]["2026-12.md"].decode()
    assert "바지락칼국수" in md
    assert len([f for f in google.files.values() if f.name == "2026-12.md"]) == 1  # 덮어쓰기


async def test_markdown_recreated_if_deleted_on_drive(backup, google, repo):
    log = await add_log(repo)
    await connect(backup)
    await backup.run()
    md_id = next(f.id for f in google.files.values() if f.name == "2026-12.md")
    del google.files[md_id]  # 사용자가 드라이브에서 지움
    await repo.update_life_log(log.id, ai_summary="바뀜")
    await backup.run()
    assert "바뀜" in google.tree()["Memex 백업"]["기록(읽기용)"]["2026-12.md"].decode()


async def test_old_snapshots_pruned(backup, google):
    await connect(backup)
    await backup.run()
    db_folder = next(f.id for f in google.files.values() if f.name == "DB")
    t = today(KST)
    names = {
        f"memex_{(t - timedelta(days=13)).isoformat()}.db": "keep",  # 최근 14일 안
        f"memex_{(t - timedelta(days=14)).isoformat()}.db": "drop",
        f"memex_{(t - timedelta(days=40)).replace(day=1).isoformat()}.db": "keep",  # 매월 1일
        f"memex_{(t - timedelta(days=40)).replace(day=2).isoformat()}.db": "drop",
        "내 메모.txt": "keep",  # 사용자가 넣은 파일은 건드리지 않음
    }
    from tests.fake_google import DriveFile
    for i, name in enumerate(names):
        google.files[f"old{i}"] = DriveFile(f"old{i}", name, [db_folder], "application/x-sqlite3")
    report = await backup.run()
    left = set(google.tree()["Memex 백업"]["DB"])
    assert report.snapshots_removed == 2
    assert left == {n for n, v in names.items() if v == "keep"} | {f"memex_{t.isoformat()}.db"}


async def test_expired_access_token_refreshed(backup, google, repo):
    await add_log(repo)
    await connect(backup)
    google.expire_access_tokens()
    backup.auth._access_expires = 10**12  # 서버는 만료됐는데 우리는 아직 유효하다고 착각한 상황
    await backup.run()
    assert "DB" in google.tree()["Memex 백업"]
    refreshes = [r for r in google.requests if r.url.host == "oauth2.googleapis.com" and b"refresh_token" in r.content]
    assert len(refreshes) == 1  # 401 → 한 번 갱신 → 계속


async def test_revoked_access_needs_login(backup, google, tmp_path):
    await connect(backup)
    google.refresh_tokens.clear()  # 사용자가 구글 계정 설정에서 권한 취소
    google.expire_access_tokens()
    backup.auth._access_token = None
    with pytest.raises(NeedLogin, match="끊겼어요"):
        await backup.run()
    assert not (tmp_path / "google_token.json").exists() and not backup.connected


async def test_transient_upload_error_retried(backup, google, media):
    name = photo(media).rsplit("/", 1)[1]
    google.fail_uploads[name] = 1
    await connect(backup)
    report = await backup.run()
    assert report.media_uploaded == 1 and report.media_failed == 0


async def test_failed_media_retried_next_time(backup, google, media):
    name = photo(media).rsplit("/", 1)[1]
    google.fail_uploads[name] = 3  # 3번 다 실패
    await connect(backup)
    report = await backup.run()
    assert (report.media_uploaded, report.media_failed, report.ok) == (0, 1, False)
    assert "다음 백업 때 다시" in format_report(report, "Memex 백업")
    again = await backup.run()
    assert again.media_uploaded == 1 and again.ok


async def test_storage_full(backup, google):
    await connect(backup)
    google.quota_full = True
    with pytest.raises(BackupError, match="가득"):
        await backup.run()


async def test_only_one_backup_at_a_time(backup):
    await connect(backup)
    first = asyncio.create_task(backup.run())
    await asyncio.sleep(0)
    with pytest.raises(BackupError, match="이미 백업 중"):
        await backup.run()
    await first


async def test_last_report_and_format(backup):
    assert await backup.last_report() is None
    await connect(backup)
    report = await backup.run()
    assert await backup.last_report() == report
    text = format_report(report, "Memex 백업")
    assert text.startswith("☁️ 구글 드라이브 백업 완료") and "(me@example.com)" in text
    assert size_label(1536) == "1.5KB" and size_label(5 * (1 << 20)) == "5.0MB" and size_label(10) == "10B"


async def test_disconnect_revokes(backup, google):
    await connect(backup)
    await backup.disconnect()
    assert google.revoked == ["rt-1"] and not backup.connected


async def test_switching_account_reuploads_everything(backup, google, media):
    photo(media)
    await connect(backup)
    await backup.run()
    google.account = "other@example.com"
    google.device_script = ["ok"]
    await connect(backup)
    report = await backup.run()
    assert report.media_uploaded == 1 and report.account == "other@example.com"


# ── 매일 자동 백업 ──────────────────────────────


async def test_scheduled_run(backup, google, repo):
    notes = []

    async def notify(text):
        notes.append(text)

    await backup.scheduled_run(notify)  # 연결 전: 아무것도 안 함
    assert notes == [] and google.files == {}

    await connect(backup)
    await backup.scheduled_run(notify)  # 성공: 조용히
    assert notes == [] and "Memex 백업" in google.tree()

    google.quota_full = True
    for _ in range(2):
        with pytest.raises(BackupError):
            await backup.scheduled_run(notify)
    assert len(notes) == 1 and "자동 백업 실패" in notes[0]  # 같은 날 실패 알림은 한 번만

    google.refresh_tokens.clear()
    google.expire_access_tokens()
    backup.auth._access_token = None
    await backup.scheduled_run(notify)
    assert "/backup" in notes[-1]


def test_daily_task_due():
    task = DailyTask(None, KST, key="k", job=None, hour=4)
    at = datetime.fromisoformat
    assert not task.due(at("2026-12-10T03:59:00+09:00"), "2026-12-09")
    assert task.due(at("2026-12-10T04:00:00+09:00"), "2026-12-09")
    assert task.due(at("2026-12-10T23:00:00+09:00"), None)
    assert not task.due(at("2026-12-10T23:00:00+09:00"), "2026-12-10")
    assert task.stamp(at("2026-12-10T05:00:00+09:00")) == "2026-12-10"


# ── 텔레그램 /backup ────────────────────────────


@pytest.fixture
def messenger():
    return FakeMessenger()


async def test_bot_backup_not_configured(services, messenger):
    logic = BotLogic(services, messenger)
    await logic.backup(42)
    assert "GOOGLE_CLIENT_ID" in messenger.sent[-1]["text"]


async def test_bot_backup_connect_then_run(services, messenger, backup, google):
    services.backup = backup
    logic = BotLogic(services, messenger)
    await logic.backup(42)
    guide = messenger.sent[0]["text"]
    assert "https://www.google.com/device" in guide and "ABCD-EFGH" in guide and "Memex 가 만든 파일만" in guide

    await backup._login_task  # 사용자가 허용 → 연결 알림 → 첫 백업
    texts = [m["text"] for m in messenger.sent]
    assert any("✅ 구글 드라이브 연결 완료 (me@example.com)" in t for t in texts)
    assert messenger.edited[-1]["text"].startswith("☁️ 구글 드라이브 백업 완료")

    await logic.backup(42)  # 연결된 뒤: 바로 백업 (뒤에서)
    await logic.wait_background()
    assert messenger.sent[-1]["text"] == "☁️ 백업 중…"
    assert "새 파일 없음" in messenger.edited[-1]["text"]

    await logic.backup(42, "해제")
    assert "연결을 해제" in messenger.sent[-1]["text"] and not backup.connected


async def test_bot_backup_error_shown(services, messenger, backup, google):
    services.backup = backup
    await connect(backup)
    google.quota_full = True
    logic = BotLogic(services, messenger)
    await logic.backup(42)
    await logic.wait_background()
    assert "⚠️ 백업 실패: 구글 드라이브 저장 공간이 가득 찼어요." == messenger.edited[-1]["text"]


def test_backup_command_registered():
    from app.bot.telegram_bot import BOT_COMMANDS

    assert "backup" in [c.command for c in BOT_COMMANDS]


# ── API ─────────────────────────────────────────


@pytest.fixture
async def client(services):
    from app.server import create_app

    app = create_app(services=services)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield c


H = {"X-API-Key": "k"}


async def test_api_backup_disabled(client):
    assert (await client.get("/api/v1/backup", headers=H)).json() == {"enabled": False, "connected": False}
    assert (await client.post("/api/v1/backup", headers=H)).status_code == 503
    assert (await client.post("/api/v1/backup/login", headers=H)).status_code == 503


async def test_api_backup_flow(services, backup, client):
    services.backup = backup
    st = (await client.get("/api/v1/backup", headers=H)).json()
    assert st["enabled"] and not st["connected"] and st["last"] is None
    assert (await client.post("/api/v1/backup", headers=H)).status_code == 409  # 연결 전

    login = (await client.post("/api/v1/backup/login", headers=H)).json()
    assert login["user_code"] == "ABCD-EFGH"
    await backup._login_task
    st = (await client.get("/api/v1/backup", headers=H)).json()
    assert st["connected"] and st["account"] == "me@example.com"

    r = await client.post("/api/v1/backup", headers=H)
    assert r.status_code == 200 and r.json()["message"].startswith("☁️ 구글 드라이브 백업 완료")
    st = (await client.get("/api/v1/backup", headers=H)).json()
    assert st["last"]["db_name"].startswith("memex_") and "DB 사본" in st["last_message"]

    assert (await client.post("/api/v1/backup/logout", headers=H)).json()["connected"] is False
    assert not backup.connected


async def test_backup_endpoints_need_key(client):
    for method, url in [("GET", "/api/v1/backup"), ("POST", "/api/v1/backup"), ("POST", "/api/v1/backup/login"),
                        ("POST", "/api/v1/backup/logout")]:
        assert (await client.request(method, url)).status_code == 401


async def test_bot_web_command(services, messenger):
    services.settings.public_url = "https://memex.1-2-3-4.sslip.io"
    logic = BotLogic(services, messenger)
    await logic.web(42)
    text = messenger.sent[-1]["text"]
    assert "https://memex.1-2-3-4.sslip.io" in text and services.settings.api_secret_key in text
    services.settings.api_secret_key = ""
    await logic.web(42)
    assert "API_SECRET_KEY 가 없어" in messenger.sent[-1]["text"]
