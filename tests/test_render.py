import html
from html.parser import HTMLParser
from pathlib import Path

from app.render import ALLOWED_TAGS, telegram_chunks, to_markdown


class Checker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.text = ""

    def handle_starttag(self, tag, attrs):
        assert tag in ALLOWED_TAGS
        assert not attrs or tag == "a" and len(attrs) == 1 and attrs[0][0] == "href"
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag

    def handle_data(self, value):
        self.text += value


def check(chunks):
    text = ""
    for chunk in chunks:
        assert len(chunk.encode("utf-16-le")) // 2 <= 4096
        parser = Checker()
        parser.feed(chunk)
        assert not parser.stack
        text += parser.text
    return text


def test_html_conversion():
    source = (Path(__file__).parent / "fixtures" / "answer.html").read_text()
    chunks = telegram_chunks(source)
    text = check(chunks)
    assert "• 첫째 주장" in text and "항목 | 수치" in text
    assert "Copy" not in text and "alert" not in text
    assert "10 < 20" in text
    md = to_markdown(source)
    assert "## 핵심 요약" in md and "alert" not in md


def test_long_nested_unicode_preserves_all_content():
    original = "😀<&>" * 5000
    source = f'<blockquote><b><a href="https://example.com/">{html.escape(original)}</a></b></blockquote>'
    chunks = telegram_chunks(source)
    assert len(chunks) > 10
    assert check(chunks).strip() == original


def test_plain_text_and_unsafe_links():
    assert check(telegram_chunks("", "<plain> & safe")) == "<plain> & safe"
    assert "javascript:" not in "".join(telegram_chunks('<a href="javascript:alert(1)">링크</a>'))


def test_long_paragraph_prefers_word_boundaries():
    source = "<p>" + "word " * 3000 + "</p>"
    chunks = telegram_chunks(source)
    assert check(chunks).strip() == ("word " * 3000).strip()


def test_complete_paragraph_moves_to_next_chunk():
    chunks = telegram_chunks("<p>" + "a" * 3000 + "</p><p>" + "b" * 2000 + "</p>")
    assert len(chunks) == 2
    assert "b" not in chunks[0] and "a" not in chunks[1]
