from pathlib import Path

import pytest

from app.affine import AffineError, affine_markdown
from app.config import load_config
from tests.test_collect import drain, handed_off


class FakeSession:
    docs: dict = {}
    folders: list = []
    calls: list = []
    fail: list = []

    def __init__(self, config):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def call(self, name, arguments):
        FakeSession.calls.append((name, arguments))
        if FakeSession.fail:
            raise AffineError(FakeSession.fail.pop(0))
        if name == "find_doc_by_title":
            return {"matches": [{"id": d, "title": t, "inTrash": False} for d, t in FakeSession.docs.items()
                                if t == arguments["title"]]}
        if name == "list_organize_nodes":
            return {"nodes": [{"id": f"f{i}", "parentId": None, "type": "folder", "data": n}
                              for i, n in enumerate(FakeSession.folders)]}
        if name == "create_folder":
            FakeSession.folders.append(arguments["name"])
            return {"id": f"f{len(FakeSession.folders) - 1}"}
        if name == "create_doc_from_markdown":
            doc = f"doc{len(FakeSession.docs)}"
            FakeSession.docs[doc] = arguments["title"]
            return {"docId": doc, "title": arguments["title"]}
        if name == "upload_blob":
            return {"key": f"blob-{arguments['filename']}"}
        if name in ("replace_doc_with_markdown", "append_markdown", "append_block"):
            return {"ok": True}
        raise AssertionError(name)


@pytest.fixture
def affine(scheduler, config):
    config.affine_workspace_id = "ws1"
    config.affine_base_url = "https://affine.example.com"
    FakeSession.docs, FakeSession.folders, FakeSession.calls, FakeSession.fail = {}, [], [], []
    scheduler.affine.session_factory = FakeSession
    return scheduler.affine


def collected(scheduler, clock, config, **kwargs):
    job = handed_off(scheduler, **kwargs)
    clock.advance(config.collect_delay_seconds)
    task = scheduler.collector.next_task()
    scheduler.collector.result(job.id, task["lease_token"], {"status": "ok", "markdown": "## 한 줄 요약\n본문", "complete": True})
    return scheduler.db.get_job(job.id)


async def test_upload_into_channel_folder_and_notify_link(scheduler, clock, config, affine):
    affine.next_job()  # 기능 도입 시점
    clock.advance(1)
    job = collected(scheduler, clock, config)
    assert not [n for n in drain(scheduler) if "md로 저장" in n]  # 링크와 함께 한 번만 알린다
    assert (await affine.process(affine.next_job())) == "uploaded"
    saved = scheduler.db.get_job(job.id)
    assert saved.affine_status == "uploaded" and saved.affine_doc_id == "doc0"
    create = next(args for name, args in FakeSession.calls if name == "create_doc_from_markdown")
    assert create["folderId"] == "f0" and FakeSession.folders == ["경제 채널"]
    assert create["title"].endswith("_경제 채널_AI 반도체 전망 리스크")
    assert create["markdown"].startswith("- 채널: 경제 채널\n- 영상: https://www.youtube.com/watch?v=abcdefghijk")
    assert "title:" not in create["markdown"] and "## 한 줄 요약" in create["markdown"]
    notices = drain(scheduler)
    assert any("https://affine.example.com/workspace/ws1/doc0" in n for n in notices)
    assert affine.next_job() is None


async def test_retry_reuses_existing_doc_and_folder(scheduler, clock, config, affine):
    job = collected(scheduler, clock, config)
    FakeSession.fail = ["websocket error"]
    assert (await affine.process(affine.next_job())) == "retry"
    assert scheduler.db.get_job(job.id).affine_error.endswith("websocket error")
    assert affine.next_job() is None
    clock.advance(300)
    await affine.process(affine.next_job())
    # 저장 직후 DB 기록 전에 죽은 경우: 같은 제목 문서를 재사용한다
    scheduler.db.update_job(job.id, affine_status=None, affine_doc_id=None)
    await affine.process(affine.next_job())
    assert len(FakeSession.docs) == 1 and len(FakeSession.folders) == 1
    assert scheduler.db.get_job(job.id).affine_doc_id == "doc0"


async def test_gives_up_after_limit_and_reupload_resets(scheduler, clock, config, affine):
    affine.next_job()
    clock.advance(1)
    job = collected(scheduler, clock, config)
    drain(scheduler)
    for _ in range(8):
        FakeSession.fail = ["down"]
        await affine.process(affine.next_job())
        clock.advance(3600)
    assert scheduler.db.get_job(job.id).affine_status == "failed"
    assert any("AFFiNE 업로드 실패" in n and "md는 저장됨" in n for n in drain(scheduler))
    assert affine.reset(job.id).affine_status is None
    assert (await affine.process(affine.next_job())) == "uploaded"


async def test_backfill_sends_links_in_chunks(scheduler, clock, config, affine):
    for c in "abcdefghij":
        job = handed_off(scheduler, f"https://youtu.be/abcdefghij{c}", conversation=f"https://chatgpt.com/c/old-{c}")
        scheduler.db.update_job(job.id, title=f"긴 제목 {c} " + "가" * 600)
    clock.advance(config.collect_delay_seconds)
    while task := scheduler.collector.next_task():
        scheduler.collector.result(task["collect_id"], task["lease_token"], {"status": "ok", "markdown": "본문", "complete": True})
    drain(scheduler)
    while job := affine.next_job():
        await affine.process(job)
    notices = drain(scheduler)
    assert len(notices) >= 2 and all(len(n) <= 4000 for n in notices)
    assert notices[0].startswith("📄 기존 요약 10건을 AFFiNE에 올렸습니다")
    assert sum(n.count("/workspace/ws1/") for n in notices) == 10


def test_markdown_drops_front_matter_and_title():
    class J:
        channel, url, conversation_url = "채널", "https://youtu.be/x", None
    text = '---\ntitle: "제목"\n---\n\n# 제목\n\n## 본문\n내용\n'
    assert affine_markdown(J, text) == "- 채널: 채널\n- 영상: https://youtu.be/x\n\n---\n\n## 본문\n내용\n"


def test_workspace_id_comes_from_affine_env_file(tmp_path):
    other = tmp_path / "affine.env"
    other.write_text("AFFINE_YOUTUBESUMMARY_WORKSPACE_ID=ws-from-file\nAFFINE_YOUTUBESUMMARY_WORKSPACE_TOKEN=aff_mcp_x\n")
    config = load_config(env={"WORKER_TOKEN": "x" * 20, "AFFINE_ENV_FILE": str(other), "AFFINE_BASE_URL": "https://affine.example.com/"})
    assert config.affine_workspace_id == "ws-from-file"
    assert load_config(env={"WORKER_TOKEN": "x" * 20}).affine_workspace_id is None


async def test_images_are_uploaded_in_order_and_reupload_keeps_the_doc(scheduler, clock, config, affine):
    job = collected(scheduler, clock, config)
    md = Path(job.result_path)
    (md.parent / "assets" / job.id).mkdir(parents=True)
    (md.parent / "assets" / job.id / "widget-01.png").write_bytes(b"\x89PNG1")
    md.write_text(f"# 제목\n\n앞 글\n\n![위젯 1](assets/{job.id}/widget-01.png)\n\n뒤 글\n")
    assert await affine.process(affine.next_job()) == "uploaded"
    names = [name for name, _ in FakeSession.calls]
    assert names[-3:] == ["upload_blob", "append_block", "append_markdown"]
    args = dict(FakeSession.calls)
    assert args["append_block"]["type"] == "image" and args["append_block"]["sourceId"].startswith(f"blob-{job.id}-widget-01-")
    assert args["append_markdown"]["markdown"] == "뒤 글\n"
    affine.reset(job.id)
    FakeSession.calls = []
    await affine.process(affine.next_job())
    names = [name for name, _ in FakeSession.calls]
    assert "create_doc_from_markdown" not in names and names[1] == "replace_doc_with_markdown"
    assert scheduler.db.get_job(job.id).affine_doc_id == "doc0"
