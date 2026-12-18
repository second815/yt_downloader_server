"""회수한 요약 .md를 AFFiNE 워크스페이스에 올리고 링크를 Telegram으로 알린다.

쓰기는 사용자가 `affine-mcp login --save-credentials`로 로그인해 둔 affine-mcp CLI(stdio MCP)를 쓴다.
워크스페이스의 aff_mcp 토큰은 AFFiNE 내장 MCP용으로 읽기/검색만 되므로 쓰지 않는다.
한 번에 한 건, 같은 제목 문서가 이미 있으면 새로 만들지 않는다(재시도해도 중복 없음).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
from pathlib import Path

from .db import HANDED_OFF, Job
from .widgets import split_images

log = logging.getLogger(__name__)

UPLOADED = "uploaded"
UPLOAD_FAILED = "failed"
UPLOAD_LIMIT = 8  # 5분→10분→…→1시간 간격, 약 5시간
CALL_TIMEOUT = 180


class AffineError(RuntimeError):
    pass


def doc_title(job: Job) -> str:
    return Path(job.result_path).stem if job.result_path else (job.title or job.video_id)


def affine_markdown(job: Job, text: str) -> str:
    """로컬 md의 YAML 머리말과 첫 제목은 AFFiNE에서 그대로 보이므로 짧은 정보 목록으로 바꾼다."""
    body = text
    if body.startswith("---\n"):
        end = body.find("\n---\n", 4)
        if end != -1:
            body = body[end + 5:]
    body = body.lstrip("\n")
    first = body.split("\n", 1)
    if first and first[0].startswith("# "):
        body = first[1] if len(first) > 1 else ""
    info = [f"- 채널: {job.channel or '-'}", f"- 영상: {job.url}"]
    if job.conversation_url:
        info.append(f"- 대화: {job.conversation_url}")
    return "\n".join(info) + "\n\n---\n\n" + body.strip() + "\n"


def _find(value, keys: tuple[str, ...]):
    """도구 결과에서 문서/폴더 ID를 찾는다 (결과 형식 변화에 견디도록 재귀 탐색)."""
    if isinstance(value, dict):
        for key in keys:
            if isinstance(value.get(key), str) and value[key]:
                return value[key]
        for item in value.values():
            found = _find(item, keys)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find(item, keys)
            if found:
                return found
    return None


class McpSession:
    """affine-mcp CLI와 stdio JSON-RPC로 통신한다."""

    def __init__(self, config):
        self.config = config
        self.proc = None
        self._id = 0

    async def __aenter__(self):
        binary = shutil.which(self.config.affine_mcp_path) or self.config.affine_mcp_path
        env = dict(os.environ, AFFINE_OPERATION_DIR=str(self.config.affine_operation_dir))
        env["PATH"] = env.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin"  # node 위치
        self.proc = await asyncio.create_subprocess_exec(
            binary, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, limit=64 * 1024 * 1024)
        await self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "ytsum", "version": "1"}})
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    async def __aexit__(self, *exc):
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()

    async def _send(self, message: dict):
        self.proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def _request(self, method: str, params: dict):
        self._id += 1
        request_id = self._id
        await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

        async def read():
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    err = (await self.proc.stderr.read())[-1500:].decode(errors="replace")
                    raise AffineError(f"affine-mcp 종료: {err.strip() or '출력 없음'}")
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if message.get("id") == request_id:
                    return message
        message = await asyncio.wait_for(read(), CALL_TIMEOUT)
        if "error" in message:
            raise AffineError(f"{method}: {message['error'].get('message', message['error'])}")
        return message.get("result", {})

    async def call(self, name: str, arguments: dict):
        result = await self._request("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise AffineError(f"{name}: {text[:500]}")
        if "structuredContent" in result:
            return result["structuredContent"]
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text


class AffineUploader:
    def __init__(self, config, db, *, clock, notice, session_factory=McpSession):
        self.config, self.db, self.clock, self.notice = config, db, clock, notice
        self.session_factory = session_factory

    @property
    def enabled(self) -> bool:
        return bool(self.config.affine_workspace_id)

    def _since(self) -> float:
        since = self.db.get_state("affine_since")
        if since is None:
            since = self.clock()
            self.db.set_state("affine_since", since)
        return since

    def next_job(self) -> Job | None:
        if not self.enabled:
            return None
        self._since()
        row = self.db.conn.execute(
            "SELECT * FROM jobs WHERE status = ? AND collect_status = 'collected' AND result_path IS NOT NULL"
            " AND affine_status IS NULL AND COALESCE(affine_next_at, 0) <= ? ORDER BY finished_at DESC LIMIT 1",
            (HANDED_OFF, self.clock())).fetchone()
        return Job.from_row(row) if row else None

    def doc_url(self, doc_id: str) -> str:
        return f"{self.config.affine_base_url}/workspace/{self.config.affine_workspace_id}/{doc_id}"

    async def _folder(self, session, name: str) -> str | None:
        workspace = self.config.affine_workspace_id
        listing = await session.call("list_organize_nodes", {"workspaceId": workspace})
        nodes = listing.get("nodes", []) if isinstance(listing, dict) else []
        for node in nodes:
            if node.get("type") == "folder" and node.get("parentId") is None and node.get("data") == name:
                return node["id"]
        created = await session.call("create_folder", {"workspaceId": workspace, "name": name})
        return _find(created, ("id", "folderId", "nodeId"))

    async def upload(self, job: Job) -> str:
        from .collect import channel_dirname
        workspace = self.config.affine_workspace_id
        title = doc_title(job)
        md_path = Path(job.result_path)
        parts = split_images(affine_markdown(job, md_path.read_text(encoding="utf-8")))
        first = parts.pop(0)[1] if parts and parts[0][0] == "md" else "-"
        async with self.session_factory(self.config) as session:
            found = await session.call("find_doc_by_title", {"workspaceId": workspace, "title": title, "limit": 5})
            matches = found.get("matches") if isinstance(found, dict) else None
            if not isinstance(matches, list):
                raise AffineError(f"find_doc_by_title 결과 형식이 다릅니다: {str(found)[:200]}")
            existing = [m["id"] for m in matches if not m.get("inTrash") and m.get("id")]
            operation = f"ytsum-{job.id}-{int(self.clock())}"
            if existing:
                # 같은 문서의 내용만 바꾼다. 이미 보낸 링크가 그대로 유지되고, 중간에 끊긴 업로드도 처음부터 채운다.
                doc_id = job.affine_doc_id if job.affine_doc_id in existing else existing[0]
                await session.call("replace_doc_with_markdown", {"workspaceId": workspace, "docId": doc_id,
                                                                 "markdown": first, "operationId": operation})
            else:
                folder = await self._folder(session, channel_dirname(job))
                arguments = {"workspaceId": workspace, "title": title, "markdown": first, "operationId": operation}
                if folder:
                    arguments["folderId"] = folder
                created = await session.call("create_doc_from_markdown", arguments)
                doc_id = _find(created, ("docId", "id"))
                if not doc_id:
                    raise AffineError(f"문서 ID를 확인하지 못했습니다: {str(created)[:300]}")
            self.db.update_job(job.id, affine_doc_id=doc_id)
            for kind, value in parts:
                if kind == "md":
                    await session.call("append_markdown", {"workspaceId": workspace, "docId": doc_id,
                                                           "markdown": value, "return": "minimal"})
                    continue
                image = md_path.parent / value
                if not image.is_file():
                    continue
                data = image.read_bytes()
                # AFFiNE은 파일 이름을 이미지 키로 쓴다. 문서마다 겹치지 않게 작업 ID와 내용 해시를 넣는다.
                name = f"{job.id}-{image.stem}-{hashlib.sha256(data).hexdigest()[:12]}.png"
                blob = await session.call("upload_blob", {"workspaceId": workspace, "filename": name,
                                                          "content": base64.b64encode(data).decode(),
                                                          "encoding": "base64", "contentType": "image/png"})
                key = _find(blob, ("key", "sourceId", "blobId", "id"))
                if not key:
                    raise AffineError(f"이미지 키를 확인하지 못했습니다: {str(blob)[:200]}")
                await session.call("append_block", {"workspaceId": workspace, "docId": doc_id, "type": "image",
                                                    "sourceId": key, "return": "minimal"})
            return doc_id

    async def process(self, job: Job) -> str:
        try:
            doc_id = await self.upload(job)
        except asyncio.CancelledError:
            raise
        except (AffineError, OSError, asyncio.TimeoutError) as exc:
            return self._failed(job, str(exc) or exc.__class__.__name__)
        url = self.doc_url(doc_id)
        self.db.update_job(job.id, affine_status=UPLOADED, affine_doc_id=doc_id, affine_error=None, affine_next_at=None,
                           affine_attempts=job.affine_attempts + 1)
        log.info("summary uploaded to AFFiNE %s: %s", job.id, url)
        if (job.finished_at or 0) >= self._since():
            self.notice(f"📄 #{job.id} 요약을 저장하고 AFFiNE에 올렸습니다.\n{job.title or job.video_id}\n{url}")
        else:
            self._backfill_done()
        return "uploaded"

    def _failed(self, job: Job, detail: str) -> str:
        attempts = job.affine_attempts + 1
        log.warning("AFFiNE upload failed %s (%s): %s", job.id, attempts, detail)
        if attempts < UPLOAD_LIMIT:
            self.db.update_job(job.id, affine_attempts=attempts, affine_error=detail[:500],
                               affine_next_at=self.clock() + min(300 * 2 ** (attempts - 1), 3600))
            return "retry"
        self.db.update_job(job.id, affine_attempts=attempts, affine_status=UPLOAD_FAILED, affine_error=detail[:500],
                           affine_next_at=None)
        if (job.finished_at or 0) >= self._since():
            self.notice(f"⚠️ #{job.id} AFFiNE 업로드 실패: {detail[:300]}\n{job.title or job.video_id}\n"
                        f"md는 저장됨: {job.result_path}\n다시 시도: python -m app.cli reupload {job.id}")
        else:
            self._backfill_done()
        return "failed"

    def _backfill_done(self) -> None:
        if self.db.get_state("affine_backfill_noticed"):
            return
        rows = self.db.conn.execute(
            "SELECT * FROM jobs WHERE status = ? AND collect_status = 'collected' AND finished_at < ?"
            " ORDER BY finished_at", (HANDED_OFF, self._since())).fetchall()
        jobs = [Job.from_row(r) for r in rows]
        if any(job.affine_status is None for job in jobs):
            return
        self.db.set_state("affine_backfill_noticed", True)
        done = [job for job in jobs if job.affine_status == UPLOADED]
        failed = len(jobs) - len(done)
        header = f"📄 기존 요약 {len(done)}건을 AFFiNE에 올렸습니다" + (f" (실패 {failed}건)" if failed else "") + "."
        lines = [f"• {job.title or job.video_id}\n{self.doc_url(job.affine_doc_id)}" for job in done]
        message = header
        for line in lines:  # Telegram 한 메시지 4096자 제한
            if len(message) + len(line) + 2 > 3900:
                self.notice(message)
                message = ""
            message = f"{message}\n\n{line}" if message else line
        if message:
            self.notice(message)

    def reset(self, job_id: str) -> Job | None:
        job = self.db.find_job_by_prefix(job_id)
        if not job or job.collect_status != "collected":
            return None
        return self.db.update_job(job.id, affine_status=None, affine_attempts=0, affine_next_at=None,
                                  affine_error=None)

    def counts(self) -> dict:
        rows = self.db.conn.execute(
            "SELECT COALESCE(affine_status, 'pending'), COUNT(*) FROM jobs WHERE collect_status = 'collected'"
            " GROUP BY 1").fetchall()
        return {status: count for status, count in rows}
