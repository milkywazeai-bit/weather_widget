"""사진·음성 파일 저장.

- 실제 위치: ``MEDIA_DIR/YYYY/MM/YYYYMMDD_HHMMSS_<랜덤>.확장자``
- DB에 저장하는 경로: ``media/YYYY/MM/파일명`` (MEDIA_DIR 위치와 무관한 논리 경로)
  → MEDIA_DIR 을 다른 디스크로 옮겨도 DB를 고칠 필요가 없고, 웹에서는 ``/media/...`` 로 그대로 서빙한다.
"""

from __future__ import annotations

import os
import re
import secrets
from datetime import datetime
from pathlib import Path, PurePosixPath

PREFIX = "media"

# MIME → 확장자 (모르는 형식은 .bin)
MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
}
EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".webm": "audio/webm",
}
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


def ext_for(mime_type: str | None = None, filename: str | None = None) -> str:
    """파일 확장자 결정: 원래 파일명의 확장자 → MIME → .bin 순."""
    if filename:
        ext = PurePosixPath(filename).suffix.lower()
        if ext == ".jpeg":
            ext = ".jpg"
        if _EXT_RE.match(ext):
            return ext
    if mime_type:
        ext = MIME_EXT.get(mime_type.split(";")[0].strip().lower())
        if ext:
            return ext
    return ".bin"


def mime_for(path: str | Path) -> str:
    return EXT_MIME.get(Path(path).suffix.lower(), "application/octet-stream")


class MediaStorage:
    def __init__(self, media_dir: Path):
        self.media_dir = Path(media_dir)

    def _new_name(self, ext: str, when: datetime) -> tuple[str, Path]:
        sub = f"{when:%Y}/{when:%m}"
        name = f"{when:%Y%m%d_%H%M%S}_{secrets.token_hex(4)}{ext}"
        return f"{PREFIX}/{sub}/{name}", self.media_dir / sub / name

    def save_bytes(self, data: bytes, *, when: datetime, ext: str) -> str:
        """파일을 저장하고 DB용 논리 경로를 돌려준다.

        임시 파일에 다 쓴 뒤 이름을 바꾸므로, 중간에 꺼져도 반쯤 쓰인 파일이 남지 않는다.
        """
        if not _EXT_RE.match(ext):
            raise ValueError(f"잘못된 확장자: {ext!r}")
        rel, abs_path = self._new_name(ext, when)
        while abs_path.exists():  # 극히 드문 이름 충돌
            rel, abs_path = self._new_name(ext, when)
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = abs_path.with_name(abs_path.name + ".part")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(abs_path)
        return rel

    def resolve(self, rel_path: str) -> Path:
        """DB 논리 경로 → 실제 파일 경로. MEDIA_DIR 밖을 가리키면 ValueError (경로 조작 방지)."""
        parts = PurePosixPath(rel_path.replace("\\", "/")).parts
        if not parts or parts[0] != PREFIX:
            raise ValueError(f"미디어 경로가 아닙니다: {rel_path!r}")
        candidate = (self.media_dir.joinpath(*parts[1:])).resolve()
        root = self.media_dir.resolve()
        if candidate == root or root not in candidate.parents:
            raise ValueError(f"허용되지 않는 경로: {rel_path!r}")
        return candidate

    def read_bytes(self, rel_path: str) -> bytes:
        return self.resolve(rel_path).read_bytes()
