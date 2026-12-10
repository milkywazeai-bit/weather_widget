# Phase 1 구현 계획 및 결정 사항

기획서(`SPEC_PHASE1.md`)를 구현하면서 사용자와 합의한 내용을 기록한다.
기획서와 이 문서가 다르면 **이 문서가 우선**한다.

## 결정 사항 (2026-12-10)

| 항목 | 결정 |
|---|---|
| 프로젝트 위치 | `weather_widget` 저장소의 `memex/` 하위 폴더 (안드로이드 위젯과 분리) |
| 방향 | 서버(Python) + 텔레그램 봇 + 웹 뷰어 구조 유지. 폰 전용 앱은 Phase 2 후보 |
| 사용자 폰 | 안드로이드 |
| 📍 현재 위치 버튼 | 만들지 않음 |
| 좌표 → 장소명 변환(역지오코딩) | 하지 않음. 좌표는 `extra_metadata` 에만 보관 |
| 구글 드라이브 | 자동 백업 추가 (암호화 없음) |
| 운영 서버 | 기존 GCP VM(`infinite-buy`)에 별도 폴더로 배포 (9단계) |

## 기획서 대비 추가·변경 사항

### 1. 사진 메타데이터(촬영 시각·GPS)
- 텔레그램 **일반 사진 전송은 메타데이터가 지워진다.** 메타데이터는 다음 경로에서만 읽는다.
  - 텔레그램 **"파일로 보내기"** 한 이미지 (document, `image/*`) — 봇은 이를 사진과 똑같이 처리한다 (앨범 묶음 포함).
  - 안드로이드 갤러리 **공유 → HTTP Shortcuts → `POST /api/v1/logs`** (원본 파일 그대로 업로드).
- 촬영 시각(EXIF `DateTimeOriginal`)이 있으면 사진 기록의 `event_time` 기본값으로 쓰고, AI에게 힌트로 준다.
  앨범이면 가장 이른 촬영 시각.
- GPS 좌표는 `raw_inputs.extra_metadata` / `life_logs.extra_metadata` 에 보관만 한다.
  **좌표는 외부(역지오코딩, Gemini)로 보내지 않는다.** 이를 위해 Gemini 에는 원본 대신
  메타데이터를 제거하고 크기를 줄인 사본(JPEG)을 보낸다. 디스크의 원본은 손대지 않는다.
- `location`(장소명)은 AI가 사진 속 간판·영수증 등에서 읽은 경우에만 채워진다.
- 사용 패키지: `Pillow`, `pillow-heif` (pip 설치만으로 동작, 외부 바이너리 없음).

### 2. 구글 드라이브 자동 백업 (새 단계 8.5)
- 서버가 원본 저장소, 드라이브는 백업 저장소. SQLite 파일을 드라이브에서 직접 쓰지 않는다.
- 권한 범위는 `drive.file` (Memex가 만든 파일만 접근).
- 매일 1회 자동 + `/backup` 명령. 업로드 대상:
  - `Memex/db/memex_YYYY-MM-DD.db` — SQLite 온라인 백업 API로 만든 안전한 사본 (최근 30개 유지)
  - `Memex/media/YYYY/MM/...` — 아직 올리지 않은 사진·음성 원본
  - `Memex/export/YYYY-MM.md` — 사람이 읽을 수 있는 월별 기록
- 구글 로그인은 처음 한 번 링크 + 인증 코드 방식.

### 3. DB 스키마 보강 (기획서 4장 + α)
- `raw_inputs` 추가 컬럼: `media_group_id`(앨범 묶음), `extra_metadata`(사진 메타데이터·API 원본 JSON 등), `updated_at`
- `life_logs` 추가 컬럼: `created_at`
- `PRAGMA user_version` 으로 스키마 버전 관리 (추후 마이그레이션 대비)

### 4. 보안 운영 원칙
- Gemini 는 **유료 등급 키** 사용 권장 (입력이 학습에 쓰이지 않음) — README 에 안내
- 서버 외부 공개는 HTTPS + `X-API-Key` 로만. 다른 봇과 폴더·계정 분리 (9단계)

## 구현 단계

| 단계 | 내용 |
|---|---|
| 1 | ✅ 뼈대, 설정, 루틴, 시간 처리 |
| 2 | DB 스키마·Repository, 미디어 파일 저장, DB 안전 백업 함수 |
| 3 | AI 스키마·프롬프트·GeminiService (메타데이터 힌트 포함) |
| 4 | IngestionService (Save-First, 백그라운드 처리, 재시도·복구), 사진 메타데이터 추출 |
| 5 | REST API + 인증 |
| 6 | 텔레그램 입력 (텍스트·음성·사진·파일 이미지·앨범, 하단 키보드, 루틴) |
| 7 | 텔레그램 수정·조회 (인라인 버튼, 답장 수정, /today /recent /search /retry /export) |
| 8 | 웹 타임라인 뷰어 |
| 8.5 | 구글 드라이브 자동 백업 |
| 9 | README 최종, GCP VM 배포, HTTP Shortcuts 공유 설정 안내, 실제 기기 테스트 |
