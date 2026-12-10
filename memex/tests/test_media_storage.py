from datetime import datetime

import pytest

from app.services.media_storage import MediaStorage, ext_for, mime_for

WHEN = datetime(2026, 12, 10, 12, 15, 0)


@pytest.fixture
def storage(tmp_path):
    return MediaStorage(tmp_path / "media")


def test_save_bytes_layout(storage, tmp_path):
    rel = storage.save_bytes(b"jpeg-bytes", when=WHEN, ext=".jpg")
    assert rel.startswith("media/2026/12/20261210_121500_")
    assert rel.endswith(".jpg")
    path = storage.resolve(rel)
    assert path.read_bytes() == b"jpeg-bytes"
    assert path.parent == (tmp_path / "media" / "2026" / "12").resolve()
    assert list(path.parent.glob("*.part")) == []  # 임시 파일이 남지 않음
    assert storage.read_bytes(rel) == b"jpeg-bytes"


def test_save_bytes_unique_names(storage):
    paths = {storage.save_bytes(b"x", when=WHEN, ext=".ogg") for _ in range(20)}
    assert len(paths) == 20


def test_save_bytes_rejects_bad_ext(storage):
    with pytest.raises(ValueError):
        storage.save_bytes(b"x", when=WHEN, ext="/../evil")


@pytest.mark.parametrize(
    "rel",
    ["media/../secret.txt", "media/2026/../../x", "other/2026/12/a.jpg", "/etc/passwd", "media", ""],
)
def test_resolve_blocks_path_traversal(storage, rel):
    with pytest.raises(ValueError):
        storage.resolve(rel)


@pytest.mark.parametrize(
    "mime, filename, expected",
    [
        ("image/jpeg", None, ".jpg"),
        ("audio/ogg", None, ".ogg"),
        ("audio/ogg; codecs=opus", None, ".ogg"),
        (None, "IMG_0001.HEIC", ".heic"),
        ("image/png", "photo.jpeg", ".jpg"),  # 파일명 우선
        (None, "noext", ".bin"),
        ("application/x-unknown", None, ".bin"),
        (None, None, ".bin"),
    ],
)
def test_ext_for(mime, filename, expected):
    assert ext_for(mime, filename) == expected


def test_mime_for():
    assert mime_for("media/2026/12/a.ogg") == "audio/ogg"
    assert mime_for("a.JPG") == "image/jpeg"
    assert mime_for("a.xyz") == "application/octet-stream"
