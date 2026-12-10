"""DB 저장 핵심 테스트 (CLAUDE.md 필수 항목)."""

import asyncio
import sqlite3

import pytest

from app.db.database import SCHEMA_VERSION, Database
from app.db.models import LifeLogQuery, NewLifeLog

REC = "2026-12-10T12:30:00+09:00"


def entry(**kw) -> NewLifeLog:
    base = dict(
        event_time="2026-12-10T12:15:00+09:00",
        category="식사",
        ai_summary="점심으로 칼국수 식사",
        sub_tags=["점심", "칼국수", "면류", "한식"],
    )
    base.update(kw)
    return NewLifeLog(**base)


async def make_raw(repo, **kw):
    base = dict(source="telegram", input_type="text", recorded_at=REC, raw_text="칼국수 먹었다")
    base.update(kw)
    return await repo.create_raw_input(**base)


# ── 스키마 ───────────────────────────────────────


async def test_schema_created_and_versioned(db):
    async with db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
        tables = {r[0] for r in await cur.fetchall()}
    assert {"raw_inputs", "life_logs"} <= tables
    async with db.conn.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone())[0] == SCHEMA_VERSION


async def test_reopen_keeps_data(tmp_path, clock):
    from app.db.repository import Repository
    from tests.conftest import KST

    path = tmp_path / "m.db"
    d1 = Database(path)
    await d1.connect()
    r1 = Repository(d1, KST, clock=clock)
    raw = await make_raw(r1)
    await d1.close()

    d2 = Database(path)
    await d2.connect()  # 이미 있는 DB를 다시 열어도 스키마 생성이 안전해야 함
    r2 = Repository(d2, KST, clock=clock)
    assert (await r2.get_raw_input(raw.id)).raw_text == "칼국수 먹었다"
    await d2.close()


# ── raw_inputs (Save-First) ──────────────────────


async def test_create_raw_input_is_pending(repo):
    raw = await make_raw(repo, media_paths=["media/2026/12/a.jpg"], telegram_chat_id=1, telegram_message_id=2)
    assert raw.id > 0
    assert raw.status == "pending"
    assert raw.media_paths == ["media/2026/12/a.jpg"]
    assert raw.extra_metadata == {}
    assert raw.recorded_at == REC


async def test_create_raw_input_validates_enums(repo):
    with pytest.raises(ValueError):
        await make_raw(repo, source="kakao")
    with pytest.raises(ValueError):
        await make_raw(repo, input_type="video")


async def test_mark_failed_then_pending(repo):
    raw = await make_raw(repo)
    await repo.mark_raw_failed(raw.id, "Gemini 503")
    failed = await repo.list_raw_inputs("failed")
    assert [r.id for r in failed] == [raw.id]
    assert failed[0].error_message == "Gemini 503"

    await repo.mark_raw_pending(raw.id)
    again = await repo.get_raw_input(raw.id)
    assert again.status == "pending"
    assert again.error_message is None


async def test_append_raw_media_for_album(repo):
    raw = await make_raw(
        repo, input_type="photo", raw_text=None, media_paths=["media/a.jpg"],
        media_group_id="g1", extra_metadata={"photos": 1},
    )
    await repo.append_raw_media(raw.id, ["media/b.jpg"], text="가족 여행", extra_metadata={"gps": [37.5, 127.0]})
    updated = await repo.append_raw_media(raw.id, ["media/c.jpg", "media/b.jpg"], text="가족 여행")
    assert updated.media_paths == ["media/a.jpg", "media/b.jpg", "media/c.jpg"]  # 중복 없이 순서 유지
    assert updated.raw_text == "가족 여행"  # 같은 캡션은 한 번만
    assert updated.extra_metadata == {"photos": 1, "gps": [37.5, 127.0]}
    assert (await repo.get_raw_input_by_media_group("g1")).id == raw.id
    assert await repo.get_raw_input_by_media_group("없음") is None


async def test_append_raw_media_concurrent_does_not_lose_photos(repo):
    """앨범 사진이 동시에 도착해도 경로가 하나도 빠지지 않아야 한다."""
    raw = await make_raw(repo, input_type="photo", raw_text=None, media_group_id="g")
    await asyncio.gather(*(repo.append_raw_media(raw.id, [f"media/{i}.jpg"]) for i in range(10)))
    final = await repo.get_raw_input(raw.id)
    assert sorted(final.media_paths) == sorted(f"media/{i}.jpg" for i in range(10))


async def test_append_raw_media_missing(repo):
    with pytest.raises(KeyError):
        await repo.append_raw_media(999, ["media/x.jpg"])


# ── life_logs: 원본 1건 → 기록 N건 ───────────────


async def test_save_multiple_entries_from_one_raw(repo):
    raw = await make_raw(repo, input_type="voice", raw_text=None)
    logs = await repo.save_life_logs(
        raw.id,
        [
            entry(),
            entry(event_time="2026-12-10T15:00:00+09:00", category="일정/업무",
                  ai_summary="오후 회의에서 스트레스", sub_tags=["회의", "업무"], mood_score=2, mood_label="스트레스"),
            entry(event_time="2026-12-10T20:00:00+09:00", category="운동/신체",
                  ai_summary="저녁에 5km 러닝", sub_tags=["러닝", "유산소"], items=["러닝"]),
        ],
        raw_text="점심에 칼국수 먹고 회의에서 스트레스받고 저녁에 5km 뛰었다",
    )
    assert len(logs) == 3
    assert [l.category for l in logs] == ["식사", "일정/업무", "운동/신체"]
    assert all(l.raw_input_id == raw.id for l in logs)
    assert all(l.source == "telegram" and l.recorded_at == REC for l in logs)
    assert logs[0].sub_tags == ["점심", "칼국수", "면류", "한식"]
    assert logs[0].mood_score is None
    assert logs[1].mood_score == 2

    raw_after = await repo.get_raw_input(raw.id)
    assert raw_after.status == "processed"
    assert raw_after.raw_text.startswith("점심에 칼국수")  # 음성 받아쓰기 반영


async def test_save_keeps_raw_text_when_not_given(repo):
    raw = await make_raw(repo)
    await repo.save_life_logs(raw.id, [entry()])
    assert (await repo.get_raw_input(raw.id)).raw_text == "칼국수 먹었다"


async def test_save_is_all_or_nothing(repo):
    raw = await make_raw(repo)
    with pytest.raises(ValueError):
        await repo.save_life_logs(raw.id, [entry(), entry(category="음식")])  # 두 번째가 잘못됨
    with pytest.raises(sqlite3.IntegrityError):
        await repo.save_life_logs(raw.id, [entry(), entry(mood_score=9)])  # DB CHECK 위반
    assert await repo.get_life_logs_by_raw_input(raw.id) == []
    assert (await repo.get_raw_input(raw.id)).status == "pending"


async def test_save_requires_entries_and_raw(repo):
    raw = await make_raw(repo)
    with pytest.raises(ValueError):
        await repo.save_life_logs(raw.id, [])
    with pytest.raises(KeyError):
        await repo.save_life_logs(999, [entry()])


async def test_reprocessing_replaces_previous_logs(repo):
    raw = await make_raw(repo)
    first = await repo.save_life_logs(raw.id, [entry(), entry(category="기타/메모")])
    second = await repo.save_life_logs(raw.id, [entry(ai_summary="재분류 결과")])
    current = await repo.get_life_logs_by_raw_input(raw.id)
    assert [l.id for l in current] == [second[0].id]
    old = await repo.get_life_log(first[0].id, include_deleted=True)
    assert old.is_deleted  # 이전 결과도 물리 삭제 없이 보존


async def test_json_fields_round_trip(repo):
    raw = await make_raw(repo)
    (log,) = await repo.save_life_logs(
        raw.id,
        [entry(people=["아내"], items=["칼국수", "김치"], amount=12000, location="망원동",
               extra_metadata={"gps": {"lat": 37.55, "lon": 126.9}}, media_paths=["media/x.jpg"])],
    )
    got = await repo.get_life_log(log.id)
    assert got.people == ["아내"]
    assert got.items == ["칼국수", "김치"]
    assert got.amount == 12000
    assert got.extra_metadata == {"gps": {"lat": 37.55, "lon": 126.9}}
    assert got.media_paths == ["media/x.jpg"]


# ── 수정 / 삭제 ──────────────────────────────────


async def test_update_life_log_partial(repo):
    raw = await make_raw(repo)
    (log,) = await repo.save_life_logs(raw.id, [entry()])
    updated = await repo.update_life_log(log.id, category="소비/장소", people=["아내"], amount=12000)
    assert updated.category == "소비/장소"
    assert updated.people == ["아내"]
    assert updated.amount == 12000
    assert updated.ai_summary == log.ai_summary  # 안 바꾼 필드는 그대로
    assert updated.updated_at != log.updated_at


async def test_update_life_log_rejects_bad_input(repo):
    raw = await make_raw(repo)
    (log,) = await repo.save_life_logs(raw.id, [entry()])
    with pytest.raises(ValueError):
        await repo.update_life_log(log.id, category="음식")
    with pytest.raises(ValueError):
        await repo.update_life_log(log.id, is_deleted=0)  # 수정 불가 필드
    with pytest.raises(ValueError):
        await repo.update_life_log(log.id, raw_input_id=5)
    assert await repo.update_life_log(999, ai_summary="x") is None


async def test_soft_delete(repo):
    raw = await make_raw(repo)
    (log,) = await repo.save_life_logs(raw.id, [entry()])
    assert await repo.soft_delete_life_log(log.id) is True
    assert await repo.soft_delete_life_log(log.id) is False  # 두 번째는 변화 없음

    assert await repo.get_life_log(log.id) is None
    kept = await repo.get_life_log(log.id, include_deleted=True)
    assert kept is not None and kept.is_deleted  # 레코드는 물리적으로 남아 있음

    assert await repo.list_life_logs() == []
    assert await repo.recent_life_logs() == []
    assert await repo.search_life_logs("칼국수") == []
    assert await repo.all_life_logs() == []
    assert await repo.update_life_log(log.id, ai_summary="x") is None  # 삭제된 건 수정 불가
    assert len(await repo.list_life_logs(LifeLogQuery(include_deleted=True))) == 1


async def test_bot_message_mapping(repo):
    raw = await make_raw(repo)
    logs = await repo.save_life_logs(raw.id, [entry(), entry(category="감정/생각")])
    await repo.set_bot_message_id([l.id for l in logs], 555)
    mapped = await repo.get_life_logs_by_bot_message(555)
    assert [l.id for l in mapped] == [l.id for l in logs]
    await repo.soft_delete_life_log(logs[0].id)
    assert [l.id for l in await repo.get_life_logs_by_bot_message(555)] == [logs[1].id]
    assert await repo.get_life_logs_by_bot_message(1) == []


# ── 조회 / 검색 ──────────────────────────────────


@pytest.fixture
async def sample(repo):
    async def add(text, **kw):
        raw = await make_raw(repo, raw_text=text)
        (log,) = await repo.save_life_logs(raw.id, [entry(**kw)])
        return log

    return [
        await add("어제 저녁 삼겹살", event_time="2026-12-09T19:00:00+09:00", ai_summary="저녁 삼겹살",
                  sub_tags=["삼겹살", "고기", "한식"], people=["팀원"]),
        await add("칼국수", event_time="2026-12-10T12:15:00+09:00"),
        await add("회의", event_time="2026-12-10T15:00:00+09:00", category="일정/업무",
                  ai_summary="분기 회의", sub_tags=["회의"], location="본사 3층"),
        await add("자정 직전 메모 100%_완료", event_time="2026-12-10T23:59:59+09:00", category="기타/메모",
                  ai_summary="메모", sub_tags=["메모"]),
        await add("다음날", event_time="2026-12-11T00:00:00+09:00", category="기타/메모",
                  ai_summary="다음날 기록", sub_tags=[]),
    ]


async def test_list_day_range_and_order(repo, sample):
    q = LifeLogQuery(start="2026-12-10T00:00:00+09:00", end="2026-12-11T00:00:00+09:00", order="asc")
    logs = await repo.list_life_logs(q)
    assert [l.ai_summary for l in logs] == ["점심으로 칼국수 식사", "분기 회의", "메모"]
    assert await repo.count_life_logs(q) == 3

    desc = await repo.list_life_logs(LifeLogQuery())
    assert [l.event_time for l in desc] == sorted((l.event_time for l in sample), reverse=True)


async def test_list_category_and_pagination(repo, sample):
    assert len(await repo.list_life_logs(LifeLogQuery(category="기타/메모"))) == 2
    page1 = await repo.list_life_logs(LifeLogQuery(limit=2, offset=0))
    page2 = await repo.list_life_logs(LifeLogQuery(limit=2, offset=2))
    page3 = await repo.list_life_logs(LifeLogQuery(limit=2, offset=4))
    ids = [l.id for l in page1 + page2 + page3]
    assert len(ids) == 5 and len(set(ids)) == 5
    assert await repo.count_life_logs() == 5


@pytest.mark.parametrize(
    "keyword, expected",
    [
        ("칼국수", ["점심으로 칼국수 식사"]),  # 요약·태그·원문
        ("고기", ["저녁 삼겹살"]),  # 태그
        ("팀원", ["저녁 삼겹살"]),  # 인물
        ("본사", ["분기 회의"]),  # 장소
        ("어제 저녁", ["저녁 삼겹살"]),  # 원본 텍스트에만 있는 말
        ("100%_", ["메모"]),  # LIKE 특수문자도 글자 그대로 검색
        ("%", ["메모"]),
        ("없는말", []),
    ],
)
async def test_search(repo, sample, keyword, expected):
    assert [l.ai_summary for l in await repo.search_life_logs(keyword)] == expected


async def test_recent_is_save_order(repo, sample):
    recent = await repo.recent_life_logs(limit=2)
    assert [l.id for l in recent] == [sample[4].id, sample[3].id]


async def test_all_life_logs_chronological(repo, sample):
    assert [l.id for l in await repo.all_life_logs()] == [l.id for l in sample]


# ── 백업 ─────────────────────────────────────────


async def test_backup_creates_consistent_copy(db, repo, sample, tmp_path):
    dest = await db.backup_to(tmp_path / "backup" / "nanal_2026-12-10.db")
    assert dest.exists()
    assert not dest.with_suffix(".db.tmp").exists()
    with sqlite3.connect(dest) as conn:
        assert conn.execute("SELECT COUNT(*) FROM life_logs").fetchone()[0] == 5
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # 같은 이름으로 다시 백업해도 덮어쓰기
    await db.backup_to(dest)
    assert dest.exists()
