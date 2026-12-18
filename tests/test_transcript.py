import asyncio
import json
from pathlib import Path

import pytest

from app import transcript as tr


FIXTURE = Path(__file__).parent / "fixtures" / "rolling.ko.vtt"


def test_vtt_rollup_and_compression():
    source = FIXTURE.read_text()
    srt = tr.convert_vtt_to_srt(source)
    compressed = tr.compress_transcript(source)
    assert compressed == tr.compress_transcript(srt)
    assert compressed.count("안녕하세요") == 1
    assert compressed.count("오늘은 요약을 설명합니다") == 1
    assert "& 반갑습니다" in compressed
    assert "[00:01]" in compressed and "[00:31]" in compressed and "[1:02:30]" in compressed
    assert "<c>" not in compressed


def test_repeated_phrase_after_long_pause_is_preserved():
    source = "00:00:01.000 --> 00:00:02.000\n반복 문장\n\n00:01:00.000 --> 00:01:02.000\n반복 문장\n"
    assert tr.compress_transcript(source).count("반복 문장") == 2


def test_preferred_language():
    paths = [Path("video.en.vtt"), Path("video.ja-orig.vtt"), Path("video.ko.vtt")]
    assert tr._choose_preferred_srt(paths) == paths[-1]


async def test_extraction_retries_membership_with_cookies(config, monkeypatch, fake_firefox):
    from tests.conftest import make_firefox_profile
    make_firefox_profile(fake_firefox, [(".youtube.com", "/", 1, 1831206240496, "SID", "v", "")])
    calls = []
    async def run(args, timeout):
        calls.append((args, timeout))
        if len(calls) == 1:
            return 1, "", "This video is members-only. Join this channel"
        if "--dump-single-json" in args:
            return 0, json.dumps({"title": "제목", "channel": "채널", "duration": 123, "subtitles": {"ko": [{"ext": "vtt"}]}}), ""
        output = Path(args[args.index("-o") + 1])
        (output.parent / "video.ko.vtt").write_text(FIXTURE.read_text())
        (output.parent / "video.info.json").write_text(json.dumps({"title": "제목", "channel": "채널", "duration": 123}))
        return 0, "", ""
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    result = await tr.get_transcript("https://youtu.be/abcdefghijk", config)
    assert result.title == "제목" and result.duration == 123 and result.language == "ko"
    assert "--cookies-from-browser" not in calls[0][0]
    # Firefox 쿠키는 -wal까지 반영해 직접 내보낸 파일로 넘긴다
    assert "--cookies" in calls[1][0] and "--cookies-from-browser" not in calls[1][0] and calls[1][1] == 180
    assert not list(config.transcripts_dir.iterdir())


async def test_no_subtitles_is_readable_failure(config, monkeypatch):
    async def run(args, timeout):
        return 0, json.dumps({"subtitles": {}, "automatic_captions": {}}), "No subtitles"
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    with pytest.raises(tr.TranscriptError, match="자막이 아직 없습니다"):
        await tr.get_transcript("https://youtu.be/abcdefghijk", config)


async def test_timeout_is_readable_failure(config, monkeypatch):
    async def run(args, timeout):
        raise asyncio.TimeoutError
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    with pytest.raises(tr.TranscriptError, match="시간이 초과"):
        await tr.get_transcript("https://youtu.be/abcdefghijk", config)


def test_missing_firefox_profile_is_readable():
    message = tr._format_ytdlp_error("ERROR: could not find firefox cookies database in '/Profiles'")
    assert "Firefox" in message and "로그인" in message


def test_manual_and_original_subtitles_precede_translated_variants():
    info = {"subtitles": {"en-speaker": [{"ext": "vtt"}]},
            "automatic_captions": {k: [{"ext": "vtt"}] for k in ("ko-ar", "ko", "ko-en-speaker", "en-orig", "en")}}
    languages = tr.subtitle_languages(info, "ko.*,en.*,.*-orig")
    assert languages[0] == "en-speaker"
    assert languages.index("en-orig") < languages.index("ko-ar")
    info["automatic_captions"]["ko-orig"] = [{"ext": "vtt"}]
    assert tr.subtitle_languages(info, "ko.*,en.*,.*-orig")[0] == "ko-orig"
    assert "ko-ar" not in tr.subtitle_languages(info, "all,-ko-ar")


async def test_subtitle_failure_tries_next_language_without_metadata_reextraction(config, monkeypatch):
    info = {"title": "원본 제목", "subtitles": {k: [{"ext": "vtt"}] for k in ("ko", "en")}}
    calls = []
    async def run(args, timeout):
        calls.append(args)
        if "--dump-single-json" in args:
            return 0, json.dumps(info), ""
        lang = args[args.index("--sub-langs") + 1]
        if lang == "ko":
            return 1, "", "HTTP Error 429"
        output = Path(args[args.index("-o") + 1])
        (output.parent / "video.en.vtt").write_text(FIXTURE.read_text())
        return 0, "", ""
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    result = await tr.get_transcript("https://youtu.be/abcdefghijk", config)
    assert result.title == "원본 제목" and result.language == "en"
    assert sum("--dump-single-json" in args for args in calls) == 1
    assert sum("--load-info-json" in args for args in calls) == 2


async def test_live_without_captions_is_retryable(config, monkeypatch):
    async def run(args, timeout):
        return 0, json.dumps({"live_status": "post_live", "subtitles": {}, "automatic_captions": {}}), ""
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    with pytest.raises(tr.TranscriptError, match="라이브") as info:
        await tr.get_transcript("https://youtu.be/abcdefghijk", config)
    assert info.value.kind == "live" and info.value.retry_after


async def test_video_without_captions_waits_for_them(config, monkeypatch):
    async def run(args, timeout):
        return 0, json.dumps({"live_status": "not_live", "subtitles": {}, "automatic_captions": {}}), ""
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    with pytest.raises(tr.TranscriptError, match="아직 없습니다") as info:
        await tr.get_transcript("https://youtu.be/abcdefghijk", config)
    assert info.value.kind == "no_subs" and info.value.retry_after


def test_rotated_cookies_are_retryable():
    error = tr._ytdlp_failure("WARNING: The provided YouTube account cookies are no longer valid. They have likely been rotated")
    assert error.kind == "cookies" and "만료" in str(error)
    assert tr._ytdlp_failure("ERROR: Private video").kind is None


def test_firefox_export_reads_wal_and_skips_other_sites(fake_firefox, tmp_path):
    import sqlite3
    from app import firefox
    from tests.conftest import make_firefox_profile
    profile = make_firefox_profile(fake_firefox, [
        (".youtube.com", "/", 1, 1831206240496, "__Secure-1PSIDTS", "old", ""),
        (".youtube.com", "/", 1, 1831206240, "SID", "sid", ""),
        (".youtube.com", "/", 1, 1831206240, "SID", "container", "^userContextId=2"),
        (".example.com", "/", 0, 1831206240, "other", "x", ""),
    ])
    # Firefox가 실행 중인 것처럼 WAL 모드에서 새 값을 쓰고 체크포인트하지 않는다
    writer = sqlite3.connect(profile / "cookies.sqlite")
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("UPDATE moz_cookies SET value='new' WHERE name='__Secure-1PSIDTS'")
    writer.commit()
    assert (profile / "cookies.sqlite-wal").stat().st_size > 0
    out = tmp_path / "cookies.txt"
    try:
        assert firefox.export_youtube_cookies(out) == 2
    finally:
        writer.close()
    text = out.read_text()
    assert "\t__Secure-1PSIDTS\tnew" in text and "\t1831206240\t" in text
    assert "example.com" not in text and "container" not in text
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert firefox.has_login_cookies() is True


@pytest.mark.parametrize("result,expected", [
    ((0, json.dumps({"entries": [{"id": "x"}]}), ""), True),
    ((0, json.dumps({"entries": []}), ""), False),
    ((0, json.dumps({"entries": []}), "WARNING: The provided YouTube account cookies are no longer valid"), False),
    ((1, "", "ERROR: HTTP Error 503"), None),
])
async def test_youtube_login_check(config, monkeypatch, fake_firefox, result, expected):
    from tests.conftest import make_firefox_profile
    make_firefox_profile(fake_firefox, [(".youtube.com", "/", 1, 1831206240, "SID", "v", "")])
    seen = []

    async def run(args, timeout):
        seen.append(args)
        return result
    monkeypatch.setattr(tr, "_run_ytdlp", run)
    ok, _ = await tr.check_youtube_login(config)
    assert ok is expected
    assert "--cookies" in seen[0] and "https://www.youtube.com/feed/subscriptions" in seen[0]
    assert not list(config.transcripts_dir.iterdir())


async def test_youtube_login_check_without_firefox_profile(config):
    ok, detail = await tr.check_youtube_login(config)
    assert ok is False and "프로필" in detail
