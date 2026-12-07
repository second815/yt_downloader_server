# Mac mini 운영 준비

README의 수동 실행과 실제 영상 요약을 확인한 뒤 적용한다. 이 파일의 시스템 설정/서비스 등록 명령은 설치 스크립트가 자동 실행하지 않는다.

## 계정과 GUI

- [ ] 작업 전용 Chrome 프로필에 확장을 로드하고 ChatGPT/Claude 로그인
- [ ] Firefox에 YouTube 로그인, 필요한 채널 멤버십 확인
- [ ] 일반 영상 / 멤버십 / 라이브 다시보기 자막 추출 각 1회 확인 (PLAN S1)
- [ ] 긴 영상 프롬프트를 두 서비스에 넣고 입력·전송·사이트 접수 확인 (S2)
- [ ] 전달 중 창 가리기 / 디스플레이 끄기 / 화면 잠금 상태에서 요청 전달 확인 (S3)
- [ ] Telegram으로 폰의 YouTube 공유 링크를 보내 전달 알림과 선택적 대화 링크 확인 (S4)
- [ ] Tailscale과 macOS 화면 공유를 설정해 로그인/사람 확인 화면에 원격 접근
- [ ] 필요 시 HDMI 더미 플러그 연결

App Nap 설정:

```sh
defaults write com.google.Chrome NSAppSleepDisabled -bool YES
```

자동 로그인과 잠금 해제 여부는 Mac의 사용 환경에 맞춰 직접 설정한다. S3에서 실패하는 디스플레이/잠금 상태는 피한다. 상시 전원 운영 시 다음 설정을 검토한다.

```sh
sudo pmset -a sleep 0 disksleep 0 autorestart 1
```

## LaunchAgent 등록

`.env`에 운영 토큰을 넣은 뒤 프로젝트 루트에서 실행한다. 기본 DATA_DIR(`./data`) 기준이다. 사용자 지정 DATA_DIR을 쓰더라도 launchd 출력 로그는 프로젝트의 `data/logs/`에 남는다.

```sh
.venv/bin/python deploy/install_launch_agents.py
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.second815.ytsum.daemon.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.second815.ytsum.chrome.plist"
launchctl print "gui/$(id -u)/com.second815.ytsum.daemon"
launchctl print "gui/$(id -u)/com.second815.ytsum.chrome"
```

Telegram 토큰이 아직 없으면 설치 명령에 `--no-telegram`을 붙여 CLI/확장 모드로 먼저 등록할 수 있다. 나중에 `.env`에 Telegram 설정을 채우고 기본 설치 명령을 다시 실행한 뒤 데몬을 `bootout`/`bootstrap`하면 Telegram 모드로 전환된다.

작업용 Chrome을 수동 실행한 상태라면 먼저 종료하고 Chrome LaunchAgent를 등록한다. 두 서비스는 사용자의 GUI 로그인 세션에서 동작한다.

코드/설정 변경 후 데몬 재시작:

```sh
launchctl kickstart -k "gui/$(id -u)/com.second815.ytsum.daemon"
```

등록 해제:

```sh
launchctl bootout "gui/$(id -u)/com.second815.ytsum.daemon"
launchctl bootout "gui/$(id -u)/com.second815.ytsum.chrome"
```

- [ ] 재부팅 및 GUI 로그인 후 두 서비스 자동 기동 확인
- [ ] 전달 도중 Chrome 종료 → 재시작 → lease 만료 후 1회 재배정 확인
- [ ] 전달 완료 후 작업 탭 닫기 → 오류·재시도 없음 확인
- [ ] 다음 요청 배정 시 이전 작업 탭만 닫는지 확인
- [ ] 전달 도중 데몬 재시작 → 확장의 기존 배정으로 전달 확인 보고
- [ ] `/pause`, `/resume`, `/cancel` 동작 확인
- [ ] 복구를 검증한 뒤 무인 운영 전환
