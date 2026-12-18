"""Telegram 입력과 요약 요청 전달 알림."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from telegram import BotCommand, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from . import doctor
from .chrome import restart_chrome
from .config import SITE_LABELS
from .db import ASSIGNED, CANCELED, DONE, HANDED_OFF, FAILED, QUEUED, READY, TRANSCRIBING, Job
from .scheduler import Scheduler
from .youtube_url import extract_videos

log = logging.getLogger(__name__)
class TelegramBot:
    def __init__(self, scheduler: Scheduler):
        self.scheduler, self.config, self.db = scheduler, scheduler.config, scheduler.db
        self.application = Application.builder().token(self.config.telegram_bot_token).build()
        for command in ("start", "help", "gpt", "claude", "redo", "status", "pause", "resume", "cancel",
                        "doctor", "restart_chrome"):
            self.application.add_handler(CommandHandler(command, self.handle))
        self.application.add_handler(MessageHandler(filters.TEXT | filters.CAPTION, self.handle))
        self.application.add_error_handler(self.on_error)
        self._last_status: dict[int, str] = {}
        self._retry_at: dict[int, float] = {}

    async def on_error(self, update, context):
        log.error("Telegram handler failed", exc_info=context.error)

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        message, chat = update.effective_message, update.effective_chat
        if not message or not chat or chat.id not in self.config.allowed_chat_ids:
            return
        content = message.text or message.caption or ""
        command = content.split(maxsplit=1)[0].split("@")[0].lower() if content.startswith("/") else ""
        if command in ("/start", "/help"):
            await message.reply_text("YouTube 링크를 보내면 ChatGPT/Claude에 요약 요청을 전달합니다.\n전달 알림 후 요약은 해당 사이트에서 진행됩니다.\n/gpt <url> /claude <url> /redo <url>\n/status /pause /resume /cancel <id>\n/doctor 멈춤 원인 진단 · /restart_chrome 작업용 Chrome 재시작")
            return
        if command == "/status":
            await message.reply_text(self.status_text())
            return
        if command == "/doctor":
            findings = await asyncio.to_thread(doctor.diagnose, self.config, self.db, self.scheduler.clock(),
                                               quiet=self.scheduler._quiet())
            await message.reply_text(doctor.report(findings), disable_web_page_preview=True)
            return
        if command == "/restart_chrome":
            ok, detail = await asyncio.to_thread(restart_chrome)
            await message.reply_text(("🔄 작업용 Chrome을 재시작했습니다. 1분 뒤 /doctor 로 확인하세요."
                                      if ok else f"재시작 실패: {detail}")[:4000])
            return
        if command in ("/pause", "/resume"):
            self.scheduler.pause() if command == "/pause" else self.scheduler.resume()
            await message.reply_text("대기열을 일시정지했습니다." if command == "/pause" else "대기열을 재개했습니다.")
            return
        if command == "/cancel":
            parts = content.split()
            ok = len(parts) == 2 and self.scheduler.cancel(parts[1])
            await message.reply_text("취소했습니다." if ok else "진행 중인 작업 ID를 지정하세요: /cancel <id>")
            return
        urls = [e.url for e in [*(message.entities or ()), *(message.caption_entities or ())] if e.url]
        refs = extract_videos(content, urls)
        if not refs:
            await message.reply_text("지원하는 YouTube 영상 링크를 보내주세요.")
            return
        site = "chatgpt" if command == "/gpt" else "claude" if command == "/claude" else self.config.default_site
        for ref in refs:
            status_message = await message.reply_text("⏳ 접수 중")
            self.scheduler.enqueue(ref.url, site, force=command == "/redo", chat_id=chat.id,
                                   status_msg_id=status_message.message_id)
        reason = self.scheduler.blocking_reason()
        if reason:
            # 대기만 표시되고 반응이 없는 상황을 피하려고 접수 즉시 막힌 이유를 알린다.
            await message.reply_text(f"⚠️ 접수는 됐지만 지금은 처리되지 않습니다.\n{reason}")

    def status_text(self) -> str:
        state = self.scheduler.status()
        import importlib.metadata
        version = importlib.metadata.version("yt-dlp")
        lines = ["일시정지" if state["paused"] else "운영 중",
                 f"대기열/작업: {state['counts']}", f"오늘 전달: {state['done_today']}",
                 f"오늘 배정: {state['assignments_today']} / 사이트당 {self.config.daily_cap_per_site}회",
                 f"yt-dlp: {version}"]
        collect = state.get("collect") or {}
        if self.config.collect_enabled:
            lines.append(f"요약 md 회수: 저장 {collect.get('collected', 0)}, 대기 {collect.get('pending', 0)}, "
                         f"실패 {collect.get('failed', 0)}")
        if self.config.affine_workspace_id:
            affine = state.get("affine") or {}
            lines.append(f"AFFiNE 업로드: 완료 {affine.get('uploaded', 0)}, 대기 {affine.get('pending', 0)}, "
                         f"실패 {affine.get('failed', 0)}")
        if state["pause_reason"]:
            lines.append(f"일시정지 사유: {state['pause_reason']}")
        for site, until in state["cooldowns"].items():
            if until > self.scheduler.clock():
                lines.append(f"{site} 쿨다운: {datetime.fromtimestamp(until).astimezone().isoformat(timespec='minutes')}")
        last = state["extension_last_seen"]
        lines.append(f"확장 마지막 연결: {datetime.fromtimestamp(last).astimezone().isoformat(timespec='seconds') if last else '아직 없음'}")
        reason = self.scheduler.blocking_reason()
        if reason:
            lines.insert(0, f"⚠️ {reason}")
        if state["worker_update_required"]:
            lines.append("Chrome 확장 업데이트가 필요합니다.")
        if state["last_error"]:
            lines.append(f"마지막 오류: {state['last_error']}")
        return "\n".join(lines)[:4000]

    def progress(self, job: Job) -> str:
        prefix = f"#{job.id} {SITE_LABELS[job.site]}"
        if job.status in (QUEUED, READY):
            waiting = self.db.jobs_with_status(QUEUED, TRANSCRIBING, READY)
            position = next((i for i, j in enumerate(waiting, 1) if j.id == job.id), 1)
            reason = self.scheduler.blocking_reason()
            retry = f"\n↻ {job.error}" if job.status == QUEUED and job.error else ""
            return f"{prefix}\n⏳ 대기 {position}번째{retry}" + (f"\n⚠️ {reason}" if reason else "")
        if job.status == TRANSCRIBING:
            return f"{prefix}\n📝 자막 추출 중"
        if job.status == ASSIGNED:
            elapsed = max(0, int((self.scheduler.clock() - (job.assigned_at or self.scheduler.clock())) / 60))
            return f"{prefix}\n🤖 요약 요청 전달 중 ({elapsed}분 경과)"
        if job.status in (HANDED_OFF, DONE):
            text = f"{prefix}\n✅ {SITE_LABELS[job.site]}에 요약 요청을 전달했습니다.\n요약은 {SITE_LABELS[job.site]}에서 진행됩니다.\n{job.title or job.video_id}"
            if job.conversation_url:
                text += f"\n대화 열기: {job.conversation_url}"
            return text[:4000]
        if job.status == CANCELED:
            return f"{prefix}\n취소됐습니다."
        return f"{prefix}\n실패: {job.error or '알 수 없는 오류'}"[:4000]

    async def _deliver(self, chat_id: int, job: Job, subscriber_id: int | None = None):
        key = f"handoff-notice:{subscriber_id}" if subscriber_id else None
        if key and self.db.get_state(key, False):
            return
        await self.application.bot.send_message(chat_id, self.progress(job), disable_web_page_preview=True)
        if key:
            self.db.set_state(key, True)

    async def poll_notifications(self):
        """대기 메시지를 전달 완료로 수정한다. 요약 본문·파일은 보내지 않는다."""
        while True:
            try:
                while not self.scheduler.events.empty():
                    notice = self.scheduler.events.get_nowait()
                    for chat_id in self.config.allowed_chat_ids:
                        try:
                            await self.application.bot.send_message(chat_id, notice[:4000])
                        except TelegramError:
                            log.exception("operational alert delivery failed")
                for sub in self.db.pending_subscribers():
                    if sub.chat_id not in self.config.allowed_chat_ids:
                        continue
                    if self._retry_at.get(sub.id, 0) > self.scheduler.clock():
                        continue
                    job = self.db.get_job(sub.job_id)
                    if not job:
                        continue
                    try:
                        progress = self.progress(job)
                        status_available = bool(sub.status_msg_id and self._last_status.get(sub.id) == progress)
                        if sub.status_msg_id and self._last_status.get(sub.id) != progress:
                            try:
                                await self.application.bot.edit_message_text(progress, sub.chat_id, sub.status_msg_id)
                                status_available = True
                            except BadRequest as exc:
                                status_available = "message is not modified" in str(exc).lower()
                                log.debug("status message unavailable", exc_info=True)
                            if status_available:
                                self._last_status[sub.id] = progress
                        if job.status in (HANDED_OFF, DONE) and not status_available:
                            await self._deliver(sub.chat_id, job, sub.id)
                        if job.status in (HANDED_OFF, DONE, FAILED, CANCELED):
                            if not status_available and job.status not in (HANDED_OFF, DONE):
                                await self.application.bot.send_message(sub.chat_id, progress)
                            self.db.mark_delivered(sub.id)
                            self._last_status.pop(sub.id, None)
                            self._retry_at.pop(sub.id, None)
                    except Forbidden:
                        self.db.mark_delivered(sub.id)
                        log.warning("bot blocked by chat %s", sub.chat_id)
                    except RetryAfter as exc:
                        delay = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else exc.retry_after
                        self._retry_at[sub.id] = self.scheduler.clock() + delay + 1
                    except (TelegramError, OSError):
                        self._retry_at[sub.id] = self.scheduler.clock() + 30
                        log.exception("subscriber delivery failed: %s", sub.id)
            except Exception:
                log.exception("notification poll failed")
            await asyncio.sleep(2)

    async def start(self):
        try:
            await self.application.initialize()
            await self.application.start()
            await self.application.updater.start_polling(drop_pending_updates=False)
            try:  # Telegram 입력창의 '/' 메뉴에 명령을 띄워 바로 누를 수 있게 한다.
                await self.application.bot.set_my_commands([
                    BotCommand("status", "대기열·연결 상태"), BotCommand("doctor", "멈춤 원인 진단"),
                    BotCommand("restart_chrome", "작업용 Chrome 재시작"), BotCommand("resume", "대기열 재개"),
                    BotCommand("pause", "대기열 일시정지"), BotCommand("gpt", "ChatGPT로 요약"),
                    BotCommand("claude", "Claude로 요약"), BotCommand("redo", "다시 요약"),
                    BotCommand("cancel", "작업 취소")])
            except TelegramError:
                log.warning("set_my_commands failed", exc_info=True)
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self.application.updater and self.application.updater.running:
            await self.application.updater.stop()
        if self.application.running:
            await self.application.stop()
        await self.application.shutdown()
