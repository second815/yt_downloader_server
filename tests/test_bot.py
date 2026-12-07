from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import NetworkError

from app.bot import TelegramBot
from tests.conftest import ready
from tests.test_scheduler import complete


@pytest.fixture
def bot(scheduler, monkeypatch):
    # Application 생성조차 Telegram 연결이 필요 없지만 테스트는 전송 인터페이스만 주입한다.
    result = TelegramBot.__new__(TelegramBot)
    result.scheduler, result.config, result.db = scheduler, scheduler.config, scheduler.db
    result.application = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock()))
    result._last_status, result._retry_at = {}, {}
    return result


async def test_unallowed_chat_cannot_enqueue(bot, db):
    message = SimpleNamespace(text="https://youtu.be/abcdefghijk", caption=None, reply_text=AsyncMock())
    await bot.handle(SimpleNamespace(effective_chat=SimpleNamespace(id=999), effective_message=message), None)
    message.reply_text.assert_not_called()
    assert not db.recent_jobs()


async def test_entities_are_enqueued_and_subscribed(bot, config, db):
    config.allowed_chat_ids = frozenset({123})
    reply = AsyncMock(return_value=SimpleNamespace(message_id=10))
    message = SimpleNamespace(text="공유 링크", caption=None, reply_text=reply,
                              entities=[SimpleNamespace(url="https://youtube.com/live/abcdefghijk")], caption_entities=None)
    await bot.handle(SimpleNamespace(effective_chat=SimpleNamespace(id=123), effective_message=message), None)
    job = db.recent_jobs()[0]
    assert job.video_id == "abcdefghijk" and db.subscribers(job.id)[0].status_msg_id == 10


async def test_handoff_notice_is_one_message_without_answer_or_attachment(bot, scheduler, db):
    job = ready(scheduler)
    complete(scheduler, scheduler.next_job())
    done = db.get_job(job.id)
    bot.application.bot.send_message.side_effect = NetworkError("offline")
    with pytest.raises(NetworkError):
        await bot._deliver(123, done, 7)
    assert db.get_state("handoff-notice:7") is None
    bot.application.bot.send_message.side_effect = None
    bot.application.bot.send_message.reset_mock()
    await bot._deliver(123, done, 7)
    await bot._deliver(123, done, 7)
    assert bot.application.bot.send_message.call_count == 1
    assert "요약 요청을 전달했습니다" in bot.application.bot.send_message.call_args.args[1]
    assert "https://chatgpt.com/c/test" in bot.application.bot.send_message.call_args.args[1]
    bot.application.bot.send_document.assert_not_awaited()
    assert db.get_state("handoff-notice:7") is True


async def test_request_while_worker_down_gets_immediate_reason(bot, config, db):
    config.allowed_chat_ids = frozenset({123})
    reply = AsyncMock(return_value=SimpleNamespace(message_id=10))
    message = SimpleNamespace(text="https://youtu.be/abcdefghijk", caption=None, reply_text=reply,
                              entities=None, caption_entities=None)
    await bot.handle(SimpleNamespace(effective_chat=SimpleNamespace(id=123), effective_message=message), None)
    texts = [call.args[0] for call in reply.call_args_list]
    assert any("Chrome 확장 연결 끊김" in t for t in texts)
    assert "Chrome 확장 연결 끊김" in bot.progress(db.recent_jobs()[0])
