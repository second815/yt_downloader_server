"""전달 완료된 ChatGPT/Claude 대화에서 요약을 회수해 .md로 저장한다.

요약 요청 전달(handoff)과 분리된 단계다. 확장이 쉬는 동안 한 건씩 맡아 사이트의 대화 JSON
(실패하면 화면)을 읽어 보내고, 데몬은 생성이 끝난 답변만 저장한다. 아직 생성 중이거나 일시 오류면
간격을 늘려가며 다시 시도한다. 같은 회수를 여러 번 해도 결과 파일은 하나다.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from .config import SITE_LABELS
from .db import HANDED_OFF, Job
from .render import to_markdown
from .widgets import count_widgets, embed_widgets

log = logging.getLogger(__name__)

COLLECTED = "collected"
COLLECT_FAILED = "failed"
COLLECT_LEASE_SECONDS = 300
COLLECT_STATUSES = {"ok", "not_ready", "login_required", "not_found", "error"}
NOT_READY_LIMIT = 12  # 5분→10분→20분→40분→1시간… 약 10시간 동안 생성 완료를 기다린다
ERROR_LIMIT = 6
STABLE_RECHECK_SECONDS = 120  # 완료 여부를 알 수 없는 답변은 이 간격으로 두 번 같으면 완료로 본다
LOGIN_RETRY_SECONDS = 900
CONVERSATION_ID = {"chatgpt": re.compile(r"/c/([0-9A-Za-z-]+)"), "claude": re.compile(r"/chat/([0-9A-Za-z-]+)")}
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')


def _part(value: str | None, limit: int) -> str:
    text = _UNSAFE.sub(" ", value or "")
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .")


def summary_filename(job: Job) -> str:
    """2026-12-18_채널명_영상제목.md"""
    date = datetime.fromtimestamp(job.finished_at or job.created_at).astimezone().strftime("%Y-%m-%d")
    parts = [date, _part(job.channel, 40), _part(job.title, 90) or job.video_id]
    return "_".join(p for p in parts if p) + ".md"


def _yaml(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def summary_document(job: Job, body: str, collected_at: float) -> str:
    when = lambda ts: datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")
    meta = [("title", job.title or job.video_id), ("channel", job.channel or ""), ("url", job.url),
            ("video_id", job.video_id), ("site", SITE_LABELS[job.site]), ("conversation", job.conversation_url or ""),
            ("requested", when(job.finished_at or job.created_at)), ("collected", when(collected_at))]
    front = "\n".join(f"{key}: {_yaml(value)}" for key, value in meta)
    body = body.strip()
    # 답변이 이미 제목(# …)으로 시작하면 제목을 한 번 더 넣지 않는다.
    heading = "" if body.startswith("# ") else f"# {job.title or job.video_id}\n\n"
    return f"---\n{front}\n---\n\n{heading}{body}\n"


def channel_dirname(job: Job) -> str:
    return _part(job.channel, 40) or "채널없음"


def write_summary(directory: Path, job: Job, body: str, collected_at: float) -> Path:
    directory = directory / channel_dirname(job)  # 채널별 폴더
    directory.mkdir(parents=True, exist_ok=True)
    name = summary_filename(job)
    path = directory / name
    # 같은 날 같은 제목의 다른 작업(/redo 등)은 덮어쓰지 않는다.
    if path.exists() and job.result_path != str(path):
        path = directory / f"{name[:-3]}_{job.site}_{job.id}.md"
    temp = path.with_name(f".{path.name}.{job.id}.tmp")
    temp.write_text(summary_document(job, body, collected_at), encoding="utf-8")
    temp.replace(path)
    return path


class Collector:
    def __init__(self, config, db, *, clock, notice):
        self.config, self.db, self.clock, self.notice = config, db, clock, notice

    def _since(self) -> float:
        """이 기능 도입 전에 전달된 작업(일괄 회수)은 건별 알림 대신 끝날 때 한 번 알린다."""
        since = self.db.get_state("collect_since")
        if since is None:
            since = self.clock()
            self.db.set_state("collect_since", since)
        return since

    def _candidates(self, now: float) -> list[Job]:
        rows = self.db.conn.execute(
            "SELECT * FROM jobs WHERE status = ? AND conversation_url IS NOT NULL"
            " AND collect_status IS NULL AND COALESCE(collect_next_at, finished_at + ?) <= ?"
            " ORDER BY finished_at DESC", (HANDED_OFF, self.config.collect_delay_seconds, now)).fetchall()
        return [Job.from_row(r) for r in rows]

    def next_task(self) -> dict | None:
        if not self.config.collect_enabled:
            return None
        now = self.clock()
        with self.db.transaction():
            self._since()
            lease = self.db.get_state("collect_lease")
            if lease and lease.get("until", 0) > now:
                return None
            for job in self._candidates(now):
                match = CONVERSATION_ID[job.site].search(job.conversation_url or "")
                if match and match[1].lower().startswith("local"):
                    # ChatGPT가 저장 전에 잠깐 쓰는 임시 주소는 서버에 없는 대화다.
                    self._fail(job, "대화 URL이 저장 전 임시 주소라 회수할 수 없습니다")
                    continue
                if not match:
                    self.db.update_job(job.id, collect_status=COLLECT_FAILED, collect_error="대화 URL에서 ID를 찾지 못했습니다")
                    continue
                token = uuid.uuid4().hex
                self.db.set_state("collect_lease", {"job_id": job.id, "token": token, "until": now + COLLECT_LEASE_SECONDS})
                return {"collect_id": job.id, "site": job.site, "conversation_url": job.conversation_url,
                        "conversation_id": match[1], "lease_token": token, "capture": self.config.capture_widgets}
        return None

    def result(self, job_id: str, token: str, payload: dict) -> str:
        from .scheduler import GoneError
        status = payload.get("status")
        if status not in COLLECT_STATUSES:
            raise ValueError("알 수 없는 collect status")
        for key in ("markdown", "html", "detail", "source"):
            if payload.get(key) is not None and not isinstance(payload[key], str):
                raise ValueError(f"{key}는 문자열이어야 합니다")
        complete = payload.get("complete")
        if complete is not None and not isinstance(complete, bool):
            raise ValueError("complete는 true/false/null이어야 합니다")
        now = self.clock()
        with self.db.transaction():
            lease = self.db.get_state("collect_lease") or {}
            if lease.get("job_id") != job_id or not token or lease.get("token") != token:
                raise GoneError("만료된 회수 작업입니다")
            self.db.delete_state("collect_lease")
            job = self.db.get_job(job_id)
            if not job or job.collect_status:
                return "ignored"
            detail = (payload.get("detail") or status)[:500]

            if status == "ok":
                body = (payload.get("markdown") or "").strip() or to_markdown(payload.get("html") or "")
                if not body.strip():
                    return self._retry(job, "답변 본문이 아직 없습니다", now, kind="not_ready")
                if complete is False:
                    return self._retry(job, "아직 생성 중입니다", now, kind="not_ready")
                if complete is None:
                    # 완료 표시를 읽지 못했으면 같은 본문이 두 번 확인될 때만 저장한다.
                    digest = hashlib.sha256(body.encode()).hexdigest()
                    key = f"collect_hash:{job.id}"
                    if self.db.get_state(key) != digest:
                        self.db.set_state(key, digest)
                        attempts = job.collect_attempts + 1
                        if attempts >= NOT_READY_LIMIT:  # 본문이 계속 바뀌면 끝없이 다시 읽지 않는다
                            return self._fail(job, f"답변이 안정되지 않습니다 ({attempts}회 시도)")
                        self.db.update_job(job.id, collect_next_at=now + STABLE_RECHECK_SECONDS, collect_attempts=attempts,
                                           collect_error="완료 확인을 위해 다시 읽습니다")
                        return "recheck"
                    self.db.delete_state(key)
                images = self._save_widgets(job, payload, count_widgets(body))
                body, used, total = embed_widgets(body, images)
                if total:
                    log.info("widgets %s: %s of %s as images", job.id, used, total)
                path = write_summary(self.config.summaries_dir, job, body, now)
                self.db.update_job(job.id, result_path=str(path), collect_status=COLLECTED, collect_error=None,
                                   collect_next_at=None, collect_attempts=job.collect_attempts + 1)
                log.info("summary collected %s via %s: %s", job.id, payload.get("source"), path)
                if self.config.affine_workspace_id:
                    pass  # AFFiNE 업로드가 끝나면 링크와 함께 알린다
                elif (job.finished_at or 0) >= self._since():
                    self.notice(f"📄 #{job.id} 요약을 md로 저장했습니다.\n{job.title or job.video_id}\n{path}")
                else:
                    self._backfill_done()
                return "saved"
            if status == "not_found":
                return self._fail(job, f"대화를 찾을 수 없습니다 ({detail})")
            if status == "login_required":
                self.db.update_job(job.id, collect_next_at=now + LOGIN_RETRY_SECONDS, collect_error=detail)
                return "login"
            return self._retry(job, detail, now, kind=status)

    def _save_widgets(self, job: Job, payload: dict, expected: int) -> dict[int, str]:
        """확장이 찍어 보낸 위젯 PNG를 채널 폴더의 assets/<작업ID>/ 에 저장하고 {순서: md에서 쓸 상대 경로}를 돌려준다."""
        relative = f"assets/{job.id}"
        folder = self.config.summaries_dir / channel_dirname(job) / relative
        widgets = payload.get("widgets")
        if payload.get("widgets_error"):
            log.warning("widget capture failed %s: %s", job.id, payload["widgets_error"])
        if isinstance(widgets, list) and len(widgets) != expected:
            # 개수가 다르면 어느 그림이 어느 자리인지 알 수 없다. 잘못된 그림을 넣느니 글자로 남긴다.
            debug = payload.get("widgets_debug") or {}
            log.warning("widget count mismatch %s: screen %s, markdown %s, %s", job.id, len(widgets), expected,
                        f"{[w.get('component') for w in debug.get('widgets') or []]} {debug.get('rootInfo')} {debug.get('screen')}"[:900]
                        if isinstance(debug, dict) else "")
            widgets = None
        saved = {}
        for item in widgets if isinstance(widgets, list) else []:
            if not isinstance(item, dict) or not isinstance(item.get("index"), int) or not 0 <= item["index"] < 500:
                continue
            if not isinstance(item.get("png"), str):
                log.warning("widget %s of %s not captured: %s", item["index"] + 1, job.id, item.get("error"))
                continue
            try:
                data = base64.b64decode(item["png"], validate=True)
            except (binascii.Error, ValueError):
                continue
            if not data.startswith(b"\x89PNG"):
                continue
            if not saved and folder.exists():  # 새로 찍었으면 예전 캡처는 지운다
                for old in folder.glob("widget-*.png"):
                    old.unlink()
            folder.mkdir(parents=True, exist_ok=True)
            name = f"widget-{item['index'] + 1:02d}.png"
            (folder / name).write_bytes(data)
            saved[item["index"]] = f"{relative}/{name}"
        if not saved and folder.exists():  # 이번에 못 찍었으면 이전 회수에서 찍은 이미지를 쓴다
            for file in sorted(folder.glob("widget-*.png")):
                saved[int(file.stem.split("-")[1]) - 1] = f"{relative}/{file.name}"
        return saved

    def _retry(self, job: Job, detail: str, now: float, *, kind: str) -> str:
        attempts = job.collect_attempts + 1
        if attempts >= (NOT_READY_LIMIT if kind == "not_ready" else ERROR_LIMIT):
            return self._fail(job, f"{detail} ({attempts}회 시도)")
        delay = min(300 * 2 ** (attempts - 1), 3600)
        self.db.update_job(job.id, collect_attempts=attempts, collect_next_at=now + delay, collect_error=detail)
        return "retry"

    def _fail(self, job: Job, detail: str) -> str:
        self.db.update_job(job.id, collect_status=COLLECT_FAILED, collect_error=detail[:500], collect_next_at=None)
        log.warning("summary collect failed %s: %s", job.id, detail)
        if (job.finished_at or 0) >= self._since():
            self.notice(f"⚠️ #{job.id} 요약 md 회수 실패: {detail}\n{job.title or job.video_id}\n"
                        f"{job.conversation_url or ''}\n다시 시도: python -m app.cli recollect {job.id}")
        else:
            self._backfill_done()
        return "failed"

    def _backfill_done(self) -> None:
        if self.db.get_state("collect_backfill_noticed"):
            return
        since = self._since()
        rows = self.db.conn.execute(
            "SELECT collect_status, COUNT(*) FROM jobs WHERE status = ? AND conversation_url IS NOT NULL"
            " AND finished_at < ? GROUP BY collect_status", (HANDED_OFF, since)).fetchall()
        counts = {status: count for status, count in rows}
        if counts.get(None):
            return
        self.db.set_state("collect_backfill_noticed", True)
        self.notice(f"📄 기존 전달 작업의 요약 회수를 마쳤습니다. 저장 {counts.get(COLLECTED, 0)}건, "
                    f"실패 {counts.get(COLLECT_FAILED, 0)}건\n{self.config.summaries_dir}")

    def organize(self) -> int:
        """채널 폴더 밖에 있는 기존 요약 파일을 채널 폴더로 옮기고 DB 경로를 고친다. 여러 번 실행해도 같다."""
        root = self.config.summaries_dir
        moved = 0
        rows = self.db.conn.execute("SELECT * FROM jobs WHERE result_path IS NOT NULL").fetchall()
        for job in map(Job.from_row, rows):
            old = Path(job.result_path)
            if old.parent != root or not old.exists():
                continue
            target = root / channel_dirname(job) / old.name
            if target.exists():
                target = target.with_name(f"{old.stem}_{job.site}_{job.id}.md")
            target.parent.mkdir(parents=True, exist_ok=True)
            old.replace(target)
            self.db.update_job(job.id, result_path=str(target))
            moved += 1
        if moved:
            log.info("moved %s summaries into channel folders", moved)
        return moved

    def reset(self, job_id: str) -> Job | None:
        with self.db.transaction():
            job = self.db.find_job_by_prefix(job_id)
            if not job or job.status != HANDED_OFF or not job.conversation_url:
                return None
            self.db.delete_state(f"collect_hash:{job.id}")
            # result_path는 남겨 다시 회수하면 같은 파일을 덮어쓴다.
            return self.db.update_job(job.id, collect_status=None, collect_attempts=0, collect_next_at=None,
                                      collect_error=None, affine_status=None, affine_attempts=0, affine_next_at=None,
                                      affine_error=None)

    def counts(self) -> dict:
        rows = self.db.conn.execute(
            "SELECT COALESCE(collect_status, 'pending'), COUNT(*) FROM jobs WHERE status = ?"
            " AND conversation_url IS NOT NULL GROUP BY 1", (HANDED_OFF,)).fetchall()
        return {status: count for status, count in rows}
