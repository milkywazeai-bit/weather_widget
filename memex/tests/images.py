"""테스트용 사진 생성 (촬영 시각·GPS 포함 JPEG)."""

from __future__ import annotations

import io

from PIL import Image


def jpeg_with_exif(
    *,
    taken: str | None = "2026:12:07 12:15:00",
    offset: str | None = None,
    gps: tuple[float, float] | None = (37.5583, 126.9100),
    size: tuple[int, int] = (64, 48),
    orientation: int | None = None,
) -> bytes:
    img = Image.new("RGB", size, "orange")
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if taken:
        ifd = exif.get_ifd(0x8769)
        ifd[36867] = taken
        if offset:
            ifd[36881] = offset
    if gps:
        lat, lon = gps

        def dms(v: float) -> tuple[float, float, float]:
            v = abs(v)
            d = int(v)
            m = int((v - d) * 60)
            s = round(((v - d) * 60 - m) * 60, 4)
            return (float(d), float(m), s)

        g = exif.get_ifd(0x8825)
        g[1] = "N" if lat >= 0 else "S"
        g[2] = dms(lat)
        g[3] = "E" if lon >= 0 else "W"
        g[4] = dms(lon)
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()
