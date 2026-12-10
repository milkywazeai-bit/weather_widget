"""사진 파일 정보(EXIF) 읽기 + AI 전송용 사본 만들기.

- 촬영 시각(DateTimeOriginal)과 GPS 좌표를 읽는다. 좌표는 DB에 보관만 하고 외부로 보내지 않는다.
- AI 에게는 **메타데이터를 전부 지우고 크기를 줄인 JPEG 사본**을 보낸다.
  (원본 파일 안의 GPS 가 Gemini 로 넘어가지 않게 하고, 토큰 비용도 줄인다)
- 디스크의 원본 파일은 절대 수정하지 않는다.
- 아이폰 HEIC 도 ``pillow-heif`` 로 처리 (pip 설치만으로 동작, 외부 프로그램 불필요).
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from app.timeutil import to_iso

try:  # HEIC/HEIF 지원 (없어도 JPEG/PNG 는 동작)
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover
    pass

logger = logging.getLogger(__name__)

AI_MAX_SIDE = 1600  # AI 전송용 사본의 긴 변 최대 픽셀
AI_JPEG_QUALITY = 85

_EXIF_IFD = 0x8769
_GPS_IFD = 0x8825
_DATETIME_ORIGINAL = 36867
_DATETIME_DIGITIZED = 36868
_OFFSET_TIME_ORIGINAL = 36881
_DATETIME = 306  # 기본 IFD 의 DateTime (편집 시각일 수 있어 마지막 수단)


@dataclass
class PhotoMetadata:
    taken_at: str | None = None  # ISO 8601 (설정 시간대)
    gps: dict[str, float] | None = None  # {"lat": .., "lon": ..}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.taken_at:
            out["taken_at"] = self.taken_at
        if self.gps:
            out["gps"] = self.gps
        return out


def _parse_exif_datetime(value: Any, offset: Any, tz: ZoneInfo) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().strip("\x00")
    try:
        dt = datetime.strptime(text[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    if isinstance(offset, str) and offset.strip():
        try:
            dt = datetime.strptime(f"{text[:19]} {offset.strip()}", "%Y:%m:%d %H:%M:%S %z")
        except ValueError:
            pass
    # 시간대 정보가 없으면 설정 시간대(한국)에서 찍은 것으로 간주
    return to_iso(dt, tz)


def _to_degrees(value: Any) -> float | None:
    try:
        d, m, s = (float(v) for v in value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return d + m / 60 + s / 3600


def _parse_gps(gps: dict[int, Any]) -> dict[str, float] | None:
    if not gps:
        return None
    lat, lon = _to_degrees(gps.get(2)), _to_degrees(gps.get(4))
    if lat is None or lon is None:
        return None
    if str(gps.get(1, "N")).upper().startswith("S"):
        lat = -lat
    if str(gps.get(3, "E")).upper().startswith("W"):
        lon = -lon
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"lat": round(lat, 6), "lon": round(lon, 6)}


def extract_metadata(data: bytes, tz: ZoneInfo) -> PhotoMetadata:
    """이미지 바이트에서 촬영 시각·GPS 를 읽는다. 읽을 수 없으면 빈 결과 (예외 없음)."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            exif = img.getexif()
            exif_ifd = exif.get_ifd(_EXIF_IFD)
            gps_ifd = exif.get_ifd(_GPS_IFD)
    except Exception as exc:
        logger.info("사진 정보를 읽을 수 없음: %r", exc)
        return PhotoMetadata()

    taken_at = (
        _parse_exif_datetime(exif_ifd.get(_DATETIME_ORIGINAL), exif_ifd.get(_OFFSET_TIME_ORIGINAL), tz)
        or _parse_exif_datetime(exif_ifd.get(_DATETIME_DIGITIZED), exif_ifd.get(_OFFSET_TIME_ORIGINAL), tz)
        or _parse_exif_datetime(exif.get(_DATETIME), None, tz)
    )
    return PhotoMetadata(taken_at=taken_at, gps=_parse_gps(dict(gps_ifd)))


def prepare_for_ai(data: bytes) -> bytes | None:
    """AI 전송용 사본: 회전 보정 → 축소 → 메타데이터 없는 JPEG.

    열 수 없는 이미지면 None (원본을 그대로 보내면 GPS 가 새어 나갈 수 있으므로 보내지 않는다).
    """
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.thumbnail((AI_MAX_SIDE, AI_MAX_SIDE))
            # 픽셀만 새 이미지로 옮겨 EXIF·XMP·ICC 등 딸려 있던 정보를 모두 버린다
            clean = Image.new(img.mode, img.size)
            clean.paste(img)
            out = io.BytesIO()
            clean.save(out, "JPEG", quality=AI_JPEG_QUALITY)
            return out.getvalue()
    except Exception as exc:
        logger.warning("AI 전송용 사진 변환 실패: %r", exc)
        return None
