"""`.env` 로딩과 검증."""

from __future__ import annotations

import os
import shlex
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

SITES = ("chatgpt", "claude")
SITE_LABELS = {"chatgpt": "ChatGPT", "claude": "Claude"}

ROOT_DIR = Path(__file__).resolve().parent.parent


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    telegram_bot_token: str = ""
    allowed_chat_ids: frozenset[int] = frozenset()
    worker_token: str = ""
    worker_host: str = "127.0.0.1"  # §4: 127.0.0.1 바인드만 허용
    worker_port: int = 8765
    default_site: str = "chatgpt"
    fallback_site: str | None = None
    claude_backend: str = "web"
    chatgpt_start_url: str = "https://chatgpt.com/"
    claude_start_url: str = "https://claude.ai/new"
    min_gap_seconds: int = 0
    gap_jitter_seconds: int = 0
    daily_cap_per_site: int = 30
    job_timeout_seconds: int = 900
    lease_seconds: int = 1200
    quiet_hours: tuple[int, int] | None = None
    data_dir: Path = field(default_factory=lambda: ROOT_DIR / "data")
    rate_limit_cooldown_seconds: int = 3600
    extension_stale_seconds: int = 180
    extension_stale_repeat_seconds: int = 21600  # 확장 끊김 알림 반복 주기 (기본 6시간)
    chrome_auto_restart: bool = True  # 확장이 응답하지 않으면 작업용 Chrome을 자동 재시작
    login_retry_seconds: int = 900  # 로그인/사람 확인으로 멈추면 이 간격부터 늘려가며 자동 재시도 (0: 끔)
    chrome_profile_dir: Path = field(default_factory=lambda: Path.home() / "Library/Application Support/ytsum-chrome")
    subtitle_wait_seconds: int = 60  # 자막 없는 영상은 이 간격으로 자막이 생길 때까지 다시 확인
    subtitle_wait_hours: int = 24  # 자막 대기 최대 시간 (0: 무제한)
    ytdlp_cookies_browser: str | None = "firefox"
    ytdlp_sub_langs: str = "ko.*,en.*,.*-orig"
    ytdlp_extra_args: tuple[str, ...] = ()
    ytdlp_auto_update: bool = True
    claude_cli_path: str = "claude"
    claude_cli_model: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ytsum.db"

    @property
    def summaries_dir(self) -> Path:
        return self.data_dir / "summaries"

    @property
    def transcripts_dir(self) -> Path:
        return self.data_dir / "transcripts"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def start_url(self, site: str) -> str:
        return self.chatgpt_start_url if site == "chatgpt" else self.claude_start_url

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.summaries_dir, self.transcripts_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)


def _int(env: dict, key: str, default: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ConfigError(f"{key}는 정수여야 합니다: {raw!r}") from e


def _site(env: dict, key: str, default: str | None) -> str | None:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    if raw not in SITES:
        raise ConfigError(f"{key}는 {'|'.join(SITES)} 중 하나여야 합니다: {raw!r}")
    return raw


def parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        a, b = raw.split("-", 1)
        start, end = int(a), int(b)
    except ValueError as e:
        raise ConfigError(f"QUIET_HOURS 형식은 HH-HH 입니다: {raw!r}") from e
    if not (0 <= start <= 23 and 0 <= end <= 24) or start == end:
        raise ConfigError(f"QUIET_HOURS 범위가 잘못됐습니다: {raw!r}")
    return start, end


def load_config(env_file: str | os.PathLike | None = None, *, env: dict | None = None,
                require_telegram: bool = False) -> Config:
    """환경변수(+ .env)를 읽어 Config를 만든다.

    `env`를 주면 os.environ 대신 그 dict만 쓴다(테스트용).
    """
    if env is None:
        load_dotenv(env_file or ROOT_DIR / ".env", override=False)
        env = dict(os.environ)

    chat_ids: set[int] = set()
    for part in (env.get("ALLOWED_CHAT_IDS") or "").replace(" ", "").split(","):
        if part:
            try:
                chat_ids.add(int(part))
            except ValueError as e:
                raise ConfigError(f"ALLOWED_CHAT_IDS에 숫자가 아닌 값: {part!r}") from e

    data_dir = Path((env.get("DATA_DIR") or "").strip() or ROOT_DIR / "data")
    if not data_dir.is_absolute():
        data_dir = (ROOT_DIR / data_dir).resolve()

    backend = (env.get("CLAUDE_BACKEND") or "web").strip().lower()
    if backend != "web":
        raise ConfigError("요약 요청 전달 방식은 CLAUDE_BACKEND=web만 지원합니다")

    cookies = (env.get("YTDLP_COOKIES_BROWSER", "firefox") or "").strip() or None
    try:
        extra_args = tuple(shlex.split(env.get("YTDLP_EXTRA_ARGS") or ""))
    except ValueError as exc:
        raise ConfigError(f"YTDLP_EXTRA_ARGS 인용부호를 확인하세요: {exc}") from exc

    cfg = Config(
        telegram_bot_token=(env.get("TELEGRAM_BOT_TOKEN") or "").strip(),
        allowed_chat_ids=frozenset(chat_ids),
        worker_token=(env.get("WORKER_TOKEN") or "").strip(),
        worker_port=_int(env, "WORKER_PORT", 8765),
        default_site=_site(env, "DEFAULT_SITE", "chatgpt") or "chatgpt",
        fallback_site=_site(env, "FALLBACK_SITE", None),
        claude_backend=backend,
        chatgpt_start_url=(env.get("CHATGPT_START_URL") or "").strip() or "https://chatgpt.com/",
        claude_start_url=(env.get("CLAUDE_START_URL") or "").strip() or "https://claude.ai/new",
        min_gap_seconds=_int(env, "MIN_GAP_SECONDS", 0),
        gap_jitter_seconds=_int(env, "GAP_JITTER_SECONDS", 0),
        daily_cap_per_site=_int(env, "DAILY_CAP_PER_SITE", 30),
        job_timeout_seconds=_int(env, "JOB_TIMEOUT_SECONDS", 900),
        lease_seconds=_int(env, "LEASE_SECONDS", 1200),
        quiet_hours=parse_quiet_hours(env.get("QUIET_HOURS") or ""),
        data_dir=data_dir,
        rate_limit_cooldown_seconds=_int(env, "RATE_LIMIT_COOLDOWN_SECONDS", 3600),
        extension_stale_seconds=_int(env, "EXTENSION_STALE_SECONDS", 180),
        extension_stale_repeat_seconds=_int(env, "EXTENSION_STALE_REPEAT_SECONDS", 21600),
        chrome_auto_restart=(env.get("CHROME_AUTO_RESTART") or "1").strip().lower() not in ("0", "false", "no"),
        login_retry_seconds=_int(env, "LOGIN_RETRY_SECONDS", 900),
        chrome_profile_dir=Path((env.get("YTSUM_CHROME_PROFILE") or "").strip()
                                or Path.home() / "Library/Application Support/ytsum-chrome").expanduser(),
        subtitle_wait_seconds=_int(env, "SUBTITLE_WAIT_SECONDS", 60),
        subtitle_wait_hours=_int(env, "SUBTITLE_WAIT_HOURS", 24),
        ytdlp_cookies_browser=cookies,
        ytdlp_sub_langs=(env.get("YTDLP_SUB_LANGS") or "").strip() or "ko.*,en.*,.*-orig",
        ytdlp_extra_args=extra_args,
        ytdlp_auto_update=(env.get("YTDLP_AUTO_UPDATE") or "1").strip().lower() not in ("0", "false", "no", ""),
        claude_cli_path=(env.get("CLAUDE_CLI_PATH") or "").strip() or "claude",
        claude_cli_model=(env.get("CLAUDE_CLI_MODEL") or "").strip() or None,
    )

    if not cfg.worker_token or cfg.worker_token == "change-me-long-random":
        raise ConfigError("WORKER_TOKEN을 긴 무작위 문자열로 설정하세요 (예: openssl rand -hex 24)")
    if require_telegram:
        if not cfg.telegram_bot_token:
            raise ConfigError("TELEGRAM_BOT_TOKEN이 비어 있습니다")
        if not cfg.allowed_chat_ids:
            raise ConfigError("ALLOWED_CHAT_IDS가 비어 있습니다")
    if cfg.lease_seconds < 120:
        raise ConfigError("LEASE_SECONDS는 120초 이상이어야 합니다 (heartbeat 주기 30초)")
    if not 1 <= cfg.worker_port <= 65535:
        raise ConfigError("WORKER_PORT는 1~65535 범위여야 합니다")
    for key in ("min_gap_seconds", "gap_jitter_seconds", "login_retry_seconds", "subtitle_wait_hours"):
        if getattr(cfg, key) < 0:
            raise ConfigError(f"{key}는 0 이상이어야 합니다")
    for key in ("daily_cap_per_site", "job_timeout_seconds", "rate_limit_cooldown_seconds", "extension_stale_seconds"):
        if getattr(cfg, key) <= 0:
            raise ConfigError(f"{key}는 양수여야 합니다")
    if cfg.subtitle_wait_seconds < 30:
        raise ConfigError("SUBTITLE_WAIT_SECONDS는 30초 이상이어야 합니다")
    for site, host in (("chatgpt", "chatgpt.com"), ("claude", "claude.ai")):
        try:
            parsed = urlsplit(cfg.start_url(site))
            invalid = parsed.scheme != "https" or parsed.hostname != host or parsed.username or parsed.password or parsed.port
        except ValueError:
            invalid = True
        if invalid:
            raise ConfigError(f"{site.upper()}_START_URL은 https://{host}/ 주소여야 합니다")
    return cfg
