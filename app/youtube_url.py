"""메시지 텍스트에서 YouTube 링크를 찾아 video_id로 바꾼다 (§7-3).

지원: youtu.be/ID, (www|m|music).youtube.com/watch?v=ID, /shorts/ID, /live/ID, /embed/ID, /v/ID,
youtube-nocookie.com/embed/ID. `si=`, `t=`, `feature=` 같은 파라미터는 무시한다. 스킴이 없어도 된다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# 공백/괄호/따옴표 전까지를 URL 후보로 본다.
_CANDIDATE_RE = re.compile(
    r"(?<![\w@./-])(?:https?://)?(?:[a-z0-9-]+\.)*(?:youtube\.com|youtube-nocookie\.com|youtu\.be)/[^\s<>\"'()\[\]{}]*",
    re.IGNORECASE,
)
_PATH_ID_RE = re.compile(r"^/(?:shorts|live|embed|v|e)/([A-Za-z0-9_-]{11})(?:[/?#]|$)")


@dataclass(frozen=True)
class VideoRef:
    video_id: str

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def parse_video_id(url: str) -> str | None:
    url = url.strip().rstrip(".,;:!?")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = parts.path or "/"

    if host == "youtu.be" or host.endswith(".youtu.be"):
        candidate = path.lstrip("/").split("/", 1)[0]
        return candidate if VIDEO_ID_RE.match(candidate) else None

    if not (host == "youtube.com" or host.endswith(".youtube.com")
            or host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com")):
        return None

    if path.rstrip("/") in ("/watch", "/watch_popup"):
        values = parse_qs(parts.query).get("v") or []
        for v in values:
            if VIDEO_ID_RE.match(v):
                return v
        return None

    m = _PATH_ID_RE.match(path)
    return m.group(1) if m else None


def extract_videos(text: str, extra_urls: list[str] | None = None) -> list[VideoRef]:
    """텍스트(+엔티티 URL)에서 중복 없이 순서대로 VideoRef를 뽑는다."""
    seen: set[str] = set()
    out: list[VideoRef] = []
    candidates = [m.group(0) for m in _CANDIDATE_RE.finditer(text or "")] + list(extra_urls or [])
    for cand in candidates:
        vid = parse_video_id(cand)
        if vid and vid not in seen:
            seen.add(vid)
            out.append(VideoRef(vid))
    return out
