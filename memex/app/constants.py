"""프로젝트 전체에서 공유하는 고정 값 (카테고리, 입력 출처, 처리 상태)."""

# 기획서 5.1 — 고정 7개 대분류 (순서 = 텔레그램 버튼 순서)
CATEGORIES: tuple[str, ...] = (
    "식사",
    "운동/신체",
    "감정/생각",
    "일정/업무",
    "소비/장소",
    "취미/문화",
    "기타/메모",
)
DEFAULT_CATEGORY = "기타/메모"

# raw_inputs.source / life_logs.source
SOURCES: tuple[str, ...] = ("telegram", "widget", "shortcut", "wearable", "web")

# raw_inputs.input_type
INPUT_TYPES: tuple[str, ...] = ("text", "voice", "photo", "mixed", "routine")

# raw_inputs.status
STATUS_PENDING = "pending"
STATUS_PROCESSED = "processed"
STATUS_FAILED = "failed"
