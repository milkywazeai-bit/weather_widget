# 개인 맞춤형 Memex 일상 자동 기록기 — Phase 1 상세 기획서 (v2)

## 1. 목표 및 설계 방향
- **1단계 범위:** 스마트폰에서 텍스트·음성·사진을 아무 형식 없이 전송하면 AI가 맥락·시각·카테고리·세부 속성을 자동 분류해 통합 타임라인 DB에 저장하고, 모바일(텔레그램)과 웹 뷰어에서 조회·회고할 수 있는 MVP 완성.
- **확장성(두 마리 토끼 전략):**
  - 당장은 별도 앱 설치 마찰이 없는 **텔레그램 봇**을 주 입력창으로 사용한다.
  - 동시에 **공통 REST API (`POST /api/v1/logs`)**를 함께 열어 두어, 추후 스마트폰 홈 화면 위젯(HTTP Shortcuts, iOS 단축어, 전용 안드로이드 위젯 APK) 및 웨어러블(헬스 커넥트) 데이터를 동일한 파이프라인으로 즉시 연결할 수 있게 한다.

---

## 2. 입력 UX 설계 (지속 가능한 초경량 입력)

### 2.1 텔레그램 봇 입력 방식
1. **자유 텍스트:** 시간·형식 상관없이 한 줄 전송 (예: "칼국수 먹었다", "어제 점심에 동료랑 제육 먹고 너무 졸렸음")
2. **음성 메시지:** 걸으면서 녹음해 전송. 1분 이상 길게 여러 주제를 말해도 AI가 개별 사건으로 자동 분리한다.
3. **사진 (단일 & 여러 장 앨범):** 음식, 영수증, 장소, 메모 사진 전송 (캡션 생략 가능).
   - **앨범 묶음 처리:** 텔레그램에서 사진 여러 장을 한 번에 보낼 때 동일한 `media_group_id`로 들어오는 메시지를 1.5초 버퍼링해 **하나의 입력으로 합쳐** AI에게 한 번에 분석시킨다.
4. **하단 빠른 버튼 (Reply Keyboard):**
   - 조회 버튼: `📊 오늘 요약`, `🔎 최근 5개`
   - 원터치 루틴 버튼 (`.env` 또는 `config/routines.json`에서 쉽게 수정 가능): 예) `☕ 모닝커피`, `💊 영양제` — 누르는 즉시 별도 입력 없이 1초 만에 자동 기록.

### 2.2 즉각 피드백 및 초간단 수정 UX
- **저장 직후 봇 답장 예시:**
  - 단일 사건: `✅ [식사] 12:15 | 점심으로 칼국수 식사 (#점심 #칼국수 #면류 #한식)`
  - 복수 사건: 1개의 음성에서 2개 이상 사건이 추출되면 각각 번호를 매겨 요약 표시
- **인라인 버튼 (모든 확인 메시지 하단 부착):**
  - `[📂 카테고리 변경]`: 클릭 시 7개 대분류 버튼이 펼쳐지며, 탭 한 번으로 해당 기록의 카테고리를 즉시 변경.
  - `[🗑️ 삭제]`: 클릭 시 Soft Delete 처리 후 `🗑️ 삭제 완료` 표시.
- **답장(Reply) 기반 자연어 수정:**
  - 사용자가 봇의 특정 기록 확인 메시지에 **텔레그램 답장(Reply)**으로 수정 지시(예: "점심 아니고 아침이야", "금액 12,000원 추가해줘", "누구랑 먹었는지 추가: 아내")를 보내면, AI가 해당 `life_logs` 레코드의 필드만 정교하게 업데이트하고 수정 결과를 회신한다.
  - 일반 새 메시지와 수정 명령이 섞여 오작동하는 일을 원천 차단한다.

### 2.3 텔레그램 내장 조회·관리 명령어
웹 뷰어를 열지 않고 폰에서 바로 꺼내 볼 수 있도록 지원한다.
- `/today` (또는 `📊 오늘 요약`): 오늘 `event_time` 기준 기록을 시간순으로 정리하고 AI 3줄 하루 회고 생성
- `/recent` (또는 `🔎 최근 5개`): 최근 저장된 기록 5건 표시
- `/search <키워드>`: 요약·원문·태그·장소·인물에서 키워드 검색 (최근 10건)
- `/retry`: AI 오류로 `failed` 상태에 머문 원본 입력을 일괄 재처리
- `/export`: 전체 기록을 날짜별 Markdown 또는 JSON 파일로 생성해 텔레그램으로 전송 (평생 데이터 백업)

---

## 3. 공통 입력 API 설계 (향후 위젯 & 웨어러블 연결용)
- **인증:** 모든 `/api/v1/*` 요청은 헤더 `X-API-Key: <API_SECRET_KEY>` 검증 필수.
- **엔드포인트:**
  - `POST /api/v1/logs`: `multipart/form-data`(텍스트 + 음성/이미지 파일 다중 첨부) 및 `application/json`(텍스트·루틴·웨어러블 데이터) 모두 지원. `source` 필드(`widget` | `shortcut` | `wearable` | `web`) 수신 가능.
  - `GET /api/v1/logs`: 날짜 범위, 카테고리, 검색어, 페이지네이션 조회.
  - `PATCH /api/v1/logs/{id}`: 카테고리/요약/태그 수동 수정.
  - `DELETE /api/v1/logs/{id}`: Soft Delete.
  - `POST /api/v1/summary/daily`: 특정 날짜의 AI 3줄 일기 요약 생성.
  - `GET /api/v1/export?format=json|markdown`: 전체 기록 내보내기.

---

## 4. 데이터베이스 설계 (원본 보존 + 연대기 구조화 분리)

SQLite 기반이며, **1개의 원본 입력이 N개의 구조화 기록을 만들 수 있도록** 두 테이블로 분리한다.

### 4.1 `raw_inputs` 테이블 (원본 영구 보존 / Save-First)
- `id`: INTEGER PRIMARY KEY AUTOINCREMENT
- `source`: TEXT (`telegram` | `widget` | `shortcut` | `wearable` | `web`)
- `input_type`: TEXT (`text` | `voice` | `photo` | `mixed` | `routine`)
- `raw_text`: TEXT (텍스트 원문 또는 사진 캡션; 음성인 경우 AI 받아쓰기 완료 후 업데이트)
- `media_paths`: TEXT (JSON 배열, 로컬 저장 경로 예: `["media/2026/12/20261210_121500_abc.jpg"]`)
- `telegram_chat_id`: INTEGER (nullable)
- `telegram_message_id`: INTEGER (nullable)
- `recorded_at`: TEXT (ISO 8601 KST, 예: `2026-12-10T22:10:00+09:00`)
- `status`: TEXT (`pending` | `processed` | `failed`)
- `error_message`: TEXT (nullable)

### 4.2 `life_logs` 테이블 (Memex 통합 연대기 테이블)
- `id`: INTEGER PRIMARY KEY AUTOINCREMENT
- `raw_input_id`: INTEGER (FK -> `raw_inputs.id`)
- `source`: TEXT (`telegram` | `widget` | `wearable` 등)
- `recorded_at`: TEXT (사용자가 기록을 전송한 시각, ISO 8601 KST)
- `event_time`: TEXT (AI가 문맥에서 추론한 실제 사건 발생 시각, ISO 8601 KST. 단서 없으면 `recorded_at`과 동일)
- `category`: TEXT (아래 7개 고정 대분류 중 택 1)
- `ai_summary`: TEXT (연대기 표시용 1~2문장 깔끔한 한국어 요약)
- `sub_tags`: TEXT (JSON 문자열 배열, 예: `["점심", "칼국수", "면류", "한식"]`)
- `mood_score`: INTEGER (1~5 정수, 감정 단서가 없는 단순 사실은 `NULL`)
- `mood_label`: TEXT (예: `평온`, `피곤`, `뿌듯함`, `스트레스`, `즐거움`, 단서 없으면 `NULL`)
- `location`: TEXT (추출된 장소·식당·지역명, 없으면 `NULL`)
- `people`: TEXT (JSON 문자열 배열, 함께한 인물/관계 예: `["아내", "팀원"]`)
- `items`: TEXT (JSON 문자열 배열, 먹은 음식·구매 물품·운동 종목·감상 작품명)
- `amount`: INTEGER (명시된 지출 금액 원화 정수, 영수증 포함, 없으면 `NULL`)
- `extra_metadata`: TEXT (JSON 객체 — 추후 웨어러블 수치·기타 확장 속성 저장)
- `media_paths`: TEXT (JSON 배열 — 연결된 사진/음성 경로)
- `bot_message_id`: INTEGER (봇이 보낸 확인 메시지 ID — 답장 수정 및 인라인 버튼 매핑용)
- `is_deleted`: INTEGER DEFAULT 0 (0: 정상, 1: 삭제)
- `updated_at`: TEXT (ISO 8601 KST)

### 4.3 미디어 파일 보관 규칙
- 모든 사진·음성 파일은 `data/media/YYYY/MM/` 하위 폴더에 타임스탬프 기반 고유 파일명으로 저장한다.

---

## 5. AI 분류 엔진 설계 (인생기록 품질의 핵심)

### 5.1 고정 7개 대분류 카테고리
1. `식사`: 아침·점심·저녁, 간식, 커피, 음주, 음식 사진
2. `운동/신체`: 러닝, 헬스, 골프, 스트레칭, 수면 시간, 몸 상태·피로·통증, 영양제
3. `감정/생각`: 기분 변화, 고민, 회고, 감사, 문득 떠오른 아이디어·다짐
4. `일정/업무`: 회의, 프로젝트, 외근, 집안일, 주요 약속 및 할 일
5. `소비/장소`: 쇼핑, 영수증, 카페·맛집·여행지 방문(식사 자체가 중심이면 `식사` + `location` 기입)
6. `취미/문화`: 독서, 유튜브·영화 감상, 요리, 공부, 관심사 탐구
7. `기타/메모`: 위 6가지에 속하지 않는 단순 기록·차량/생활 관리 메모

### 5.2 AI 구조화 출력 스키마 (Pydantic 강제)
Gemini API 호출 시 반드시 아래 구조의 JSON을 반환하도록 강제한다.
- `raw_transcript`: 음성 입력 시 전체 한국어 받아쓰기 원문 (텍스트/사진만 있으면 `null`)
- `entries`: 추출된 사건 객체 리스트 (최소 1개 이상)
  - 각 항목 필드: `event_time`, `category`, `ai_summary`, `sub_tags` (3~6개), `mood_score` (`1~5` or `null`), `mood_label` (or `null`), `location` (or `null`), `people` (list), `items` (list), `amount` (int or `null`)

### 5.3 AI 분류 프롬프트 핵심 규칙
- **시간 추론:** 입력 시각(`recorded_at`, KST)을 기준으로 상대 시간("아까 점심에", "어제 저녁", "오늘 아침 6시에")을 계산해 `event_time`을 정확한 ISO 8601 KST로 산출한다.
- **복수 사건 분리:** 한 메시지에 성격이 다른 사건이 2개 이상 섞여 있으면(예: "점심에 제육 먹고, 오후 회의에서 스트레스받아서, 저녁에 5km 뛰었다") 반드시 `entries`를 여러 개로 분리해 각각 정확한 `category`와 `event_time`을 부여한다.
- **보수적 감정 추정:** "칼국수 먹었다"처럼 감정이 드러나지 않는 단순 사실은 억지로 감정을 지어내지 않고 `mood_score: null`, `mood_label: null`로 둔다.
- **사진 분석:**
  - 음식 사진: 메뉴명을 추정해 `items`에 넣고 `식사`로 분류.
  - 영수증 사진: 상호명(`location`), 품목(`items`), 총 결제금액(`amount`)을 OCR 추출.
  - 풍경/장소/메모 사진: 핵심 장면과 읽히는 텍스트를 `ai_summary`에 정리.
- **취향 분석 친화적 태깅:** 향후 "내가 자주 먹는 음식", "스트레스 받을 때 찾는 메뉴" 등을 분석할 수 있도록 `sub_tags`에 구체 명사 + 상위 범주(예: `칼국수`, `면류`, `한식`)를 함께 넣는다.

---

## 6. 초경량 웹 타임라인 뷰어 (`http://localhost:8000`)
- 별도 프론트엔드 빌드 과정 없이 FastAPI에서 직접 서빙하는 단일 HTML + Tailwind CDN + Vanilla JS 페이지.
- **화면 기능:**
  1. 날짜별 그룹핑된 역순(최신순) 카드형 Memex 타임라인 (`event_time` 기준 정렬)
  2. 카테고리 색상 뱃지, AI 요약, 사진 썸네일(클릭 시 확대), 해시태그, 장소/인물/금액 칩, 감정 아이콘 표시
  3. 상단 카테고리 필터 + 키워드 검색창 + 날짜 선택기
  4. "오늘 하루 3줄 요약" 버튼 및 "전체 데이터 백업(JSON/MD)" 버튼
  5. 웹에서도 간단한 텍스트 빠른 입력창 제공 (PC에서 바로 기록 가능)

---

## 7. 폴더 구조 권장안 및 환경변수
- 폴더 구조:
  - `main.py` (FastAPI + Telegram Bot 통합 실행 진입점)
  - `app/config.py` (환경변수 및 루틴 버튼 로드)
  - `app/db/database.py` & `app/db/repository.py` (SQLite 초기화 및 CRUD)
  - `app/services/gemini_service.py` (`google-genai` 기반 분석·수정·요약)
  - `app/services/ingestion_service.py` (Save-First 저장 + AI 분류 + DB 기록 공통 파이프라인)
  - `app/bot/telegram_bot.py` (메시지·음성·사진·앨범 버퍼·인라인 버튼·답장 수정 핸들러)
  - `app/api/routes.py` (공통 REST API 및 웹 뷰어 서빙)
  - `app/web/index.html` (모바일 친화적 반응형 타임라인 뷰어)
  - `tests/` (`pytest` 단위 테스트)
- `.env.example` 필수 항목:
  - `TELEGRAM_BOT_TOKEN=`
  - `ALLOWED_TELEGRAM_USER_ID=`
  - `GEMINI_API_KEY=`
  - `GEMINI_MODEL=gemini-3.5-flash`
  - `API_SECRET_KEY=`
  - `TIMEZONE=Asia/Seoul`
  - `DATABASE_PATH=data/memex.db`
  - `MEDIA_DIR=data/media`
