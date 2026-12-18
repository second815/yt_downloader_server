import asyncio
from datetime import datetime

import pytest

from app.db import DB
from app.scheduler import GoneError, Scheduler
from tests.conftest import ready


def complete(scheduler, assignment):
    scheduler.result(assignment["job_id"], assignment["lease_token"], {
        "status": "handed_off",
        "conversation_url": "https://chatgpt.com/c/test" if assignment["site"] == "chatgpt" else "https://claude.ai/chat/test"})


async def test_pipeline_ends_on_handoff_without_summary_or_cache(scheduler, db):
    job, kind = scheduler.enqueue("https://youtu.be/abcdefghijk", chat_id=123, status_msg_id=1)
    assert kind == "created"
    await scheduler.tick()
    await scheduler._extract_task
    job = db.get_job(job.id)
    assert job.status == "ready" and "[자막 원문]" in job.prompt
    assignment = scheduler.next_job()
    assert assignment["job_id"] == job.id and scheduler.next_job() is None
    scheduler.heartbeat(job.id, assignment["lease_token"], "generating", 123)
    complete(scheduler, assignment)
    complete(scheduler, assignment)  # HTTP 성공 응답 유실 뒤 재전송
    done = db.get_job(job.id)
    assert done.status == "handed_off" and done.result_path is None
    assert done.result_html is None and done.result_text is None
    assert done.conversation_url == "https://chatgpt.com/c/test"
    assert not list(scheduler.config.summaries_dir.glob("*.md"))
    same, kind = scheduler.enqueue(job.url)
    assert kind == "created" and same.id != job.id
    redone, kind = scheduler.enqueue(job.url, force=True)
    assert kind == "merged" and redone.id == same.id


def test_merge_and_cli_connections(config, scheduler, db):
    one, _ = scheduler.enqueue("https://youtu.be/abcdefghijk", chat_id=1)
    other_db = DB(config.db_path)
    try:
        other = Scheduler(config, other_db)
        two, kind = other.enqueue(one.url, chat_id=2)
        assert kind == "merged" and one.id == two.id and len(db.subscribers(one.id)) == 2
    finally:
        other_db.close()


def test_pause_gap_cap_and_single_assignment(scheduler, config, db, clock):
    config.min_gap_seconds, config.gap_jitter_seconds, config.daily_cap_per_site = 60, 60, 1
    first = ready(scheduler)
    ready(scheduler, "https://youtu.be/12345678901")
    scheduler.pause()
    assert scheduler.next_job() is None
    scheduler.resume()
    assignment = scheduler.next_job()
    assert scheduler.next_job() is None
    complete(scheduler, assignment)
    assert scheduler.next_job() is None
    clock.advance(121)
    assert scheduler.next_job() is None  # daily cap
    clock.advance(86400)
    assert scheduler.next_job() is not None


def test_quiet_hours_cross_midnight(scheduler, config, clock):
    ready(scheduler)
    config.quiet_hours = (23, 7)
    clock.now = datetime.now().replace(hour=2, minute=0, second=0).timestamp()
    assert scheduler.next_job() is None
    clock.advance(6 * 3600)
    assert scheduler.next_job() is not None


@pytest.mark.parametrize("status", ["login_required", "challenge"])
def test_login_challenge_pauses_and_refunds(scheduler, db, status):
    job = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.result(job.id, assignment["lease_token"], {"status": status, "detail": "로그인 필요"})
    assert scheduler.status()["paused"]
    assert db.get_job(job.id).status == "ready" and db.get_job(job.id).attempts == 0
    assert db.count_assignments("chatgpt", 0) == 0
    assert scheduler.next_job() is None
    scheduler.resume()
    assert scheduler.next_job()["job_id"] == job.id


def test_cooldown_and_fallback(scheduler, config, db, clock):
    config.fallback_site = "claude"
    job = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.result(job.id, assignment["lease_token"], {"status": "rate_limited", "detail": "Try again in 2 hours"})
    assert scheduler.status()["cooldowns"]["chatgpt"] == clock() + 7200
    assert db.get_job(job.id).origin_site == "chatgpt"
    assert scheduler.next_job()["site"] == "claude"


@pytest.mark.parametrize("status", ["timeout", "error"])
def test_retry_once_then_fail(scheduler, db, status):
    job = ready(scheduler)
    one = scheduler.next_job()
    scheduler.result(job.id, one["lease_token"], {"status": status, "detail": "sent: 실패"})
    two = scheduler.next_job()
    assert one["lease_token"] != two["lease_token"]
    with pytest.raises(GoneError):
        complete(scheduler, one)
    scheduler.result(job.id, two["lease_token"], {"status": status, "detail": "sent: 실패"})
    assert db.get_job(job.id).status == "failed"


async def test_expired_lease_retry_then_failure(scheduler, db, clock, config):
    job = ready(scheduler)
    first = scheduler.next_job()
    clock.advance(config.lease_seconds + 1)
    with pytest.raises(GoneError):
        scheduler.heartbeat(job.id, first["lease_token"], "generating")
    await scheduler.tick()
    assert db.get_job(job.id).status == "ready"
    second = scheduler.next_job()
    clock.advance(config.lease_seconds + 1)
    await scheduler.tick()
    assert db.get_job(job.id).status == "failed"


def test_cancel_blocks_next_until_old_worker_ack(scheduler, db):
    job = ready(scheduler)
    ready(scheduler, "https://youtu.be/12345678901")
    assignment = scheduler.next_job()
    assert scheduler.cancel(job.id[:4])
    assert scheduler.next_job() is None
    with pytest.raises(GoneError):
        scheduler.heartbeat(job.id, assignment["lease_token"], "sent")
    assert db.get_job(job.id).status == "canceled"
    assert scheduler.next_job() is not None


async def test_cancel_during_extraction_does_not_resurrect(scheduler, db):
    gate = asyncio.Event()
    real_extract = scheduler.extractor
    async def delayed(url, cfg):
        await gate.wait()
        return await real_extract(url, cfg)
    scheduler.extractor = delayed
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    await scheduler.tick()
    scheduler.cancel(job.id)
    gate.set()
    await scheduler._extract_task
    assert db.get_job(job.id).status == "canceled"


async def test_stale_extension_alerts_repeats_and_recovers(scheduler, clock, config):
    config.chrome_auto_restart = False
    ready(scheduler)
    clock.advance(config.extension_stale_seconds + 1)
    await scheduler.tick()
    await scheduler.tick()
    assert scheduler.events.qsize() == 1
    assert "작업용 Chrome 프로필이 없음" in scheduler.events.get_nowait()
    # 끊김이 계속되면 반복 주기마다 다시 알린다.
    clock.advance(config.extension_stale_repeat_seconds - 1)
    await scheduler.tick()
    assert scheduler.events.qsize() == 0
    clock.advance(2)
    await scheduler.tick()
    assert scheduler.events.qsize() == 1
    scheduler.events.get_nowait()
    # 다시 연결되면 복구 알림 1회, 이후 새 끊김은 즉시 알림
    assert scheduler.next_job(busy=True) is None
    assert "다시 연결" in scheduler.events.get_nowait()
    assert scheduler.next_job(busy=True) is None
    assert scheduler.events.qsize() == 0
    clock.advance(config.extension_stale_seconds + 1)
    await scheduler.tick()
    assert scheduler.events.qsize() == 1


async def test_stale_extension_restarts_chrome_before_alerting(scheduler, clock, config):
    from app.scheduler import CHROME_RESTART_GAP
    ready(scheduler)
    clock.advance(config.extension_stale_seconds + 1)
    await scheduler.tick()
    await scheduler.tick()
    # 1차: 조용히 재시작하고 결과를 기다린다
    assert len(scheduler.restarts) == 1 and scheduler.events.qsize() == 0
    clock.advance(CHROME_RESTART_GAP)
    await scheduler.tick()
    assert len(scheduler.restarts) == 2 and scheduler.events.qsize() == 0
    clock.advance(CHROME_RESTART_GAP)
    await scheduler.tick()
    # 2회 재시작으로도 안 되면 그때 알린다
    assert len(scheduler.restarts) == 2
    text = scheduler.events.get_nowait()
    assert "자동으로 2회 재시작" in text
    await scheduler.tick()
    assert scheduler.events.qsize() == 0 and len(scheduler.restarts) == 2
    # 반복 알림 때 한 번 더 재시작
    clock.advance(config.extension_stale_repeat_seconds)
    await scheduler.tick()
    assert scheduler.events.qsize() == 1 and len(scheduler.restarts) == 3
    scheduler.events.get_nowait()
    # 복구되면 재시작 횟수가 초기화된다
    scheduler.next_job(busy=True)
    assert "다시 연결" in scheduler.events.get_nowait()
    assert scheduler.db.get_state("chrome_restart") is None


async def test_silent_recovery_after_restart_sends_no_message(scheduler, clock, config):
    ready(scheduler)
    clock.advance(config.extension_stale_seconds + 1)
    await scheduler.tick()
    assert len(scheduler.restarts) == 1
    clock.advance(40)
    scheduler.next_job(busy=True)
    assert scheduler.events.qsize() == 0
    assert scheduler.db.get_state("chrome_restart") is None


async def test_removed_extension_alerts_immediately_without_restart(scheduler, clock, config):
    import json
    default = config.chrome_profile_dir / "Default"
    default.mkdir(parents=True)
    (default / "Secure Preferences").write_text(json.dumps({"extensions": {"settings": {}}}))
    ready(scheduler)
    clock.advance(config.extension_stale_seconds + 1)
    await scheduler.tick()
    await scheduler.tick()
    assert scheduler.restarts == []
    text = scheduler.events.get_nowait()
    assert "제거됨" in text and "재시작했지만" not in text
    assert scheduler.events.qsize() == 0


async def test_old_extension_code_triggers_one_restart_not_a_loop(scheduler, clock, db):
    from app.scheduler import CHROME_RESTART_GAP
    ready(scheduler)
    for _ in range(3):
        db.set_state("worker_update_required", True)
        scheduler.next_job(busy=True)
        await scheduler.tick()
        clock.advance(30)
    assert len(scheduler.restarts) == 1
    clock.advance(CHROME_RESTART_GAP)
    scheduler.next_job(busy=True)
    await scheduler.tick()
    assert len(scheduler.restarts) == 2
    clock.advance(CHROME_RESTART_GAP)
    await scheduler.tick()
    assert len(scheduler.restarts) == 2


async def test_login_pause_retries_automatically_with_backoff(scheduler, db, clock, config):
    job = ready(scheduler)
    lease = scheduler.next_job()["lease_token"]
    scheduler.result(job.id, lease, {"status": "login_required", "detail": "로그인이 필요합니다"})
    assert scheduler.status()["paused"]
    assert "15분 뒤 자동" in scheduler.events.get_nowait()
    assert "자동 재시도" in scheduler.blocking_reason()
    clock.advance(config.login_retry_seconds - 1)
    await scheduler.tick()
    assert scheduler.next_job() is None
    clock.advance(1)
    await scheduler.tick()
    lease = scheduler.next_job()["lease_token"]
    # 다시 실패하면 간격을 두 배로, 중간 실패는 조용히
    scheduler.result(job.id, lease, {"status": "login_required", "detail": "로그인이 필요합니다"})
    assert scheduler.events.qsize() == 0
    clock.advance(config.login_retry_seconds * 2 - 1)
    await scheduler.tick()
    assert scheduler.status()["paused"]
    clock.advance(1)
    await scheduler.tick()
    lease = scheduler.next_job()["lease_token"]
    scheduler.result(job.id, lease, {"status": "handed_off", "conversation_url": None})
    assert "자동 재시도로 다시 전달" in scheduler.events.get_nowait()
    assert db.get_state("auto_resume") is None and db.get_state("last_error") is None


async def test_manual_pause_is_never_auto_resumed(scheduler, db, clock, config):
    job = ready(scheduler)
    lease = scheduler.next_job()["lease_token"]
    scheduler.result(job.id, lease, {"status": "challenge", "detail": "확인 화면"})
    scheduler.pause()
    clock.advance(100000)
    await scheduler.tick()
    assert scheduler.status()["paused"]


def test_blocking_reason_explains_waiting(scheduler, clock, config, db):
    ready(scheduler)
    assert "연결 기록 없음" in scheduler.blocking_reason()
    scheduler.next_job(busy=True)
    assert scheduler.blocking_reason() == ""
    db.set_state("cooldown:chatgpt", clock() + 600)
    assert "쿨다운" in scheduler.blocking_reason()
    scheduler.pause("로그인 필요")
    assert "로그인 필요" in scheduler.blocking_reason()


def test_input_rejected_has_no_retry(scheduler, db):
    job = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.result(job.id, assignment["lease_token"], {"status": "input_rejected", "detail": "too long"})
    assert db.get_job(job.id).status == "failed"


def test_persisted_pause_and_transcript_recovery(config, db):
    job = db.create_job(video_id="abcdefghijk", url="https://youtu.be/abcdefghijk", site="chatgpt")
    db.update_job(job.id, status="transcribing")
    Scheduler(config, db).pause("확인 필요")
    reopened = DB(config.db_path)
    try:
        assert reopened.reset_stale_transcribing() == 1
        assert reopened.get_job(job.id).status == "queued"
        assert Scheduler(config, reopened).status()["paused"]
    finally:
        reopened.close()


async def test_handoff_releases_queue_and_late_errors_cannot_retry(scheduler, db, clock):
    first = ready(scheduler)
    second = ready(scheduler, "https://youtu.be/12345678901")
    assignment = scheduler.next_job()
    complete(scheduler, assignment)
    next_assignment = scheduler.next_job()
    assert next_assignment["job_id"] == second.id
    assert scheduler.heartbeat(first.id, assignment["lease_token"], "generating") is True
    scheduler.result(first.id, assignment["lease_token"], {"status": "error", "detail": "tab closed"})
    clock.advance(scheduler.config.lease_seconds + 1)
    await scheduler.tick()
    assert db.get_job(first.id).status == "handed_off"
    assert db.get_job(first.id).attempts == 1


def test_legacy_result_body_is_discarded(scheduler, db):
    job = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.result(job.id, assignment["lease_token"], {"status": "ok", "html": "<p>private answer</p>", "text": "private answer"})
    done = db.get_job(job.id)
    assert done.status == "handed_off"
    assert (done.result_html, done.result_text, done.result_path) == (None, None, None)


def test_migrate_already_sent_and_unsent_jobs_once(scheduler, db):
    first = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.heartbeat(first.id, assignment["lease_token"], "generating")
    db.add_subscriber(first.id, 123, 1)
    db.conn.execute("UPDATE subscribers SET delivered=1")
    assert scheduler.migrate_handoff_workflow() == [first.id]
    assert db.get_job(first.id).status == "handed_off"
    assert db.subscribers(first.id)[0].delivered == 0
    assert scheduler.migrate_handoff_workflow() == []


def test_unsent_lease_is_requeued_during_migration(scheduler, db):
    job = ready(scheduler)
    scheduler.next_job()
    scheduler.migrate_handoff_workflow()
    assert db.get_job(job.id).status == "ready"
    assert db.get_job(job.id).attempts == 0
    assert db.count_assignments("chatgpt", 0) == 0


def test_legacy_send_click_alone_cannot_migrate_to_success(scheduler, db):
    job = ready(scheduler)
    assignment = scheduler.next_job()
    scheduler.heartbeat(job.id, assignment["lease_token"], "sent")
    assert scheduler.migrate_handoff_workflow() == []
    assert db.get_job(job.id).status == "failed"


def test_temporary_local_chatgpt_url_is_not_recorded(scheduler, db):
    job = ready(scheduler)
    lease = scheduler.next_job()["lease_token"]
    scheduler.result(job.id, lease, {"status": "handed_off",
                                     "conversation_url": "https://chatgpt.com/c/local-chatgpt%3A769e4160"})
    assert db.get_job(job.id).status == "handed_off" and db.get_job(job.id).conversation_url is None


async def _extract_once(scheduler):
    await scheduler.tick()
    if scheduler._extract_task:
        await scheduler._extract_task


async def test_expired_youtube_cookies_refresh_firefox_and_retry(scheduler, db, clock):
    from app.transcript import Transcript, TranscriptError
    outcomes = [TranscriptError("YouTube 쿠키가 만료됐습니다.", kind="cookies", retry_after=120)] * 2

    async def extract(url, cfg):
        if outcomes:
            raise outcomes.pop(0)
        return Transcript("제목", "채널", 60, "ko", "[00:00] 자막")
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "queued" and "자동 재시도" in db.get_job(job.id).error
    assert "다시 보낼 필요 없습니다" in scheduler.events.get_nowait()
    assert len(scheduler.cookie_refreshes) == 1
    clock.advance(119)
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "queued" and len(scheduler.cookie_refreshes) == 1
    clock.advance(1)
    await _extract_once(scheduler)
    # 두 번째 실패는 조용히, 간격은 두 배
    assert scheduler.events.qsize() == 0 and len(scheduler.cookie_refreshes) == 2
    clock.advance(240)
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "ready"
    assert "자동 재시도로 성공" in scheduler.events.get_nowait()
    assert db.get_state(f"extract_retry:{job.id}") is None


async def test_retry_limit_then_fails_with_login_hint(scheduler, db, clock):
    from app.transcript import TranscriptError

    async def extract(url, cfg):
        raise TranscriptError("YouTube 쿠키가 만료됐습니다.", kind="cookies", retry_after=120)
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    for _ in range(4):
        await _extract_once(scheduler)
        clock.advance(10000)
    current = db.get_job(job.id)
    assert current.status == "failed" and "다시 로그인" in current.error
    assert len(scheduler.cookie_refreshes) == 3


async def test_live_video_waits_for_captions(scheduler, db, clock):
    from app.transcript import TranscriptError

    async def extract(url, cfg):
        raise TranscriptError("라이브 직후", kind="live", retry_after=60)
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "queued" and scheduler.cookie_refreshes == []
    assert db.get_state(f"extract_retry:{job.id}")["at"] == clock() + 60
    # 다른 영상은 기다리지 않고 먼저 처리된다
    other, _ = scheduler.enqueue("https://youtu.be/bbbbbbbbbbb")
    await _extract_once(scheduler)
    assert db.get_job(other.id).status == "queued"  # 같은 추출기라 실패하지만 먼저 시도됐다
    assert db.get_state(f"extract_retry:{other.id}")
    assert scheduler.cancel(job.id) and db.get_state(f"extract_retry:{job.id}") is None


async def test_missing_captions_polled_every_minute_until_they_appear(scheduler, db, clock):
    from app.transcript import Transcript, TranscriptError
    misses = [0]

    async def extract(url, cfg):
        if misses[0] < 5:
            misses[0] += 1
            raise TranscriptError("사용 가능한 자막이 아직 없습니다", kind="no_subs", retry_after=60)
        return Transcript("제목", "채널", 60, "ko", "[00:00] 자막")
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "queued" and "자막 대기 1회째" in db.get_job(job.id).error
    notice = scheduler.events.get_nowait()
    assert "1분마다" in notice and "최대 24시간" in notice and f"/cancel {job.id}" in notice
    clock.advance(59)
    await _extract_once(scheduler)
    assert misses[0] == 1  # 1분이 지나기 전에는 다시 확인하지 않는다
    for _ in range(4):
        clock.advance(60)
        await _extract_once(scheduler)
    assert misses[0] == 5 and scheduler.events.qsize() == 0  # 알림은 처음 한 번만
    clock.advance(60)
    await _extract_once(scheduler)
    assert db.get_job(job.id).status == "ready"
    assert "자동 재시도로 성공" in scheduler.events.get_nowait()
    assert db.get_state(f"extract_retry:{job.id}") is None


async def test_caption_wait_gives_up_after_limit(scheduler, db, clock, config):
    from app.transcript import TranscriptError
    config.subtitle_wait_hours = 1

    async def extract(url, cfg):
        raise TranscriptError("사용 가능한 자막이 아직 없습니다", kind="no_subs", retry_after=60)
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    for _ in range(60):
        await _extract_once(scheduler)
        clock.advance(60)
    assert db.get_job(job.id).status == "queued"
    await _extract_once(scheduler)
    current = db.get_job(job.id)
    assert current.status == "failed" and "1시간 동안 기다렸지만" in current.error


async def test_caption_wait_unlimited_and_survives_transient_error(scheduler, db, clock, config):
    from app.transcript import TranscriptError
    config.subtitle_wait_hours = 0
    errors = [TranscriptError("일시 오류", kind="transient", retry_after=300)]

    async def extract(url, cfg):
        if errors and clock() > 1_800_000_000 + 3 * 86400:
            raise errors.pop()
        raise TranscriptError("사용 가능한 자막이 아직 없습니다", kind="no_subs", retry_after=60)
    scheduler.extractor = extract
    job, _ = scheduler.enqueue("https://youtu.be/abcdefghijk")
    await _extract_once(scheduler)
    assert "취소할 때까지" in scheduler.events.get_nowait()
    clock.advance(3 * 86400 + 60)
    await _extract_once(scheduler)  # 일시 오류: 1회째로 세고 5분 뒤
    state = db.get_state(f"extract_retry:{job.id}")
    assert state["kind"] == "transient" and state["count"] == 1 and state["at"] == clock() + 300
    clock.advance(300)
    await _extract_once(scheduler)  # 다시 자막 없음: 알림 없이 1분 간격 대기를 이어간다
    assert db.get_job(job.id).status == "queued"
    assert db.get_state(f"extract_retry:{job.id}")["at"] == clock() + 60
    assert "다시 시도합니다" in scheduler.events.get_nowait() and scheduler.events.qsize() == 0


async def test_youtube_login_check_refreshes_firefox_before_alerting(scheduler, db, clock):
    from app.scheduler import YOUTUBE_LOGIN_CHECK_GAP
    # 1회차: 첫 점검 실패 → 새로고침 후 재점검 성공 → 알림 없음
    scheduler.login_results[:] = [(False, "쿠키가 회전돼 무효"), (True, "정상")]
    await scheduler.tick()
    await scheduler._login_task
    assert len(scheduler.cookie_refreshes) == 1 and scheduler.events.qsize() == 0
    # 주기 전에는 다시 점검하지 않음
    await scheduler.tick()
    assert scheduler._login_task.done() and len(scheduler.cookie_refreshes) == 1
    # 2회차: 새로고침해도 실패 → 한 번만 알림
    clock.advance(YOUTUBE_LOGIN_CHECK_GAP)
    scheduler.login_results[:] = [(False, "로그인되지 않음"), (False, "로그인되지 않음")]
    await scheduler.tick()
    await scheduler._login_task
    assert "YouTube 로그인이 풀린" in scheduler.events.get_nowait()
    clock.advance(YOUTUBE_LOGIN_CHECK_GAP)
    scheduler.login_results[:] = [(False, "x"), (False, "x")]
    await scheduler.tick()
    await scheduler._login_task
    assert scheduler.events.qsize() == 0
    # 복구되면 알림
    clock.advance(YOUTUBE_LOGIN_CHECK_GAP)
    await scheduler.tick()
    await scheduler._login_task
    assert "다시 정상" in scheduler.events.get_nowait()


async def test_unknown_login_check_result_does_not_alert(scheduler):
    scheduler.login_results[:] = [(None, "네트워크")]
    await scheduler.tick()
    assert await scheduler._login_task is None
    assert scheduler.cookie_refreshes == [] and scheduler.events.qsize() == 0


async def test_firefox_is_relaunched_periodically(scheduler, clock):
    from app.scheduler import FIREFOX_CHECK_GAP
    calls = []
    scheduler.firefox_keeper = lambda: calls.append(clock()) or True
    await scheduler.tick()
    await scheduler.tick()
    assert len(calls) == 1
    clock.advance(FIREFOX_CHECK_GAP)
    await scheduler.tick()
    assert len(calls) == 2
