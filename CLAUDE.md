# CLAUDE.md - Personal Memex Lifelog System

## 프로젝트 본질 (절대 타협하지 말 것)
이 프로젝트는 비개발자 개인이 매일 2초 만에 텍스트·음성·사진을 던져 평생의 기록(연대기)을 쌓는 **개인 맞춤형 Memex 라이프로그 시스템**이다.
모든 설계와 구현은 다음 두 가지 최우선 기준을 따른다.
1. **지속 가능한 초경량 입력:** 어떤 형태로 던져도 유실 없이 즉시 접수되고, 수정도 원터치로 끝나야 한다.
2. **정확하고 확장 가능한 AI 분류:** 단발성 메모가 아니라 수년 뒤 취향 분석과 연대기 검색이 가능하도록, 원본(Raw)과 구조화 기록(Structured)을 분리해 정교하게 축적한다.

## 핵심 기술 스택 및 금지 사항
- **언어:** Python 3.11+ (비동기 `async/await` 기반)
- **Gemini SDK:** 반드시 최신 공식 SDK인 **`google-genai`** 패키지를 사용한다. (구버전 `google-generativeai` 사용 절대 금지)
- **모델 설정:** 기본 모델은 `.env`의 `GEMINI_MODEL` (기본값: `gemini-2.5-flash`)로 주입하며, 반드시 Pydantic 스키마 기반 Structured Output을 사용한다.
- **오디오 처리:** 텔레그램 `.ogg` 음성 파일은 `ffmpeg` 변환 없이 `audio/ogg` 원본 그대로 Gemini API에 전달한다. (외부 바이너리 의존성 금지)
- **백엔드 통합:** FastAPI(`lifespan`)와 `python-telegram-bot`(v21+)을 단일 프로세스에서 충돌 없이 실행하거나, 명확한 단일 진입점(`main.py`)으로 구동한다.
- **데이터베이스:** SQLite (`aiosqlite` 또는 깔끔한 Repository 패턴 분리). 추후 PostgreSQL/Firestore로 교체할 수 있도록 DB 접근 로직을 `app/db/` 모듈로 격리한다.
- **보안:** 텔레그램은 `ALLOWED_TELEGRAM_USER_ID` 화이트리스트 외 모든 메시지를 무응답 차단하고, HTTP API는 `X-API-Key` 헤더를 검증한다.

## 아키텍처 핵심 원칙
- **Save-First (원본 우선 저장):** AI 호출 전에 반드시 원본 입력(`raw_inputs`)과 미디어 파일을 디스크/DB에 먼저 저장한다. AI 오류가 나도 사용자 기록은 절대 유실되지 않는다.
- **단일 수집 파이프라인:** 텔레그램 봇과 추후 홈 화면 위젯/단축어(`POST /api/v1/logs`)는 동일한 `IngestionService`를 통과해야 한다.
- **Soft Delete:** 삭제 요청 시 DB 레코드를 물리 삭제하지 않고 `is_deleted = 1` 처리한다.
- **한국어 우선:** 사용자 응답 메시지, AI 분류 요약, 태그, 웹 UI 라벨은 모두 자연스러운 한국어로 작성한다.

## 작업 및 검증 규칙
- 코드를 작성하기 전 항상 폴더 구조와 모듈 역할을 먼저 제안하고 승인을 받는다.
- 핵심 모듈(DB 저장, AI JSON 파싱, 복수 사건 분리, API 인증)에 대한 단위 테스트(`pytest`)를 작성하고 통과 여부를 확인한다.
- 비개발자가 실행할 수 있도록 `README.md`에 환경변수 설정 및 실행 명령어를 단계별로 적는다.
