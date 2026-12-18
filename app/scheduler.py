"""순차 작업 배정, 추출, lease, 속도 제한과 복구."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import uuid
from datetime import datetime
from urllib.parse import urlsplit

from . import chrome, doctor, firefox
from .affine import AffineUploader
from .collect import Collector
from .config import Config, SITES
from .db import ACTIVE_STATUSES, ASSIGNED, CANCELED, HANDED_OFF, FAILED, QUEUED, READY, TRANSCRIBING, DB, Job
from .prompt import build_prompt
from .transcript import TranscriptError, check_youtube_login, get_transcript
from .youtube_url import VideoRef, parse_video_id

log = logging.getLogger(__name__)
CHROME_RESTART_GAP = 300  # 자동 재시작 후 결과를 기다리는 시간
CHROME_RESTART_MAX = 2  # 연속 자동 재시작 횟수. 넘으면 Telegram으로 알린다
LOGIN_RETRY_MAX = 21600
# 자막 추출 자동 재시도 횟수: 쿠키 회전(2→4→8분), 일시 오류(5→10→20분)
EXTRACT_RETRY_LIMIT = {"cookies": 3, "transient": 3}
# 자막이 아직 없는 영상: 횟수 대신 SUBTITLE_WAIT_SECONDS 간격, SUBTITLE_WAIT_HOURS 동안 다시 확인
SUBTITLE_WAIT_KINDS = {"live", "no_subs"}
FIREFOX_CHECK_GAP = 600  # Firefox가 꺼졌는지 확인하는 주기
YOUTUBE_LOGIN_CHECK_GAP = 21600  # Firefox의 YouTube 로그인 점검 주기  # 로그인 자동 재시도 최대 간격
RESULT_STATUSES = {"handed_off", "ok", "login_required", "challenge", "rate_limited", "input_rejected", "timeout", "error"}


class GoneError(ValueError):
    pass


class Scheduler:
    def __init__(self, config: Config, db: DB, *, clock=time.time, jitter=random.uniform, extractor=get_transcript,
                 restarter=chrome.restart_chrome, cookie_refresher=firefox.refresh_youtube,
                 firefox_keeper=firefox.ensure_running, login_checker=check_youtube_login, settle_seconds=90):
        self.config, self.db = config, db
        self.clock, self.jitter, self.extractor = clock, jitter, extractor
        self.restarter = restarter
        self.cookie_refresher = cookie_refresher
        self.firefox_keeper, self.login_checker, self.settle_seconds = firefox_keeper, login_checker, settle_seconds
        self._login_task: asyncio.Task | None = None
        self.events: asyncio.Queue[str] = asyncio.Queue()
        self._extract_task: asyncio.Task | None = None
        self.updating_ytdlp = False
        self._started_at = clock()
        self.collector = Collector(config, db, clock=clock, notice=self._notice)
        self.affine = AffineUploader(config, db, clock=clock, notice=self._notice)
        self._affine_task: asyncio.Task | None = None

    def enqueue(self, url: str, site: str | None = None, *, force: bool = False,
                chat_id: int | None = None, status_msg_id: int | None = None) -> tuple[Job, str]:
        site = site or self.config.default_site
        vid = parse_video_id(url)
        if not vid or site not in SITES:
            raise ValueError("올바른 YouTube URL과 사이트(chatgpt/claude)를 지정하세요")
        with self.db.transaction():
            job = self.db.find_active(vid, site)
            disposition = "merged"
            if not job:
                job = self.db.create_job(video_id=vid, url=VideoRef(vid).url, site=site, force=force)
                disposition = "created"
            if chat_id is not None:
                self.db.add_subscriber(job.id, chat_id, status_msg_id)
        return job, disposition

    def _notice(self, message: str) -> None:
        self.events.put_nowait(message)

    def migrate_handoff_workflow(self) -> list[str]:
        """이전 전달된 작업을 재전송하지 않고 새 완료 기준으로 한 번 이관한다."""
        converted = []
        with self.db.transaction():
            if self.db.get_state("workflow_mode") == "handoff-v1":
                return converted
            for job in self.db.jobs_with_status(ASSIGNED, FAILED):
                if job.stage == "generating":
                    self.db.update_job(job.id, status=HANDED_OFF, stage="handed_off", lease_until=None,
                                       result_html=None, result_text=None, result_path=None,
                                       error=None, finished_at=self.clock())
                    self.db.conn.execute("UPDATE subscribers SET delivered = 0 WHERE job_id = ?", (job.id,))
                    converted.append(job.id)
                elif job.status == ASSIGNED and job.stage == "sent":
                    self.db.update_job(job.id, status=FAILED, lease_until=None, finished_at=self.clock(),
                                       error="이전 버전의 전달 여부를 확인하지 못했습니다. 대화 확인 후 다시 요청하세요.")
                elif job.status == ASSIGNED:
                    self._requeue(job, "전달 방식 업데이트 후 재배정")
                    self.db.refund_assignment(job.id)
                    self.db.update_job(job.id, attempts=max(0, job.attempts - 1))
            last_error = self.db.get_state("last_error", "") or ""
            if any(job_id in last_error for job_id in converted):
                self.db.delete_state("last_error")
            self.db.set_state("next_allowed_at", 0)
            self.db.set_state("workflow_mode", "handoff-v1")
        return converted

    def _error(self, detail: str) -> None:
        self.db.set_state("last_error", detail)

    def _day_start(self) -> float:
        return datetime.fromtimestamp(self.clock()).astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def _quiet(self) -> bool:
        if not self.config.quiet_hours:
            return False
        start, end = self.config.quiet_hours
        hour = datetime.fromtimestamp(self.clock()).hour
        return start <= hour < end if start < end else hour >= start or hour < end

    def pause(self, reason: str = "사용자 요청", *, auto: bool = False) -> None:
        self.db.set_state("paused", True)
        self.db.set_state("pause_reason", reason)
        if not auto:
            self.db.delete_state("auto_resume")  # 사용자가 멈춘 것은 자동으로 풀지 않는다

    def resume(self) -> None:
        self.db.set_state("paused", False)
        self.db.delete_state("pause_reason")
        self.db.delete_state("auto_resume")

    def cancel(self, job_id: str) -> bool:
        with self.db.transaction():
            job = self.db.find_job_by_prefix(job_id)
            if not job or job.status not in ACTIVE_STATUSES:
                return False
            self.db.update_job(job.id, status=CANCELED, lease_until=None, finished_at=self.clock())
            self.db.delete_state(f"extract_retry:{job.id}")
            if job.status == ASSIGNED:
                # 실제 탭이 heartbeat로 취소를 확인할 때까지 새 작업을 시작하지 않는다.
                self.db.set_state("worker_canceling", {"job_id": job.id, "until": job.lease_until})
                self._pace()
        return True

    def _pace(self):
        self.db.set_state("next_allowed_at", self.clock() + self.config.min_gap_seconds
                          + self.jitter(0, self.config.gap_jitter_seconds))

    def next_job(self, *, backend: str = "web", busy: bool = False) -> dict | None:
        now = self.clock()
        with self.db.transaction():
            if backend == "web":
                self.db.set_state("extension_last_seen", now)
                restart = self.db.get_state("chrome_restart")
                # 예전 코드 확장의 폴링은 복구로 보지 않는다 (재시작 반복 방지).
                if restart and not self.db.get_state("worker_update_required", False):
                    self.db.delete_state("chrome_restart")
                    log.info("extension reconnected after %s automatic Chrome restart(s)", restart.get("count"))
                if self.db.get_state("extension_stale_alerted_at"):
                    self.db.delete_state("extension_stale_alerted_at")
                    waiting = len(self.db.ready_jobs())
                    self._notice(f"✅ Chrome 확장이 다시 연결됐습니다. 대기 {waiting}건을 이어서 처리합니다.")
            if busy:
                return None
            if self.db.get_state("paused", False) or self._quiet() or self.db.assigned_jobs():
                return None
            canceling = self.db.get_state("worker_canceling")
            if canceling and (canceling.get("until") or 0) > now:
                return None
            if self.db.get_state("next_allowed_at", 0) > now:
                return None
            for job in self.db.ready_jobs():
                if backend != "web":
                    continue
                if self.db.get_state(f"cooldown:{job.site}", 0) > now:
                    continue
                if self.db.count_assignments(job.site, self._day_start()) >= self.config.daily_cap_per_site:
                    continue
                token = uuid.uuid4().hex
                self.db.update_job(job.id, status=ASSIGNED, lease_until=now + self.config.lease_seconds,
                                   lease_token=token, assigned_at=now, stage="assigned", stage_chars=0,
                                   attempts=job.attempts + 1)
                self.db.record_assignment(job.id, job.site, now)
                return {"job_id": job.id, "site": job.site, "start_url": self.config.start_url(job.site),
                        "prompt": job.prompt, "lease_seconds": self.config.lease_seconds,
                        "mode": "handoff",
                        "lease_token": token, "timeout_seconds": self.config.job_timeout_seconds}
        return None

    def _owned(self, job_id: str, token: str) -> Job:
        job = self.db.get_job(job_id)
        if not job or not token or job.lease_token != token or job.status != ASSIGNED or (job.lease_until or 0) <= self.clock():
            raise GoneError("취소되었거나 점유 시간이 만료된 작업입니다")
        return job

    def heartbeat(self, job_id: str, token: str, stage: str, chars: int = 0) -> bool:
        if stage not in ("inserted", "sent", "generating") or isinstance(chars, bool) or not isinstance(chars, int) or chars < 0:
            raise ValueError("잘못된 heartbeat")
        self._ack_canceled(job_id, token)
        with self.db.transaction():
            prior = self.db.get_job(job_id)
            if prior and prior.status == HANDED_OFF and token and prior.lease_token == token:
                return True
            self._owned(job_id, token)
            self.db.update_job(job_id, stage=stage, stage_chars=chars,
                               lease_until=self.clock() + self.config.lease_seconds)
        return False

    @staticmethod
    def _conversation_url(job: Job, value: str | None) -> str | None:
        if not value:
            return None
        if "/c/local-" in value or "/c/local%3A" in value.lower():
            return None  # ChatGPT가 저장 전에 붙이는 임시 주소는 열리지 않는다
        parsed = urlsplit(value)
        host = "chatgpt.com" if job.site == "chatgpt" else "claude.ai"
        path = r"/c/[^/]+" if job.site == "chatgpt" else r"/chat/[^/]+"
        if (parsed.scheme != "https" or parsed.hostname != host or parsed.username or parsed.password
                or parsed.port or not re.search(path, parsed.path)):
            raise ValueError("올바르지 않은 대화 URL")
        return value

    def result(self, job_id: str, token: str, payload: dict) -> None:
        status = payload.get("status")
        if status not in RESULT_STATUSES:
            raise ValueError("알 수 없는 result status")
        for key in ("html", "text", "conversation_url", "detail"):
            if key in payload and payload[key] is not None and not isinstance(payload[key], str):
                raise ValueError(f"{key}는 문자열이어야 합니다")
        self._ack_canceled(job_id, token)
        with self.db.transaction():
            prior = self.db.get_job(job_id)
            if prior and prior.status == HANDED_OFF and token and prior.lease_token == token:
                # 늦은 구버전 완료/오류 보고도 전달 완료를 되돌리지 않는다.
                if not prior.conversation_url and payload.get("conversation_url"):
                    self.db.update_job(job_id, conversation_url=self._conversation_url(prior, payload["conversation_url"]))
                return
            job = self._owned(job_id, token)
            now = self.clock()
            detail = (payload.get("detail") or status)[:2000]
            if status in ("handed_off", "ok"):
                conversation_url = self._conversation_url(job, payload.get("conversation_url"))
                self.db.update_job(job.id, status=HANDED_OFF, stage="handed_off", result_path=None,
                                   result_html=None, result_text=None, conversation_url=conversation_url,
                                   lease_until=None, error=None, finished_at=now)
                if self.db.get_state("auto_resume"):
                    self.db.delete_state("auto_resume")
                    self.db.delete_state("last_error")
                    self._notice(f"✅ {job.site} 자동 재시도로 다시 전달되기 시작했습니다.")
            elif status in ("login_required", "challenge"):
                failures = (self.db.get_state("auto_resume") or {}).get("count", 0)
                self.pause(detail, auto=True)
                self._requeue(job, detail)
                self.db.refund_assignment(job.id)
                self.db.update_job(job.id, attempts=max(0, job.attempts - 1))
                base = self.config.login_retry_seconds
                if base > 0:
                    # 잘못 감지했거나 잠깐 뜬 확인 화면이면 다시 시도할 때 저절로 풀린다.
                    delay = min(base * 2 ** failures, LOGIN_RETRY_MAX)
                    self.db.set_state("auto_resume", {"count": failures + 1, "at": now + delay})
                    if failures == 0 or delay >= LOGIN_RETRY_MAX:
                        self._notice(f"{job.site}: {detail}\n{doctor.duration(delay)} 뒤 자동으로 다시 시도합니다. "
                                     "계속 실패하면 Mac 화면 공유로 로그인/확인 후 /resume 하세요.")
                else:
                    self._notice(f"{job.site}: {detail}\nMac 화면 공유로 로그인/확인 후 /resume 하세요.")
            elif status == "rate_limited":
                until = self._cooldown_until(detail)
                self.db.set_state(f"cooldown:{job.site}", until)
                self._requeue(job, detail)
                # 생성 전에 거절된 작업만 일일 상한에서 제외한다.
                if job.stage in ("assigned", "inserted"):
                    self.db.refund_assignment(job.id)
                fallback = self.config.fallback_site
                if fallback and fallback != job.site and self.db.get_state(f"cooldown:{fallback}", 0) <= now:
                    self.db.update_job(job.id, site=fallback, origin_site=job.origin_site or job.site, attempts=0)
                else:
                    self.db.update_job(job.id, attempts=max(0, job.attempts - 1))
                when = datetime.fromtimestamp(until).astimezone().isoformat(timespec="minutes")
                self._notice(f"{job.site} 사용 한도: {detail}\n재개 예정: {when}")
            elif status in ("timeout", "error") and job.attempts < 2:
                self._requeue(job, detail)
                self._notice(f"#{job.id} 1회 재시도: {detail}")
            else:
                self.db.update_job(job.id, status=FAILED, error=detail, lease_until=None, finished_at=now)
            if status not in ("ok", "handed_off"):
                self._error(f"#{job.id} {job.site}: {detail}")
            self._pace()

    def _ack_canceled(self, job_id: str, token: str):
        job = self.db.get_job(job_id)
        if job and job.status == CANCELED and token and job.lease_token == token:
            pending = self.db.get_state("worker_canceling")
            if pending and pending["job_id"] == job_id:
                self.db.delete_state("worker_canceling")
            raise GoneError("취소된 작업입니다")

    def _cooldown_until(self, detail: str) -> float:
        # 상대 시간만 확실하게 해석한다. 시간대가 없는 시각은 기본 쿨다운 사용.
        match = re.search(r"(?:in\s*)?(\d+)\s*(minutes?|mins?|hours?|hrs?|분|시간)(?:\s*후)?", detail, re.I)
        seconds = self.config.rate_limit_cooldown_seconds
        if match:
            seconds = int(match[1]) * (3600 if match[2].lower().startswith(("h", "시간")) else 60)
        return self.clock() + max(60, seconds)

    def _requeue(self, job: Job, detail: str):
        self.db.update_job(job.id, status=READY, lease_until=None, lease_token=None, error=detail,
                           queue_key=self.db.front_queue_key(), stage=None)

    async def _extract(self, job: Job):
        try:
            transcript = await self.extractor(job.url, self.config)
            current = self.db.get_job(job.id)
            if not current or current.status != TRANSCRIBING:
                return
            prompt = build_prompt(title=transcript.title, channel=transcript.channel,
                                  duration=transcript.duration, url=job.url, transcript=transcript.text)
            self.db.update_job(job.id, status=READY, title=transcript.title, channel=transcript.channel,
                               duration=transcript.duration, transcript_lang=transcript.language,
                               prompt=prompt, queue_key=self.clock(), error=None)
            if self.db.get_state(f"extract_retry:{job.id}"):
                self.db.delete_state(f"extract_retry:{job.id}")
                self._notice(f"✅ #{job.id} 자막 추출이 자동 재시도로 성공했습니다.")
        except asyncio.CancelledError:
            raise
        except TranscriptError as exc:
            current = self.db.get_job(job.id)
            if not current or current.status != TRANSCRIBING:
                return
            key = f"extract_retry:{job.id}"
            now = self.clock()
            state = self.db.get_state(key) or {}
            # 종류가 바뀌면 횟수는 새로 세고, 자막 대기 시작 시각은 처음 자막 없음을 본 때로 유지한다.
            count = state.get("count", 0) if state.get("kind") == exc.kind else 0
            waiting = exc.kind in SUBTITLE_WAIT_KINDS
            wait_since = state.get("wait_since") or (now if waiting else None)
            wait_limit = self.config.subtitle_wait_hours * 3600
            if waiting:
                retry, delay = not wait_limit or now - wait_since < wait_limit, self.config.subtitle_wait_seconds
            else:
                retry = bool(exc.kind and exc.retry_after) and count < EXTRACT_RETRY_LIMIT.get(exc.kind, 0)
                delay = (exc.retry_after or 0) * 2 ** count
            if retry:
                noticed = state.get("noticed", [])
                self.db.set_state(key, {"count": count + 1, "at": now + delay, "kind": exc.kind,
                                        "wait_since": wait_since, "noticed": sorted({*noticed, exc.kind})})
                if waiting:
                    detail = f"{exc} (자막 대기 {count + 1}회째, {doctor.duration(delay)} 뒤 다시 확인)"
                else:
                    detail = f"{exc} ({doctor.duration(delay)} 뒤 자동 재시도)"
                self.db.update_job(job.id, status=QUEUED, error=detail)
                (log.info if count else log.warning)("transcript retry %s for %s in %ss: %s", count + 1, job.id, delay, exc)
                if exc.kind not in noticed:
                    if waiting:
                        until = f"최대 {doctor.duration(wait_limit)}" if wait_limit else "취소할 때까지"
                        self._notice(f"#{job.id} 자막: {exc}\n자막이 생길 때까지 {doctor.duration(delay)}마다 다시 확인합니다"
                                     f"({until}). 다시 보낼 필요 없고, 그만두려면 /cancel {job.id}")
                    else:
                        self._notice(f"#{job.id} 자막: {exc}\n{doctor.duration(delay)} 뒤 자동으로 다시 시도합니다. 다시 보낼 필요 없습니다.")
                if exc.kind == "cookies":
                    await asyncio.to_thread(self.cookie_refresher)
                return
            self.db.delete_state(key)
            hint = "\nFirefox에서 YouTube에 다시 로그인한 뒤 링크를 다시 보내세요." if exc.kind == "cookies" else ""
            if waiting:
                hint = f"\n{doctor.duration(wait_limit)} 동안 기다렸지만 자막이 생기지 않았습니다."
            self.db.update_job(job.id, status=FAILED, error=f"{exc}{hint}", finished_at=self.clock())
            self._error(f"#{job.id} 자막: {exc}")
        except Exception as exc:
            log.exception("transcript extraction failed for %s", job.id)
            current = self.db.get_job(job.id)
            if current and current.status == TRANSCRIBING:
                self.db.update_job(job.id, status=FAILED, error=str(exc), finished_at=self.clock())
                self._error(f"#{job.id} 자막: {exc}")

    async def tick(self):
        now = self.clock()
        with self.db.transaction():
            for job in self.db.assigned_jobs():
                if (job.lease_until or 0) <= now:
                    detail = "Chrome 작업 점유 시간 만료"
                    if job.attempts < 2:
                        self._requeue(job, detail)
                        self._notice(f"#{job.id} 점유 시간 만료, 1회 재배정합니다.")
                    else:
                        self.db.update_job(job.id, status=FAILED, error=detail, lease_until=None, finished_at=now)
                    self._error(f"#{job.id}: {detail}")
                    self._pace()
        auto_resume = self.db.get_state("auto_resume")
        if auto_resume and now >= auto_resume["at"] and self.db.get_state("paused", False):
            log.info("auto-resuming after %s (attempt %s)", self.db.get_state("pause_reason"), auto_resume["count"])
            self.db.set_state("paused", False)
            self.db.delete_state("pause_reason")
        last_seen = self.db.get_state("extension_last_seen", self._started_at)
        web_pending = any(j.site != "claude" or self.config.claude_backend == "web"
                          for j in self.db.jobs_with_status(*ACTIVE_STATUSES))
        if web_pending and now - last_seen > self.config.extension_stale_seconds:
            await self._watch_extension(now, last_seen)
        elif web_pending and self.db.get_state("worker_update_required", False):
            # 예전 코드가 로드된 확장: Chrome을 다시 띄우면 디스크의 새 코드를 읽는다.
            restart = self.db.get_state("chrome_restart") or {"count": 0, "at": 0}
            if self.config.chrome_auto_restart and restart["count"] < CHROME_RESTART_MAX and now - restart["at"] >= CHROME_RESTART_GAP:
                await self._restart_chrome(now, restart["count"] + 1, "확장 코드 버전 불일치")
        if self.config.ytdlp_cookies_browser == "firefox":
            await self._watch_firefox(now)
        if not self._affine_task or self._affine_task.done():
            upload = self.affine.next_job()
            if upload:
                self._affine_task = asyncio.create_task(self.affine.process(upload))
        if not self.updating_ytdlp and (not self._extract_task or self._extract_task.done()):
            with self.db.transaction():
                job = next((j for j in self.db.jobs_with_status(QUEUED)
                            if (self.db.get_state(f"extract_retry:{j.id}") or {}).get("at", 0) <= now), None)
                if job:
                    self.db.update_job(job.id, status=TRANSCRIBING)
            if job:
                self._extract_task = asyncio.create_task(self._extract(job))

    async def run(self):
        self.migrate_handoff_workflow()
        self.db.reset_stale_transcribing()
        try:
            self.collector.organize()
        except OSError:
            log.exception("summary folder migration failed")
        try:
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.exception("scheduler tick failed")
                await asyncio.sleep(1)
        finally:
            for task in (self._extract_task, self._login_task, self._affine_task):
                if task and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def _watch_firefox(self, now: float) -> None:
        """Firefox를 켜 두고(쿠키 갱신), 주기적으로 YouTube 로그인을 점검해 먼저 고친다."""
        if now - self.db.get_state("firefox_checked_at", 0) >= FIREFOX_CHECK_GAP:
            self.db.set_state("firefox_checked_at", now)
            await asyncio.to_thread(self.firefox_keeper)
        if (now - self.db.get_state("youtube_login_checked_at", 0) >= YOUTUBE_LOGIN_CHECK_GAP
                and (not self._login_task or self._login_task.done())):
            self.db.set_state("youtube_login_checked_at", now)
            self._login_task = asyncio.create_task(self.check_youtube_login())

    async def check_youtube_login(self) -> bool | None:
        try:
            ok, detail = await self.login_checker(self.config)
            if ok is False:
                # 대부분은 Firefox가 YouTube를 한 번 열면 새 쿠키를 받아 풀린다.
                log.warning("YouTube 로그인 점검 실패(%s) → Firefox에서 YouTube 새로고침", detail)
                await asyncio.to_thread(self.cookie_refresher)
                await asyncio.sleep(self.settle_seconds)
                ok, detail = await self.login_checker(self.config)
            alerted = self.db.get_state("youtube_login_alerted", False)
            if ok is False and not alerted:
                self.db.set_state("youtube_login_alerted", True)
                self._notice("⚠️ Firefox의 YouTube 로그인이 풀린 것 같습니다 "
                             f"({detail}). 자동 새로고침으로도 복구되지 않았습니다.\n"
                             "일반 영상은 계속 처리되고, 멤버십 영상만 실패합니다. "
                             "여유 있을 때 Firefox에서 YouTube에 로그인하세요. 6시간마다 다시 점검합니다.")
            elif ok and alerted:
                self.db.delete_state("youtube_login_alerted")
                self._notice("✅ Firefox의 YouTube 로그인이 다시 정상입니다.")
            log.info("YouTube 로그인 점검: %s (%s)", ok, detail)
            return ok
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("YouTube 로그인 점검 실패")
            return None

    async def _restart_chrome(self, now: float, count: int, why: str) -> bool:
        self.db.set_state("chrome_restart", {"count": count, "at": now})
        ok, detail = await asyncio.to_thread(self.restarter)
        log.warning("automatic Chrome restart #%s (%s): %s %s", count, why, "ok" if ok else "failed", detail)
        return ok

    async def _watch_extension(self, now: float, last_seen: float) -> None:
        """확장이 작업을 안 가져가면 먼저 Chrome을 자동 재시작하고, 그래도 안 되면 알린다."""
        auto = self.config.chrome_auto_restart
        restart = self.db.get_state("chrome_restart") or {"count": 0, "at": 0}
        count, waited = restart["count"], now - restart["at"]
        if auto and waited < CHROME_RESTART_GAP:
            return  # 직전 재시작 결과를 기다린다
        broken = None
        if auto and count < CHROME_RESTART_MAX:
            profile = await asyncio.to_thread(doctor.inspect_profile, self.config.chrome_profile_dir)
            broken = profile.extension_installed is False or profile.extension_disabled
            if not broken:
                if await self._restart_chrome(now, count + 1, "확장 응답 없음"):
                    return
            else:
                # 확장이 지워졌거나 꺼졌으면 재시작으로는 안 고쳐진다. 바로 알린다.
                self.db.set_state("chrome_restart", {"count": CHROME_RESTART_MAX, "at": 0})
        alerted_at = self.db.get_state("extension_stale_alerted_at", 0)
        if now - alerted_at < self.config.extension_stale_repeat_seconds:
            return
        # 한 번만 알리면 놓치기 쉽다. 끊김이 계속되면 주기적으로 다시 알린다.
        self.db.set_state("extension_stale_alerted_at", now)
        self._notice(await self.stale_alert_text(now, last_seen, restarted=count if auto and not broken else 0))
        if auto and alerted_at and broken is None:
            # 반복 알림 때마다 한 번 더 재시작해 본다 (Chrome 업데이트 직후 등).
            profile = await asyncio.to_thread(doctor.inspect_profile, self.config.chrome_profile_dir)
            if not (profile.extension_installed is False or profile.extension_disabled):
                await self._restart_chrome(now, count, "주기적 재시도")

    async def stale_alert_text(self, now: float, last_seen: float, *, restarted: int = 0) -> str:
        findings = await asyncio.to_thread(doctor.diagnose, self.config, self.db, now, quiet=self._quiet())
        causes = [f.line() for f in findings if f.level == doctor.FAIL and "작업을 가져가지 않음" not in f.title]
        waiting = len(self.db.jobs_with_status(QUEUED, TRANSCRIBING, READY))
        lines = [f"⚠️ Chrome 확장이 {doctor._ago(now - last_seen)}부터 작업을 가져가지 않습니다 (대기 {waiting}건)."]
        if restarted:
            lines.append(f"작업용 Chrome을 자동으로 {restarted}회 재시작했지만 복구되지 않았습니다.")
        lines += [*(causes or ["원인 미확인 → /doctor 로 상세 진단"]),
                  f"끊김이 계속되면 {self.config.extension_stale_repeat_seconds // 3600}시간마다 다시 알립니다."]
        return "\n".join(lines)[:4000]

    def blocking_reason(self) -> str:
        return doctor.blocking_reason(self.config, self.db, self.clock(), quiet=self._quiet())

    def status(self) -> dict:
        return {"paused": self.db.get_state("paused", False), "pause_reason": self.db.get_state("pause_reason"),
                "counts": self.db.count_by_status(), "done_today": self.db.count_done_since(self._day_start()),
                "assignments_today": {s: self.db.count_assignments(s, self._day_start()) for s in SITES},
                "cooldowns": {s: self.db.get_state(f"cooldown:{s}", 0) for s in SITES},
                "next_allowed_at": self.db.get_state("next_allowed_at", 0),
                "extension_last_seen": self.db.get_state("extension_last_seen"),
                "worker_update_required": self.db.get_state("worker_update_required", False),
                "last_error": self.db.get_state("last_error"),
                "collect": self.collector.counts(), "affine": self.affine.counts()}
