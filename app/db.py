"""SQLite 저장소 (표준 sqlite3).

DB가 유일한 상태 저장소다. 데몬과 `app.cli`가 같은 파일을 쓰므로(WAL), 일시정지/쿨다운 같은
운영 상태도 메모리가 아니라 `state` 테이블에 둔다.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Iterable

# 상태 전이: queued → transcribing → ready → assigned → done | failed | canceled
QUEUED = "queued"
TRANSCRIBING = "transcribing"
READY = "ready"
ASSIGNED = "assigned"
DONE = "done"
HANDED_OFF = "handed_off"
FAILED = "failed"
CANCELED = "canceled"

ACTIVE_STATUSES = (QUEUED, TRANSCRIBING, READY, ASSIGNED)
FINAL_STATUSES = (DONE, HANDED_OFF, FAILED, CANCELED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    video_id         TEXT NOT NULL,
    url              TEXT NOT NULL,
    title            TEXT,
    channel          TEXT,
    duration         INTEGER,
    site             TEXT NOT NULL,
    origin_site      TEXT,              -- FALLBACK_SITE로 바뀌기 전 사이트
    status           TEXT NOT NULL,
    prompt           TEXT,
    transcript_lang  TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    lease_until      REAL,
    lease_token      TEXT,
    assigned_at      REAL,
    stage            TEXT,
    stage_chars      INTEGER,
    queue_key        REAL,              -- ready 작업 정렬 키 (작을수록 먼저)
    force            INTEGER NOT NULL DEFAULT 0,
    conversation_url TEXT,
    result_path      TEXT,
    result_html      TEXT,
    result_text      TEXT,
    error            TEXT,
    collect_status   TEXT,              -- 요약 .md 회수: NULL(대기) | collected | failed
    collect_attempts INTEGER NOT NULL DEFAULT 0,
    collect_next_at  REAL,
    collect_error    TEXT,
    affine_status    TEXT,              -- AFFiNE 업로드: NULL(대기) | uploaded | failed
    affine_doc_id    TEXT,
    affine_attempts  INTEGER NOT NULL DEFAULT 0,
    affine_next_at   REAL,
    affine_error     TEXT,
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    finished_at      REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS jobs_video_site ON jobs(video_id, site);

-- 한 작업을 여러 요청(채팅/메시지)이 기다릴 수 있다(같은 video_id+site 병합).
CREATE TABLE IF NOT EXISTS subscribers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        TEXT NOT NULL,
    chat_id       INTEGER NOT NULL,
    status_msg_id INTEGER,
    delivered     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS subscribers_job ON subscribers(job_id);

-- 일일 상한 계산용 배정 기록
CREATE TABLE IF NOT EXISTS assignments (
    job_id      TEXT NOT NULL,
    site        TEXT NOT NULL,
    assigned_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS assignments_site_time ON assignments(site, assigned_at);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


@dataclass
class Job:
    id: str
    video_id: str
    url: str
    title: str | None
    channel: str | None
    duration: int | None
    site: str
    origin_site: str | None
    status: str
    prompt: str | None
    transcript_lang: str | None
    attempts: int
    lease_until: float | None
    lease_token: str | None
    assigned_at: float | None
    stage: str | None
    stage_chars: int | None
    queue_key: float | None
    force: int
    conversation_url: str | None
    result_path: str | None
    result_html: str | None
    result_text: str | None
    error: str | None
    collect_status: str | None
    collect_attempts: int
    collect_next_at: float | None
    collect_error: str | None
    affine_status: str | None
    affine_doc_id: str | None
    affine_attempts: int
    affine_next_at: float | None
    affine_error: str | None
    created_at: float
    updated_at: float
    finished_at: float | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Job":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


@dataclass
class Subscriber:
    id: int
    job_id: str
    chat_id: int
    status_msg_id: int | None
    delivered: int = 0


_JOB_COLUMNS = {f.name for f in fields(Job)}


class DB:
    def __init__(self, path: str | Path, *, clock=time.time):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript(SCHEMA)
        # 기존 개발 DB도 보존하며 새 필드만 추가한다.
        for table, column, definition in (("jobs", "lease_token", "TEXT"),
                                           ("jobs", "collect_status", "TEXT"),
                                           ("jobs", "collect_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                           ("jobs", "collect_next_at", "REAL"),
                                           ("jobs", "collect_error", "TEXT"),
                                           ("jobs", "affine_status", "TEXT"),
                                           ("jobs", "affine_doc_id", "TEXT"),
                                           ("jobs", "affine_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                           ("jobs", "affine_next_at", "REAL"),
                                           ("jobs", "affine_error", "TEXT"),
                                           ("subscribers", "delivered", "INTEGER NOT NULL DEFAULT 0")):
            columns = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @contextmanager
    def transaction(self):
        """CLI와 데몬의 접수/배정을 하나의 원자적 변경으로 묶는다. await 금지."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()

    # ---- jobs -------------------------------------------------------------

    def create_job(self, *, video_id: str, url: str, site: str, force: bool = False) -> Job:
        now = self.clock()
        job_id = uuid.uuid4().hex[:8]
        self.conn.execute(
            "INSERT INTO jobs (id, video_id, url, site, status, force, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, video_id, url, site, QUEUED, int(force), now, now),
        )
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return Job.from_row(row) if row else None

    def find_job_by_prefix(self, prefix: str) -> Job | None:
        prefix = prefix.strip().lstrip("#")
        if not prefix or any(c not in "0123456789abcdef" for c in prefix):
            return None
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE id LIKE ? ORDER BY created_at DESC LIMIT 2", (prefix + "%",)
        ).fetchall()
        return Job.from_row(rows[0]) if len(rows) == 1 else None

    def update_job(self, job_id: str, **values: Any) -> Job | None:
        unknown = set(values) - _JOB_COLUMNS
        if unknown:
            raise KeyError(f"unknown job columns: {unknown}")
        values["updated_at"] = self.clock()
        cols = ", ".join(f"{k} = ?" for k in values)
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*values.values(), job_id))
        return self.get_job(job_id)

    def find_active(self, video_id: str, site: str) -> Job | None:
        row = self.conn.execute(
            f"SELECT * FROM jobs WHERE video_id = ? AND site = ? AND status IN ({_qs(ACTIVE_STATUSES)})"
            " ORDER BY created_at LIMIT 1",
            (video_id, site, *ACTIVE_STATUSES),
        ).fetchone()
        return Job.from_row(row) if row else None

    def find_cached(self, video_id: str, site: str) -> Job | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE video_id = ? AND site = ? AND status = ? AND result_html IS NOT NULL"
            " ORDER BY finished_at DESC LIMIT 1",
            (video_id, site, DONE),
        ).fetchone()
        return Job.from_row(row) if row else None

    def jobs_with_status(self, *statuses: str, order: str = "created_at") -> list[Job]:
        if order not in ("created_at", "queue_key, created_at"):
            raise ValueError("invalid job ordering")
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE status IN ({_qs(statuses)}) ORDER BY {order}", statuses
        ).fetchall()
        return [Job.from_row(r) for r in rows]

    def next_queued(self) -> Job | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY created_at LIMIT 1", (QUEUED,)
        ).fetchone()
        return Job.from_row(row) if row else None

    def ready_jobs(self) -> list[Job]:
        return self.jobs_with_status(READY, order="queue_key, created_at")

    def assigned_jobs(self) -> list[Job]:
        return self.jobs_with_status(ASSIGNED)

    def front_queue_key(self) -> float:
        row = self.conn.execute("SELECT MIN(queue_key) FROM jobs WHERE status = ?", (READY,)).fetchone()
        current = row[0]
        return (current - 1.0) if current is not None else self.clock()

    def recent_jobs(self, limit: int = 10) -> list[Job]:
        rows = self.conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [Job.from_row(r) for r in rows]

    def count_by_status(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
        return {r[0]: r[1] for r in rows}

    def count_done_since(self, since: float) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT site, COUNT(*) FROM jobs WHERE status IN (?, ?) AND finished_at >= ? GROUP BY site",
            (DONE, HANDED_OFF, since),
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def reset_stale_transcribing(self) -> int:
        """데몬이 자막 추출 중에 죽었으면 다시 queued로 돌린다."""
        cur = self.conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE status = ?", (QUEUED, self.clock(), TRANSCRIBING)
        )
        return cur.rowcount

    # ---- subscribers ----------------------------------------------------

    def add_subscriber(self, job_id: str, chat_id: int, status_msg_id: int | None) -> None:
        self.conn.execute(
            "INSERT INTO subscribers (job_id, chat_id, status_msg_id) VALUES (?, ?, ?)",
            (job_id, chat_id, status_msg_id),
        )

    def subscribers(self, job_id: str) -> list[Subscriber]:
        rows = self.conn.execute(
            "SELECT id, job_id, chat_id, status_msg_id, delivered FROM subscribers WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
        return [Subscriber(*r) for r in rows]

    def mark_delivered(self, subscriber_id: int) -> None:
        self.conn.execute("UPDATE subscribers SET delivered = 1 WHERE id = ?", (subscriber_id,))

    def pending_subscribers(self) -> list[Subscriber]:
        rows = self.conn.execute(
            "SELECT s.id, s.job_id, s.chat_id, s.status_msg_id, s.delivered FROM subscribers s "
            "JOIN jobs j ON j.id = s.job_id WHERE s.delivered = 0 "
            "ORDER BY s.id"
        ).fetchall()
        return [Subscriber(*r) for r in rows]

    # ---- assignments ----------------------------------------------------

    def record_assignment(self, job_id: str, site: str, ts: float) -> None:
        self.conn.execute("INSERT INTO assignments (job_id, site, assigned_at) VALUES (?, ?, ?)", (job_id, site, ts))

    def count_assignments(self, site: str, since: float) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM assignments WHERE site = ? AND assigned_at >= ?", (site, since)
        ).fetchone()
        return int(row[0])

    def refund_assignment(self, job_id: str) -> None:
        """사이트에 메시지가 실제로 안 간 배정(로그인/검사/한도 화면)은 일일 상한에서 뺀다."""
        self.conn.execute(
            "DELETE FROM assignments WHERE rowid = (SELECT MAX(rowid) FROM assignments WHERE job_id = ?)",
            (job_id,),
        )

    # ---- state (key/value, JSON) ---------------------------------------

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        if row is None or row[0] is None:
            return default
        return json.loads(row[0])

    def set_state(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def delete_state(self, key: str) -> None:
        self.conn.execute("DELETE FROM state WHERE key = ?", (key,))


def _qs(items: Iterable) -> str:
    return ", ".join("?" for _ in items)
