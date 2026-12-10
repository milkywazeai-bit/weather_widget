"""프로젝트 전체에서 공유하는 고정 값 (기본 카테고리, 입력 출처, 처리 상태)."""

# 기획서 5.1 — 기본 7개 대분류. DB 의 categories 표가 처음 만들어질 때 이 값으로 채워진다.
# 이후 카테고리는 AI 제안 + 사용자 승인으로 늘거나(추가) 줄어든다(병합). → app/services/categories.py
# (이름, 이모지, AI 에게 줄 설명)
BASE_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("식사", "🍚", "아침·점심·저녁, 간식, 커피, 음주, 음식 사진"),
    ("운동/신체", "💪", "러닝, 헬스, 골프, 스트레칭, 수면 시간, 몸 상태·피로·통증, 영양제"),
    ("감정/생각", "💭", "기분 변화, 고민, 회고, 감사, 문득 떠오른 아이디어·다짐"),
    ("일정/업무", "📅", "회의, 프로젝트, 외근, 집안일, 주요 약속 및 할 일"),
    ("소비/장소", "🛍️", "쇼핑, 영수증, 카페·맛집·여행지 방문 (식사 자체가 중심이면 '식사' + location 기입)"),
    ("취미/문화", "🎨", "독서, 유튜브·영화 감상, 요리, 공부, 관심사 탐구"),
    ("기타/메모", "📝", "다른 카테고리에 속하지 않는 단순 기록·차량/생활 관리 메모"),
)
BASE_CATEGORY_NAMES: tuple[str, ...] = tuple(name for name, _, _ in BASE_CATEGORIES)

# AI 가 분류할 곳을 못 찾을 때 넣는 안전망. 이 카테고리는 병합·숨김 대상이 될 수 없다.
FALLBACK_CATEGORY = "기타/메모"

MAX_ACTIVE_CATEGORIES = 12

# raw_inputs.source / life_logs.source
SOURCES: tuple[str, ...] = ("telegram", "widget", "shortcut", "wearable", "web")

# raw_inputs.input_type
INPUT_TYPES: tuple[str, ...] = ("text", "voice", "photo", "mixed", "routine")

# raw_inputs.status
STATUS_PENDING = "pending"
STATUS_PROCESSED = "processed"
STATUS_FAILED = "failed"
