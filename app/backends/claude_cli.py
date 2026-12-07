"""선택적 공식 Claude CLI 백엔드. OAuth 토큰을 직접 다루지 않는다."""
from __future__ import annotations

import asyncio
import json
import logging

import markdown

from ..scheduler import GoneError, Scheduler
from ..transcript import _child_env

log = logging.getLogger(__name__)


async def run(scheduler: Scheduler):
    while True:
        job = scheduler.next_job(backend="cli")
        if not job:
            await asyncio.sleep(2)
            continue
        proc = None
        try:
            args = [scheduler.config.claude_cli_path, "-p", "--output-format", "json",
                    "--max-turns", "1", "--tools", "", "--no-session-persistence",
                    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
            if scheduler.config.claude_cli_model:
                args += ["--model", scheduler.config.claude_cli_model]
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=_child_env(), limit=16 * 1024 * 1024,
            )
            communication = asyncio.create_task(proc.communicate(job["prompt"].encode()))
            started = scheduler.clock()
            try:
                while not communication.done():
                    await asyncio.wait({communication}, timeout=30)
                    scheduler.heartbeat(job["job_id"], job["lease_token"], "generating", 0)
                    if scheduler.clock() - started > scheduler.config.job_timeout_seconds:
                        raise TimeoutError("Claude CLI 생성 시간 초과")
                stdout, stderr = await communication
            finally:
                if proc.returncode is None:
                    proc.kill()
                await asyncio.gather(communication, return_exceptions=True)
            if proc.returncode:
                raise RuntimeError(stderr.decode("utf-8", "replace")[-1500:] or f"Claude CLI exit {proc.returncode}")
            result = json.loads(stdout)
            if result.get("is_error"):
                raise RuntimeError(str(result.get("result") or result.get("errors")))
            text = result.get("result", "")
            scheduler.result(job["job_id"], job["lease_token"],
                             {"status": "ok", "text": text, "html": markdown.markdown(text, extensions=["tables", "fenced_code"])})
        except GoneError:
            pass  # /cancel 또는 lease 만료
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Claude CLI failed")
            try:
                scheduler.result(job["job_id"], job["lease_token"],
                                 {"status": "timeout" if isinstance(exc, TimeoutError) else "error", "detail": str(exc)})
            except GoneError:
                pass
        finally:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
