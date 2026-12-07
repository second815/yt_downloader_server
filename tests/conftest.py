import pytest

from app.config import Config
from app.db import DB
from app.scheduler import Scheduler
from app.transcript import Transcript


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


def make_firefox_profile(root, rows):
    import sqlite3
    profile = root / "abc.default-release"
    profile.mkdir(parents=True)
    con = sqlite3.connect(profile / "cookies.sqlite")
    con.execute("CREATE TABLE moz_cookies (host TEXT, path TEXT, isSecure INT, expiry INT, name TEXT, value TEXT, originAttributes TEXT)")
    con.executemany("INSERT INTO moz_cookies VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return profile


@pytest.fixture(autouse=True)
def fake_firefox(tmp_path, monkeypatch):
    """테스트가 실제 Firefox 쿠키를 읽지 않게 한다."""
    import app.firefox
    root = tmp_path / "firefox-profiles"
    root.mkdir()
    monkeypatch.setattr(app.firefox, "PROFILES_DIR", root)
    return root


@pytest.fixture
def config(tmp_path):
    return Config(worker_token="test-worker-secret", data_dir=tmp_path,
                  min_gap_seconds=0, gap_jitter_seconds=0, ytdlp_auto_update=False,
                  chrome_profile_dir=tmp_path / "chrome-profile")


@pytest.fixture
def db(config, clock):
    database = DB(config.db_path, clock=clock)
    yield database
    database.close()


@pytest.fixture
def scheduler(config, db, clock):
    async def extract(url, cfg):
        return Transcript("제목 <&>", "채널", 3661, "ko", "[00:00] 자막입니다.")
    restarts = []

    def restarter():
        restarts.append(clock())
        return True, ""
    refreshes = []
    login_results = []

    async def login_checker(cfg):
        return login_results.pop(0) if login_results else (True, "정상")
    instance = Scheduler(config, db, clock=clock, jitter=lambda a, b: b, extractor=extract, restarter=restarter,
                         cookie_refresher=lambda: refreshes.append(clock()),
                         firefox_keeper=lambda: False, login_checker=login_checker, settle_seconds=0)
    instance.login_results = login_results
    instance.restarts, instance.cookie_refreshes = restarts, refreshes
    return instance


def ready(scheduler, url="https://youtu.be/abcdefghijk", site="chatgpt"):
    job, _ = scheduler.enqueue(url, site)
    return scheduler.db.update_job(job.id, status="ready", prompt="프롬프트 <&>", queue_key=scheduler.clock())
