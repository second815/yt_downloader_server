from aiohttp.test_utils import TestClient, TestServer
import pytest

from app.worker_api import create_app
from tests.conftest import ready


@pytest.fixture
async def client(scheduler, config):
    async with TestClient(TestServer(create_app(scheduler)), headers={"X-Worker-Token": config.worker_token, "X-Worker-Protocol": "handoff-v1"}) as client:
        yield client


async def test_auth_health_and_no_cors(client):
    response = await client.get("/api/health", headers={"X-Worker-Token": "bad", "Origin": "https://evil.test"})
    assert response.status == 401
    response = await client.get("/api/health")
    assert response.status == 200 and (await response.json())["ok"]
    assert "Access-Control-Allow-Origin" not in response.headers
    assert (await client.get("/api/jobs/next")).status == 204


async def test_claim_heartbeat_result_and_stale_token(client, scheduler, db):
    job = ready(scheduler)
    response = await client.get("/api/jobs/next", headers={"X-Worker-Busy": "1"})
    assert response.status == 204
    assignment = await (await client.get("/api/jobs/next")).json()
    assert assignment["job_id"] == job.id
    endpoint = f"/api/jobs/{job.id}"
    assert (await client.post(endpoint + "/heartbeat", json={"stage": "sent"})).status == 410
    headers = {"X-Lease-Token": assignment["lease_token"]}
    assert (await client.post(endpoint + "/heartbeat", headers=headers, json={"stage": "sent", "chars": 10})).status == 200
    result = {"status": "handed_off", "conversation_url": "https://chatgpt.com/c/test"}
    assert (await client.post(endpoint + "/result", headers=headers, json=result)).status == 200
    assert (await client.post(endpoint + "/result", headers=headers, json=result)).status == 200
    assert db.get_job(job.id).status == "handed_off"


@pytest.mark.parametrize("body", [[], {"status": "unknown"}, {"status": "ok", "html": {}}, {"status": ["ok"]}])
async def test_invalid_payload_is_400(client, scheduler, body):
    job = ready(scheduler)
    assignment = scheduler.next_job()
    response = await client.post(f"/api/jobs/{job.id}/result", json=body,
                                 headers={"X-Lease-Token": assignment["lease_token"]})
    assert response.status == 400


async def test_legacy_extension_cannot_claim_new_jobs(client, scheduler, db):
    job = ready(scheduler)
    response = await client.get("/api/jobs/next", headers={"X-Worker-Protocol": ""})
    assert response.status == 204
    assert response.headers["X-Worker-Update-Required"] == "handoff-v1"
    assert db.get_job(job.id).status == "ready"
    assert db.get_state("worker_update_required") is True


async def test_next_reports_extension_build_for_self_reload(client, tmp_path):
    from app.chrome import extension_build
    response = await client.get("/api/jobs/next")
    build = response.headers["X-Worker-Build"]
    assert len(build) == 16 and build == extension_build()
    (tmp_path / "ext").mkdir()
    (tmp_path / "ext" / "a.js").write_text("1")
    (tmp_path / "ext" / "config.local.json").write_text("secret")
    first = extension_build(tmp_path / "ext")
    (tmp_path / "ext" / "config.local.json").write_text("other secret")
    assert extension_build(tmp_path / "ext") == first
    (tmp_path / "ext" / "a.js").write_text("22")
    assert extension_build(tmp_path / "ext") != first
