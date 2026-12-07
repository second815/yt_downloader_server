"""Firefox YouTube 쿠키를 직접 꺼내고, Firefox를 살려 두어 쿠키가 계속 갱신되게 한다.

yt-dlp의 `--cookies-from-browser firefox`는 cookies.sqlite만 복사하고 -wal 파일을 무시한다.
Firefox가 실행 중이면 YouTube가 수시로 회전시키는 쿠키(__Secure-*PSIDTS, SIDCC)의 최신 값은
-wal에만 있어서, yt-dlp는 낡은 쿠키를 보내고 "cookies are no longer valid"로 실패한다
(2026-12-07 장애). 여기서는 -wal/-shm까지 함께 복사해 최신 쿠키를 Netscape 형식으로 내보낸다.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)
PROFILES_DIR = Path.home() / "Library/Application Support/Firefox/Profiles"
_HOSTS = ("youtube.com", "google.com")
LOGIN_COOKIES = ("SID", "__Secure-3PSID", "LOGIN_INFO")


class CookieExportError(RuntimeError):
    pass


def find_profile(profiles_dir: Path | None = None) -> Path | None:
    """yt-dlp와 같이 가장 최근에 쓰인 프로필을 고르되, -wal 갱신 시각도 본다."""
    best, best_time = None, -1.0
    for db in (profiles_dir or PROFILES_DIR).glob("*/cookies.sqlite"):
        mtime = max((p.stat().st_mtime for p in (db, db.with_name("cookies.sqlite-wal")) if p.exists()), default=0)
        if mtime > best_time:
            best, best_time = db.parent, mtime
    return best


def _host_matches(host: str) -> bool:
    bare = host.lstrip(".")
    return any(bare == h or bare.endswith("." + h) for h in _HOSTS)


def read_cookies(profile: Path) -> list[tuple]:
    """(host, path, secure, expiry초, name, value) 목록. 컨테이너 탭 쿠키는 제외한다."""
    with tempfile.TemporaryDirectory(prefix="ff-cookies-") as tmp:
        copy = Path(tmp) / "cookies.sqlite"
        try:
            for suffix in ("", "-wal", "-shm"):
                src = profile / f"cookies.sqlite{suffix}"
                if src.exists():
                    shutil.copyfile(src, f"{copy}{suffix}")
            con = sqlite3.connect(copy)
            try:
                rows = con.execute("SELECT host, path, isSecure, expiry, name, value, originAttributes FROM moz_cookies").fetchall()
            finally:
                con.close()
        except (OSError, sqlite3.Error) as exc:
            raise CookieExportError(f"Firefox 쿠키를 읽지 못했습니다: {exc}") from exc
    cookies = []
    for host, path, secure, expiry, name, value, origin in rows:
        if not _host_matches(host or "") or "userContextId" in (origin or ""):
            continue
        expiry = int(expiry or 0)
        if expiry > 10**11:  # 최근 Firefox는 밀리초로 저장한다
            expiry //= 1000
        cookies.append((host, path or "/", bool(secure), expiry, name, value))
    return cookies


def export_youtube_cookies(dest: Path, profiles_dir: Path | None = None) -> int:
    """YouTube/Google 쿠키를 Netscape cookies.txt로 쓴다(권한 600). 내보낸 개수를 돌려준다."""
    profile = find_profile(profiles_dir)
    if not profile:
        raise CookieExportError("Firefox 프로필을 찾을 수 없습니다")
    cookies = read_cookies(profile)
    lines = ["# Netscape HTTP Cookie File"]
    for host, path, secure, expiry, name, value in cookies:
        lines.append("\t".join([host, "TRUE" if host.startswith(".") else "FALSE", path,
                                "TRUE" if secure else "FALSE", str(expiry), name, value]))
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(cookies)


def has_login_cookies(profiles_dir: Path | None = None) -> bool | None:
    profile = find_profile(profiles_dir)
    if not profile:
        return None
    try:
        names = {c[4] for c in read_cookies(profile) if "youtube.com" in c[0]}
    except CookieExportError:
        return None
    return any(name in names for name in LOGIN_COOKIES)


def running() -> bool | None:
    try:
        return subprocess.run(["pgrep", "-x", "firefox"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def _open(*args: str) -> bool:
    try:
        return subprocess.run(["open", *args], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        log.warning("open %s 실패", args, exc_info=True)
        return False


def ensure_running() -> bool:
    """꺼져 있으면 창을 앞으로 가져오지 않고 띄운다. 띄웠으면 True."""
    if running() is not False:
        return False
    log.warning("Firefox가 꺼져 있어 다시 실행합니다")
    return _open("-g", "-a", "Firefox")


def refresh_youtube() -> None:
    """Firefox에서 YouTube를 백그라운드로 열어 로그인 쿠키를 새로 받게 한다."""
    _open("-g", "-a", "Firefox", "https://www.youtube.com/")
