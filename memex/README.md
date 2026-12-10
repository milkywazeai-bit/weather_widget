# 📒 Memex — 개인 맞춤형 일상 자동 기록기

텔레그램으로 텍스트·음성·사진을 아무렇게나 보내면, AI(Gemini)가 시각·카테고리·태그를 자동으로 정리해
평생 연대기로 쌓아 주는 개인용 라이프로그입니다.

- 상세 기획서: [`docs/SPEC_PHASE1.md`](docs/SPEC_PHASE1.md)
- 개발 규칙: [`CLAUDE.md`](CLAUDE.md)
- 구현 계획·결정 사항: [`docs/PLAN_PHASE1.md`](docs/PLAN_PHASE1.md)

> 🚧 **개발 진행 중 (Phase 1)** — 지금은 8단계(텔레그램 봇 + 카테고리 자동 제안 + 웹 타임라인 화면)까지 완성된 상태입니다.
> 구글 드라이브 자동 백업은 8.5단계, 서버 배포는 9단계에서 붙습니다.

| 단계 | 내용 | 상태 |
|---|---|---|
| 1 | 뼈대, 설정(.env), 루틴 버튼, 시간 처리 | ✅ 완료 |
| 2 | DB 저장소, 사진·음성 파일 보관 | ✅ 완료 |
| 3 | Gemini AI 분류 (분류·답장 수정·3줄 회고) | ✅ 완료 |
| 4 | 공통 수집 파이프라인 (Save-First), 사진 촬영 정보 | ✅ 완료 |
| 5 | REST API + 인증 | ✅ 완료 |
| 6 | 텔레그램 입력 (글·음성·사진·앨범·루틴, 오늘 요약·최근 5개) | ✅ 완료 |
| 7 | 텔레그램 수정·조회 (버튼·답장 수정·검색·재시도·백업) | ✅ 완료 |
| 7.5 | 카테고리 늘리기·합치기 (AI 가 제안 → 내가 승인, 매월 1일 자동 점검) | ✅ 완료 |
| 8 | 웹 타임라인 화면 (보기·검색·고치기·빠른 입력·회고·내보내기) | ✅ 완료 |
| 8.5 | 구글 드라이브 자동 백업 | ⏳ |
| 9 | 실제 기기 테스트 · 최종 안내 | ⏳ |

---

## 1. 준비물

- **Python 3.11 이상** — 터미널에서 `python3 --version` (Windows는 `python --version`) 으로 확인
  - 없으면 https://www.python.org/downloads/ 에서 설치 (Windows는 설치 화면에서 **"Add python.exe to PATH"** 체크)
- 텔레그램 계정
- Google 계정 (Gemini API 키 발급용, 무료 사용량 있음)

## 2. 설치 (처음 한 번만)

터미널(Windows는 "명령 프롬프트" 또는 "PowerShell")을 열고 아래를 차례로 입력합니다.

```bash
# 1) memex 폴더로 이동
cd weather_widget/memex

# 2) 이 프로젝트 전용 파이썬 환경 만들기
python3 -m venv .venv          # Windows: python -m venv .venv

# 3) 전용 환경 켜기 (터미널을 새로 열 때마다 다시 입력)
source .venv/bin/activate      # Windows: .venv\Scripts\activate

# 4) 필요한 패키지 설치
pip install -r requirements.txt
```

환경이 켜지면 터미널 줄 앞에 `(.venv)` 가 붙습니다.

## 3. 환경변수(.env) 설정

```bash
cp .env.example .env           # Windows: copy .env.example .env
```

그다음 `.env` 파일을 메모장 등으로 열어 아래 값을 채웁니다.

| 항목 | 받는 방법 |
|---|---|
| `TELEGRAM_BOT_TOKEN` | 텔레그램에서 **@BotFather** 검색 → `/newbot` → 이름 정하기 → 받은 `123456:ABC...` 복사 |
| `ALLOWED_TELEGRAM_USER_ID` | 텔레그램에서 **@userinfobot** 에게 아무 말이나 보내면 나오는 숫자 `Id` (내 메시지만 받도록 하는 잠금장치) |
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey 접속 → **Create API key** |
| `GEMINI_MODEL` | 그대로 `gemini-2.5-flash` 두면 됨 |
| `API_SECRET_KEY` | 나중에 폰 위젯/단축어가 쓸 비밀번호. 아래 명령으로 무작위 생성 후 붙여넣기 |

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

나머지(`TIMEZONE`, `DATABASE_PATH`, `MEDIA_DIR`, `HOST`, `PORT`)는 기본값 그대로 두면 됩니다.

> 🔒 `.env` 에는 비밀번호가 들어 있으니 **절대 다른 사람에게 보내거나 깃허브에 올리지 마세요.**
> (이미 `.gitignore` 에 등록되어 자동으로 제외됩니다.)

### 빠진 값이 있으면?
- 봇 토큰이나 허용 ID가 비어 있으면 → 텔레그램 봇 없이 웹만 켜집니다.
- Gemini 키가 비어 있으면 → 기록은 원본 그대로 저장되고, 나중에 키를 넣고 `/retry` 로 분류할 수 있습니다.
- API 비밀키가 비어 있으면 → 외부 API 요청은 모두 거부됩니다(안전 기본값).

## 4. 원터치 루틴 버튼 바꾸기

텔레그램 하단에 뜨는 `☕ 모닝커피`, `💊 영양제` 같은 버튼은 [`config/routines.json`](config/routines.json) 에서 바꿉니다.

```json
[
  { "label": "☕ 모닝커피", "text": "모닝커피 마심", "category": "식사", "tags": ["커피", "모닝루틴", "음료"] },
  { "label": "🚶 산책",    "text": "산책함" }
]
```

- `label`: 버튼에 보이는 글자 / `text`: 기록될 문장
- `category`(선택): `식사`, `운동/신체`, `감정/생각`, `일정/업무`, `소비/장소`, `취미/문화`, `기타/메모` 중 하나.
  적어 두면 AI를 거치지 않고 즉시 기록됩니다. 생략하면 AI가 분류합니다.
- `tags`(선택): 함께 붙일 태그

파일 편집이 번거로우면 `.env` 의 `ROUTINES` 한 줄로도 지정할 수 있습니다 (이 값이 있으면 파일보다 우선).

```
ROUTINES=☕ 모닝커피=모닝커피 마심;💊 영양제=영양제 먹음
```

## 5. 실행하기

```bash
source .venv/bin/activate      # Windows: .venv\Scripts\activate
python main.py
```

`📒 Memex 실행 중 → http://127.0.0.1:8000` 이 보이면 성공입니다. 끄려면 `Ctrl + C`.

텔레그램에서 내 봇을 찾아 `/start` 를 보내면 아래에 버튼이 나타납니다.

| 보내는 것 | 결과 |
|---|---|
| 글 · 음성 | 곧바로 `📥 접수했어요. 분석 중…` → 몇 초 뒤 같은 메시지가 `✅ [식사] 12:15 \| …` 로 바뀜 |
| 사진 여러 장(앨범) | 한 묶음으로 합쳐 한 번에 분석 |
| 📎 → **파일**로 보낸 사진 | 압축 없는 원본이라 **촬영 시각**까지 반영 (일반 사진 전송은 텔레그램이 촬영 정보를 지움) |
| `📊 오늘 요약` / `/today` | 오늘 기록을 시간순으로 + AI 3줄 회고 |
| `🔎 최근 5개` / `/recent` | 최근 저장한 기록 5개 |
| 루틴 버튼 (`☕ 모닝커피` 등) | 누르는 즉시 기록 |
| `/search 칼국수` | 요약·원문·태그·장소·인물에서 찾기 (최근 10건) |
| `/retry` | AI 오류로 실패한 기록을 다시 분류 |
| `/export` | 전체 기록을 Markdown(읽기용) + JSON(복원용) 파일로 받기 |
| `/categories` | 카테고리별 기록 수 (전체 · 최근 60일), 합쳐진 카테고리 |
| `/suggest` | AI 에게 카테고리 정리 제안 받기 (아래 설명) |

**고치기**
- ✅ 메시지 아래 `[📂 카테고리 변경]` → 지금 쓰는 카테고리 중 하나 탭, `[🗑️ 삭제]` → 바로 삭제 (`[↩️ 되돌리기]` 로 복구 가능)
- ✅ 메시지를 길게 눌러 **답장** 으로 "점심 아니고 아침이야", "금액 12,000원 추가해줘", "누구랑 먹었는지 추가: 아내" 처럼 보내면 AI 가 그 기록만 고칩니다.
  봇 메시지에 대한 답장은 항상 '수정'으로만 처리되고 새 기록이 되지 않습니다.

**카테고리 늘리기 · 합치기 (AI 가 제안, 내가 결정)**

처음엔 기본 7개(식사, 운동/신체, 감정/생각, 일정/업무, 소비/장소, 취미/문화, 기타/메모)로 시작합니다.
매월 1일 오전 9시(또는 `/suggest` 를 보낼 때) AI 가 최근 60일 기록을 살펴보고, 필요할 때만 제안합니다.

```
💡 카테고리 제안
⛳ '골프' 카테고리를 새로 만들까요?
• 이유: 최근 60일 골프 기록 20건이 운동/신체에 섞여 있어요.
[✅ 추가] [❌ 거절]
   ↓ 추가하면
지난 기록 중 태그가 맞는 20건도 '골프'로 옮길까요?
[📦 옮기기] [🆕 앞으로만]
```

- **내가 ✅ 를 누르기 전에는 아무것도 바뀌지 않습니다.** 거절한 제안은 다시 하지 않습니다.
- 거의 안 쓰는 카테고리는 다른 곳에 **합치자는** 제안도 옵니다 (기본 7개 포함). 단 `기타/메모` 는 안전망이라 합치지 않습니다.
- 합치거나 옮겨도 기록은 지워지지 않고, 기록마다 "원래 어느 카테고리였는지" 가 남습니다.
- 기록이 충분히 쌓이기 전(최근 60일 30건 미만)에는 제안하지 않습니다. 새 카테고리는 같은 주제가 60일에 15건 이상일 때만 제안하고, 최대 12개까지입니다.
- 월간 점검에서 제안할 게 없으면 조용히 넘어갑니다.

- 내 계정(`ALLOWED_TELEGRAM_USER_ID`)의 1:1 대화만 받습니다. 다른 사람이나 그룹방 메시지에는 **아무 반응도 하지 않습니다.**
- 텔레그램 봇은 20MB 가 넘는 파일은 받을 수 없습니다.

- 꺼져 있던 동안 처리하지 못한 기록은 다시 켤 때 자동으로 이어서 분류합니다.
- 브라우저에서 http://127.0.0.1:8000/docs 를 열면 API 를 화면에서 바로 시험해 볼 수 있습니다
  (오른쪽 위 **Authorize** 에 `API_SECRET_KEY` 값 입력).

### 웹 타임라인 화면

브라우저에서 http://127.0.0.1:8000 을 열고, 처음 한 번 `API_SECRET_KEY` 값을 넣으면 됩니다 (그 브라우저에만 저장).
휴대폰 브라우저에서도 그대로 쓸 수 있게 만들었습니다 (어두운 화면 모드 자동 지원).

| 화면 | 할 수 있는 일 |
|---|---|
| 맨 위 입력칸 | 글 쓰고 `기록하기` (또는 Ctrl+Enter), `📎 첨부` 로 사진·음성 파일, 루틴 버튼 원터치 |
| `하루` 보기 | 날짜별 기록을 아침 → 밤 순서로. `‹ ›` 로 하루씩, 📅 로 날짜 고르기, 일주일 띠의 점 = 기록 수 |
| `전체` 보기 | 모든 기록 최신순, 날짜별로 묶어서. 아래 `더 보기` |
| 검색칸 · 카테고리 칩 | 요약·원문·태그·장소·사람에서 찾기, 카테고리로 거르기. 태그(#칼국수)를 누르면 그 태그로 검색 |
| 기록 카드 | 📄 원문 보기 · ✏️ 고치기(카테고리·시각·요약·태그·장소·금액·사람·기분) · 🗑️ 삭제 (바로 아래 `되돌리기`) |
| 사진 | 누르면 크게 보기 |
| `3줄 회고 만들기` | 고른 날짜의 하루 회고를 AI 가 작성 |
| 노란·빨간 띠 | AI 분류 중 / 실패한 기록 수. `🔄 다시 분류` 로 재시도 |
| ☰ 메뉴 | 날짜별 기록(Markdown)·전체 백업(JSON) 받기, 카테고리 현황, API 키 바꾸기 |

- 화면은 외부 인터넷(글꼴·CDN 등)을 하나도 쓰지 않습니다. 기록은 내 서버와 브라우저 사이에서만 오갑니다.

### API 빠른 안내 (위젯·단축어·웨어러블 연결용)

모든 요청에 헤더 `X-API-Key: <API_SECRET_KEY>` 가 필요합니다.

| 하는 일 | 요청 |
|---|---|
| 글 기록 | `POST /api/v1/logs` JSON `{"text": "칼국수 먹었다"}` |
| 사진·음성 기록 | `POST /api/v1/logs` multipart: `text`(선택), `files`(여러 개), `source=shortcut` |
| 루틴 버튼 | `POST /api/v1/logs` JSON `{"routine": "☕ 모닝커피", "source": "widget"}` |
| 결과까지 기다리기 | 위 요청에 `wait=true` → 응답의 `message` 에 `✅ [식사] 12:15 \| …` |
| 목록·검색 | `GET /api/v1/logs?start_date=2026-12-01&end_date=2026-12-10&category=식사&q=칼국수&page=1&size=50` |
| 수정 | `PATCH /api/v1/logs/{id}` JSON `{"category": "소비/장소", "amount": 12000}` |
| 삭제 (DB에는 보관됨) | `DELETE /api/v1/logs/{id}` |
| 하루 3줄 회고 | `POST /api/v1/summary/daily` JSON `{"date": "2026-12-10"}` |
| 전체 백업 | `GET /api/v1/export?format=json` 또는 `format=markdown` |
| 삭제 되돌리기 | `POST /api/v1/logs/{id}/restore` |
| 분류 중·실패 원본 / 다시 분류 | `GET /api/v1/inputs`, `GET /api/v1/inputs/{원본id}` / `POST /api/v1/retry` |
| 날짜별 기록 수 | `GET /api/v1/stats/days?start_date=2026-12-01&end_date=2026-12-31` |
| 카테고리 · 루틴 목록 | `GET /api/v1/categories`, `GET /api/v1/routines` |

`source` 는 `widget`, `shortcut`, `wearable`, `web` 중 하나입니다 (기본 `web`).

## 6. 테스트 실행 (정상 동작 확인)

```bash
pytest
```

마지막 줄에 `passed` 만 나오고 `failed` 가 없으면 정상입니다.

---

## 폴더 구조

```
memex/
├── main.py                  # 실행 진입점 (웹·API·봇을 한 번에)
├── config/routines.json     # 원터치 루틴 버튼
├── app/
│   ├── config.py            # .env · 루틴 설정 로드
│   ├── constants.py         # 기본 카테고리 7개, 상태값 등 고정 값
│   ├── timeutil.py          # 한국 시간(KST) 처리
│   ├── db/                  # SQLite 저장소 (모든 SQL은 repository.py 에만)
│   ├── schemas.py           # AI 출력 형식(JSON 스키마)
│   ├── services/            # 파일 보관 · AI 분류(gemini_service, prompts, ai_parser) · 수집 파이프라인(ingestion_service) · 사진 정보(photo_metadata) · 카테고리 목록(categories) · 카테고리 제안(category_advisor) · 월간 작업(scheduler)
│   ├── formatting.py        # "✅ [식사] 12:15 | …" 메시지 형식
│   ├── bot/                 # 텔레그램 봇 (telegram_bot 연결부 · logic 동작 · album_buffer 앨범 묶음)
│   ├── server.py            # 앱 조립 (DB·서비스·웹서버 시작/종료)
│   ├── api/                 # REST API (routes) · X-API-Key 인증 (auth)
│   └── web/index.html       # 웹 타임라인 화면 (파일 하나, 외부 의존 없음)
├── data/                    # 내 기록 DB와 사진·음성 (자동 생성, 깃허브 제외)
└── tests/                   # 자동 테스트
```
