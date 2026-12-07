# yt_downloader_server — 개발 계획서 (v3)

## v3: 요약 세션 전달 (2026-11-11, 현재 적용 기준)

사용자 요청에 따라 **요약 요청을 ChatGPT/Claude 웹 세션에 넘기는 것까지** 처리한다. Telegram으로 요약 본문을 회수하지 않는다. 아래 v2의 결과 수집·Markdown 저장·완료 대기·완료본 캐시·CLI 백엔드 계획은 이 변경으로 대체하며, 이력으로만 보존한다.

### 동작

1. Telegram 링크 수신 → yt-dlp 자막 추출 및 30초 압축 → 프롬프트 생성.
2. Chrome 확장이 작업 전용 탭에서 프롬프트를 입력하고 전송한다.
3. 생성 표시, 새 답변 출현, 또는 새 대화 URL/사용자 메시지 + 비워진 입력창으로 **사이트의 요청 접수**를 확인한다. 버튼 클릭만으로 완료 처리하지 않는다. 실제 한국어 ChatGPT의 `보내기`/`중지` 버튼을 검증해 반영했다.
4. `handed_off`를 보고하고 lease를 해제한다. Telegram 상태 메시지를 “ChatGPT에 요약 요청을 전달했습니다. 요약은 ChatGPT에서 진행됩니다.”로 수정한다. 가능한 경우 대화 링크도 포함한다.
5. AI 응답 완료·텍스트 안정화를 기다리지 않으며, 답변 HTML/텍스트 수집과 Markdown 저장·첨부를 하지 않는다.
6. 직전 작업 탭은 다음 작업이 배정되면 닫고 새 작업을 연다. 전달 후 사용자가 탭을 닫아도 오류·재시도로 처리하지 않는다. 일반 탭에는 관여하지 않는다.

### 상태·프로토콜

```text
queued → transcribing → ready → assigned → handed_off
                                   └── failed / canceled
```

- 완료 후 같은 링크를 다시 보내면 새 요약 세션을 만든다. 아직 전달 중인 같은 영상·사이트 요청만 합친다.
- `X-Worker-Protocol: handoff-v1`을 보내는 확장만 새 작업을 배정받는다. 배정 응답은 `mode: handoff`를 포함한다.
- `/api/jobs/{id}/result`의 성공 상태는 `handed_off`이며 대화 URL만 선택적으로 보낸다. `html`, `text`는 보내지 않는다.
- 전달 확인과 늦은 보고는 멱등 처리한다. 전달 후 도착한 이전 확장의 오류는 작업을 재시도시키지 않는다.
- 배정별 `X-Lease-Token`, loopback 바인드, `X-Worker-Token`, 로그인·검사 일시정지, 한도 쿨다운, 전달 전 한 번 재시도는 유지한다.
- 추가 작업 간격의 기본값을 0초로 변경한다. 다음 요청은 AI 생성 완료와 무관하게 다음 30초 폴링에서 전달한다. 일일 상한과 선택적 quiet hours는 유지한다.
- `CLAUDE_BACKEND=web`만 사용한다. 이전 `render.py`와 Claude CLI 코드는 현재 실행 경로에서 사용하지 않는다.

### 적용 및 검증

- 확장 버전 0.2.0. 자체 `activate.html`에서 `chrome.runtime.reload()`를 호출해 적용할 수 있다. MV3 재기동 시 현재 전달 작업·미보고 전달 확인·직전 작업 탭은 session storage로 복구한다.
- 기존 DB를 백업하고, 실제 생성이 확인된 `generating` 작업만 완료로 이관한다. 클릭만 확인된 `sent` 작업을 성공으로 오인하지 않는다. 이번 실환경 진단에서 `보내기` 버튼을 찾지 못해 초안에 남은 요청들을 확인해 수정 후 재처리했다.
- Python 74개, Node 확장 테스트 19개 통과. 답변 미수집·파일 미전송, 전달 즉시 대기열 해제, 다음 작업 시 이전 작업 탭만 닫기, 전달 후 수동 닫기, 구버전 배정 차단, 멱등 보고와 재시도를 검증했다.
- 실행 절차와 실제 적용 현황은 [README.md](README.md), [deploy/SETUP_STATUS.md](deploy/SETUP_STATUS.md)에 기록한다.

---

## v2 계획과 구현 이력 (현재 요약 전달 정책은 위 v3 우선)

> **목표**: 폰에서 YouTube 링크를 Telegram 봇에 공유하면 → 집의 **Mac mini**가 자막을 받아 → Mac mini의 **Chrome(로그인된 ChatGPT/Claude 웹)**에서 요약시키고 → 결과를 **Telegram**으로 받는다.
>
> - 작성: 2026-11-10 (v1의 "CLI 우선" 방향을 폐기하고 다시 씀)
> - 기반 코드: [`second815/yt_downloader`](https://github.com/second815/yt_downloader) (Windows용 Chrome Extension + Native Host)
> - 이 문서만 보고 Mac에서 개발을 시작할 수 있게 쓰는 것이 목표다. 기존 코드에서 가져올 부분은 §7에 정리했다.

---

## 구현 현황 (2026-11-10)

이번 작업 시작 시 `config.py`, `db.py`, `youtube_url.py`와 기본 디렉터리만 작성돼 있었다.

| 범위 | 현재 상태 |
|---|---|
| Python 파이프라인 | 자막 추출·30초 압축·프롬프트·SQLite·scheduler·worker API·CLI·Markdown 저장 구현 |
| Telegram | 허용 목록, 전체 명령, 진행 메시지 수정, HTML 분할, 첨부, 전송 위치 저장 구현. 실제 봇 인증·본인 chat_id 설정·Telegram 모드 기동 완료 |
| Chrome 확장 | ChatGPT/Claude, 작업 탭 claim, 안전한 입력, 완료 감지, heartbeat, 결과 재전송과 MV3 복구 구현 |
| 운영 | 일시정지·쿨다운·한 번 재시도·lease·확장 생존 감시·속도 조절·일일 상한 구현 |
| 배포 | Python 3.12 환경 구성, Firefox 설치, 전용 Chrome 실행, launchd 두 서비스 등록·실행 완료. 데몬 SIGTERM 후 자동 복구 확인 |
| 선택 기능 | FALLBACK_SITE, 공식 Claude CLI 백엔드 구현. STT·긴 영상 분할·동기화·기존 확장 연동은 미구현 |
| 자동 검증 | Python 68개, Node 확장 테스트 9개 통과. 실제 데몬 프로세스의 API·CLI 제어·중복 실행 차단·SIGTERM 종료도 검증 |
| 실환경 검증 | 공개 영상과 사용자 멤버십 영상(Firefox 쿠키)의 자막·메타데이터 추출 성공. 작업 `005e02a0` 프롬프트 준비 완료. 확장 첫 연결·웹 요약·Telegram·재부팅/디스플레이 검증 대기 |

원본 Windows 저장소는 로컬에 없고 GitHub 접근도 되지 않아 자막 코드는 이 계획서 기준으로 재구현했다. `sites.js`는 실계정에서 확정하기 전의 후보 셀렉터다. 자동 테스트는 외부 계정에 메시지를 보내지 않는다.

프로토콜 보강: 배정 응답에 `lease_token`과 `timeout_seconds`를 추가했다. heartbeat/result는 `X-Lease-Token`도 보내며, 오래된 탭의 결과를 거부한다. 작업 중 `X-Worker-Busy: 1`로 next를 호출하면 새 배정 없이 생존 시각만 갱신한다. Telegram 없이 확인하는 실행 순서는 [README.md](README.md)를 따른다.

설정 수행 결과는 [deploy/SETUP_STATUS.md](deploy/SETUP_STATUS.md)에 기록했다. 자막 언어의 정규식이 여러 자동 번역 파생본까지 선택해 HTTP 429가 나던 문제를 실환경에서 확인해, 메타데이터에서 원본/수동 자막을 먼저 고르고 한 트랙씩 받도록 보완했다.

---

## 1. 확정된 결정

| 항목 | 결정 | 이유 |
|---|---|---|
| 요약 엔진 | **ChatGPT/Claude 웹 UI** (구독) | ChatGPT 웹은 한도를 **메시지 수**로 센다. 긴 자막을 넣어도 1건이다. CLI/API 대비 사용량 여유가 훨씬 크다. |
| 웹 조작 방식 | **Chrome 확장이 직접 조작** (Playwright/Puppeteer 사용 안 함) | 자동화 도구가 Chrome을 원격 조종하면 `navigator.webdriver`나 CDP 흔적이 남아 Cloudflare 봇 검사에 걸리기 쉽다. 확장의 content script는 지금 수동으로 쓰는 것과 사이트 입장에서 똑같이 보인다. |
| 폰 쪽 | **앱 개발 없음.** Telegram 봇이 입력과 출력을 모두 맡음 | 공유 시트 → Telegram → 봇. 인바운드 포트 개방도 필요 없다(long polling). |
| 기본 사이트 | ChatGPT. `/claude`로 Claude 지정 | 기존 확장의 기본 동작과 같다. |
| Claude 백엔드 | 웹이 기본. `claude -p`(CLI)는 **선택 옵션**으로만 남김 | claude.ai와 Claude Code는 같은 사용량 한도를 공유하므로(착수 시 재확인) Claude는 웹을 써도 한도상 이득이 적다. 대신 웹은 대화 기록이 남는다. |

**웹 방식만의 보너스:** 결과 메시지에 **대화 링크**(`chatgpt.com/c/…`)를 같이 보낸다. 폰의 ChatGPT/Claude 앱에서 그 링크를 열면 바로 이어서 질문할 수 있다.

**감수하는 리스크:** 두 서비스 약관에는 자동화 금지 조항이 있다. 다만 개인 규모(하루 수~수십 건, 1건씩 순차 처리, 정상 Chrome 사용)라면 실제 위험은 낮다고 판단한다. 0은 아니다. 그래서 §5의 속도 조절(pacing)을 기본으로 켠다.

---

## 2. 전체 구조

```
[폰] YouTube 앱 ─공유→ Telegram (내 봇 채팅)
                              │ long polling (Mac mini → Telegram, 아웃바운드만)
                              ▼
┌──────────────────── Mac mini ─────────────────────────────────────────┐
│  ytsum 데몬 (Python, asyncio 단일 프로세스)                           │
│   ├─ bot        : Telegram 수신/응답, 권한 체크, 상태 메시지 수정     │
│   ├─ scheduler  : 자막 추출 → 프롬프트 생성 → 작업 대기열(SQLite)     │
│   │               속도 조절, 일시정지/쿨다운, 작업 점유 시간 만료 처리 │
│   ├─ transcript : yt-dlp (기존 native_host.py 로직 이식)              │
│   ├─ worker_api : http://127.0.0.1:8765  (확장 전용, 토큰 인증)       │
│   └─ render     : 답변 HTML → Telegram HTML / .md                     │
│              ▲ GET /api/jobs/next          │                          │
│              │ POST /api/jobs/{id}/result  ▼                          │
│  Chrome (작업 전용 프로필, ChatGPT/Claude 로그인 상태)                │
│   └─ extension_worker (MV3)                                           │
│       ├─ background.js : 30초 알람으로 작업 확인 → 작업 탭 열기       │
│       └─ content_chatgpt.js / content_claude.js                       │
│            입력 → 전송 → 완료 대기 → 답변 추출 → background로 보고    │
└───────────────────────────────────────────────────────────────────────┘
                              │
                              ▼
         Telegram: 헤더(제목·길이·대화링크) + 본문(4096자 분할) + .md 첨부
```

---

## 3. 작업 흐름

1. **수신** — 봇이 메시지를 받는다.
   - `ALLOWED_CHAT_IDS`에 없는 사람은 무시한다.
   - 메시지에서 URL을 모두 추출한다(§7-3의 URL 패턴).
2. **접수** — 같은 `video_id`와 사이트 조합이 이미 진행 중이면 기존 작업에 합친다. 완료본 캐시가 있으면 즉시 전송한다(`/redo`로 무시 가능).
   - 봇은 상태 메시지를 하나 보내고 진행에 따라 그 메시지를 **수정**해 나간다: `⏳ 대기 2번째` → `📝 자막 추출 중` → `🤖 ChatGPT 생성 중 (3분 경과)` → 완료 시 결과 전송.
3. **자막 추출 (데몬)** — yt-dlp로 자막을 받아 VTT→SRT로 변환하고, **30초 단위 문단으로 압축**한다(§7-2). 그다음 프롬프트를 조립한다(부록 A).
   - 실패하면 사유를 사람이 읽을 수 있는 메시지로 보낸다. 멤버십 차단, 쿠키 만료, 자막 없음 등.
4. **작업 배정** — 확장이 `GET /api/jobs/next`를 호출한다. 데몬은 다음을 모두 만족할 때만 작업을 내준다:
   - 일시정지 상태가 아님
   - 해당 사이트가 쿨다운 중이 아님
   - 직전 작업 후 최소 간격이 지남
   - 일일 상한 미만
   - 작업을 내주면 **점유 시간(lease)**을 건다(기본 20분). 그 안에 결과가 안 오면 재시도 대기열로 돌린다.
5. **웹 조작 (확장)**
   - 작업 전용 창에 새 탭을 **활성 상태로** 연다.
   - content script가 다음 순서로 진행한다: 로그인/검사 화면 확인 → 프롬프트 입력 → 전송 → 생성 완료 대기 → 마지막 답변의 HTML과 텍스트, 대화 URL 추출.
   - 진행 중 30초마다 heartbeat를 보내 점유 시간을 연장하고 상태 메시지를 갱신한다.
   - 끝나면 결과를 보고하고 탭을 닫는다. 대화는 웹 기록에 남는다.
6. **결과 처리 (데몬)**
   - 답변 HTML을 Telegram HTML로 변환하고 4096자 이하로 블록 경계에서 분할해 전송한다.
   - `.md`로 변환해 `data/summaries/{video_id}.{site}.md`에 저장하고 파일로도 첨부한다.
   - 실패 상태별 처리는 §5.

---

## 4. 데몬 ↔ 확장 프로토콜

- 바인드: `127.0.0.1:8765`만 허용한다.
- 모든 요청에 `X-Worker-Token: <WORKER_TOKEN>` 헤더를 붙인다. 이 토큰은 `.env`와 확장 옵션에 같은 값으로 넣는다.
- CORS 헤더는 주지 않는다. 확장 background에서 오는 요청은 `host_permissions`로 허용되므로 CORS가 필요 없다.

| 메서드 | 경로 | 요청 | 응답 |
|---|---|---|---|
| GET | `/api/health` | – | `{ok, paused, queue_len}` |
| GET | `/api/jobs/next` | – | `200 {job_id, site, start_url, prompt, lease_seconds}` 또는 `204` |
| POST | `/api/jobs/{id}/heartbeat` | `{stage: "inserted"\|"sent"\|"generating", chars}` | `200 {lease_seconds}` / `410` (취소된 작업 → 탭 닫기) |
| POST | `/api/jobs/{id}/result` | `{status, html, text, conversation_url, detail}` | `200` |

`status` 값:
- `ok`
- `login_required` — 로그인 화면
- `challenge` — Cloudflare 등 사람 확인 화면
- `rate_limited` — 한도 문구 감지. `detail`에 원문 문구.
- `input_rejected` — 길이 초과 등으로 전송 불가
- `timeout`
- `error` — 셀렉터 누락 등. `detail`에 단계와 메시지.

`start_url` 기본값은 `https://chatgpt.com/`, `https://claude.ai/new`이다. `.env`에서 **ChatGPT/Claude 프로젝트 URL**로 바꾸면 요약 대화가 그 프로젝트 폴더에 모인다(권장).

---

## 5. 실패 처리, 속도 조절, 운영 제어

| 상황 | 데몬 동작 | Telegram 알림 |
|---|---|---|
| `login_required` / `challenge` | **전체 일시정지**. 작업은 대기열 앞으로 복귀 | "Mac mini 화면 공유로 로그인/확인 후 `/resume`" |
| `rate_limited` | 해당 사이트 **쿨다운**(기본 60분. 문구에서 리셋 시각을 읽을 수 있으면 그 시각까지). `FALLBACK_SITE`가 설정돼 있으면 그쪽으로 재배정 | 한도 문구 원문 + 재개 예정 시각 |
| `timeout` / `error` | 1회 재시도 후 실패 처리 | 단계와 오류 내용 |
| 점유 시간 만료 (탭이 죽거나 Chrome이 재시작됨) | 1회 재배정 | 재시도 시에만 알림 |
| 자막 추출 실패 | 즉시 실패 처리 | 사유 (기존 `_format_ytdlp_error` 문구 활용) |

- **속도 조절 기본값** (`.env`):
  - `MIN_GAP_SECONDS=60`: 작업 사이 최소 간격
  - `GAP_JITTER_SECONDS=60`: 간격에 더할 무작위 시간
  - `DAILY_CAP_PER_SITE=30`
  - (선택) `QUIET_HOURS=02-07`
  - 동시 처리는 항상 1건이다.
- **봇 명령**:

  | 명령 | 동작 |
  |---|---|
  | (링크만 보내기) | 기본 사이트로 요약 |
  | `/gpt <url>`, `/claude <url>` | 사이트를 지정해서 요약 |
  | `/redo <url>` | 캐시 무시하고 재요약 |
  | `/status` | 대기열, 일시정지/쿨다운 상태, 오늘 처리 건수, 마지막 오류, yt-dlp 버전, 확장 마지막 연결 시각 |
  | `/pause`, `/resume` | 대기열 일시정지/재개 |
  | `/cancel <id>` | 작업 취소 |
- **확장 생존 감시**: 확장이 3분 이상 `/api/jobs/next`를 호출하지 않으면 "Chrome 작업 프로세스 응답 없음" 알림을 보낸다. 같은 장애에는 1회만 알린다.

---

## 6. 디렉터리 구조

```
yt_downloader_server/
├── PLAN.md
├── README.md                      # Mac 설치/운영 절차 (§8을 실제 명령으로)
├── requirements.txt               # python-telegram-bot>=21, aiohttp, beautifulsoup4,
│                                  # markdownify, python-dotenv, yt-dlp  (dev: pytest, pytest-asyncio)
├── .env.example
├── .gitignore                     # .env, .venv/, data/, __pycache__/, *.pyc, .DS_Store
├── app/
│   ├── main.py                    # 하나의 asyncio 루프에서 bot + aiohttp + scheduler 기동
│   ├── config.py                  # .env 로딩/검증
│   ├── db.py                      # SQLite (표준 sqlite3). jobs 테이블, 상태 전이 함수
│   ├── youtube_url.py             # URL → video_id
│   ├── transcript.py              # 기존 코드 이식 + 문단 압축
│   ├── prompt.py                  # 부록 A 프롬프트
│   ├── scheduler.py               # 자막 추출 태스크, 배정 조건, 점유 만료, 쿨다운
│   ├── worker_api.py              # aiohttp 라우트 (§4)
│   ├── bot.py                     # Telegram 핸들러 (§5 명령)
│   ├── render.py                  # 답변 HTML → Telegram HTML(분할) / Markdown
│   ├── cli.py                     # python -m app.cli enqueue <url> --site chatgpt / status
│   │                              # (Telegram 없이 끝까지 테스트하기 위한 도구)
│   └── backends/claude_cli.py     # (선택) claude -p 백엔드
├── extension_worker/              # Mac mini 작업용 Chrome 확장 (기존 확장과 별개)
│   ├── manifest.json
│   ├── background.js
│   ├── sites.js                   # 사이트별 셀렉터/문구 패턴 한 곳에 모음
│   ├── content_chatgpt.js
│   ├── content_claude.js
│   └── options.html / options.js  # 데몬 URL, 토큰
├── deploy/
│   ├── start_chrome_worker.sh     # 작업 전용 프로필 + 스로틀링 해제 옵션으로 Chrome 실행
│   ├── com.second815.ytsum.daemon.plist
│   ├── com.second815.ytsum.chrome.plist
│   └── macos_setup.md             # §8 체크리스트
├── data/                          # (gitignore) ytsum.db, summaries/, logs/
└── tests/
    ├── fixtures/                  # 샘플 VTT/SRT, ChatGPT/Claude 답변 HTML 스냅샷
    ├── test_youtube_url.py
    ├── test_transcript.py
    ├── test_render.py
    └── test_scheduler.py          # 배정 조건, 점유 만료, 쿨다운 상태 전이
```

**jobs 테이블 (초안)**

```
id TEXT PK, chat_id INT, video_id TEXT, url TEXT, title TEXT, site TEXT,
status TEXT  -- queued → transcribing → ready → assigned → done | failed | canceled
prompt TEXT, attempts INT, lease_until TS, conversation_url TEXT,
result_path TEXT, error TEXT, status_msg_id INT, created_at TS, updated_at TS
```

---

## 7. 기존 코드(`yt_downloader`)에서 가져올 것과 고칠 점

### 7-1. 확장 (`extension/` → `extension_worker/`)

**그대로 쓸 수 있는 것 (검증된 입력/전송 로직):**
- ChatGPT (`content_chatgpt.js`)
  - 입력창 셀렉터: `#prompt-textarea` → `div[contenteditable="true"][data-placeholder]` → `div.ProseMirror` 순으로 찾는다.
  - 전송 버튼: `button[data-testid="send-button"]`, `button[aria-label="Send prompt"]`, `button[aria-label="메시지 보내기"]`.
  - 버튼을 못 찾으면 form 안의 svg 버튼으로 대체한다.
- Claude (`content_claude.js`)
  - 에디터: `[data-testid="chat-input"]` (Tiptap).
  - 입력: `document.execCommand('insertText')`. 실패하면 `ClipboardEvent('paste')`로 대체한다.
  - 전송: 에디터 상위 컨테이너의 마지막 활성 버튼. 못 찾으면 Enter 키.

**반드시 고칠 것:**
1. **ChatGPT 입력이 HTML 이스케이프 없이 `innerHTML`에 들어간다.** 현재 코드는 `inputEl.innerHTML = '<p>' + prompt.replace(...)`이다. 자막에 `<`나 `&`가 있으면 내용이 깨지거나 태그로 해석된다. → Claude처럼 `execCommand('insertText')`를 먼저 쓰고, 실패할 때만 **이스케이프한 뒤** `<p>`로 감싼다.
2. **프롬프트를 전역 저장 키(`yt_summarize_prompt`) 하나로 넘긴다.** 아무 ChatGPT 탭이나 먼저 열린 쪽이 가져가므로 경쟁 조건이 생긴다. → 작업 확장에서는 content script가 로드될 때 `chrome.runtime.sendMessage({action:'worker:claim'})`을 보낸다. background는 `sender.tab.id`가 현재 작업 탭일 때만 작업을 돌려준다. 그 외 탭(사람이 직접 연 탭)에서는 아무것도 하지 않는다.
3. **기존 확장은 입력과 전송까지만 한다.** 완료 감지와 답변 추출은 새로 만들어야 한다(아래 셀렉터 후보 참고).

**새로 필요한 셀렉터 — 후보일 뿐이니 Phase 0에서 DevTools로 확인하고 `sites.js`에 확정한다:**

| 용도 | ChatGPT 후보 | Claude 후보 |
|---|---|---|
| 생성 중 표시 | `button[data-testid="stop-button"]` | `[data-is-streaming="true"]`, `button[aria-label*="Stop"]` |
| 마지막 답변 | `[data-message-author-role="assistant"]`의 마지막 요소 → `.markdown` | `.font-claude-response`의 마지막 요소 (또는 `data-is-streaming="false"` 컨테이너) |
| 대화 URL | 전송 후 `location.href`가 `/c/<id>`로 바뀜 | `/chat/<uuid>` |
| 로그인 필요 | `button[data-testid="login-button"]`, URL `/auth` | URL `/login` |
| 사람 확인 화면 | `document.title`에 "Just a moment", `iframe[src*="challenges.cloudflare.com"]` | 동일 |
| 한도 도달 | 페이지 문구 정규식, 예: `/(hit|reached).*limit|limit resets|사용 한도/i` | `/(usage|message) limit|will reset|사용량 한도/i` |

**완료 판정은 셀렉터 하나에 의존하지 않는다:**
- 다음 세 조건을 모두 만족하면 완료로 본다: "생성 중" 표시가 **한 번 나타났다가 사라짐**, 마지막 답변 텍스트 길이가 **5초간 변화 없음**, 전송 후 최소 10초 경과.
- 상한은 `JOB_TIMEOUT` 15분이다.
- Thinking 모델은 생성 시작 전에 시간이 걸리므로, "생성 중" 표시 대기 상한을 3분으로 둔다.

**답변 추출:**
- 클립보드는 쓰지 않는다(권한과 포커스 문제).
- 마지막 답변 요소의 `innerHTML`과 `innerText`를 그대로 보낸다.
- Markdown/Telegram 변환은 Python(`render.py`)에서 한다. 테스트하기 쉽고 확장을 얇게 유지할 수 있다.

**MV3 주의사항:**
- service worker는 수시로 종료된다. 따라서:
  - 현재 작업 정보(`{jobId, tabId, startedAt}`)는 `chrome.storage.session`에 둔다.
  - 폴링은 `chrome.alarms`로 한다(최소 주기 30초).
- 생성을 기다리는 일은 content script가 맡는다. content script는 탭이 살아 있는 동안 유지된다. 결과는 `runtime.sendMessage`로 보내며, 이 메시지가 service worker를 다시 깨운다.
- content script는 데몬에 직접 `fetch`하지 않는다. 사이트의 CSP에 막힐 수 있으므로 항상 background를 거친다.
- `chrome.tabs.onRemoved`로 작업 탭이 닫히는 것을 감지해 `error`로 보고한다.
- 매니페스트:
  - `permissions: ["tabs","storage","alarms"]`
  - `host_permissions: ["http://127.0.0.1/*","https://chatgpt.com/*","https://claude.ai/*"]`
  - content script는 두 사이트에 정적으로 등록한다.
- 원격 코드 로딩은 금지돼 있으므로 라이브러리가 필요하면 확장 안에 넣는다. 현재 계획상으로는 필요 없다.

### 7-2. 자막 (`native_host.py` → `app/transcript.py`)

**복사해서 이식할 것:**
- `YTDLP_MEMBERSHIP_CMD`, `_SUBS_CLIENT_ARGS`, `OUT_TMPL_NAME`
- `_run_ytdlp`, `_child_env`
- `get_transcript`의 2단계 재시도: 기본 커맨드 → 멤버십이 감지되면 Firefox 쿠키로 재시도
- `convert_vtt_to_srt` (자동자막 롤링 중복 제거 포함), `_choose_preferred_srt` (ko 우선)
- 오류 판별 함수: `_is_membership_block`, `_is_cookie_rotated`, `_is_subs_pot_skipped`, `_is_transient_video_error`, `_format_ytdlp_error`

**버릴 것:**
- Native Messaging 입출력(`read_message`, `send_message`)
- `pick_folder`(tkinter), `open_in_explorer`(`os.startfile`)
- **900KB 절단 로직**: Native Messaging 1MB 제한 때문에 있던 것이라 서버에는 필요 없다.

**바꿀 것:**
- `subprocess.run`을 이벤트 루프 밖에서 실행한다: `asyncio.to_thread` 또는 `asyncio.create_subprocess_exec`.
- 타임아웃을 늘린다. 기존 1차 50초 / 2차 90초는 확장 응답 대기 때문에 짧게 잡은 값이다. 서버에서는 120초 / 180초 정도가 적당하다.
- 제목과 길이는 같은 실행에서 `--print`로 함께 얻는다(상태 메시지용).

**새로 만들 것 — 문단 압축:**
- 기존 `_transcript_with_timestamps_from_srt`는 큐(cue)마다 `[00:00:01 --> 00:00:04] 텍스트` 형식으로 출력한다.
- 이를 **30초 단위로 합치고 시작 시각만** 남긴다. 1시간 미만이면 `[12:30]`, 이상이면 `[1:02:30]`.
- 예상 효과: 길이 30~50% 감소(추정, 실측할 것). 웹 입력 길이 제한 회피와 응답 속도에 도움이 된다.

### 7-3. URL 파싱 (`is_valid_youtube_url` 대체)

기존 정규식은 `www.`과 `watch`/`youtu.be`만 허용한다. **폰에서 공유되는 링크 상당수를 놓친다.** 다음 형식을 모두 지원하고, `si=`, `t=`, `feature=` 같은 파라미터는 무시한다.

```
https://youtu.be/ID?si=...           https://www.youtube.com/watch?v=ID&t=30
https://m.youtube.com/watch?v=ID     https://youtube.com/live/ID?si=...
https://www.youtube.com/shorts/ID    https://music.youtube.com/watch?v=ID
```

video_id 형식은 `[A-Za-z0-9_-]{11}`이다.

### 7-4. 데몬의 Claude CLI 백엔드 (선택)

`CLAUDE_BACKEND=cli`일 때만 쓴다.
- 공식 `claude` 바이너리를 subprocess로 호출한다: stdin으로 프롬프트, `-p`, `--output-format json`, `--max-turns 1`, 도구 비활성화.
- 구독 OAuth 토큰을 SDK나 직접 HTTP 호출에 쓰는 것은 금지돼 있다(착수 시 재확인).

---

## 8. Mac mini 환경 준비 체크리스트

**설치**
- [x] Homebrew → `brew install python@3.12 node git`. node는 yt-dlp `--js-runtimes node`용이다.
- [x] Google Chrome, Firefox 설치. Firefox는 yt-dlp 멤버십 쿠키용이다. macOS의 Chrome 쿠키는 Keychain 승인 프롬프트가 떠서 무인 운영에 맞지 않는다.
- [ ] 두 저장소 clone (서버 저장소와 Python 3.12 venv/requirements는 준비 완료. 원본 Windows 저장소 접근 불가)
- [x] `.env` 작성: `TELEGRAM_BOT_TOKEN`, `ALLOWED_CHAT_IDS`, `WORKER_TOKEN`, `DEFAULT_SITE`, `CHATGPT_START_URL`, `CLAUDE_START_URL`, 속도 조절 값들

**작업용 Chrome**
- [x] `deploy/start_chrome_worker.sh`: 아래 옵션으로 Chrome을 실행한다. 평소 쓰는 Chrome과 분리된 별도 인스턴스가 된다.
  ```
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
    --user-data-dir="$HOME/Library/Application Support/ytsum-chrome" \
    --disable-background-timer-throttling \
    --disable-renderer-backgrounding \
    --disable-backgrounding-occluded-windows
  ```
- [x] 이 프로필에서 chatgpt.com, claude.ai에 **직접 로그인**한다 (사용자 완료 확인).
- [ ] `chrome://extensions` → 개발자 모드 → **압축해제된 확장 프로그램 로드**로 `extension_worker/`를 올린다.
  - Chrome 137부터 정식 Chrome은 `--load-extension` 실행 옵션을 무시하므로 UI로 한 번 로드해야 한다. 로드한 확장은 프로필에 유지된다.
- [ ] 확장 옵션에서 데몬 URL과 `WORKER_TOKEN`을 입력한다.
- [x] App Nap 끄기: `defaults write com.google.Chrome NSAppSleepDisabled -bool YES`

**macOS (무인 GUI 세션 유지)**
- [ ] 시스템 설정 → 사용자 및 그룹 → **자동 로그인**
- [ ] 화면 잠금/화면보호기 암호 끄기. 잠기면 창이 가려진 상태로 처리되어 스로틀링이 걸릴 수 있다.
- [ ] `sudo pmset -a sleep 0 disksleep 0 autorestart 1` (정전 후 자동 부팅 포함). 디스플레이 꺼짐 허용 여부는 Phase 0의 S3 결과로 결정한다.
- [ ] **HDMI 더미 플러그** (권장, 몇천 원): 모니터가 없을 때 생기는 저해상도와 렌더링 이슈를 예방한다.
- [ ] Tailscale + 화면 공유 켜기. 로그인 만료나 사람 확인 화면이 뜨면 폰이나 PC에서 직접 들어가 해결한다.

**서비스화 (launchd LaunchAgent, `KeepAlive=true`)**
- [x] `com.second815.ytsum.daemon.plist`: `.venv/bin/python -m app.main`, 로그는 `data/logs/` (Telegram 모드 전환 완료)
- [x] `com.second815.ytsum.chrome.plist`: `start_chrome_worker.sh`. Chrome이 업데이트나 크래시로 종료되면 재실행된다.
- [x] yt-dlp 매일 업데이트: 데몬 기동 시 + 하루 1회 `pip install -U 'yt-dlp[default]'`

---

## 9. 단계별 계획

### Phase 0 — Mac에서 리스크 확인 (반나절, 코드 작성 전)

| # | 확인 내용 | 통과 기준 | 실패 시 |
|---|---|---|---|
| S1 | Mac mini 회선으로 yt-dlp 자막 받기: 일반, 멤버십(Firefox 쿠키), 라이브 다시보기 각 1개 | 3개 모두 SRT 생성 | PO Token 플러그인 검토, 쿠키 재로그인 |
| S2 | 작업용 Chrome의 DevTools 콘솔에서 **가장 긴 샘플**(1시간 라이브 ko.srt를 압축한 프롬프트)을 기존 입력 로직으로 ChatGPT와 Claude에 넣고 전송 | 길이 오류 없이 전송되고 응답이 생성됨. §7-1 셀렉터 후보 확정 | 너무 길면 분할 전송(1/2, 2/2 후 "요약 시작")이나 파일 첨부 방식 설계 |
| S3 | 생성 중에 다른 앱으로 창 가리기, 디스플레이 끄기, (화면 잠금) 상태에서 응답이 끝까지 오는지 | 모든 상태에서 완료 감지 | 잠금/디스플레이 끄기 금지, 더미 플러그 |
| S4 | BotFather로 봇 생성, echo 봇으로 폰 공유 → 수신 확인, 내 `chat_id` 확보 | 폰 공유 시 URL 수신 | – |

### Phase 1 — 파이프라인 MVP, Telegram 없이 (1~2일)
- [x] `youtube_url.py`, `transcript.py`(재구현 + 압축), `prompt.py` + 테스트 (`tests/fixtures`의 샘플 VTT)
- [x] `db.py`, `scheduler.py`, `worker_api.py`
- [x] `extension_worker`: 알람 폴링 → 작업 확인(claim) → ChatGPT 입력/전송/완료 감지/추출 → 결과 보고 (자동 검증, 실계정 검증 대기)
- [x] `render.py`: HTML → Markdown 저장
- [ ] `python -m app.cli enqueue <url> --site chatgpt` → `data/summaries/`에 md가 생기면 완료

### Phase 2 — Telegram 연결 (1일)
- [x] `bot.py`: 허용 chat_id 확인, URL 수신, 상태 메시지 수정, `/gpt` `/claude` `/status`
- [x] `render.py`: Telegram HTML 변환
  - 허용 태그만 사용: `b i u s a code pre blockquote`
  - 제목은 `<b>`, 목록은 `• `로 바꾸고, 표는 `<pre>`로 넣는다.
  - 4096자 이하로 블록 경계에서 분할하고, 분할 지점에서 태그 짝이 맞는지 보장한다.
  - `.md` 파일 첨부와 대화 링크를 붙인다.
- [ ] 폰에서 처음부터 끝까지 동작하면 MVP 완료

### Phase 3 — Claude 웹 + 무인 운영 (1~2일)
- [x] `content_claude.js` 완료 감지와 추출 (실계정 셀렉터 검증 대기)
- [x] §5 실패 처리: 일시정지/쿨다운/재시도/점유 만료/확장 생존 감시, `/pause` `/resume` `/redo` `/cancel` (한도 재개 시간은 상대 시간 우선, 불명확하면 기본 쿨다운)
- [x] 속도 조절과 일일 상한
- [x] launchd 템플릿 두 개와 경로 치환 설치 도구, Mac 운영 문서
- [x] launchd 두 개 등록 및 데몬 SIGTERM 후 자동 복구 확인
- [ ] 재부팅 후 자동 복구 확인. 정전을 가정해 전원을 뽑았다 꽂아본다.

### Phase 4 — 선택 기능
- [x] `FALLBACK_SITE` (ChatGPT 한도 → Claude 웹), `CLAUDE_BACKEND=cli` (CLI 실제 로그인/호출 검증 대기)
- [ ] 자막 없는 영상: 오디오 다운로드 → `mlx-whisper` 로컬 STT (ffmpeg 필요)
- [ ] 아주 긴 영상(3시간 이상 라이브) 분할 요약
- [ ] 요약본 NAS/Obsidian 동기화
- [ ] 데스크톱 확장(`yt_downloader`)에 "서버로 보내기" 버튼 추가 → 같은 대기열 사용, 결과는 Telegram으로

---

## 10. 리스크 정리

| 리스크 | 가능성 | 대응 |
|---|---|---|
| 웹 UI 변경으로 셀렉터 깨짐 | 높음 (몇 달에 한 번) | 셀렉터를 `sites.js` 한 곳에 모으고, 셀렉터마다 후보를 여러 개 둔다. 실패 시 단계 정보와 함께 알림. 테스트용 HTML 스냅샷 보관 |
| 로그인 만료, 사람 확인 화면 | 중간 | 자동 일시정지 + 알림 → 화면 공유로 해결 → `/resume` |
| 웹 사용 한도 도달 | 사용량에 따라 다름 | 쿨다운, 대체 사이트, 문단 압축으로 입력 축소 |
| 백그라운드 스로틀링으로 멈춤 | 중간 (Phase 0의 S3로 확인) | 실행 옵션, App Nap 끄기, 잠금 금지, 더미 플러그, 작업 탭은 항상 활성 상태 |
| 약관 위반 판정, 계정 제재 | 낮음 (0은 아님) | 동시 1건, 간격과 무작위 지연, 일일 상한, 정상 Chrome 사용 |
| YouTube 자막 차단 | 중간 | yt-dlp 매일 업데이트, Firefox 쿠키, 클라이언트 조합, (Phase 4) Whisper |
| 로컬 API 오용 | 낮음 | 127.0.0.1 바인드 + 토큰, 봇은 chat_id 허용 목록 |

---

## 11. 미정 사항 (MVP를 막지 않음)

1. 폰 OS. Phase 4 공유 단축어에만 영향이 있다.
2. 보유 구독 플랜. 한도와 대체 순서 결정에 쓴다.
3. Mac mini 칩/메모리. Whisper를 도입할지 결정에 쓴다.
4. Mac mini에서도 멤버십 영상이 필요한지. 필요하면 Firefox 로그인 유지가 운영 항목이 된다.

---

## 부록 A. 요약 프롬프트 (기존 `content_youtube.js`와 동일)

```
[요청]
아래 유튜브 스크립트를 타임스탬프를 유지한 상태로 상세 요약해라.
- 단순 요약이 아니라 영상 내용을 공부 자료처럼 정리해라.:
- 말한 순서를 유지하되, 반복되는 말은 통합해라.:
- 핵심 주장, 배경 설명, 원인, 결과, 전망, 수치, 사례를 빠뜨리지 마라.
- 화자의 의견과 객관적 사실을 구분해서 정리해라.
- 애매한 부분은 추측하지 말고 “스크립트상 불명확함”이라고 표시해라.
출력 형식:
1. 한 줄 요약
2. 타임스탬프별 상세 요약
3. 핵심 주장 정리
4. 근거/사례 정리
5. 최종 결론
6. 영상에서 주의해서 봐야 할 부분

[영상 정보]
제목: {title}
채널: {channel}
길이: {duration}
URL: {url}

[자막 원문]
{transcript}
```

`[영상 정보]` 블록은 새로 추가한 것이다. 기존 프롬프트의 `다운로드 파일:` 목록은 서버에서는 의미가 없으므로 뺐다.

## 부록 B. `.env.example`

```
TELEGRAM_BOT_TOKEN=
ALLOWED_CHAT_IDS=123456789
WORKER_TOKEN=change-me-long-random
WORKER_PORT=8765
DEFAULT_SITE=chatgpt            # chatgpt | claude
FALLBACK_SITE=                  # 비우면 대체 사이트 없음
CLAUDE_BACKEND=web              # web | cli
CHATGPT_START_URL=https://chatgpt.com/
CLAUDE_START_URL=https://claude.ai/new
MIN_GAP_SECONDS=60
GAP_JITTER_SECONDS=60
DAILY_CAP_PER_SITE=30
JOB_TIMEOUT_SECONDS=900
LEASE_SECONDS=1200
QUIET_HOURS=
DATA_DIR=./data
```
