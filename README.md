# yt_downloader_server

Telegram으로 YouTube 링크를 보내면 Mac이 자막을 추출해 Chrome의 ChatGPT/Claude에 요약 요청을 전달한다. 사이트의 요청 접수를 확인하면 Telegram에 **“ChatGPT에 요약 요청을 전달했습니다. 요약은 ChatGPT에서 진행됩니다.”**라고 알리고 다음 작업을 받는다. 요약 완료를 기다리거나 답변을 수집·저장·첨부하지 않는다. 대화 URL이 확인되면 알림에 함께 넣는다.

전달 후에는 탭을 닫아도 작업이 실패하지 않는다. 탭을 열어둔 경우 다음 요청이 배정되면 이전 작업 탭을 닫고 새 요청을 처리한다. 일반 Chrome 탭은 건드리지 않는다. 현재 설계는 [PLAN.md](PLAN.md)의 v3 변경 사항을 따른다.

## 설치

Python 3.11 이상(권장 3.12), Node, Chrome이 필요하다. 멤버십/로그인 영상은 Firefox의 YouTube 쿠키로 재시도한다.

`requirements.txt`는 YouTube JavaScript 처리를 위한 `yt-dlp-ejs`도 설치하도록 `yt-dlp[default]`를 사용한다. [yt-dlp 공식 의존성 안내](https://github.com/yt-dlp/yt-dlp#dependencies)에 따라 Node 런타임과 함께 사용한다.

요청이 대기에서 넘어가지 않으면 봇에 `/doctor`를 보내고 [장애 대응 매뉴얼](deploy/RUNBOOK.md)을 따른다.

현재 Mac에서 수행한 설치·실행·검증 결과는 [설정 현황](deploy/SETUP_STATUS.md)에 기록한다.

```sh
brew install python@3.12 node git
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
openssl rand -hex 24
```

생성한 값을 `.env`의 `WORKER_TOKEN`에 넣는다. Telegram을 사용하려면 BotFather에서 만든 `TELEGRAM_BOT_TOKEN`과 본인 채팅의 `ALLOWED_CHAT_IDS`도 채운다. 여러 채팅 ID는 쉼표로 구분한다. 허용 목록 밖의 채팅은 무시한다. `.env`와 `data/`는 Git에 포함하지 않는다.

`ALLOWED_CHAT_IDS`는 봇 사용을 허용할 **숫자 채팅 ID 목록**이다. 개인용이면 본인과 봇의 개인 채팅 ID 하나를 넣는다(예: `ALLOWED_CHAT_IDS=123456789`). 봇의 `@사용자이름`은 별도의 값이다. 봇에 `/start`를 보내면 Telegram 수신 업데이트의 `message.chat.id`에서 본인 채팅 ID를 확인할 수 있다.

`CHATGPT_START_URL`과 `CLAUDE_START_URL`에 각 사이트의 프로젝트 URL을 넣을 수 있다. `YTDLP_COOKIES_BROWSER=`로 비우면 쿠키 재시도를 끈다. `YTDLP_AUTO_UPDATE=1`은 기동 시와 하루 한 번 현재 venv의 yt-dlp를 업데이트한다. 업데이트를 수동 관리하려면 `0`으로 바꾼다.

자막은 영상 메타데이터에서 후보를 골라 하나씩 받는다. 한국어·영어의 수동 자막과 원본 자동자막을 자동 번역 파생본보다 우선하며, 실패하면 최대 세 후보까지 시도한다. 따라서 기본 `ko.*,en.*,.*-orig` 설정으로도 수십 개 번역 트랙을 한꺼번에 요청하지 않는다.

자막이 아직 없는 영상(업로드 직후, 라이브 중이거나 끝난 직후)은 실패로 끝내지 않고 대기열에 남겨 `SUBTITLE_WAIT_SECONDS`(기본 60초)마다 자막이 생겼는지 다시 확인한다. 처음 한 번만 Telegram으로 알리고, 자막이 생기면 자동으로 요약 요청을 전달한다. `SUBTITLE_WAIT_HOURS`(기본 24시간)가 지나도 자막이 없으면 실패 처리하며, 0이면 `/cancel <id>` 전까지 계속 확인한다. 기다리는 동안 다른 영상은 먼저 처리된다.

## Chrome 확장

```sh
zsh deploy/start_chrome_worker.sh
```

1. 전용 Chrome에서 ChatGPT와 Claude에 직접 로그인한다.
2. `chrome://extensions`에서 개발자 모드를 켜고 **압축해제된 확장 프로그램 로드**로 `extension_worker/`를 선택한다.
3. 확장 옵션에서 `http://127.0.0.1:8765`와 `.env`의 `WORKER_TOKEN`을 저장하고 연결을 확인한다.

토큰을 직접 복사하는 대신 프로젝트 루트에서 `.venv/bin/python deploy/configure_extension.py`를 실행하면 확장을 로드할 때 연결 설정이 자동 적용된다. 생성되는 `extension_worker/config.local.json`은 Git에서 제외된다. 이미 옵션에서 저장한 값이 있으면 그 값이 우선하므로 토큰을 변경한 경우에는 옵션도 갱신한다.

확장은 30초마다 데몬에 작업을 요청한다. 입력·전송은 한 번에 한 건씩 처리하되, 전달 이후 AI의 생성 완료는 기다리지 않는다. service worker가 종료돼도 현재 전달 작업·미전송 확인 보고·직전 작업 탭 ID는 `chrome.storage.session`에서 복구한다. Chrome 전체가 재시작되면 미완료 전달 작업만 lease 만료 후 한 번 재배정한다. 로그인/사람 확인 실패 탭은 수동 조치할 수 있게 남긴다.

기존 설치는 확장 옵션의 **프로그램 변경 적용**을 누르거나 `chrome://extensions`에서 새로고침한다. 새 버전은 0.2.0이며 구버전 확장에는 새 작업을 배정하지 않는다. 자체 업데이트 페이지는 Chrome의 [`runtime.reload()`](https://developer.chrome.com/docs/extensions/reference/api/runtime#method-reload)를 사용한다.

## Telegram 없이 실행

터미널 하나에서 데몬을 실행한다.

```sh
.venv/bin/python -m app.main --no-telegram
```

다른 터미널에서 실제 영상 URL을 넣는다.

```sh
.venv/bin/python -m app.cli enqueue 'https://youtu.be/VIDEO_ID_11' --site chatgpt
.venv/bin/python -m app.cli status
```

`VIDEO_ID_11`은 실제 11자리 영상 ID로 바꾼다. 사이트에 전달되면 작업 상태가 `handed_off`가 되고 `conversation_url`에 대화 링크가 기록된다(확인 가능한 경우). `.md`는 생성하지 않는다. 제어는 `pause`, `resume`, `cancel <id>`다. CLI는 데몬과 같은 DB를 사용하며 데몬이 꺼져 있어도 접수할 수 있다. `--env-file /path/to/.env`는 서브명령 앞에 둔다.

## Telegram 실행

```sh
.venv/bin/python -m app.main
```

| 입력 | 동작 |
|---|---|
| YouTube 링크 (여러 개 가능) | 기본 사이트에 요약 요청 전달 |
| `/gpt <url>`, `/claude <url>` | 사이트 지정 |
| `/redo <url>` | 기본 사이트에 새 요약 요청 (전달 완료 후 재요청) |
| `/status` | 대기열, 처리 건수, 쿨다운, 마지막 오류, yt-dlp 버전, 확장 연결 시각 |
| `/pause`, `/resume` | 새 요청 전달 일시정지·재개 |
| `/cancel <id>` | 아직 전달되지 않은 작업 취소 (이미 전달된 웹 생성은 제어하지 않음) |

같은 영상·사이트의 전달 진행 중 요청은 합친다. 전달 완료 후 같은 링크를 보내면 새로운 세션을 시작한다. 기존 상태 메시지를 전달 완료 알림으로 수정하며, 요약 본문이나 첨부 파일을 보내지 않는다. Telegram 전송 성공 직후 DB 기록 전에 프로세스가 종료되면 알림 하나가 중복될 수 있다.

기본 추가 간격은 0초다(`MIN_GAP_SECONDS=0`, `GAP_JITTER_SECONDS=0`). 다음 요청은 이전 AI 생성 완료를 기다리지 않고 다음 폴링에서 배정된다(최대 약 30초). 사이트별 하루 30회 상한과 선택적 `QUIET_HOURS`는 유지한다. 날짜는 데몬의 로컬 시간대(LaunchAgent는 Asia/Seoul)를 따른다. 로그인/사람 확인은 전체 일시정지, 한도는 사이트별 쿨다운, 전달 전 오류/타임아웃/lease 만료는 한 번 재시도한다. 전달이 확인된 뒤의 탭 닫힘이나 늦은 오류는 재시도하지 않는다.

`FALLBACK_SITE`를 설정하면 한도 발생 시 다른 웹 사이트로 전달한다. 이 방식은 웹 세션 전달이므로 `CLAUDE_BACKEND=web`만 지원한다. 이전 CLI 백엔드와 `render.py`는 실행 경로에서 사용하지 않는 기존 코드다.

## API와 운영

API는 `127.0.0.1`에만 바인드하며 모든 요청에 `X-Worker-Token`이 필요하다. CORS를 열지 않는다.

| 경로 | 동작 |
|---|---|
| `GET /api/health` | 상태 |
| `GET /api/jobs/next` | 작업 배정 또는 204 |
| `POST /api/jobs/{id}/heartbeat` | 전달 중 lease 갱신 |
| `POST /api/jobs/{id}/result` | `status: handed_off` 전달 확인 또는 전달 실패 보고 |

확장은 `X-Worker-Protocol: handoff-v1`을 보낸다. 배정 응답에는 `mode: handoff`, `lease_token`, `timeout_seconds`가 포함된다. heartbeat/result에는 해당 배정의 `X-Lease-Token`도 보낸다. 취소되거나 만료된 배정은 410으로 거부한다. 전달 확인은 멱등 처리하며, 늦은 오류가 전달 완료를 취소하지 않는다. `X-Worker-Busy: 1`은 새 배정 없이 생존 시각만 갱신한다. 동시 데몬 실행은 DATA_DIR 파일 잠금으로 차단한다.

로그는 `data/logs/daemon.log`에서 회전 저장한다. 무인 운영과 launchd 등록은 [deploy/macos_setup.md](deploy/macos_setup.md)를 따른다.

## 검증

```sh
.venv/bin/python -m pytest -q
node --test tests/extension_worker.test.cjs
```

자동 검증은 외부 계정에 메시지를 보내지 않는다. 전달 직후 대기열 해제, 응답 본문·파일 미수집, 다음 작업 시 이전 탭 닫기, 전달 후 수동 닫기, MV3 복구와 전달 전 실패를 검증한다. 실제 웹 셀렉터는 `extension_worker/sites.js`에 모았다. 원본 Windows 저장소는 현재 환경에서 접근되지 않아 자막 추출 코드는 계획서 기준으로 재구현했다.

Whisper STT, 3시간 이상 영상 분할 요약, NAS/Obsidian 동기화와 기존 데스크톱 확장의 서버 전송 버튼은 아직 구현하지 않았다.

참고한 공식 문서: [Chrome 확장 네트워크 요청](https://developer.chrome.com/docs/extensions/develop/concepts/network-requests), [alarms](https://developer.chrome.com/docs/extensions/reference/api/alarms), [yt-dlp 옵션](https://github.com/yt-dlp/yt-dlp#usage-and-options), [python-telegram-bot Application](https://docs.python-telegram-bot.org/en/stable/telegram.ext.application.html), [Claude CLI](https://code.claude.com/docs/en/cli-reference).
