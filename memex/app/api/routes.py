"""공통 REST API (/api/v1/*) 와 웹 뷰어 서빙.

홈 화면 위젯·안드로이드 공유(HTTP Shortcuts)·웹 입력창이 모두 여기로 들어오고,
텔레그램과 똑같이 ``IngestionService`` 를 통과한다.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from app.api.auth import require_api_key
from app.api.schemas import (
    DailySummaryRequest,
    DayCount,
    InputsResponse,
    InputStatus,
    RoutineOut,
    DailySummaryResponse,
    DiaryResponse,
    LogCreateJSON,
    LogCreateResponse,
    LogListResponse,
    LogPatch,
)
from app.constants import STATUS_FAILED, STATUS_PENDING, STATUS_PROCESSED
from app.db.models import Category, LifeLog, LifeLogQuery, RawInput
from app.formatting import format_saved_message
from app.server import AppServices
from app.services.backup_service import BackupError, format_report
from app.services.export_service import export_json, export_markdown
from app.services.google_auth import AuthError, NeedLogin
from app.services.gemini_service import AIError
from app.services.ingestion_service import ProcessResult
from app.services.media_storage import EXT_MIME, ext_for
from app.timeutil import day_range, normalize_iso, now_iso, today

MAX_FILES = 10
MAX_FILE_BYTES = 50 * 1024 * 1024  # 파일 1개당 50MB
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

api_router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)], tags=["api"])
web_router = APIRouter(tags=["web"])


def services(request: Request) -> AppServices:
    return request.app.state.services


def _bad_request(detail: str, code: int = 422) -> HTTPException:
    return HTTPException(code, detail=detail)


# ── 기록 생성 ───────────────────────────────────


def _media_kind(upload: UploadFile) -> str:
    """업로드 파일의 MIME (image/* 또는 audio/*). 그 외는 415."""
    ctype = (upload.content_type or "").split(";")[0].strip().lower()
    if not (ctype.startswith("image/") or ctype.startswith("audio/")):
        # 공유 앱이 application/octet-stream 으로 보내는 경우 파일명으로 판단
        ctype = EXT_MIME.get(ext_for(None, upload.filename), "")
    if not (ctype.startswith("image/") or ctype.startswith("audio/")):
        raise _bad_request(
            f"사진이나 음성 파일만 올릴 수 있어요: {upload.filename or '(이름 없음)'}",
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        )
    return ctype


def _input_type(text: str | None, kinds: list[str]) -> str:
    has_image = any(k.startswith("image/") for k in kinds)
    has_audio = any(k.startswith("audio/") for k in kinds)
    if has_image and has_audio:
        return "mixed"
    if has_audio:
        return "mixed" if text else "voice"
    if has_image:
        return "photo"  # 글은 사진 캡션으로 취급 (텔레그램과 동일)
    return "text"


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


async def _parse_create(request: Request) -> tuple[LogCreateJSON, list[UploadFile]]:
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data"):
        form = await request.form(max_files=MAX_FILES + 1, max_part_size=MAX_FILE_BYTES)
        uploads = [f for key in ("files", "file") for f in form.getlist(key) if isinstance(f, UploadFile)]
        fields = {
            k: form.get(k)
            for k in ("text", "source", "input_type", "recorded_at", "routine")
            if isinstance(form.get(k), str) and form.get(k) != ""
        }
        fields["wait"] = _bool(form.get("wait", "false"))
        try:
            return LogCreateJSON.model_validate(fields), uploads
        except ValidationError as exc:
            raise _bad_request(f"입력 형식 오류: {exc.errors()[0]['msg']}") from exc
    try:
        body = await request.json()
    except ValueError as exc:
        raise _bad_request("JSON 형식이 올바르지 않아요.") from exc
    try:
        return LogCreateJSON.model_validate(body), []
    except ValidationError as exc:
        raise _bad_request(f"입력 형식 오류: {exc.errors()[0]['msg']}") from exc


def _response(svc: AppServices, raw_id: int, result: ProcessResult | None) -> JSONResponse:
    tz = svc.settings.tz
    if result is None:
        body = LogCreateResponse(raw_input_id=raw_id, status="pending", message="📥 접수했어요. AI가 분류하고 있어요.")
        code = status.HTTP_202_ACCEPTED
    elif result.ok:
        body = LogCreateResponse(
            raw_input_id=raw_id, status=STATUS_PROCESSED,
            message=format_saved_message(result.logs, tz), logs=result.logs,
        )
        code = status.HTTP_201_CREATED
    else:
        body = LogCreateResponse(
            raw_input_id=raw_id, status=STATUS_FAILED, error=result.error,
            message=f"⚠️ 원본은 안전하게 저장했어요. 분류는 실패했어요: {result.error}",
        )
        code = status.HTTP_202_ACCEPTED
    return JSONResponse(body.model_dump(mode="json"), status_code=code)


@api_router.post("/logs", response_model=LogCreateResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_log(request: Request, svc: AppServices = Depends(services)):
    """기록 추가. JSON 또는 multipart/form-data(text + files 여러 개)."""
    body, uploads = await _parse_create(request)
    if len(uploads) > MAX_FILES:
        raise _bad_request(f"파일은 한 번에 {MAX_FILES}개까지 올릴 수 있어요.", 413)
    text = body.text.strip() if body.text and body.text.strip() else None
    tz = svc.settings.tz
    received = now_iso(tz)
    recorded_at = normalize_iso(body.recorded_at, tz, received) if body.recorded_at else received

    # 원터치 루틴 (홈 화면 위젯 버튼)
    if body.routine:
        routine = next((r for r in svc.settings.routine_list if r.label == body.routine), None)
        if routine is None:
            raise _bad_request(f"등록되지 않은 루틴이에요: {body.routine}", status.HTTP_404_NOT_FOUND)
        outcome = await svc.ingestion.record_routine(routine, source=body.source, wait=body.wait)
        if isinstance(outcome, ProcessResult):
            return _response(svc, outcome.raw_input_id, outcome)
        return _response(svc, outcome.id, None)

    kinds = [_media_kind(u) for u in uploads]
    if not text and not uploads:
        raise _bad_request("기록할 글이나 파일이 없어요.")

    # Save-First ①: 파일부터 디스크에 저장
    paths = []
    for upload, kind in zip(uploads, kinds):
        data = await upload.read()
        if len(data) > MAX_FILE_BYTES:
            raise _bad_request("파일이 너무 커요 (최대 50MB).", 413)
        if not data:
            continue
        paths.append(svc.ingestion.save_media(data, mime_type=kind, filename=upload.filename))
    if not text and not paths:
        raise _bad_request("빈 파일만 올라왔어요.")

    # Save-First ②: 원본 저장, ③: 분류 (wait 이면 기다림)
    extra = {"client_metadata": body.metadata} if body.metadata else None
    raw = await svc.ingestion.create_input(
        source=body.source,
        input_type="routine" if body.input_type == "routine" and not paths else _input_type(text, kinds),
        text=text,
        media_paths=paths,
        recorded_at=recorded_at,
        extra_metadata=extra,
    )
    if body.wait:
        return _response(svc, raw.id, await svc.ingestion.process(raw.id))
    svc.ingestion.submit(raw.id)
    return _response(svc, raw.id, None)


# ── 조회 / 수정 / 삭제 ──────────────────────────


@api_router.get("/logs", response_model=LogListResponse)
async def list_logs(
    svc: AppServices = Depends(services),
    start_date: date | None = Query(None, description="이 날짜부터 (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="이 날짜까지 포함 (YYYY-MM-DD)"),
    category: str | None = Query(None),
    q: str | None = Query(None, description="검색어 (요약·원문·태그·장소·인물·품목)"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
):
    tz = svc.settings.tz
    if category and svc.categories.get(category) is None:
        raise _bad_request(f"카테고리는 {', '.join(svc.categories.names)} 중 하나여야 해요.")
    if start_date and end_date and start_date > end_date:
        raise _bad_request("시작 날짜가 끝 날짜보다 늦어요.")
    query = LifeLogQuery(
        start=day_range(start_date, tz)[0] if start_date else None,
        end=day_range(end_date, tz)[1] if end_date else None,
        category=category,
        keyword=q,
        limit=size,
        offset=(page - 1) * size,
    )
    items = await svc.repo.list_life_logs(query)
    total = await svc.repo.count_life_logs(query)
    return LogListResponse(items=items, total=total, page=page, size=size)


async def _get_or_404(svc: AppServices, log_id: int) -> LifeLog:
    log = await svc.repo.get_life_log(log_id)
    if log is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="기록을 찾을 수 없어요.")
    return log


@api_router.get("/logs/{log_id}", response_model=LifeLog)
async def get_log(log_id: int, svc: AppServices = Depends(services)):
    return await _get_or_404(svc, log_id)


_NOT_NULLABLE = {"category", "ai_summary", "sub_tags", "event_time", "people", "items"}


@api_router.patch("/logs/{log_id}", response_model=LifeLog)
async def patch_log(log_id: int, patch: LogPatch, svc: AppServices = Depends(services)):
    current = await _get_or_404(svc, log_id)
    changes = patch.model_dump(exclude_unset=True)
    for key in _NOT_NULLABLE & changes.keys():
        if changes[key] is None:
            raise _bad_request(f"{key} 는 비울 수 없어요.")
    if "category" in changes and not svc.categories.is_active(changes["category"]):
        raise _bad_request(f"카테고리는 {', '.join(svc.categories.names)} 중 하나여야 해요.")
    if "ai_summary" in changes:
        changes["ai_summary"] = changes["ai_summary"].strip()
        if not changes["ai_summary"]:
            raise _bad_request("요약은 비울 수 없어요.")
    if "sub_tags" in changes:
        changes["sub_tags"] = [t.strip().lstrip("#") for t in changes["sub_tags"] if t.strip().lstrip("#")]
    if "event_time" in changes:
        normalized = normalize_iso(changes["event_time"], svc.settings.tz, "")
        if not normalized:
            raise _bad_request("event_time 은 ISO 8601 형식이어야 해요 (예: 2026-12-10T12:15:00+09:00).")
        changes["event_time"] = normalized
    if not changes:
        return current
    updated = await svc.repo.update_life_log(log_id, **changes)
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="기록을 찾을 수 없어요.")
    return updated


@api_router.delete("/logs/{log_id}")
async def delete_log(log_id: int, svc: AppServices = Depends(services)):
    if not await svc.repo.soft_delete_life_log(log_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="기록을 찾을 수 없어요.")
    return {"id": log_id, "deleted": True, "message": "🗑️ 삭제 완료"}


@api_router.post("/logs/{log_id}/restore", response_model=LifeLog)
async def restore_log(log_id: int, svc: AppServices = Depends(services)):
    """삭제 되돌리기."""
    await svc.repo.restore_life_log(log_id)
    return await _get_or_404(svc, log_id)


@api_router.get("/routines", response_model=list[RoutineOut])
async def list_routines(svc: AppServices = Depends(services)):
    return [RoutineOut(label=r.label, text=r.text, category=r.category) for r in svc.settings.routine_list]


def _input_status(raw: RawInput) -> InputStatus:
    return InputStatus.model_validate(raw.model_dump())


@api_router.get("/inputs", response_model=InputsResponse)
async def list_inputs(svc: AppServices = Depends(services)):
    """분류 중이거나 실패한 원본 (웹에서 '분류 중 n건 · 실패 n건' 표시용)."""
    pending = await svc.repo.list_raw_inputs(STATUS_PENDING, limit=50)
    failed = await svc.repo.list_raw_inputs(STATUS_FAILED, limit=50)
    return InputsResponse(
        pending=[_input_status(r) for r in pending], failed=[_input_status(r) for r in failed]
    )


@api_router.get("/inputs/{raw_id}", response_model=InputStatus)
async def get_input(raw_id: int, svc: AppServices = Depends(services)):
    """기록의 원본 입력 (원문 보기용)."""
    raw = await svc.repo.get_raw_input(raw_id)
    if raw is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="원본을 찾을 수 없어요.")
    return _input_status(raw)


@api_router.post("/retry")
async def retry_failed(svc: AppServices = Depends(services)):
    ids = await svc.ingestion.retry_failed()
    message = f"🔄 {len(ids)}건을 다시 분류할게요." if ids else "✨ 다시 분류할 실패 기록이 없어요."
    return {"count": len(ids), "raw_input_ids": ids, "message": message}


@api_router.get("/stats/days", response_model=list[DayCount])
async def day_counts(
    svc: AppServices = Depends(services),
    start_date: date = Query(..., description="YYYY-MM-DD"),
    end_date: date = Query(..., description="YYYY-MM-DD (포함)"),
):
    """날짜별 기록 수 (달력 점 표시용). 최대 400일."""
    if start_date > end_date or (end_date - start_date).days > 400:
        raise _bad_request("기간이 올바르지 않아요 (최대 400일).")
    tz = svc.settings.tz
    rows = await svc.repo.day_counts(day_range(start_date, tz)[0], day_range(end_date, tz)[1])
    return [DayCount(date=d, count=n) for d, n in rows]


@api_router.get("/categories", response_model=list[Category])
async def list_categories(svc: AppServices = Depends(services), include_inactive: bool = False):
    """카테고리 목록 (웹 필터·색상용). include_inactive=true 면 병합돼 숨겨진 것도."""
    return svc.categories.all if include_inactive else svc.categories.active


# ── 하루 요약 / 내보내기 / 미디어 ───────────────


@api_router.post("/summary/daily", response_model=DailySummaryResponse)
async def daily_summary(body: DailySummaryRequest | None = None, svc: AppServices = Depends(services)):
    day = (body.date if body else None) or today(svc.settings.tz)
    try:
        logs, lines = await svc.ingestion.daily_summary(day)
    except AIError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if not logs:
        message = "이 날은 기록이 없어요."
    elif not lines:
        message = "AI 키가 설정되지 않아 회고를 만들지 못했어요."
    else:
        message = "\n".join(lines)
    return DailySummaryResponse(date=day, lines=lines, logs=logs, message=message)


# ── 하루 일기 ────────────────────────────────


async def _diary_response(svc: AppServices, day: date, diary=None) -> DiaryResponse:
    logs = await svc.diary.logs_for_day(day)
    diary = diary or await svc.diary.get(day)
    return DiaryResponse(
        date=day, diary=diary, log_count=len(logs), stale=diary is not None and diary.log_count != len(logs)
    )


@api_router.get("/diary/{day}", response_model=DiaryResponse)
async def get_diary(day: date, svc: AppServices = Depends(services)):
    """저장된 일기 보기 (AI 를 부르지 않음)."""
    return await _diary_response(svc, day)


@api_router.post("/diary/{day}", response_model=DiaryResponse)
async def write_diary(day: date, force: bool = Query(False), svc: AppServices = Depends(services)):
    """일기 쓰기. 기록이 그대로면 저장된 것을 돌려주고, force=true 면 다시 쓴다."""
    if day > today(svc.settings.tz):
        raise _bad_request("아직 오지 않은 날이에요.")
    try:
        diary, _ = await svc.diary.write(day, force=force)
    except AIError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if diary is None:
        raise _bad_request("이 날은 기록이 없어 일기를 쓸 수 없어요.", 404)
    return await _diary_response(svc, day, diary)


@api_router.get("/export")
async def export(
    svc: AppServices = Depends(services),
    format: str = Query("json", pattern="^(json|markdown)$"),
):
    tz = svc.settings.tz
    stamp = now_iso(tz)
    logs = await svc.repo.all_life_logs()
    day = today(tz).strftime("%Y%m%d")
    if format == "markdown":
        content = export_markdown(logs, tz=tz, exported_at=stamp)
        media_type, filename = "text/markdown; charset=utf-8", f"nanal_{day}.md"
    else:
        content = export_json(logs, await svc.repo.all_raw_inputs(), exported_at=stamp)
        media_type, filename = "application/json", f"nanal_{day}.json"
    return Response(
        content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@api_router.get("/media/{path:path}")
async def get_media(path: str, svc: AppServices = Depends(services)):
    """사진·음성 원본 파일 (웹 뷰어 썸네일용). 경로 조작은 MediaStorage 가 차단한다."""
    try:
        file_path = svc.media.resolve(f"media/{path}")
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="파일을 찾을 수 없어요.") from exc
    if not file_path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="파일을 찾을 수 없어요.")
    return FileResponse(file_path, media_type=EXT_MIME.get(file_path.suffix.lower(), "application/octet-stream"))


# ── 구글 드라이브 백업 ──────────────────────────


def _backup_service(svc: AppServices):
    if svc.backup is None:
        raise HTTPException(503, detail="구글 드라이브 백업이 설정되지 않았어요 (GOOGLE_CLIENT_ID/SECRET).")
    return svc.backup


@api_router.get("/backup")
async def backup_status(svc: AppServices = Depends(services)):
    if svc.backup is None:
        return {"enabled": False, "connected": False}
    b = svc.backup
    last = await b.last_report()
    return {
        "enabled": True, "connected": b.connected, "account": b.auth.account, "running": b.running,
        "login_in_progress": b.login_in_progress, "folder": b.folder_name,
        "last": asdict(last) if last else None,
        "last_message": format_report(last, b.folder_name) if last else None,
    }


@api_router.post("/backup")
async def backup_now(svc: AppServices = Depends(services)):
    """지금 백업 (끝날 때까지 기다림)."""
    b = _backup_service(svc)
    if b.running:
        raise HTTPException(409, detail="이미 백업 중이에요.")
    try:
        report = await b.run()
    except NeedLogin as exc:
        raise HTTPException(409, detail=f"{exc} 먼저 연결해 주세요.") from exc
    except BackupError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"report": asdict(report), "message": format_report(report, b.folder_name)}


@api_router.post("/backup/login")
async def backup_login(request: Request, svc: AppServices = Depends(services)):
    """구글 연결 시작: 화면에 보여줄 주소와 코드. 허용하면 텔레그램으로도 알림."""
    b = _backup_service(svc)
    notify = getattr(request.app.state, "notify", None)

    async def on_done(account, error) -> None:
        if notify:
            await notify(f"⚠️ 구글 드라이브 연결 실패: {error}" if error else
                         f"✅ 구글 드라이브 연결 완료{f' ({account})' if account else ''}. 매일 새벽 자동으로 백업해요.")

    try:
        login = await b.start_login(on_done)
    except AuthError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"verification_url": login.verification_url, "user_code": login.user_code,
            "expires_in_minutes": login.expires_in_minutes}


@api_router.post("/backup/logout")
async def backup_logout(svc: AppServices = Depends(services)):
    await _backup_service(svc).disconnect()
    return {"connected": False, "message": "🔌 구글 드라이브 연결을 해제했어요."}


# ── 웹 ─────────────────────────────────────────


# 웹 화면은 외부 파일을 하나도 불러오지 않는다 → 다른 곳으로 기록이 새어 나가지 않도록 브라우저에 못 박아 둔다
WEB_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


@web_router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index():
    page = WEB_DIR / "index.html"
    if page.exists():
        return FileResponse(page, media_type="text/html; charset=utf-8", headers=WEB_HEADERS)
    return HTMLResponse("<h1>나날</h1><p>웹 화면 파일(app/web/index.html)이 없어요.</p>", headers=WEB_HEADERS)


@web_router.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}
