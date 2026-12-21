import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import completion_handlers as handlers_module


class FakeCallback:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = SimpleNamespace(
            chat=SimpleNamespace(id=100),
            message_id=50,
            date=datetime(2026, 7, 18, 10, 0, tzinfo=timezone.utc),
        )
        self.from_user = SimpleNamespace(id=200, full_name="Участник")
        self.answers = []

    async def answer(self, text: str) -> None:
        self.answers.append(text)


def test_invalid_completion_callback_is_always_answered() -> None:
    callback = FakeCallback("completion_done:not-a-number")

    asyncio.run(handlers_module.completion_done_callback(callback, object()))

    assert callback.answers == ["Не удалось отметить выполнение. Попробуй ещё раз."]


def test_internal_completion_error_is_always_answered(monkeypatch) -> None:
    async def fail(*args, **kwargs):
        raise RuntimeError("test failure")

    monkeypatch.setattr(handlers_module, "claim_completion_callback", fail)
    callback = FakeCallback("completion_done:1")

    asyncio.run(handlers_module.completion_done_callback(callback, object()))

    assert callback.answers == ["Не удалось отметить выполнение. Попробуй ещё раз."]


@pytest.mark.parametrize("chat_id", [200, -100123], ids=["private", "group"])
def test_successful_completion_callback_returns_service_text(
    monkeypatch, chat_id
) -> None:
    captured = {}
    finished = []
    result = {"response_text": "Выполнено."}

    async def claim(**kwargs):
        captured.update(kwargs)
        return result

    async def finish(bot, claimed_result):
        finished.append((bot, claimed_result))

    monkeypatch.setattr(handlers_module, "claim_completion_callback", claim)
    monkeypatch.setattr(handlers_module, "finish_completion_callback", finish)
    callback = FakeCallback("completion_done:1")
    callback.message.chat.id = chat_id
    bot = object()

    asyncio.run(handlers_module.completion_done_callback(callback, bot))

    assert callback.answers == ["Выполнено."]
    assert captured == {
        "occurrence_id": 1,
        "chat_id": chat_id,
        "callback_message_id": 50,
        "callback_message_sent_at": callback.message.date,
        "user_id": 200,
        "display_name": "Участник",
    }
    assert finished == [(bot, result)]


@pytest.mark.parametrize(
    "service_text",
    [
        "Это напоминание уже выполнено.",
        "Эта кнопка устарела. Проверь последнее сообщение с напоминанием.",
        "Кнопка относится к другому чату.",
        "Напоминание больше не действует.",
    ],
)
def test_every_completion_result_is_answered(monkeypatch, service_text) -> None:
    async def claim(*args, **kwargs):
        return {"response_text": service_text}

    async def finish(*args, **kwargs):
        return None

    monkeypatch.setattr(handlers_module, "claim_completion_callback", claim)
    monkeypatch.setattr(handlers_module, "finish_completion_callback", finish)
    callback = FakeCallback("completion_done:1")

    asyncio.run(handlers_module.completion_done_callback(callback, object()))

    assert callback.answers == [service_text]


def test_callback_is_answered_before_slow_completion_work(monkeypatch) -> None:
    events = []

    async def claim(*args, **kwargs):
        events.append("durable_claim")
        return {"response_text": "Выполнено."}

    async def finish(*args, **kwargs):
        events.append("slow_finish")

    class OrderedCallback(FakeCallback):
        async def answer(self, text: str) -> None:
            events.append("answer")
            await super().answer(text)

    monkeypatch.setattr(handlers_module, "claim_completion_callback", claim)
    monkeypatch.setattr(handlers_module, "finish_completion_callback", finish)
    callback = OrderedCallback("completion_done:1")

    asyncio.run(handlers_module.completion_done_callback(callback, object()))

    assert events == ["durable_claim", "answer", "slow_finish"]


def test_answer_failure_does_not_skip_completion_work(monkeypatch) -> None:
    events = []

    async def claim(*args, **kwargs):
        return {"response_text": "Выполнено."}

    async def finish(*args, **kwargs):
        events.append("slow_finish")

    class FailingCallback(FakeCallback):
        async def answer(self, text: str) -> None:
            events.append("answer")
            raise RuntimeError("test answer failure")

    monkeypatch.setattr(handlers_module, "claim_completion_callback", claim)
    monkeypatch.setattr(handlers_module, "finish_completion_callback", finish)
    callback = FailingCallback("completion_done:1")

    asyncio.run(handlers_module.completion_done_callback(callback, object()))

    assert events == ["answer", "slow_finish"]
