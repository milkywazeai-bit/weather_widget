import io

from PIL import Image

from app.services.photo_metadata import AI_MAX_SIDE, extract_metadata, prepare_for_ai
from app.timeutil import get_tz
from tests.images import jpeg_with_exif

KST = get_tz("Asia/Seoul")


def test_extract_taken_at_and_gps():
    meta = extract_metadata(jpeg_with_exif(), KST)
    assert meta.taken_at == "2026-12-07T12:15:00+09:00"  # 시간대 없으면 한국 시간으로 간주
    assert meta.gps["lat"] == pytest_approx(37.5583)
    assert meta.gps["lon"] == pytest_approx(126.91)
    assert meta.to_dict().keys() == {"taken_at", "gps"}


def pytest_approx(v):
    import pytest

    return pytest.approx(v, abs=1e-4)


def test_extract_uses_offset_time():
    meta = extract_metadata(jpeg_with_exif(taken="2026:12:07 03:15:00", offset="+00:00"), KST)
    assert meta.taken_at == "2026-12-07T12:15:00+09:00"


def test_extract_southern_western_hemisphere():
    meta = extract_metadata(jpeg_with_exif(gps=(-33.8688, -151.2093)), KST)
    assert meta.gps["lat"] < 0 and meta.gps["lon"] < 0


def test_extract_without_exif():
    meta = extract_metadata(jpeg_with_exif(taken=None, gps=None), KST)
    assert meta.taken_at is None and meta.gps is None
    assert meta.to_dict() == {}


def test_extract_ignores_bad_values():
    meta = extract_metadata(jpeg_with_exif(taken="0000:00:00 00:00:00", gps=(0.0, 0.0)), KST)
    assert meta.taken_at is None
    assert meta.gps is None


def test_extract_not_an_image():
    assert extract_metadata(b"not an image", KST).to_dict() == {}


def test_prepare_for_ai_strips_metadata_and_resizes():
    original = jpeg_with_exif(size=(4000, 3000), orientation=6)
    safe = prepare_for_ai(original)
    assert safe is not None
    with Image.open(io.BytesIO(safe)) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= AI_MAX_SIDE
        assert img.size[1] > img.size[0]  # orientation 6(90° 회전) 반영 → 세로 사진
        exif = img.getexif()
        assert len(exif) == 0
        assert exif.get_ifd(0x8825) == {}  # GPS 없음
        assert "exif" not in img.info and "xmp" not in img.info
    # 사본에서는 촬영 정보도 읽히지 않아야 한다
    assert extract_metadata(safe, KST).to_dict() == {}


def test_prepare_for_ai_png_with_alpha():
    img = Image.new("RGBA", (10, 10), (255, 0, 0, 128))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    safe = prepare_for_ai(buf.getvalue())
    with Image.open(io.BytesIO(safe)) as out:
        assert out.mode == "RGB"


def test_prepare_for_ai_rejects_garbage():
    assert prepare_for_ai(b"garbage") is None


def test_heic_supported():
    """아이폰 HEIC: 촬영 시각 읽기 + JPEG 사본 변환."""
    img = Image.new("RGB", (80, 60), "blue")
    exif = Image.Exif()
    exif.get_ifd(0x8769)[36867] = "2026:12:07 12:15:00"
    buf = io.BytesIO()
    img.save(buf, "HEIF", exif=exif)
    data = buf.getvalue()
    assert extract_metadata(data, KST).taken_at == "2026-12-07T12:15:00+09:00"
    assert prepare_for_ai(data)[:2] == b"\xff\xd8"
