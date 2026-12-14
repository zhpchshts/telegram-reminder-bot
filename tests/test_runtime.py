import asyncio
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
import pytest

from app import database, handlers, tma_buttons
from app import runtime as runtime_module
from app.api_auth import get_tma_launch_context
from app.runtime import (
    BotRuntime,
    bind_api_runtime,
    create_api_server,
    create_bot_runtime,
    prepare_bot_runtime,
    run_polling_and_api_runtime,
    shutdown_runtime,
)
from app.tma_launch import TmaLaunchTokenError, validate_tma_launch_token


def test_bind_api_runtime_stores_shared_bot_and_scheduler() -> None:
    fastapi_app = FastAPI()
    bot = object()

    bind_api_runtime(
        fastapi_app,
        bot=bot,
        bot_token="test-token",
    )

    assert fastapi_app.state.bot is bot
    assert fastapi_app.state.bot_token == "test-token"
    assert fastapi_app.state.scheduler is runtime_module.scheduler


def test_create_bot_runtime_builds_polling_and_api_context(
    monkeypatch,
) -> None:
    class FakeBot:
        def __init__(self, token: str) -> None:
            self.token = token
            self.session = Mock()

    class FakeDispatcher:
        def __init__(self) -> None:
            self.routers = []

        def include_router(self, router) -> None:
            self.routers.append(router)

    monkeypatch.setattr(runtime_module, "Bot", FakeBot)
    monkeypatch.setattr(runtime_module, "Dispatcher", FakeDispatcher)

    fastapi_app = FastAPI()

    runtime = create_bot_runtime(
        bot_token="test-token",
        fastapi_app=fastapi_app,
    )

    assert runtime.bot.token == "test-token"
    runtime.bot.session.middleware.register.assert_called_once_with(
        runtime_module.pause_on_group_send_denied
    )
    assert runtime.dispatcher.routers == [
        runtime_module.completion_router,
        runtime_module.router,
    ]
    assert runtime.api_app is fastapi_app
    assert fastapi_app.state.bot is runtime.bot
    assert fastapi_app.state.bot_token == "test-token"
    assert fastapi_app.state.scheduler is runtime_module.scheduler


def test_runtime_token_signs_handler_launch_context_for_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeBot:
        def __init__(self, token: str) -> None:
            self.token = token
            self.session = Mock()

    class FakeDispatcher:
        def include_router(self, router) -> None:
            pass

    runtime_token = "123456789:runtime-bound-token"
    direct_url = "https://t.me/ZhpchshtsReminderBot?startapp="
    monkeypatch.setattr(runtime_module, "Bot", FakeBot)
    monkeypatch.setattr(runtime_module, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(handlers, "TMA_DIRECT_URL", direct_url)

    fastapi_app = FastAPI()
    runtime = create_bot_runtime(
        bot_token=runtime_token,
        fastapi_app=fastapi_app,
    )
    message = SimpleNamespace(
        bot=runtime.bot,
        chat=SimpleNamespace(id=-100, type="supergroup", title="Home"),
    )

    keyboard = handlers.build_tma_keyboard_for_message(message)

    assert keyboard is not None
    launch_url = keyboard.inline_keyboard[0][0].url
    assert launch_url is not None
    launch_context = get_tma_launch_context(
        SimpleNamespace(
            start_param=launch_url.removeprefix(direct_url),
            chat=None,
        ),
        bot_token=fastapi_app.state.bot_token,
    )
    assert launch_context.chat_id == -100
    assert launch_context.chat_type == "supergroup"
    assert launch_context.chat_title == "Home"


def test_create_bot_runtime_requires_configured_bot_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_module, "BOT_TOKEN", None)

    with pytest.raises(RuntimeError, match="BOT_TOKEN is not set"):
        create_bot_runtime(fastapi_app=FastAPI())


@pytest.mark.parametrize("hours_since_issue", [6 * 24 + 1, 8 * 24])
def test_overdue_app_button_is_refreshed_in_place_after_restart(
    monkeypatch, hours_since_issue
) -> None:
    database.init_db()
    day = 24 * 60 * 60
    original_issue_time = int(time()) - hours_since_issue * 3600
    monkeypatch.setattr(handlers, "time", lambda: original_issue_time)
    chat = SimpleNamespace(id=-100123, type="supergroup", title="Семья")
    bot = SimpleNamespace(token="synthetic-signing-key")
    sent = SimpleNamespace(chat=chat, message_id=74)
    command = SimpleNamespace(bot=bot, chat=chat, answer=AsyncMock(return_value=sent))

    async def scenario() -> None:
        monkeypatch.setattr(tma_buttons, "scheduler", AsyncIOScheduler())
        await handlers.app_command(command)
        old_keyboard = command.answer.await_args.kwargs["reply_markup"]
        old_url = old_keyboard.inline_keyboard[0][0].url
        old_token = old_url.removeprefix(handlers.TMA_DIRECT_URL)
        if hours_since_issue > 7 * 24:
            with pytest.raises(TmaLaunchTokenError, match="expired"):
                validate_tma_launch_token(old_token, secret=bot.token)
        else:
            assert (
                validate_tma_launch_token(old_token, secret=bot.token).chat_id
                == chat.id
            )
        [record] = database.list_tma_button_refreshes()
        assert record["refresh_at"] == original_issue_time + 6 * day

        restarted = AsyncIOScheduler()
        monkeypatch.setattr(tma_buttons, "scheduler", restarted)
        finished = asyncio.get_running_loop().create_future()
        restarted.add_listener(
            finished.set_result, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR
        )
        bot.edit_message_reply_markup = AsyncMock(return_value=sent)
        restarted.start()
        try:
            before_refresh = int(time())
            tma_buttons.restore_tma_button_refreshes(bot)
            event = await asyncio.wait_for(finished, timeout=5)
            assert event.exception is None
            bot.edit_message_reply_markup.assert_awaited_once()
            edit = bot.edit_message_reply_markup.await_args.kwargs
            assert (edit["chat_id"], edit["message_id"]) == (chat.id, sent.message_id)
            [button] = edit["reply_markup"].inline_keyboard[0]
            assert button.text == old_keyboard.inline_keyboard[0][0].text
            context = validate_tma_launch_token(
                button.url.removeprefix(handlers.TMA_DIRECT_URL), secret=bot.token
            )
            assert (context.chat_id, context.chat_type) == (chat.id, chat.type)
            [record] = database.list_tma_button_refreshes()
            assert before_refresh <= record["refresh_at"] - 6 * day <= int(time())
            [next_refresh] = restarted.get_jobs()
            assert next_refresh.next_run_time.timestamp() == record["refresh_at"]
            command.answer.assert_awaited_once()
        finally:
            restarted.shutdown()

    asyncio.run(scenario())


def test_create_api_server_uses_runtime_api_app_and_network_settings() -> None:
    runtime = BotRuntime(
        bot=object(),
        dispatcher=object(),
        api_app=FastAPI(),
    )

    server = create_api_server(
        runtime,
        host="127.0.0.1",
        port=9000,
    )

    assert server.config.app is runtime.api_app
    assert server.config.host == "127.0.0.1"
    assert server.config.port == 9000


def test_membership_backlog_is_applied_without_acknowledging_unhandled_commands(
    monkeypatch,
):
    prepare_jobs = AsyncMock()
    monkeypatch.setattr(runtime_module, "prepare_future_reminder_jobs", prepare_jobs)
    first_page = [
        SimpleNamespace(update_id=i, my_chat_member=(i == 75 or None))
        for i in range(100)
    ]
    command = SimpleNamespace(update_id=100, my_chat_member=None)
    rejoin = SimpleNamespace(update_id=101, my_chat_member=object())
    bot = SimpleNamespace(
        get_updates=AsyncMock(side_effect=[first_page, [command, rejoin]]),
        get_webhook_info=AsyncMock(
            return_value=SimpleNamespace(pending_update_count=102)
        ),
    )
    allowed = ["my_chat_member", "message", "callback_query"]
    dispatcher = SimpleNamespace(
        resolve_used_update_types=Mock(return_value=allowed), feed_update=AsyncMock()
    )
    runtime = BotRuntime(bot=bot, dispatcher=dispatcher, api_app=FastAPI())

    asyncio.run(runtime_module.apply_pending_membership_updates(runtime))

    assert [call.kwargs for call in bot.get_updates.await_args_list] == [
        {"offset": None, "limit": 100, "timeout": 0, "allowed_updates": allowed},
        {"offset": 100, "limit": 100, "timeout": 0, "allowed_updates": allowed},
    ]
    handled = [call.args for call in dispatcher.feed_update.await_args_list]
    assert handled == [(bot, update) for update in [*first_page, rejoin]]
    prepare_jobs.assert_awaited_once_with(bot)


def test_prepare_bot_runtime_starts_shared_scheduler_and_restores_jobs(
    monkeypatch,
) -> None:
    calls = []
    bot = object()

    class FakeScheduler:
        running = False

        def start(self, *, paused: bool) -> None:
            assert paused
            self.running = True
            calls.append("scheduler.start")

        def resume(self) -> None:
            calls.append("scheduler.resume")

        def get_job(self, job_id: str):
            return object()

        def add_job(self, func, *, trigger, args, **kwargs):
            assert func is runtime_module.recover_paused_chat_memberships
            assert trigger == "date" and args == [bot]
            calls.append("recover_paused_chat_memberships")

    async def fake_set_bot_commands(received_bot) -> None:
        calls.append(("set_bot_commands", received_bot))

    async def fake_restore_active_reminders(received_bot) -> None:
        calls.append(("restore_active_reminders", received_bot))

    def fake_schedule_healthcheck(
        *,
        bot,
        chat_id: int,
    ) -> None:
        calls.append(("schedule_healthcheck", bot, chat_id))

    monkeypatch.setattr(runtime_module, "init_db", lambda: calls.append("init_db"))
    monkeypatch.setattr(runtime_module, "set_bot_commands", fake_set_bot_commands)
    monkeypatch.setattr(
        runtime_module,
        "apply_pending_membership_updates",
        AsyncMock(
            side_effect=lambda runtime: calls.append(
                ("pending_membership", runtime.bot)
            )
        ),
    )
    monkeypatch.setattr(
        runtime_module,
        "restore_active_reminders",
        fake_restore_active_reminders,
    )
    monkeypatch.setattr(
        runtime_module,
        "schedule_healthcheck",
        fake_schedule_healthcheck,
    )
    monkeypatch.setattr(
        runtime_module,
        "restore_tma_button_refreshes",
        lambda bot: calls.append(("restore_tma_button_refreshes", bot)),
    )
    monkeypatch.setattr(runtime_module, "scheduler", FakeScheduler())
    monkeypatch.setattr(runtime_module, "HEALTHCHECK_CHAT_ID", 100)

    runtime = BotRuntime(
        bot=bot,
        dispatcher=object(),
        api_app=FastAPI(),
    )

    asyncio.run(prepare_bot_runtime(runtime))

    assert calls == [
        "init_db",
        ("set_bot_commands", bot),
        "scheduler.start",
        ("pending_membership", bot),
        ("restore_active_reminders", bot),
        ("schedule_healthcheck", bot, 100),
        ("restore_tma_button_refreshes", bot),
        "recover_paused_chat_memberships",
        "scheduler.resume",
    ]
    assert runtime.api_app.state.reminders_restored is True


def test_prepare_bot_runtime_fails_closed_when_required_worker_is_missing(
    monkeypatch,
) -> None:
    bot = object()

    class FakeScheduler:
        running = True
        pause = Mock()

        def get_job(self, job_id: str):
            if job_id == "completion-occurrence-repeat-worker":
                return None
            return object()

    async def fake_set_bot_commands(received_bot) -> None:
        assert received_bot is bot

    async def fake_restore_active_reminders(received_bot) -> None:
        assert received_bot is bot

    monkeypatch.setattr(runtime_module, "init_db", lambda: None)
    monkeypatch.setattr(runtime_module, "set_bot_commands", fake_set_bot_commands)
    monkeypatch.setattr(runtime_module, "apply_pending_membership_updates", AsyncMock())
    monkeypatch.setattr(
        runtime_module,
        "restore_active_reminders",
        fake_restore_active_reminders,
    )
    monkeypatch.setattr(runtime_module, "scheduler", FakeScheduler())
    monkeypatch.setattr(runtime_module, "HEALTHCHECK_CHAT_ID", None)
    runtime = BotRuntime(
        bot=bot,
        dispatcher=object(),
        api_app=FastAPI(),
    )

    with pytest.raises(
        RuntimeError,
        match="completion-occurrence-repeat-worker",
    ):
        asyncio.run(prepare_bot_runtime(runtime))

    assert runtime.api_app.state.reminders_restored is False


def test_run_polling_and_api_runtime_starts_polling_and_api_server(
    monkeypatch,
) -> None:
    calls = []
    bot = object()

    class FakeDispatcher:
        async def start_polling(
            self,
            received_bot,
            *,
            handle_signals: bool,
        ) -> None:
            calls.append(("start_polling", received_bot, handle_signals))

    class FakeApiServer:
        async def serve(self) -> None:
            calls.append("api_server.serve")

    runtime = BotRuntime(
        bot=bot,
        dispatcher=FakeDispatcher(),
        api_app=FastAPI(),
    )

    def fake_create_bot_runtime() -> BotRuntime:
        calls.append("create_bot_runtime")
        return runtime

    async def fake_prepare_bot_runtime(received_runtime: BotRuntime) -> None:
        calls.append(("prepare_bot_runtime", received_runtime))

    def fake_create_api_server(
        received_runtime: BotRuntime,
        *,
        host: str,
        port: int,
    ) -> FakeApiServer:
        calls.append(("create_api_server", received_runtime, host, port))
        return FakeApiServer()

    monkeypatch.setattr(
        runtime_module,
        "create_bot_runtime",
        fake_create_bot_runtime,
    )
    monkeypatch.setattr(
        runtime_module,
        "prepare_bot_runtime",
        fake_prepare_bot_runtime,
    )
    monkeypatch.setattr(
        runtime_module,
        "create_api_server",
        fake_create_api_server,
    )

    asyncio.run(
        run_polling_and_api_runtime(
            api_host="127.0.0.1",
            api_port=9000,
        )
    )

    assert calls == [
        "create_bot_runtime",
        ("prepare_bot_runtime", runtime),
        ("create_api_server", runtime, "127.0.0.1", 9000),
        ("start_polling", bot, False),
        "api_server.serve",
    ]


def test_combined_runtime_stops_polling_when_api_fails(
    monkeypatch,
) -> None:
    calls: list[object] = []
    stop_event = asyncio.Event()

    class FakeDispatcher:
        async def start_polling(
            self,
            received_bot,
            *,
            handle_signals: bool,
        ) -> None:
            calls.append(("polling_started", handle_signals))
            await stop_event.wait()

        async def stop_polling(self) -> None:
            calls.append("polling_stopped")
            stop_event.set()

    class FakeApiServer:
        should_exit = False

        async def serve(self) -> None:
            await asyncio.sleep(0)
            raise RuntimeError("api failed")

    runtime = BotRuntime(
        bot=object(),
        dispatcher=FakeDispatcher(),
        api_app=FastAPI(),
    )
    monkeypatch.setattr(runtime_module, "create_bot_runtime", lambda: runtime)
    monkeypatch.setattr(
        runtime_module,
        "prepare_bot_runtime",
        lambda received_runtime: asyncio.sleep(0),
    )
    monkeypatch.setattr(
        runtime_module,
        "create_api_server",
        lambda *args, **kwargs: FakeApiServer(),
    )

    async def fake_shutdown_runtime(received_runtime: BotRuntime) -> None:
        calls.append(("runtime_stopped", received_runtime))

    monkeypatch.setattr(runtime_module, "shutdown_runtime", fake_shutdown_runtime)

    with pytest.raises(RuntimeError, match="api failed"):
        asyncio.run(run_polling_and_api_runtime())

    assert ("polling_started", False) in calls
    assert "polling_stopped" in calls
    assert ("runtime_stopped", runtime) in calls


def test_combined_runtime_bounds_stuck_polling_shutdown(monkeypatch) -> None:
    calls: list[object] = []
    never_stops = asyncio.Event()

    class FakeDispatcher:
        async def start_polling(
            self,
            received_bot,
            *,
            handle_signals: bool,
        ) -> None:
            calls.append(("polling_started", handle_signals))
            await never_stops.wait()

        async def stop_polling(self) -> None:
            calls.append("polling_stop_requested")
            await never_stops.wait()

    class FakeApiServer:
        should_exit = False

        async def serve(self) -> None:
            await asyncio.sleep(0)
            raise RuntimeError("api failed")

    runtime = BotRuntime(
        bot=object(),
        dispatcher=FakeDispatcher(),
        api_app=FastAPI(),
    )
    monkeypatch.setattr(runtime_module, "RUNTIME_SHUTDOWN_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(runtime_module, "create_bot_runtime", lambda: runtime)
    monkeypatch.setattr(
        runtime_module,
        "prepare_bot_runtime",
        lambda received_runtime: asyncio.sleep(0),
    )
    monkeypatch.setattr(
        runtime_module,
        "create_api_server",
        lambda *args, **kwargs: FakeApiServer(),
    )

    async def fake_shutdown_runtime(received_runtime: BotRuntime) -> None:
        calls.append(("runtime_stopped", received_runtime))

    monkeypatch.setattr(runtime_module, "shutdown_runtime", fake_shutdown_runtime)

    with pytest.raises(RuntimeError, match="api failed"):
        asyncio.run(run_polling_and_api_runtime())

    assert "polling_stop_requested" in calls
    assert ("runtime_stopped", runtime) in calls


@pytest.mark.parametrize(
    ("scheduler_running", "shutdown_raises"),
    [(True, False), (False, False), (True, True)],
)
def test_shutdown_runtime_clears_readiness_and_closes_resources(
    monkeypatch: pytest.MonkeyPatch,
    scheduler_running: bool,
    shutdown_raises: bool,
) -> None:
    calls = []
    fastapi_app = FastAPI()
    fastapi_app.state.reminders_restored = True

    class FakeScheduler:
        running = scheduler_running

        def shutdown(self, *, wait: bool) -> None:
            assert fastapi_app.state.reminders_restored is False
            calls.append(("scheduler.shutdown", wait))
            if shutdown_raises:
                raise RuntimeError("scheduler shutdown failed")
            self.running = False

    async def close_session() -> None:
        assert fastapi_app.state.reminders_restored is False
        calls.append("session.close")

    runtime = BotRuntime(
        bot=SimpleNamespace(session=SimpleNamespace(close=close_session)),
        dispatcher=object(),
        api_app=fastapi_app,
    )
    monkeypatch.setattr(runtime_module, "scheduler", FakeScheduler())

    asyncio.run(shutdown_runtime(runtime))

    assert fastapi_app.state.reminders_restored is False
    expected_calls = [("scheduler.shutdown", True)] if scheduler_running else []
    assert calls == [*expected_calls, "session.close"]
