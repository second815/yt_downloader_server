"""확장 전용 loopback API. CORS 헤더를 추가하지 않는다."""
from __future__ import annotations

import hmac
import json
import logging

from aiohttp import web

from .chrome import extension_build
from .db import ACTIVE_STATUSES
from .scheduler import GoneError, Scheduler

log = logging.getLogger(__name__)


def create_app(scheduler: Scheduler) -> web.Application:
    @web.middleware
    async def authenticated(request, handler):
        token = request.headers.get("X-Worker-Token", "")
        if not token or not hmac.compare_digest(token.encode(), scheduler.config.worker_token.encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            return await handler(request)
        except GoneError as exc:
            return web.json_response({"error": str(exc)}, status=410)
        except (ValueError, TypeError, KeyError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except web.HTTPException:
            raise
        except Exception:
            log.exception("worker API failure")
            return web.json_response({"error": "데몬 내부 오류, 로그를 확인하세요"}, status=500)

    async def body(request):
        try:
            value = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("JSON 객체가 필요합니다") from None
        if not isinstance(value, dict):
            raise ValueError("JSON 객체가 필요합니다")
        return value

    async def health(request):
        state = scheduler.status()
        return web.json_response({"ok": True, "paused": state["paused"],
                                  "mode": "handoff", "worker_update_required": state["worker_update_required"],
                                  "queue_len": sum(state["counts"].get(s, 0) for s in ACTIVE_STATUSES)})

    async def next_job(request):
        if request.headers.get("X-Worker-Protocol") != "handoff-v1":
            scheduler.db.set_state("worker_update_required", True)
            scheduler.next_job(busy=True)
            return web.Response(status=204, headers={"X-Worker-Update-Required": "handoff-v1"})
        scheduler.db.set_state("worker_update_required", False)
        scheduler.db.set_state("worker_protocol", "handoff-v1")
        result = scheduler.next_job(busy=request.headers.get("X-Worker-Busy") == "1")
        # 확장은 이 값이 바뀌면 스스로 다시 로드해 디스크의 새 코드를 적용한다.
        headers = {"X-Worker-Build": extension_build()}
        return web.json_response(result, headers=headers) if result else web.Response(status=204, headers=headers)

    async def heartbeat(request):
        value = await body(request)
        handed_off = scheduler.heartbeat(request.match_info["job_id"], request.headers.get("X-Lease-Token", ""),
                            value.get("stage"), value.get("chars", 0))
        return web.json_response({"lease_seconds": scheduler.config.lease_seconds, "handed_off": handed_off})

    async def result(request):
        scheduler.result(request.match_info["job_id"], request.headers.get("X-Lease-Token", ""), await body(request))
        return web.json_response({"ok": True})

    async def collect_next(request):
        task = scheduler.collector.next_task()
        return web.json_response(task) if task else web.Response(status=204)

    async def collect_result(request):
        outcome = scheduler.collector.result(request.match_info["job_id"], request.headers.get("X-Lease-Token", ""),
                                             await body(request))
        return web.json_response({"ok": True, "outcome": outcome})

    async def diagnostics(request):
        value = await body(request)
        if len(json.dumps(value, ensure_ascii=False)) > 8192:
            raise ValueError("진단 정보가 너무 큽니다")
        scheduler.db.set_state("worker_diagnostics", value)
        return web.json_response({"ok": True})

    app = web.Application(middlewares=[authenticated], client_max_size=64 * 1024 * 1024)
    app.add_routes([web.get("/api/health", health), web.get("/api/jobs/next", next_job),
                    web.post("/api/jobs/{job_id}/heartbeat", heartbeat),
                    web.post("/api/jobs/{job_id}/result", result),
                    web.get("/api/collect/next", collect_next),
                    web.post("/api/collect/{job_id}/result", collect_result),
                    web.post("/api/worker/diagnostics", diagnostics)])
    return app


async def start_server(scheduler: Scheduler) -> web.AppRunner:
    if scheduler.config.worker_host != "127.0.0.1":
        raise ValueError("worker API는 127.0.0.1에만 바인드할 수 있습니다")
    runner = web.AppRunner(create_app(scheduler))
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", scheduler.config.worker_port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
