"""구글 드라이브 자동 백업.

드라이브의 '내 드라이브 > Memex 백업' 폴더 구조:
    Memex 백업/
      DB/memex_2026-12-10.db          매일 1개 (최근 14일 + 매월 1일 것은 계속 보관)
      사진·음성/2026/12/....jpg       새 파일만 추가 (한 번 올린 건 다시 올리지 않음)
      기록(읽기용)/2026-12.md         월별 Markdown, 그달 기록이 바뀌었을 때만 갱신

- 서버가 원본, 드라이브는 사본이다. 드라이브의 파일을 지워도 서버 기록은 그대로다.
- DB 사본은 SQLite 온라인 백업 API 로 만든다 (실행 중에도 깨지지 않음).
- 이 DB 파일 하나만 있으면 모든 기록(원본 글·AI 분류·카테고리)을 복원할 수 있다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import tempfile
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from app.db.database import Database
from app.db.repository import Repository
from app.services.drive_client import DriveClient, DriveError
from app.services.export_service import export_markdown
from app.services.google_auth import AuthError, DeviceLogin, GoogleAuth, NeedLogin
from app.services.media_storage import mime_for
from app.timeutil import now_iso, parse_iso, today

logger = logging.getLogger(__name__)

DB_FOLDER = "DB"
MEDIA_FOLDER = "사진·음성"
MD_FOLDER = "기록(읽기용)"
KEEP_DAILY = 14
STATE_LAST = "drive_last_backup"
SNAPSHOT_RE = re.compile(r"^memex_(\d{4}-\d{2}-\d{2})\.db$")


class BackupError(Exception):
    """사용자에게 보여줄 한국어 메시지."""


@dataclass
class BackupReport:
    at: str
    db_name: str = ""
    db_bytes: int = 0
    media_uploaded: int = 0
    media_bytes: int = 0
    media_failed: int = 0
    media_total: int = 0
    months_updated: list[str] = field(default_factory=list)
    snapshots_removed: int = 0
    seconds: float = 0.0
    account: str | None = None

    @property
    def ok(self) -> bool:
        return self.media_failed == 0


def size_label(n: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= scale:
            return f"{n / scale:.1f}{unit}"
    return f"{n}B"


class BackupService:
    def __init__(
        self,
        *,
        repo: Repository,
        db: Database,
        media_dir: Path,
        auth: GoogleAuth,
        http: httpx.AsyncClient,
        tz: ZoneInfo,
        folder_name: str = "Memex 백업",
        keep_daily: int = KEEP_DAILY,
        drive_sleep=asyncio.sleep,
    ):
        self.repo = repo
        self.db = db
        self.media_dir = Path(media_dir)
        self.auth = auth
        self.http = http
        self.tz = tz
        self.folder_name = folder_name
        self.keep_daily = keep_daily
        self.drive = DriveClient(http, auth, sleep=drive_sleep)
        self._lock = asyncio.Lock()
        self._login_task: asyncio.Task | None = None

    @property
    def connected(self) -> bool:
        return self.auth.connected

    @property
    def running(self) -> bool:
        return self._lock.locked()

    # ── 연결 (기기 코드 로그인) ─────────────────

    @property
    def login_in_progress(self) -> bool:
        return self._login_task is not None and not self._login_task.done()

    async def start_login(
        self, on_done: Callable[[str | None, Exception | None], Awaitable[None]] | None = None
    ) -> DeviceLogin:
        """코드를 받아 오고, 사용자가 허용할 때까지 뒤에서 기다린다.

        on_done(계정 이메일, None) 또는 on_done(None, 오류) 로 결과를 알린다.
        """
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        login = await self.auth.start_device_login()

        async def wait() -> None:
            try:
                await self.auth.wait_for_approval(login)
                account = await self.drive.account()
                previous = await self.repo.get_state("drive_account")
                if previous and account and previous != account:
                    await self.repo.clear_backup_files()  # 다른 계정이면 처음부터 전부 올린다
                await self.repo.set_state("drive_account", account or "")
                self.auth.set_account(account)
                logger.info("구글 드라이브 연결 완료 (%s)", account)
                result: tuple[str | None, Exception | None] = (account, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("구글 드라이브 연결 실패: %s", exc)
                result = (None, exc)
            if on_done:
                try:
                    await on_done(*result)
                except Exception:
                    logger.exception("구글 연결 결과 알림 실패")

        self._login_task = asyncio.create_task(wait(), name="google-device-login")
        return login

    async def disconnect(self) -> None:
        await self.auth.revoke()

    async def shutdown(self) -> None:
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
            try:
                await self._login_task
            except (asyncio.CancelledError, Exception):
                pass

    # ── 백업 ────────────────────────────────────

    async def run(self) -> BackupReport:
        if not self.connected:
            raise NeedLogin("구글 드라이브가 연결되어 있지 않아요.")
        if self._lock.locked():
            raise BackupError("이미 백업 중이에요. 끝나면 알려 드릴게요.")
        async with self._lock:
            started = time.monotonic()
            report = BackupReport(at=now_iso(self.tz), account=self.auth.account)
            try:
                root = await self.drive.ensure_folder(self.folder_name)
                await self._backup_db(root, report)
                await self._backup_markdown(root, report)
                await self._backup_media(root, report)
            except (DriveError, AuthError) as exc:
                raise BackupError(str(exc)) from exc
            report.seconds = round(time.monotonic() - started, 1)
            await self.repo.set_state(STATE_LAST, json.dumps(asdict(report), ensure_ascii=False))
            logger.info("드라이브 백업 완료: %s", report)
            return report

    async def _backup_db(self, root: str, report: BackupReport) -> None:
        folder = await self.drive.ensure_folder(DB_FOLDER, root)
        day = today(self.tz)
        name = f"memex_{day.isoformat()}.db"
        with tempfile.TemporaryDirectory(prefix="memex-backup-") as tmp:
            snapshot = await self.db.backup_to(Path(tmp) / name)
            data = snapshot.read_bytes()
        existing = await self.drive.find(name, folder)  # 같은 날 두 번째 백업이면 덮어쓰기
        await self.drive.upload(name, folder, data, mime="application/x-sqlite3", file_id=existing)
        report.db_name, report.db_bytes = name, len(data)
        report.snapshots_removed = await self._prune_snapshots(folder, day)

    async def _prune_snapshots(self, folder: str, day: date) -> int:
        """최근 keep_daily 일치 + 매월 1일 사본만 남긴다."""
        cutoff = day - timedelta(days=self.keep_daily - 1)
        removed = 0
        for f in await self.drive.list_files(folder):
            m = SNAPSHOT_RE.match(f.get("name", ""))
            if not m:
                continue  # 사용자가 넣은 다른 파일은 건드리지 않음
            snap = date.fromisoformat(m.group(1))
            if snap < cutoff and snap.day != 1:
                await self.drive.delete(f["id"])
                removed += 1
        return removed

    async def _backup_markdown(self, root: str, report: BackupReport) -> None:
        by_month = defaultdict(list)
        for log in await self.repo.all_life_logs():
            by_month[parse_iso(log.event_time, self.tz).strftime("%Y-%m")].append(log)
        done = await self.repo.get_backup_files("md/")
        folder: str | None = None
        for month, logs in sorted(by_month.items()):
            fingerprint = hashlib.sha256(
                json.dumps([log.model_dump(mode="json") for log in logs], ensure_ascii=False, sort_keys=True).encode()
            ).hexdigest()
            key = f"md/{month}"
            if done.get(key, ("", ""))[1] == fingerprint:
                continue
            folder = folder or await self.drive.ensure_folder(MD_FOLDER, root)
            y, m = month.split("-")
            content = export_markdown(logs, tz=self.tz, exported_at=report.at, title=f"Memex 기록 {y}년 {int(m)}월")
            remote = await self.drive.upload(
                f"{month}.md", folder, content, mime="text/markdown", file_id=done.get(key, (None,))[0]
            )
            await self.repo.set_backup_file(key, remote, fingerprint)
            report.months_updated.append(month)

    async def _backup_media(self, root: str, report: BackupReport) -> None:
        if not self.media_dir.is_dir():
            return
        done = await self.repo.get_backup_files("media/")
        folders: dict[tuple[str, ...], str] = {}

        async def folder_for(parts: tuple[str, ...]) -> str:
            """('2026', '12') → 사진·음성/2026/12 폴더 id (만들면서 기억)."""
            if parts not in folders:
                if not parts:
                    folders[parts] = await self.drive.ensure_folder(MEDIA_FOLDER, root)
                else:
                    folders[parts] = await self.drive.ensure_folder(parts[-1], await folder_for(parts[:-1]))
            return folders[parts]

        for path in sorted(self.media_dir.rglob("*")):
            if not path.is_file() or path.name.startswith(".") or path.suffix == ".part":
                continue
            rel = path.relative_to(self.media_dir)
            key = "media/" + rel.as_posix()
            report.media_total += 1
            size = path.stat().st_size
            if done.get(key, ("", ""))[1] == str(size):
                continue
            try:
                parent = await folder_for(tuple(rel.parts[:-1]))
                remote = await self.drive.upload(path.name, parent, path, mime=mime_for(path))
            except DriveError as exc:
                if "가득" in str(exc):
                    raise  # 저장 공간 부족은 더 해도 소용없음
                logger.warning("미디어 백업 실패 %s: %s", key, exc)
                report.media_failed += 1
                continue
            await self.repo.set_backup_file(key, remote, str(size))
            report.media_uploaded += 1
            report.media_bytes += size

    async def scheduled_run(self, notify: Callable[[str], Awaitable[None]]) -> None:
        """매일 자동 백업. 잘 되면 조용히, 문제가 있으면 알린다 (같은 날 실패 알림은 한 번만)."""
        if not self.connected:
            return  # 연결 전에는 할 일이 없음
        try:
            report = await self.run()
        except NeedLogin as exc:
            await notify(f"⚠️ 오늘 자동 백업을 하지 못했어요: {exc}\n텔레그램에서 /backup 을 보내 다시 연결해 주세요.")
            return
        except BackupError as exc:
            day = today(self.tz).isoformat()
            if self.running:  # 수동 백업이 도는 중 → 다음 확인 때 다시
                raise
            if await self.repo.get_state("drive_backup_fail_notified") != day:
                await self.repo.set_state("drive_backup_fail_notified", day)
                await notify(f"⚠️ 자동 백업 실패: {exc}\n원본은 서버에 그대로 있어요. 잠시 뒤 자동으로 다시 시도해요.")
            raise
        if not report.ok:
            await notify(format_report(report, self.folder_name))

    # ── 상태 ────────────────────────────────────

    async def last_report(self) -> BackupReport | None:
        raw = await self.repo.get_state(STATE_LAST)
        if not raw:
            return None
        try:
            return BackupReport(**json.loads(raw))
        except (TypeError, ValueError):
            return None


def format_report(report: BackupReport, folder_name: str) -> str:
    lines = ["☁️ 구글 드라이브 백업 완료" if report.ok else "☁️ 구글 드라이브 백업 (일부 실패)"]
    lines.append(f"• DB 사본: {report.db_name} ({size_label(report.db_bytes)})")
    if report.media_uploaded:
        lines.append(f"• 사진·음성 새 파일 {report.media_uploaded}개 ({size_label(report.media_bytes)})")
    else:
        lines.append(f"• 사진·음성: 새 파일 없음 (보관 중 {report.media_total}개)")
    if report.media_failed:
        lines.append(f"• ⚠️ 올리지 못한 파일 {report.media_failed}개 — 다음 백업 때 다시 시도해요")
    if report.months_updated:
        months = report.months_updated
        shown = ", ".join(months[-3:]) + (f" 외 {len(months) - 3}개" if len(months) > 3 else "")
        lines.append(f"• 읽기용 월별 기록 갱신: {shown}")
    if report.snapshots_removed:
        lines.append(f"• 오래된 DB 사본 {report.snapshots_removed}개 정리 (최근 14일 + 매월 1일 것은 보관)")
    where = f"📁 내 드라이브 › {folder_name}"
    if report.account:
        where += f" ({report.account})"
    lines.append(where)
    return "\n".join(lines)
