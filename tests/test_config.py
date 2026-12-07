import pytest

from app.config import ConfigError, load_config, parse_quiet_hours


def test_headless_configuration():
    cfg = load_config(env={"WORKER_TOKEN": "random-test", "YTDLP_COOKIES_BROWSER": "", "QUIET_HOURS": "23-07"})
    assert cfg.quiet_hours == (23, 7)
    assert cfg.ytdlp_cookies_browser is None
    with pytest.raises(ConfigError):
        load_config(env={"WORKER_TOKEN": "random-test"}, require_telegram=True)


@pytest.mark.parametrize("values", [{"WORKER_TOKEN": ""}, {"WORKER_TOKEN": "change-me-long-random"},
    {"WORKER_PORT": "0"}, {"DAILY_CAP_PER_SITE": "-1"}, {"LEASE_SECONDS": "30"},
    {"CHATGPT_START_URL": "https://evil.test/"}, {"DEFAULT_SITE": "bad"}, {"MIN_GAP_SECONDS": "-1"},
    {"YTDLP_EXTRA_ARGS": "'"}, {"CLAUDE_START_URL": "https://claude.ai:bad/"}])
def test_reject_bad_configuration(values):
    with pytest.raises(ConfigError):
        load_config(env={"WORKER_TOKEN": "random-test", **values})


@pytest.mark.parametrize("value", ["24-07", "02-02", "oops"])
def test_bad_quiet_hours(value):
    with pytest.raises(ConfigError):
        parse_quiet_hours(value)
