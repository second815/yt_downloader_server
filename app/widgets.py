"""ChatGPT 답변 속 위젯 코드(<card>, <row>, <grid>, <Chart> …)를 이미지나 글로 바꾼다.

ChatGPT는 시각 요소를 코드로만 저장하고 화면에서 그린다. 확장이 화면에서 찍은 PNG가 있으면 그 자리에 이미지를 넣고,
없으면 코드 안의 글자만 뽑아 인용문으로 남긴다.
"""
from __future__ import annotations

import re

_OPEN = re.compile(r"^<([A-Za-z][\w-]*)\b")
# 글 성격의 코드. 화면에서도 위젯으로 세지 않는다 (content_common.js의 PLAIN_COMPONENTS와 맞춘다).
PLAIN_TAGS = {"title", "text", "list", "table", "divider", "code", "blockquote", "quote", "math", "caption", "badge",
              "cite", "memorycite"}
_IMAGE = re.compile(r"^!\[[^\]]*\]\((assets/[^)\s]+\.png)\)$")


def split_widgets(body: str) -> list[tuple[str, str]]:
    """본문을 ("text", 글)과 ("widget", 코드) 조각으로 나눈다. 코드 블록(```) 안은 건드리지 않는다."""
    parts: list[tuple[str, str]] = []
    text: list[str] = []
    lines = body.split("\n")
    fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fence = not fence
        match = None if fence else _OPEN.match(line)
        end = None
        if match:
            closing = f"</{match[1]}>"
            if line.rstrip().endswith("/>") or closing in line:
                end = i
            else:
                end = next((j for j in range(i + 1, len(lines)) if lines[j].rstrip() == closing), None)
        if end is None:
            text.append(line)
            i += 1
            continue
        code = "\n".join(lines[i:end + 1])
        i = end + 1
        if match[1].lower() in PLAIN_TAGS:
            bullet = "- " if match[1].lower() == "list" else ""
            text += [bullet + line for line in widget_text(code).split("\n") if line]
            continue
        parts.append(("text", "\n".join(text)))
        text = []
        parts.append(("widget", code))
    parts.append(("text", "\n".join(text)))
    return [(kind, value) for kind, value in parts if kind == "widget" or value.strip()]


def count_widgets(body: str) -> int:
    return sum(kind == "widget" for kind, _ in split_widgets(body))


def clean_inline(text: str) -> str:
    """글 사이에 섞인 위젯용 코드를 걷어낸다. 상태 선언과 출처 표시는 지우고, 배지 등은 글자만 남긴다."""
    out: list[str] = []
    fence = False
    depth = 0  # 여러 줄에 걸친 {@body …}
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fence = not fence
        if fence:
            out.append(line)
            continue
        if depth > 0 or re.match(r"\s*\{@\w+", line):
            depth = max(0, depth + line.count("{") - line.count("}"))
            continue
        line = re.sub(r"\s*<(?:Memory)?Cite\b[^>]*>", "", line)
        line = re.sub(r'<Entity\b[^>]*?\bvalue="([^"]*)"[^>]*>', r"\1", line)
        line = re.sub(r"</?(?:badge|text|Entity)\b[^>]*>", "", line)
        out.append(line)
    return "\n".join(out)


def widget_text(code: str) -> str:
    """위젯 코드에서 사람이 읽을 글자만 뽑는다."""
    # 반복 항목 배열의 문구는 중괄호 안에 있으므로 먼저 꺼내 그 자리에 둔다.
    def items(match):
        values = re.findall(r'"([^"]{2,})"', match[1])
        return "\n" + "\n".join(v for v in values if not re.fullmatch(r"#[0-9A-Fa-f]{3,8}|[a-z-]+", v)) + "\n"
    code = re.sub(r"\{#each\s+(\[.*?\])\s+as\b[^{}]*\}", items, code, flags=re.S)
    previous = None
    while previous != code:  # 중첩된 중괄호는 안쪽부터 걷어낸다 (속성 안의 => 도 함께 사라진다)
        previous, code = code, re.sub(r"\{[^{}]*\}", "", code)
    code = re.sub(r"<[^<>]*>", "\n", code)
    lines = (re.sub(r"\s+", " ", line).strip() for line in code.split("\n"))
    return "\n".join(line for line in lines if re.search(r"\w", line))


def embed_widgets(body: str, images: dict[int, str]) -> tuple[str, int, int]:
    """위젯을 이미지 링크(없으면 글자)로 바꾼 본문과 (이미지 수, 위젯 수)를 돌려준다."""
    parts = split_widgets(body)
    total = sum(kind == "widget" for kind, _ in parts)
    # 화면의 위젯 수가 코드와 다르면 순서를 믿을 수 없으므로 이미지를 쓰지 않는다.
    usable = images if images and max(images) < total and len(images) <= total else {}
    out, index, used = [], 0, 0
    for kind, value in parts:
        if kind == "text":
            out.append(clean_inline(value).strip("\n"))
            continue
        if index in usable:
            out.append(f"![위젯 {index + 1}]({usable[index]})")
            used += 1
        else:
            text = widget_text(value)
            if text:
                out.append("\n".join("> " + line + "  " for line in text.split("\n")))
        index += 1
    return "\n\n".join(p for p in out if p.strip()), used, total


def split_images(markdown: str) -> list[tuple[str, str]]:
    """AFFiNE 업로드용: ("md", 글)과 ("image", 상대 경로) 조각으로 나눈다."""
    parts: list[tuple[str, str]] = []
    text: list[str] = []
    for line in markdown.split("\n"):
        match = _IMAGE.match(line.strip())
        if match:
            if "\n".join(text).strip():
                parts.append(("md", "\n".join(text).strip() + "\n"))
            text = []
            parts.append(("image", match[1]))
        else:
            text.append(line)
    if "\n".join(text).strip():
        parts.append(("md", "\n".join(text).strip() + "\n"))
    return parts
