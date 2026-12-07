#!/bin/zsh
set -eu

chrome_bin="${YTSUM_CHROME_BIN:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
worker_profile="${YTSUM_CHROME_PROFILE:-$HOME/Library/Application Support/ytsum-chrome}"

if [[ ! -x "$chrome_bin" ]]; then
  print -u2 "Google Chrome을 찾을 수 없습니다: $chrome_bin"
  exit 1
fi

# --disable-sync: Google 계정 동기화가 확장·개발자 모드 설정을 덮어써 ytsum 확장이 사라진 적이 있다(2026-12-04).
exec "$chrome_bin" \
  --user-data-dir="$worker_profile" \
  --no-first-run \
  --no-default-browser-check \
  --disable-sync \
  --disable-background-timer-throttling \
  --disable-renderer-backgrounding \
  --disable-backgrounding-occluded-windows
