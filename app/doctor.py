"""대기열이 멈췄을 때 원인을 자동으로 좁힌다 (`/doctor`, `python -m app.cli doctor`).

순서대로 확인해 가장 심각한 것을 먼저 보여주고, 각 항목에 바로 할 조치를 붙인다.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import firefox
from .chrome import EXTENSION_DIR
from .config import SITE_LABELS, SITES, Config
from .db import ASSIGNED, QUEUED, READY, TRANSCRIBING, DB

FAIL, WARN, OK = "fail", "warn", "ok"
_ICON = {FAIL: "❌", WARN: "⚠️", OK: "✅"}
_RANK = {FAIL: 0, WARN: 1, OK: 2}


@dataclass
class Finding:
    level: str
    title: str
    fix: str = ""

    def line(self) -> str:
        return f"{_ICON[self.level]} {self.title}" + (f"\n   → {self.fix}" if self.fix else "")


@dataclass
class ProfileInfo:
    exists: bool
    extension_installed: bool | None = None  # None: 판단 불가
    extension_disabled: bool = False
    developer_mode: bool | None = None
    signed_in: bool = False


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def inspect_profile(profile_dir: Path, extension_dir: Path = EXTENSION_DIR) -> ProfileInfo:
    default = profile_dir / "Default"
    if not default.is_dir():
        return ProfileInfo(exists=False)
    prefs = _load_json(default / "Preferences")
    secure = _load_json(default / "Secure Preferences")
    if not prefs and not secure:
        return ProfileInfo(exists=True)
    target = extension_dir.resolve()
    installed, disabled = False, False
    for source in (secure, prefs):
        for entry in (source.get("extensions", {}).get("settings", {}) or {}).values():
            path = entry.get("path") or ""
            if path and Path(path).is_absolute() and Path(path).resolve() == target:
                installed = True
                disabled = disabled or bool(entry.get("disable_reasons")) or entry.get("state") == 0
    # Chrome 버전에 따라 개발자 모드가 Secure Preferences에 저장되기도 한다.
    dev_mode = None
    # Google 계정에 로그인하면 계정 값(account_values)이 화면에 적용된다.
    for source in (secure, prefs, secure.get("account_values", {}), prefs.get("account_values", {})):
        ui = source.get("extensions", {}).get("ui", {}) or {}
        if "developer_mode" in ui:
            dev_mode = bool(ui["developer_mode"]) or bool(dev_mode)
    return ProfileInfo(exists=True, extension_installed=installed, extension_disabled=disabled,
                       developer_mode=bool(dev_mode),
                       signed_in=bool(prefs.get("account_info")))


def chrome_running(profile_dir: Path) -> bool | None:
    try:
        out = subprocess.run(["pgrep", "-f", f"user-data-dir={profile_dir}"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.returncode == 0


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}초 전"
    if seconds < 7200:
        return f"{seconds // 60}분 전"
    if seconds < 172800:
        return f"{seconds // 3600}시간 전"
    return f"{seconds // 86400}일 전"


def duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}분"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours}시간" + (f" {minutes}분" if minutes else "")


def _pause_fix(db: DB) -> str:
    auto = db.get_state("auto_resume")
    if auto:
        return f"{_at(auto['at'])}에 자동 재시도 (바로 하려면 화면 공유로 확인 후 /resume)"
    return "/resume"


def _at(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def extension_stale(config: Config, db: DB, now: float) -> float | None:
    """확장이 끊겼으면 마지막 연결 시각(없으면 0)을, 정상이면 None을 돌려준다."""
    last = db.get_state("extension_last_seen")
    if last is None or now - last > config.extension_stale_seconds:
        return last or 0.0
    return None


def blocking_reason(config: Config, db: DB, now: float, *, quiet: bool = False) -> str:
    """대기 중 작업이 왜 안 넘어가는지 한 줄로. 막힌 게 없으면 빈 문자열."""
    if db.get_state("paused", False):
        return f"일시정지 중: {db.get_state('pause_reason') or '사용자 요청'} → {_pause_fix(db)}"
    stale = extension_stale(config, db, now)
    if stale is not None:
        since = f"마지막 연결 {_at(stale)}" if stale else "연결 기록 없음"
        return f"Chrome 확장 연결 끊김({since}) → /doctor"
    if quiet:
        return "조용한 시간대(QUIET_HOURS)라 배정 보류"
    cooling = [f"{SITE_LABELS[s]} ~{_at(u)}" for s in SITES if (u := db.get_state(f"cooldown:{s}", 0)) > now]
    if cooling:
        return "사용 한도 쿨다운: " + ", ".join(cooling)
    return ""


def diagnose(config: Config, db: DB, now: float, *, quiet: bool = False,
             profile: ProfileInfo | None = None, running: bool | None = None,
             check_local: bool = True) -> list[Finding]:
    findings: list[Finding] = []
    counts = db.count_by_status()
    waiting = sum(counts.get(s, 0) for s in (QUEUED, TRANSCRIBING, READY))

    if db.get_state("paused", False):
        findings.append(Finding(FAIL, f"대기열 일시정지 중 (사유: {db.get_state('pause_reason') or '사용자 요청'})",
                                "로그인/사람 확인 화면이면 화면 공유로 처리 · " + _pause_fix(db)))
    if quiet:
        findings.append(Finding(WARN, "지금은 QUIET_HOURS라 배정하지 않습니다", "시간이 지나면 자동 재개"))

    stale = extension_stale(config, db, now)
    if stale is not None:
        since = f"{_at(stale)} ({_ago(now - stale)})" if stale else "기록 없음"
        restart = db.get_state("chrome_restart")
        tried = f" (자동 재시작 {restart['count']}회 시도)" if restart and restart.get("at") else ""
        findings.append(Finding(FAIL, f"Chrome 확장이 작업을 가져가지 않음 — 마지막 연결 {since}{tried}",
                                "아래 Chrome/확장 항목을 확인"))
    else:
        findings.append(Finding(OK, f"Chrome 확장 연결 정상 ({_ago(now - db.get_state('extension_last_seen'))})"))

    if check_local:
        if running is None:
            running = chrome_running(config.chrome_profile_dir)
        if running is False:
            findings.append(Finding(FAIL, "작업용 Chrome이 실행 중이 아님",
                                    "/restart_chrome 또는 launchctl kickstart -k gui/$(id -u)/com.second815.ytsum.chrome"))
        elif running:
            findings.append(Finding(OK, "작업용 Chrome 실행 중"))

        profile = profile or inspect_profile(config.chrome_profile_dir)
        if not profile.exists:
            findings.append(Finding(FAIL, f"작업용 Chrome 프로필이 없음: {config.chrome_profile_dir}",
                                    "deploy/macos_setup.md의 작업용 Chrome 절차를 다시 진행"))
        elif profile.extension_installed is False:
            findings.append(Finding(FAIL, "ytsum 확장이 작업용 Chrome 프로필에서 제거됨",
                                    "화면 공유로 접속 → chrome://extensions → 개발자 모드 켜기 → "
                                    f"'압축해제된 확장 프로그램 로드'로 {EXTENSION_DIR} 선택 (RUNBOOK 2장)"))
        elif profile.extension_disabled:
            findings.append(Finding(FAIL, "ytsum 확장이 사용 중지됨",
                                    "chrome://extensions에서 ytsum Chrome Worker 사용 설정"))
        elif profile.extension_installed:
            findings.append(Finding(OK, "ytsum 확장 설치됨"))
        if profile.exists and profile.developer_mode is False:
            findings.append(Finding(WARN, "chrome://extensions의 개발자 모드가 꺼져 있음",
                                    "꺼져 있으면 Chrome이 압축해제 확장을 끄거나 지울 수 있음 → 켜 두기"))
        if config.ytdlp_cookies_browser == "firefox" and firefox.running() is False:
            findings.append(Finding(WARN, "Firefox가 꺼져 있음 (멤버십 영상용 YouTube 쿠키가 갱신되지 않음)",
                                    "10분 안에 자동으로 다시 실행됨"))
        if profile.signed_in:
            findings.append(Finding(WARN, "작업용 Chrome에 Google 계정이 로그인(동기화)되어 있음",
                                    "실행 옵션(--disable-sync)으로 동기화는 막았지만, 작업용 프로필은 Google 로그아웃 권장"))

    if db.get_state("youtube_login_alerted", False):
        findings.append(Finding(WARN, "Firefox의 YouTube 로그인이 풀림 (멤버십 영상만 실패)",
                                "Firefox에서 YouTube 로그인. 6시간마다 자동 점검하며 복구되면 알림"))
    if db.get_state("worker_update_required", False):
        findings.append(Finding(FAIL, "Chrome 확장 버전이 데몬과 맞지 않음",
                                "chrome://extensions에서 ytsum Chrome Worker '새로고침'"))
    for job in db.jobs_with_status(ASSIGNED):
        if (job.lease_until or 0) <= now:
            findings.append(Finding(WARN, f"#{job.id} 점유 시간이 지났는데 아직 assigned", "1초 내 자동 재배정됨"))
    cooling = [f"{SITE_LABELS[s]} ~{_at(u)}" for s in SITES if (u := db.get_state(f"cooldown:{s}", 0)) > now]
    if cooling:
        findings.append(Finding(WARN, "사용 한도 쿨다운: " + ", ".join(cooling), "시각이 지나면 자동 재개"))
    nxt = db.get_state("next_allowed_at", 0)
    if nxt > now:
        findings.append(Finding(OK, f"다음 배정까지 {int(nxt - now)}초 대기(속도 조절)"))

    ready_jobs = db.ready_jobs()
    if ready_jobs:
        oldest = min(j.updated_at for j in ready_jobs)
        findings.append(Finding(WARN if now - oldest > 900 else OK,
                                f"대기 {waiting}건, 가장 오래된 대기 {_ago(now - oldest)} 시작"))
    elif waiting:
        findings.append(Finding(OK, f"자막 추출 대기/진행 {waiting}건"))
    else:
        findings.append(Finding(OK, "대기 중인 작업 없음"))

    last_error = db.get_state("last_error")
    if last_error:
        findings.append(Finding(OK, f"마지막 오류 기록: {last_error}"))
    findings.sort(key=lambda f: _RANK[f.level])
    return findings


def report(findings: list[Finding]) -> str:
    worst = findings[0].level if findings else OK
    head = {FAIL: "🩺 진단: 조치가 필요합니다", WARN: "🩺 진단: 주의 항목이 있습니다",
            OK: "🩺 진단: 이상 없음"}[worst]
    return "\n".join([head, *(f.line() for f in findings)])[:4000]
