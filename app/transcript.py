"""yt-dlp 자막 추출, 롤링 중복 제거, 30초 문단 압축.

기존 Windows 저장소 없이도 동작하는 Mac 구현. subprocess는 asyncio로 실행한다.
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import logging
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import firefox
from .config import Config
from .prompt import format_duration

log = logging.getLogger(__name__)

_TIMING = re.compile(r"(?P<start>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*(?P<end>(?:\d+:)?\d{2}:\d{2}[.,]\d{3})")
_TAGS = re.compile(r"<[^>]*>")


class TranscriptError(RuntimeError):
    """kind가 있으면 시간이 지나면 풀릴 수 있는 오류다. scheduler가 retry_after 초 뒤 자동 재시도한다."""

    def __init__(self, message: str, *, kind: str | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.kind, self.retry_after = kind, retry_after


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class Transcript:
    title: str
    channel: str
    duration: int | None
    language: str
    text: str


def _seconds(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    result = 0.0
    for part in parts:
        result = result * 60 + float(part)
    return result


def parse_cues(source: str) -> list[Cue]:
    cues: list[Cue] = []
    # NOTE/STYLE blocks and cue identifiers are ignored by looking only at timing lines.
    lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    previous = ""
    previous_end = -1.0
    index = 0
    while index < len(lines):
        timing = _TIMING.search(lines[index])
        index += 1
        if not timing:
            continue
        body = []
        while index < len(lines) and lines[index].strip():
            body.append(lines[index])
            index += 1
        text = " ".join(html.unescape(_TAGS.sub("", " ".join(body))).split())
        start, end = _seconds(timing["start"]), _seconds(timing["end"])
        if not text or end <= start:
            continue
        original = text
        # 자동자막은 앞 큐의 끝부분을 다음 큐 첫부분에 반복한다. 시간상 이어질 때만 제거.
        if start <= previous_end + 1:
            overlap = 0
            for size in range(min(len(previous), len(text)), 0, -1):
                if previous[-size:] == text[:size] and (
                    size == len(text) or text[size:size + 1].isspace()
                    or previous[-size:-size + 1].isspace() or size >= 8
                ):
                    overlap = size
                    break
            text = text[overlap:].strip()
        previous, previous_end = original, end
        if text:
            cues.append(Cue(start, end, text))
    return cues


def _srt_time(seconds: float) -> str:
    millis = round(seconds * 1000)
    secs, ms = divmod(millis, 1000)
    hours, remainder = divmod(secs, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def convert_vtt_to_srt(source: str) -> str:
    return "\n\n".join(
        f"{i}\n{_srt_time(c.start)} --> {_srt_time(c.end)}\n{c.text}"
        for i, c in enumerate(parse_cues(source), 1)
    ) + "\n"


def compress_transcript(source: str, interval: int = 30) -> str:
    if interval <= 0:
        raise ValueError("interval must be positive")
    groups: list[tuple[float, list[str]]] = []
    bucket = None
    for cue in parse_cues(source):
        current = int(cue.start // interval)
        if current != bucket:
            groups.append((cue.start, []))
            bucket = current
        groups[-1][1].append(cue.text)
    return "\n\n".join(f"[{format_duration(start)}] {' '.join(texts)}" for start, texts in groups)


def _choose_preferred_srt(paths: list[Path]) -> Path | None:
    def rank(path: Path):
        lang = path.stem.split(".", 1)[-1].lower()
        priority = 0 if lang == "ko" else 1 if lang.startswith("ko") else 2 if "orig" in lang else 3 if lang.startswith("en") else 4
        return priority, path.suffix != ".srt", path.name
    return min(paths, key=rank) if paths else None


def _is_membership_block(error: str) -> bool:
    return bool(re.search(r"members.only|join this channel|membership|sign in|login required|confirm your age|멤버십", error, re.I))


def _is_cookie_rotated(error: str) -> bool:
    return bool(re.search(r"cookies?.*(?:expired|rotat|no longer valid)|failed to decrypt|could not copy.*cookie", error, re.I))


def _is_subs_pot_skipped(error: str) -> bool:
    return bool(re.search(r"(?:subtitle|subtitles).*po token|po token.*(?:subtitle|subtitles)", error, re.I))


def _is_transient_video_error(error: str) -> bool:
    return bool(re.search(r"timed? out|HTTP Error (?:429|5\d\d)|temporarily unavailable|connection reset", error, re.I))


def _ytdlp_failure(error: str) -> TranscriptError:
    message = _format_ytdlp_error(error)
    if _is_cookie_rotated(error) or re.search(r"could not find .*cookies? database|could not find .*firefox.*profile", error, re.I):
        # YouTube는 브라우저에서 쓰는 쿠키를 수시로 회전시킨다. Firefox가 새 쿠키를 받으면 대개 풀린다.
        return TranscriptError(message, kind="cookies", retry_after=120)
    if _is_transient_video_error(error):
        return TranscriptError(message, kind="transient", retry_after=300)
    return TranscriptError(message)


def _format_ytdlp_error(error: str) -> str:
    if re.search(r"could not find .*cookies? database|could not find .*firefox.*profile", error, re.I):
        return "Firefox의 YouTube 쿠키를 찾을 수 없습니다. Firefox를 실행하고 해당 YouTube 계정으로 로그인하세요."
    if _is_cookie_rotated(error):
        return "YouTube 쿠키가 만료됐습니다. Firefox에서 다시 로그인하세요."
    if _is_membership_block(error):
        return "멤버십 또는 로그인이 필요한 영상입니다. Firefox 로그인과 채널 멤버십을 확인하세요."
    if _is_subs_pot_skipped(error):
        return "YouTube가 자막용 PO Token을 요구합니다. yt-dlp 업데이트와 추출 설정을 확인하세요."
    if _is_transient_video_error(error):
        return "YouTube 접속이 일시적으로 실패했습니다. 잠시 후 다시 요청하세요."
    if re.search(r"private video|video unavailable|removed|not available", error, re.I):
        return "비공개·삭제·지역 제한 등으로 영상을 열 수 없습니다."
    return "자막 추출 실패: " + (error.strip()[-700:] or "사용 가능한 자막이 없습니다.")


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", "")))
    return env


async def _run_ytdlp(args: list[str], timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_child_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()
        raise
    return proc.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")


def subtitle_languages(info: dict, patterns: str) -> list[str]:
    """업로드된 자막과 원본 자동자막을 번역 파생 트랙보다 먼저 선택한다.

    ko.*는 ko-ar, ko-ja 등 다른 언어에서 번역한 트랙까지 선택한다. 메타데이터에서
    후보를 정한 뒤 한 트랙씩 받아 불필요한 요청과 번역 트랙의 429 오류를 피한다.
    """
    manual = {k for k, v in (info.get("subtitles") or {}).items() if v}
    automatic = {k for k, v in (info.get("automatic_captions") or {}).items() if v}
    available = manual | automatic
    selected: set[str] = set()
    try:
        for pattern in patterns.split(","):
            pattern = pattern.strip()
            if not pattern:
                continue
            exclude = pattern.startswith("-")
            expression = pattern[1:] if exclude else pattern
            matched = available if expression == "all" else {k for k in available if re.fullmatch(expression, k)}
            selected = selected - matched if exclude else selected | matched
    except re.error as exc:
        raise TranscriptError(f"YTDLP_SUB_LANGS 정규식을 확인하세요: {exc}") from exc

    def rank(lang):
        base = lang.split("-", 1)[0]
        if lang in manual:
            priority = 0 if base == "ko" else 2 if base == "en" else 4
        elif lang.endswith("-orig"):
            priority = 1 if base == "ko" else 3 if base == "en" else 5
        else:
            priority = 6 if lang == "ko" else 7 if lang == "en" else 8
        return priority, len(lang), lang
    return sorted(selected, key=rank)


def _cookie_args(config: Config, work: Path) -> list[str]:
    if config.ytdlp_cookies_browser == "firefox":
        # yt-dlp의 --cookies-from-browser는 Firefox의 -wal을 무시해 회전된 쿠키를 놓친다 (firefox.py 참고).
        target = work / "cookies.txt"
        try:
            firefox.export_youtube_cookies(target)
            return ["--cookies", str(target)]
        except (firefox.CookieExportError, OSError) as exc:
            log.warning("Firefox 쿠키 직접 추출 실패, yt-dlp 방식으로 대체: %s", exc)
    return ["--cookies-from-browser", config.ytdlp_cookies_browser]


async def check_youtube_login(config: Config) -> tuple[bool | None, str]:
    """Firefox 쿠키로 구독 피드를 읽어 YouTube 로그인이 살아 있는지 본다. None은 판단 불가(네트워크 등)."""
    config.ensure_dirs()
    with tempfile.TemporaryDirectory(prefix="login-check-", dir=config.transcripts_dir) as work:
        target = Path(work) / "cookies.txt"
        try:
            firefox.export_youtube_cookies(target)
        except (firefox.CookieExportError, OSError) as exc:
            return False, str(exc)
        try:
            code, output, error = await _run_ytdlp(
                ["--ignore-config", "--flat-playlist", "--playlist-items", "1", "--dump-single-json",
                 "--socket-timeout", "30", "--cookies", str(target), "--", "https://www.youtube.com/feed/subscriptions"], 120)
        except asyncio.TimeoutError:
            return None, "확인 시간 초과"
    if _is_cookie_rotated(error):
        return False, "쿠키가 회전돼 무효"
    if code:
        return None, error.strip()[-300:]
    try:
        entries = json.loads(output).get("entries") or []
    except (json.JSONDecodeError, AttributeError):
        return None, "응답 해석 실패"
    return (True, "정상") if entries else (False, "로그인되지 않음 (구독 피드가 비어 있음)")


async def get_transcript(url: str, config: Config) -> Transcript:
    config.ensure_dirs()
    with tempfile.TemporaryDirectory(prefix="extract-", dir=config.transcripts_dir) as work:
        args = [
            "--ignore-config", "--no-playlist", "--skip-download", "--no-simulate",
            "--js-runtimes", "node",
            "--socket-timeout", "30", "--retries", "2", "--no-progress",
            "-o", str(Path(work) / "video.%(ext)s"), *config.ytdlp_extra_args,
        ]
        error = ""
        for cookies in (False, True):
            extra = _cookie_args(config, Path(work)) if cookies else []
            try:
                code, output, error = await _run_ytdlp(
                    [*args, *extra, "--dump-single-json", "--no-write-subs", "--no-write-auto-subs",
                     "--no-write-info-json", "--", url], 180 if cookies else 120)
                if code:
                    if not cookies and config.ytdlp_cookies_browser and _is_membership_block(error):
                        continue
                    break
                try:
                    info = json.loads(output)
                except json.JSONDecodeError:
                    raise TranscriptError("yt-dlp가 올바른 영상 메타데이터를 반환하지 않았습니다.") from None
                languages = subtitle_languages(info, config.ytdlp_sub_langs)
                if not languages:
                    # 업로드 직후·라이브 직후에는 YouTube가 자동자막을 아직 만들지 않았을 수 있다.
                    # scheduler가 SUBTITLE_WAIT_SECONDS 간격으로 자막이 생길 때까지 다시 확인한다.
                    if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                        raise TranscriptError("라이브 방송 중이거나 끝난 직후라 YouTube 자막이 아직 없습니다.",
                                              kind="live", retry_after=60)
                    raise TranscriptError("사용 가능한 자막이 아직 없습니다 (수동·자동 자막 모두 없음).",
                                          kind="no_subs", retry_after=60)
                metadata = Path(work) / "metadata.json"
                metadata.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
                for lang in languages[:3]:
                    code, _, error = await _run_ytdlp(
                        [*args, *extra, "--load-info-json", str(metadata), "--write-subs", "--write-auto-subs",
                         "--sub-langs", re.escape(lang), "--sub-format", "vtt/srt/best", "--write-info-json"],
                        180 if cookies else 120)
                    paths = list(Path(work).glob("*.srt")) + list(Path(work).glob("*.vtt"))
                    chosen = _choose_preferred_srt(paths)
                    if chosen:
                        text = compress_transcript(chosen.read_text(encoding="utf-8-sig"))
                        if text:
                            return Transcript(
                                info.get("title") or url, info.get("channel") or info.get("uploader") or "알 수 없음",
                                int(info["duration"]) if info.get("duration") is not None else None,
                                chosen.stem.removeprefix("video."), text,
                            )
            except asyncio.TimeoutError:
                raise TranscriptError("자막 추출 시간이 초과됐습니다 (yt-dlp).") from None
            if cookies or not config.ytdlp_cookies_browser or not _is_membership_block(error):
                break
        log.warning("yt-dlp failed for %s: %s", url, error.strip()[-1500:])
        raise _ytdlp_failure(error)
