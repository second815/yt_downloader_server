from aiohttp.test_utils import TestClient, TestServer
import pytest

from app.collect import summary_filename
from app.config import load_config
from app.scheduler import GoneError
from app.worker_api import create_app
from tests.conftest import ready


def handed_off(scheduler, url="https://youtu.be/abcdefghijk", site="chatgpt", conversation="https://chatgpt.com/c/abc-123"):
    job = ready(scheduler, url, site)
    lease = scheduler.next_job()
    scheduler.result(job.id, lease["lease_token"], {"status": "handed_off", "conversation_url": conversation})
    return scheduler.db.update_job(job.id, title="AI 반도체: 전망/리스크?", channel="경제 채널")


def drain(scheduler):
    notices = []
    while not scheduler.events.empty():
        notices.append(scheduler.events.get_nowait())
    return notices


def test_waits_before_first_collection_then_saves_markdown(scheduler, clock, config):
    scheduler.collector.next_task()  # 기능 도입 시점 기록
    clock.advance(1)
    job = handed_off(scheduler)
    drain(scheduler)
    assert scheduler.collector.next_task() is None
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    assert task["collect_id"] == job.id and task["conversation_id"] == "abc-123"
    assert scheduler.collector.next_task() is None  # 한 번에 한 건
    outcome = scheduler.collector.result(job.id, task["lease_token"],
                                         {"status": "ok", "markdown": "## 한 줄 요약\n내용", "complete": True, "source": "api"})
    assert outcome == "saved"
    saved = scheduler.db.get_job(job.id)
    assert saved.collect_status == "collected"
    path = config.summaries_dir / "경제 채널" / summary_filename(saved)
    assert saved.result_path == str(path)
    assert path.name.endswith("_경제 채널_AI 반도체 전망 리스크.md")
    text = path.read_text()
    assert text.startswith("---\ntitle: \"AI 반도체: 전망/리스크?\"")
    assert "conversation: \"https://chatgpt.com/c/abc-123\"" in text and text.endswith("## 한 줄 요약\n내용\n")
    assert any(str(path) in notice for notice in drain(scheduler))
    with pytest.raises(GoneError):
        scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "markdown": "x", "complete": True})
    clock.advance(10_000)
    assert scheduler.collector.next_task() is None


def test_still_generating_backs_off_and_unknown_completion_needs_two_equal_reads(scheduler, clock, config):
    job = handed_off(scheduler)
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    assert scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "markdown": "부분", "complete": False}) == "retry"
    assert scheduler.collector.next_task() is None
    clock.advance(300)
    task = scheduler.collector.next_task()
    assert scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "html": "<h2>요약</h2>", "complete": None}) == "recheck"
    clock.advance(120)
    task = scheduler.collector.next_task()
    assert scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "html": "<h2>요약</h2>", "complete": None}) == "saved"
    assert "## 요약" in open(scheduler.db.get_job(job.id).result_path).read()


def test_failures_give_up_with_notice_and_recollect_overwrites_same_file(scheduler, clock, config):
    scheduler.collector.next_task()
    clock.advance(1)
    job = handed_off(scheduler)
    drain(scheduler)
    clock.advance(config.collect_delay_seconds)
    for _ in range(6):
        task = scheduler.collector.next_task()
        scheduler.collector.result(job.id, task["lease_token"], {"status": "error", "detail": "HTTP 500"})
        clock.advance(3600)
    failed = scheduler.db.get_job(job.id)
    assert failed.collect_status == "failed" and "HTTP 500" in failed.collect_error
    assert any("회수 실패" in notice for notice in drain(scheduler))
    assert scheduler.collector.next_task() is None
    assert scheduler.collector.reset(job.id[:6]).collect_status is None
    task = scheduler.collector.next_task()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "markdown": "첫 본문", "complete": True})
    first = scheduler.db.get_job(job.id).result_path
    scheduler.collector.reset(job.id)
    task = scheduler.collector.next_task()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "markdown": "새 본문", "complete": True})
    assert scheduler.db.get_job(job.id).result_path == first
    assert open(first).read().endswith("새 본문\n")


def test_login_does_not_count_and_missing_conversation_fails_at_once(scheduler, clock, config):
    job = handed_off(scheduler)
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "login_required", "detail": "토큰 없음"})
    assert scheduler.db.get_job(job.id).collect_attempts == 0
    clock.advance(900)
    task = scheduler.collector.next_task()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "not_found", "detail": "HTTP 404"})
    assert scheduler.db.get_job(job.id).collect_status == "failed"


def test_backfill_sends_one_summary_notice_and_same_title_gets_distinct_file(scheduler, clock, config):
    old = [handed_off(scheduler, f"https://youtu.be/abcdefghij{c}", conversation=f"https://chatgpt.com/c/old-{c}") for c in "xy"]
    drain(scheduler)
    clock.advance(config.collect_delay_seconds)
    paths = []
    for _ in old:
        task = scheduler.collector.next_task()
        scheduler.collector.result(task["collect_id"], task["lease_token"], {"status": "ok", "markdown": "본문", "complete": True})
        paths.append(scheduler.db.get_job(task["collect_id"]).result_path)
    assert len(set(paths)) == 2
    notices = drain(scheduler)
    assert len(notices) == 1 and "저장 2건" in notices[0]
    assert scheduler.status()["collect"] == {"collected": 2}


def test_jobs_without_conversation_url_or_with_bad_url_are_skipped(scheduler, clock, config):
    job = handed_off(scheduler, conversation=None)
    clock.advance(config.collect_delay_seconds)
    assert scheduler.collector.next_task() is None
    scheduler.db.update_job(job.id, conversation_url="https://chatgpt.com/g/project")
    assert scheduler.collector.next_task() is None
    assert scheduler.db.get_job(job.id).collect_status == "failed"
    scheduler.collector.reset(job.id)
    scheduler.db.update_job(job.id, conversation_url="https://chatgpt.com/c/local-chatgpt%3A769e4160")
    assert scheduler.collector.next_task() is None
    assert "임시 주소" in scheduler.db.get_job(job.id).collect_error


def test_disabled_collection_and_summary_dir_setting(tmp_path):
    env = {"WORKER_TOKEN": "x" * 20, "SUMMARY_DIR": "~/notes/yt", "COLLECT_SUMMARIES": "0"}
    config = load_config(env=env)
    assert not config.collect_enabled
    assert str(config.summaries_dir).endswith("notes/yt") and config.summaries_dir.is_absolute()
    assert load_config(env={"WORKER_TOKEN": "x" * 20, "DATA_DIR": str(tmp_path)}).summaries_dir == tmp_path / "summaries"


async def test_collect_api_requires_lease(scheduler, clock, config):
    job = handed_off(scheduler)
    clock.advance(config.collect_delay_seconds)
    headers = {"X-Worker-Token": config.worker_token, "X-Worker-Protocol": "handoff-v1"}
    async with TestClient(TestServer(create_app(scheduler)), headers=headers) as client:
        task = await (await client.get("/api/collect/next")).json()
        assert (await client.get("/api/collect/next")).status == 204
        endpoint = f"/api/collect/{job.id}/result"
        body = {"status": "ok", "markdown": "본문", "complete": True}
        assert (await client.post(endpoint, json=body)).status == 410
        assert (await client.post(endpoint, json={"status": "bogus"}, headers={"X-Lease-Token": task["lease_token"]})).status == 400
        response = await client.post(endpoint, json=body, headers={"X-Lease-Token": task["lease_token"]})
        assert (await response.json())["outcome"] == "saved"


def test_existing_flat_files_move_into_channel_folders(scheduler, clock, config):
    job = handed_off(scheduler)
    config.summaries_dir.mkdir(parents=True, exist_ok=True)
    flat = config.summaries_dir / summary_filename(job)
    flat.write_text("본문")
    scheduler.db.update_job(job.id, result_path=str(flat), collect_status="collected")
    assert scheduler.collector.organize() == 1
    moved = config.summaries_dir / "경제 채널" / flat.name
    assert moved.read_text() == "본문" and not flat.exists()
    assert scheduler.db.get_job(job.id).result_path == str(moved)
    assert scheduler.collector.organize() == 0
