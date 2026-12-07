"""작업용 Chrome 제어와 확장 코드 버전 계산."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from .config import ROOT_DIR

CHROME_AGENT = "com.second815.ytsum.chrome"
EXTENSION_DIR = ROOT_DIR / "extension_worker"
# 확장 동작과 무관하거나 비밀이 든 파일은 빌드 해시에서 뺀다.
_BUILD_EXCLUDE = {"config.local.json"}
_build_cache: tuple[tuple, str] | None = None


def restart_chrome() -> tuple[bool, str]:
    """launchd의 작업용 Chrome을 강제 재시작한다 (확장 멈춤/Chrome 먹통 대응)."""
    try:
        out = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{CHROME_AGENT}"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return out.returncode == 0, (out.stderr or out.stdout).strip()


def extension_build(directory: Path = EXTENSION_DIR) -> str:
    """디스크에 있는 확장 코드의 짧은 해시. 확장은 이 값이 바뀌면 스스로 다시 로드한다."""
    global _build_cache
    try:
        files = sorted(p for p in directory.iterdir()
                       if p.is_file() and p.name not in _BUILD_EXCLUDE and not p.name.startswith("."))
        key = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)
    except OSError:
        return ""
    if _build_cache and _build_cache[0] == key:
        return _build_cache[1]
    digest = hashlib.sha256()
    for p in files:
        try:
            digest.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
        except OSError:
            return ""
    value = digest.hexdigest()[:16]
    _build_cache = (key, value)
    return value
