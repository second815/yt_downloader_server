"""웹 답변을 Telegram HTML과 Markdown으로 변환한다."""
from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import markdownify

ALLOWED_TAGS = {"b", "i", "u", "s", "a", "code", "pre", "blockquote"}
_ALIASES = {"strong": "b", "em": "i", "del": "s", "strike": "s"}
_BLOCKS = {"p", "div", "section", "article", "ul", "ol", "figure"}


def _clean(source: str) -> BeautifulSoup:
    soup = BeautifulSoup(source or "", "html.parser")
    for node in soup.select("script, style, button, svg, noscript, iframe, [aria-hidden=true]"):
        node.decompose()
    return soup


def _safe_href(value: str) -> bool:
    try:
        return len(value) <= 512 and urlsplit(value).scheme in ("https", "http", "mailto", "tg")
    except ValueError:
        return False


def _tokens(node, depth: int = 0):
    if isinstance(node, NavigableString):
        yield "text", str(node)
        return
    if not isinstance(node, Tag):
        return
    name = node.name.lower()
    if name == "br":
        yield "text", "\n"
        return
    if name == "table":
        rows = [" | ".join(cell.get_text(" ", strip=True) for cell in row.find_all(["td", "th"]))
                for row in node.find_all("tr")]
        yield "open", ("pre", "<pre>")
        yield "text", "\n".join(rows)
        yield "close", "pre"
        yield "text", "\n\n"
        yield "boundary", None
        return
    mapped = "b" if re.fullmatch(r"h[1-6]", name) else _ALIASES.get(name, name)
    if mapped == "a" and not _safe_href(node.get("href", "")):
        mapped = "span"
    wrapped = mapped in ALLOWED_TAGS and depth < 20
    if wrapped:
        opening = f'<a href="{html.escape(node["href"], quote=True)}">' if mapped == "a" else f"<{mapped}>"
        yield "open", (mapped, opening)
    if name == "li":
        yield "text", "• "
    for child in node.children:
        yield from _tokens(child, depth + int(wrapped))
    if wrapped:
        yield "close", mapped
    if name in _BLOCKS or re.fullmatch(r"h[1-6]", name):
        yield "text", "\n\n"
        yield "boundary", None
    elif name in ("li", "pre", "blockquote"):
        yield "text", "\n"
        yield "boundary", None


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def telegram_chunks(source: str, text: str = "", limit: int = 4096) -> list[str]:
    """태그와 엔티티를 중간에 자르지 않는다. 각 조각은 태그를 닫고 다음에서 다시 연다.

    직렬화한 HTML 자체를 4096 UTF-16 단위로 제한하므로 Telegram 본문 제한보다 보수적이다.
    """
    if limit < 128:
        raise ValueError("limit must be at least 128")
    soup = _clean(source if source.strip() else html.escape(text))
    stack: list[tuple[str, str]] = []
    chunks: list[str] = []
    parts: list[str] = []
    size = 0
    has_text = False

    def closing() -> str:
        return "".join(f"</{name}>" for name, opening in reversed(stack) if opening)

    def flush():
        nonlocal parts, size, has_text
        if has_text:
            chunks.append("".join(parts) + closing())
        parts = [opening for _, opening in stack]
        size = _units("".join(parts))
        has_text = False

    # 다음 블록이 통째로 들어가지 않으면 직전 블록 경계에서 먼저 분할한다.
    segments = [[]]
    for kind, value in _tokens(soup):
        if kind == "boundary":
            if segments[-1]:
                segments.append([])
        else:
            segments[-1].append((kind, value))
    tokens = []
    for segment in segments:
        tokens.append(("segment", segment))
        tokens.extend(segment)
    for kind, value in tokens:
        if kind == "segment":
            serialized = "".join(v[1] if k == "open" else f"</{v}>" if k == "close" else html.escape(v, quote=False)
                                 for k, v in value)
            if has_text and size + _units(serialized + closing()) > limit:
                flush()
            continue
        if kind == "open":
            name, opening = value
            if size + _units(opening + closing() + f"</{name}>") > limit:
                flush()
            # For an unusually small custom limit, omit markup that cannot fit.
            if size + _units(opening + closing() + f"</{name}>") >= limit - 12:
                stack.append((name, ""))
            else:
                stack.append((name, opening))
                parts.append(opening)
                size += _units(opening)
        elif kind == "close":
            name, opening = stack.pop()
            if opening:
                parts.append(f"</{name}>")
                size += len(name) + 3
        else:
            for piece in re.findall(r"\s+|[^\s]+", value):
                escaped = html.escape(piece, quote=False)
                if size + _units(escaped + closing()) <= limit:
                    parts.append(escaped)
                    size += _units(escaped)
                    has_text = has_text or bool(piece.strip())
                    continue
                if _units(escaped) <= limit - _units("".join(o for _, o in stack) + closing()):
                    flush()
                    parts.append(escaped)
                    size += _units(escaped)
                    has_text = bool(piece.strip())
                    continue
                for char in piece:
                    escaped_char = html.escape(char, quote=False)
                    if size + _units(escaped_char + closing()) > limit:
                        flush()
                    parts.append(escaped_char)
                    size += _units(escaped_char)
                    has_text = has_text or bool(char.strip())
    flush()
    return chunks


def to_markdown(source: str, text: str = "") -> str:
    return markdownify(str(_clean(source)), heading_style="ATX").strip() if source.strip() else text.strip()


def summary_markdown(job, source: str, text: str, conversation_url: str | None) -> str:
    header = f"# {job.title or job.video_id}\n\n영상: {job.url}\n\n요약: {job.site}\n"
    if conversation_url:
        header += f"\n대화: {conversation_url}\n"
    return header + "\n---\n\n" + to_markdown(source, text) + "\n"


def save_summary(directory: Path, job, source: str, text: str, conversation_url: str | None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{job.video_id}.{job.site}.md"
    temp = path.with_suffix(f".{job.id}.tmp")
    temp.write_text(summary_markdown(job, source, text, conversation_url), encoding="utf-8")
    temp.replace(path)
    return path
