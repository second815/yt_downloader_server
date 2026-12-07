# 현재 Mac 설정 현황

2026-11-10 설치 및 2026-11-11 요약 요청 전달 방식 변경 기록이다.

## 수행 완료

- Apple Silicon macOS에서 Python 3.12.16 설치 및 `.venv` 재구성, requirements 설치 완료
- 기존 Python 3.11 환경은 `data/setup/venv-python311-backup/`에 보관
- Node 26.4.0, Git, Google Chrome 설치 확인, Firefox 설치 완료
- `.env` 항목 보완, 무작위 WORKER_TOKEN 생성, 파일 권한 600 적용
- `extension_worker/config.local.json`에 연결 설정 생성, 파일 권한 600 및 Git 제외 확인
- 작업용 Chrome 프로필 생성 및 실행, 확장 관리 화면·ChatGPT·Claude 페이지 열기
- Chrome App Nap 비활성화 적용
- `com.second815.ytsum.daemon`과 `com.second815.ytsum.chrome` LaunchAgent 설치 및 등록, 두 서비스 running 확인
- 데몬을 Telegram 모드로 전환 완료. 봇 `@yj_yt_sum_bot` 인증, 허용 개인 채팅 접근, Application 시작 및 Telegram 수신 기동 확인
- `http://127.0.0.1:8765/api/health`: 올바른 토큰은 200, 토큰 없으면 401 확인
- 실제 데몬의 CLI pause/resume와 SIGTERM 종료 후 launchd 자동 복구 확인
- 요약 요청 전달 방식으로 전환: 서버 `handoff-v1`, 확장 0.2.0, 대기 간격 0초
- Python 테스트 74개, 확장 테스트 19개 통과 및 pip 의존성 검사 정상

## 실제 자막 검증

| 영상 | 결과 |
|---|---|
| 공개 샘플 `UF8uR6Z6KLc` | Stanford, 15분 4초, 수동 영어 자막, 압축 후 12,409자 |
| 사용자 지정 `wXmY49WQeAc` | 멤버십 영상, Firefox 로그인 후 성공. 5시간 50분 12초, 한국어 원본 자동자막, 압축 후 89,026자 |

압축 자막과 검증 로그는 `data/transcripts/` 및 `data/setup/`에 저장했다. 메타데이터를 먼저 확보하고 자막 트랙을 선택하도록 보완해, 번역 트랙의 HTTP 429 때문에 유효한 원본 자막까지 실패하던 문제를 수정했다.

## 진행·대기

- 사용자에게서 ChatGPT·Claude 로그인 완료를 확인받음
- 작업용 Chrome 확장 로드 및 폴링 연결 확인. 자체 업데이트 페이지를 열어 새 `handoff-v1` 프로토콜 연결 확인
- 실제 한국어 ChatGPT 전송 버튼이 `보내기`, 생성 중 버튼이 `중지`인 것을 자체 확장 진단으로 확인해 셀렉터 보완. 기존 초안을 실제 전송으로 오인하던 문제를 수정
- 처음 이관 시 전송 클릭만으로 성공 처리됐던 작업은 바로잡고, 사이트 접수 확인을 거쳐 처리
- 멤버십 영상 `005e02a0`은 실제 대화 URL 및 생성 상태 확인. 이어서 `1e1dcef9`, `c93ca189`도 새 확장에서 자동 전달 완료 확인
- `.env`의 `ALLOWED_CHAT_IDS`와 Telegram 모드 설정 완료. 앞으로 Telegram에는 전달 알림·선택적 대화 링크만 보내며 요약 본문·파일은 보내지 않음
- 이전 AI 생성 완료를 기다리지 않고 다음 요청을 처리하며, Telegram에는 짧은 전달 알림만 표시
- 재부팅·디스플레이 꺼짐·잠금 상태와 정전 후 GUI 복구는 미검증

Telegram 모드 재등록 명령은 다음과 같다 (현재 전환 완료).

```sh
.venv/bin/python deploy/install_launch_agents.py
launchctl bootout "gui/$(id -u)/com.second815.ytsum.daemon"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.second815.ytsum.daemon.plist"
```

`bootout` 직후 `bootstrap`이 일시적으로 오류 5를 반환하면 잠시 후 `bootstrap`을 다시 실행한다. 이번 전환에서도 재시도 후 정상 등록과 API 응답을 확인했다.

현재 서비스 로그는 `data/logs/`에 있다. 토큰 값은 이 문서나 명령 출력에 기록하지 않는다.
