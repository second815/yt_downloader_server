import pytest

from app.youtube_url import extract_videos, parse_video_id


@pytest.mark.parametrize("url", [
    "https://youtu.be/abcdefghijk?si=xxx", "https://www.youtube.com/watch?v=abcdefghijk&t=30",
    "https://m.youtube.com/watch?v=abcdefghijk", "https://music.youtube.com/watch?v=abcdefghijk",
    "https://youtube.com/live/abcdefghijk?si=xxx", "www.youtube.com/shorts/abcdefghijk",
    "https://www.youtube-nocookie.com/embed/abcdefghijk", "https://youtube.com/watch?feature=share&v=abcdefghijk",
])
def test_forms(url):
    assert parse_video_id(url) == "abcdefghijk"


@pytest.mark.parametrize("url", ["https://youtube.com.evil.test/watch?v=abcdefghijk", "https://evil.test/watch?v=abcdefghijk",
                                  "https://youtu.be/short", "https://youtube.com/playlist?list=abcdefghijk", "not a url"])
def test_invalid(url):
    assert parse_video_id(url) is None


def test_extract_entities_and_order():
    refs = extract_videos("링크 (https://youtu.be/abcdefghijk), https://m.youtube.com/watch?v=abcdefghijk", ["https://youtube.com/live/12345678901"])
    assert [r.video_id for r in refs] == ["abcdefghijk", "12345678901"]


def test_does_not_extract_youtube_substring_from_unrelated_hostname():
    assert extract_videos("https://notyoutube.com/watch?v=abcdefghijk") == []
    assert extract_videos("https://evil-youtube.com/watch?v=abcdefghijk") == []
