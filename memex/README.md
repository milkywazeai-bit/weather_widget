# 📒 Memex — 개인 맞춤형 일상 자동 기록기

텔레그램으로 텍스트·음성·사진을 아무렇게나 보내면, AI(Gemini)가 시각·카테고리·태그를 자동으로 정리해
평생 연대기로 쌓아 주는 개인용 라이프로그입니다.

- 상세 기획서: [`docs/SPEC_PHASE1.md`](docs/SPEC_PHASE1.md)
- 개발 규칙: [`CLAUDE.md`](CLAUDE.md)
- 구현 계획·결정 사항: [`docs/PLAN_PHASE1.md`](docs/PLAN_PHASE1.md)

> 🚧 **개발 진행 중 (Phase 1)** — 지금은 4단계(공통 수집 파이프라인)까지 완성된 상태입니다.
> 봇 실행 방법(`python main.py`)은 이후 단계에서 이 문서에 추가됩니다.

| 단계 | 내용 | 상태 |
|---|---|---|
| 1 | 뼈대, 설정(.env), 루틴 버튼, 시간 처리 | ✅ 완료 |
| 2 | DB 저장소, 사진·음성 파일 보관 | ✅ 완료 |
| 3 | Gemini AI 분류 (분류·답장 수정·3줄 회고) | ✅ 완료 |
| 4 | 공통 수집 파이프라인 (Save-First), 사진 촬영 정보 | ✅ 완료 |
| 5 | REST API | ⏳ |
| 6~7 | 텔레그램 봇 | ⏳ |
| 8 | 웹 타임라인 뷰어 | ⏳ |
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

## 5. 테스트 실행 (정상 동작 확인)

```bash
pytest
```

마지막 줄에 `passed` 만 나오고 `failed` 가 없으면 정상입니다.

---

## 폴더 구조

```
memex/
├── main.py                  # (5단계 이후) 실행 진입점
├── config/routines.json     # 원터치 루틴 버튼
├── app/
│   ├── config.py            # .env · 루틴 설정 로드
│   ├── constants.py         # 7개 카테고리 등 고정 값
│   ├── timeutil.py          # 한국 시간(KST) 처리
│   ├── db/                  # SQLite 저장소 (모든 SQL은 repository.py 에만)
│   ├── schemas.py           # AI 출력 형식(JSON 스키마)
│   ├── services/            # 파일 보관 · AI 분류(gemini_service, prompts, ai_parser) · 수집 파이프라인(ingestion_service) · 사진 정보(photo_metadata)
│   ├── bot/                 # (6~7단계) 텔레그램 봇
│   ├── api/                 # (5단계) REST API
│   └── web/                 # (8단계) 웹 타임라인 뷰어
├── data/                    # 내 기록 DB와 사진·음성 (자동 생성, 깃허브 제외)
└── tests/                   # 자동 테스트
```
