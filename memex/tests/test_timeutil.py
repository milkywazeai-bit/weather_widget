from datetime import date, datetime, timezone

import pytest

from app.timeutil import day_range, get_tz, normalize_iso, now_iso, parse_iso, to_iso

KST = get_tz("Asia/Seoul")
FALLBACK = "2026-12-10T22:10:00+09:00"


def test_get_tz_invalid():
    with pytest.raises(ValueError):
        get_tz("Not/AZone")


def test_to_iso_converts_to_kst_and_drops_microseconds():
    utc = datetime(2026, 12, 10, 13, 10, 0, 123456, tzinfo=timezone.utc)
    assert to_iso(utc, KST) == "2026-12-10T22:10:00+09:00"


def test_to_iso_naive_is_treated_as_kst():
    assert to_iso(datetime(2026, 12, 10, 12, 15), KST) == "2026-12-10T12:15:00+09:00"


def test_now_iso_format():
    value = now_iso(KST)
    assert value.endswith("+09:00")
    assert parse_iso(value, KST).tzinfo is not None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-12-10T12:15:00+09:00", "2026-12-10T12:15:00+09:00"),
        ("2026-12-10T03:15:00Z", "2026-12-10T12:15:00+09:00"),
        ("2026-12-10T03:15:00+00:00", "2026-12-10T12:15:00+09:00"),
        ("2026-12-10T12:15:00", "2026-12-10T12:15:00+09:00"),
        ("2026-12-10 12:15", "2026-12-10T12:15:00+09:00"),
        ("2026-12-10", "2026-12-10T00:00:00+09:00"),
        ("  2026-12-10T12:15:30.999+09:00 ", "2026-12-10T12:15:30+09:00"),
    ],
)
def test_normalize_iso_valid(value, expected):
    assert normalize_iso(value, KST, FALLBACK) == expected


@pytest.mark.parametrize("value", [None, "", "어제 저녁", "2026-13-45T99:00:00", "12:15"])
def test_normalize_iso_invalid_uses_fallback(value):
    assert normalize_iso(value, KST, FALLBACK) == FALLBACK


def test_parse_iso_rejects_blank():
    with pytest.raises(ValueError):
        parse_iso("  ", KST)


def test_day_range():
    start, end = day_range(date(2026, 12, 31), KST)
    assert start == "2026-12-31T00:00:00+09:00"
    assert end == "2027-01-01T00:00:00+09:00"
    # 저장 형식이 같으므로 문자열 비교로 범위 판정이 가능해야 한다
    assert start <= "2026-12-31T23:59:59+09:00" < end
    assert not ("2027-01-01T00:00:00+09:00" < end)
