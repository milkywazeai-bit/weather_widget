"""앨범(media_group_id) 묶음 처리."""

import asyncio

from app.bot.album_buffer import AlbumBuffer


async def make_buffer(services, delay=0.05):
    flushed = []

    async def on_flush(state):
        flushed.append(state)

    return AlbumBuffer(services.ingestion, on_flush, delay=delay), flushed


async def add(buf, i, group="g1", kind="photo", caption=None):
    buf.begin(group_id=group, chat_id=1, message_id=100 + i)
    return await buf.add(group_id=group, chat_id=1, message_id=100 + i,
                         media_path=f"media/{group}_{i}.jpg", kind=kind, caption=caption)


async def test_three_photos_become_one_raw(services):
    buf, flushed = await make_buffer(services)
    await add(buf, 1)
    await add(buf, 2, caption="가족 여행")
    await add(buf, 3)
    await asyncio.sleep(0.15)

    (state,) = flushed
    assert state.count == 3
    assert state.first_message_id == 101
    raw = await services.repo.get_raw_input(state.raw_id)
    assert raw.media_paths == ["media/g1_1.jpg", "media/g1_2.jpg", "media/g1_3.jpg"]
    assert raw.raw_text == "가족 여행"
    assert raw.input_type == "photo"
    assert raw.media_group_id == "g1"
    assert raw.telegram_message_id == 101
    assert raw.status == "pending"  # 분류는 on_flush 이후


async def test_raw_saved_immediately_before_flush(services):
    """Save-First: 첫 사진이 도착한 순간 DB에 있다 (대기 중 꺼져도 복구 가능)."""
    buf, flushed = await make_buffer(services, delay=10)
    state = await add(buf, 1)
    assert flushed == []
    assert (await services.repo.get_raw_input(state.raw_id)).media_paths == ["media/g1_1.jpg"]
    buf.cancel_all()
    assert (await services.repo.list_raw_inputs("pending"))[0].id == state.raw_id


async def test_timer_restarts_with_each_photo(services):
    buf, flushed = await make_buffer(services, delay=0.1)
    await add(buf, 1)
    await asyncio.sleep(0.06)
    await add(buf, 2)  # 타이머 다시 시작
    await asyncio.sleep(0.06)
    assert flushed == []  # 첫 사진 기준이면 이미 닫혔을 시간
    await asyncio.sleep(0.1)
    assert len(flushed) == 1 and flushed[0].count == 2


async def test_does_not_close_while_downloading(services):
    buf, flushed = await make_buffer(services, delay=0.03)
    await add(buf, 1)
    buf.begin(group_id="g1", chat_id=1, message_id=102)  # 두 번째 사진 다운로드 시작
    await asyncio.sleep(0.1)
    assert flushed == []  # 다운로드 중에는 닫지 않음
    await buf.add(group_id="g1", chat_id=1, message_id=102, media_path="media/late.jpg", kind="photo")
    await asyncio.sleep(0.1)
    assert flushed[0].count == 2


async def test_abort_failed_download(services):
    buf, flushed = await make_buffer(services, delay=0.03)
    buf.begin(group_id="g2", chat_id=1, message_id=1)
    buf.abort("g2")
    assert "g2" not in buf  # 저장된 사진이 없으면 묶음 자체를 버림

    await add(buf, 1, group="g3")
    buf.begin(group_id="g3", chat_id=1, message_id=2)
    buf.abort("g3")
    await asyncio.sleep(0.1)
    assert len(flushed) == 1 and flushed[0].count == 1


async def test_separate_groups(services):
    buf, flushed = await make_buffer(services)
    await add(buf, 1, group="a")
    await add(buf, 1, group="b")
    await add(buf, 2, group="a")
    await asyncio.sleep(0.15)
    counts = {s.group_id: s.count for s in flushed}
    assert counts == {"a": 2, "b": 1}


async def test_concurrent_adds_do_not_split_album(services):
    buf, flushed = await make_buffer(services)
    for i in range(5):
        buf.begin(group_id="g", chat_id=1, message_id=i)
    await asyncio.gather(*(
        buf.add(group_id="g", chat_id=1, message_id=i, media_path=f"media/{i}.jpg", kind="photo") for i in range(5)
    ))
    await asyncio.sleep(0.15)
    (state,) = flushed
    raws = await services.repo.list_raw_inputs("pending")
    assert len(raws) == 1 and len(raws[0].media_paths) == 5


async def test_mixed_album(services):
    buf, flushed = await make_buffer(services)
    await add(buf, 1)
    await add(buf, 2, kind="voice")
    await buf.flush_all()
    raw = await services.repo.get_raw_input(flushed[0].raw_id)
    assert raw.input_type == "mixed"
