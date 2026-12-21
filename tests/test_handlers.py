import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
import pytest

from app import handlers, tma_buttons
from app.reminder_models import ReminderCreateData
from app.reminder_parsing import ReminderParseError, ReminderParseResult
from app.tma_launch import validate_tma_launch_token

CHAT_ID = 100
USER_ID = 123
TIMEZONE_NAME = "Asia/Yekaterinburg"
TIMEZONE = ZoneInfo(TIMEZONE_NAME)
BOT = object()
ISSUED_AT = 1_800_000_000
LINK_WARNING = (
    "Не пересылай это сообщение. По ссылке можно управлять напоминаниями этого чата."
)


def test_dispatcher_receives_bot_membership_update(monkeypatch) -> None:
    membership = AsyncMock()
    monkeypatch.setattr(handlers, "update_chat_reminder_membership", membership)
    dispatcher = Dispatcher()
    dispatcher.include_router(deepcopy(handlers.router))
    assert "my_chat_member" in dispatcher.resolve_used_update_types()

    async def scenario() -> None:
        async with Bot(token="123456:synthetic") as bot:
            bot_user = {"id": bot.id, "is_bot": True, "first_name": "Незабудка"}
            update = {
                "update_id": 71,
                "my_chat_member": {
                    "chat": {"id": -231, "type": "supergroup"},
                    "from": {"id": USER_ID, "is_bot": False, "first_name": "Олег"},
                    "date": ISSUED_AT,
                    "old_chat_member": {"user": bot_user, "status": "member"},
                    "new_chat_member": {"user": bot_user, "status": "left"},
                },
            }
            await dispatcher.feed_raw_update(bot, update)
            membership.assert_awaited_once_with(
                bot,
                -231,
                is_member=False,
                event_at=datetime.fromtimestamp(ISSUED_AT, timezone.utc),
                update_id=71,
            )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("old_status", "new_status", "expected"),
    [
        (("kicked", None), ("member", None), True),
        (("restricted", True), ("restricted", False), False),
        (("restricted", False), ("restricted", True), True),
        (("member", None), ("administrator", None), None),
        (("member", None), ("restricted", True), None),
        (("left", None), ("kicked", None), None),
    ],
)
def test_membership_changes_only_when_bot_enters_or_leaves(
    monkeypatch, old_status, new_status, expected
) -> None:
    membership = AsyncMock()
    monkeypatch.setattr(handlers, "update_chat_reminder_membership", membership)
    date = datetime.fromtimestamp(ISSUED_AT, timezone.utc)
    event = SimpleNamespace(
        old_chat_member=SimpleNamespace(status=old_status[0], is_member=old_status[1]),
        new_chat_member=SimpleNamespace(status=new_status[0], is_member=new_status[1]),
        chat=SimpleNamespace(id=CHAT_ID),
        date=date,
    )
    asyncio.run(
        handlers.bot_membership_changed(event, BOT, SimpleNamespace(update_id=5))
    )
    if expected is None:
        membership.assert_not_awaited()
    else:
        membership.assert_awaited_once_with(
            BOT, CHAT_ID, is_member=expected, event_at=date, update_id=5
        )


@dataclass(frozen=True, slots=True)
class CreateCommandCase:
    handler_name: str
    parser_name: str
    command_text: str
    parse_result: ReminderParseResult


class FakeMessage:
    def __init__(
        self,
        text: str,
        *,
        chat_type: str = "private",
        chat_title: str | None = None,
        from_user_id: int | None = USER_ID,
        reply_to_message: object | None = None,
        bot_token: str | None = "test-bot-token",
        sent_message_id: int = 951,
    ) -> None:
        self.text = text
        self.chat = SimpleNamespace(
            id=CHAT_ID,
            type=chat_type,
            title=chat_title,
        )
        self.reply_to_message = reply_to_message
        self.from_user = (
            None if from_user_id is None else SimpleNamespace(id=from_user_id)
        )
        self.bot = SimpleNamespace(token=bot_token)
        self.sent_message_id = sent_message_id
        self.answers: list[tuple[str, dict[str, object]]] = []

    async def answer(self, text: str, **kwargs: object) -> SimpleNamespace:
        self.answers.append((text, kwargs))
        return SimpleNamespace(message_id=self.sent_message_id, chat=self.chat)


@pytest.fixture
def register_button(monkeypatch: pytest.MonkeyPatch) -> Mock:
    register = Mock()
    monkeypatch.setattr(handlers, "register_tma_button", register)
    return register


@pytest.fixture
def sign_button(monkeypatch: pytest.MonkeyPatch) -> Mock:
    signer = Mock(return_value="signed-token")
    monkeypatch.setattr(tma_buttons, "create_tma_launch_token", signer)
    monkeypatch.setattr(handlers, "time", lambda: ISSUED_AT)
    return signer


def assert_button_signed_and_registered(
    message: FakeMessage, sign_button: Mock, register_button: Mock
) -> None:
    sign_button.assert_called_once_with(
        chat_id=CHAT_ID,
        chat_type="supergroup",
        chat_title="Home",
        secret="test-bot-token",
        now=ISSUED_AT,
    )
    register_button.assert_called_once_with(
        bot=message.bot,
        chat_id=CHAT_ID,
        message_id=message.sent_message_id,
        chat_type="supergroup",
        chat_title="Home",
        issued_at=ISSUED_AT,
    )
    assert len(message.answers) == 1
    text, kwargs = message.answers[0]
    assert "ссылка действует" not in text
    assert "6 дней" not in text
    assert "7 дней" not in text
    assert text.endswith(LINK_WARNING)
    assert kwargs["parse_mode"] == "HTML"
    [[button]] = kwargs["reply_markup"].inline_keyboard
    assert button.text == "Открыть Незабудку"
    assert button.style == "primary"
    assert (
        button.url
        == f"https://t.me/ZhpchshtsReminderBot?startapp={sign_button.return_value}"
    )
    assert button.web_app is None


def make_datetime(
    year: int,
    month: int,
    day: int,
    hour: int = 12,
    minute: int = 12,
) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TIMEZONE)


CREATE_COMMAND_CASES = [
    CreateCommandCase(
        handler_name="remind",
        parser_name="parse_remind_command",
        command_text="/remind 2099-06-10 12:12 Одноразово проверить релиз",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Одноразово проверить релиз",
                schedule_type="once",
                start_at=make_datetime(2099, 6, 10),
                timezone_name=TIMEZONE_NAME,
            ),
            reject_past_heading="Дата и время должны быть в будущем.",
        ),
    ),
    CreateCommandCase(
        handler_name="every_days",
        parser_name="parse_every_days_command",
        command_text="/every_days 3 12:12 Каждые три дня",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Каждые три дня",
                schedule_type="every_days",
                start_at=make_datetime(2099, 1, 1),
                timezone_name=TIMEZONE_NAME,
                interval_days=3,
            ),
        ),
    ),
    CreateCommandCase(
        handler_name="every_days_from",
        parser_name="parse_every_days_from_command",
        command_text=("/every_days_from 3 2099-06-10 12:12 Каждые три дня с 10 июня"),
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Каждые три дня с 10 июня",
                schedule_type="every_days",
                start_at=make_datetime(2099, 6, 10),
                timezone_name=TIMEZONE_NAME,
                interval_days=3,
            ),
            reject_past_heading="Укажи дату и время начала в будущем.",
        ),
    ),
    CreateCommandCase(
        handler_name="every_week",
        parser_name="parse_every_week_command",
        command_text="/every_week 2 sun 12:12 Каждое второе воскресенье",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Каждое второе воскресенье",
                schedule_type="every_week",
                start_at=make_datetime(2099, 1, 4),
                timezone_name=TIMEZONE_NAME,
                interval_weeks=2,
                day_of_week="SUN",
            ),
        ),
    ),
    CreateCommandCase(
        handler_name="every_week_from",
        parser_name="parse_every_week_from_command",
        command_text=(
            "/every_week_from 2 sun 2099-06-10 12:12 "
            "Каждое второе воскресенье с 10 июня"
        ),
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Каждое второе воскресенье с 10 июня",
                schedule_type="every_week",
                start_at=make_datetime(2099, 6, 14),
                timezone_name=TIMEZONE_NAME,
                interval_weeks=2,
                day_of_week="SUN",
            ),
            reject_past_heading=("Первое напоминание должно быть в будущем."),
            reject_past_show_candidate=True,
        ),
    ),
    CreateCommandCase(
        handler_name="monthly_weekday",
        parser_name="parse_monthly_weekday_command",
        command_text="/monthly_weekday 1 mon 12:12 Первый понедельник месяца",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Первый понедельник месяца",
                schedule_type="monthly_weekday",
                start_at=make_datetime(2099, 1, 5),
                timezone_name=TIMEZONE_NAME,
                day_of_week="MON",
                month_week_number=1,
            ),
        ),
    ),
    CreateCommandCase(
        handler_name="monthly_weekday_from",
        parser_name="parse_monthly_weekday_from_command",
        command_text=(
            "/monthly_weekday_from 1 mon 2099-07-01 12:12 "
            "Первый понедельник месяца с июля"
        ),
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Первый понедельник месяца с июля",
                schedule_type="monthly_weekday",
                start_at=make_datetime(2099, 7, 6),
                timezone_name=TIMEZONE_NAME,
                day_of_week="MON",
                month_week_number=1,
            ),
            reject_past_heading=("Первое напоминание должно быть в будущем."),
            reject_past_show_candidate=True,
        ),
    ),
    CreateCommandCase(
        handler_name="monthly_day",
        parser_name="parse_monthly_day_command",
        command_text="/monthly_day 11 12:12 Оплатить интернет",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Оплатить интернет",
                schedule_type="monthly_day",
                start_at=make_datetime(2099, 1, 11),
                timezone_name=TIMEZONE_NAME,
                month_day=11,
            ),
        ),
    ),
    CreateCommandCase(
        handler_name="monthly_day_from",
        parser_name="parse_monthly_day_from_command",
        command_text="/monthly_day_from 11 2099-07-01 12:12 Оплатить интернет с июля",
        parse_result=ReminderParseResult(
            data=ReminderCreateData(
                reminder_text="Оплатить интернет с июля",
                schedule_type="monthly_day",
                start_at=make_datetime(2099, 7, 11),
                timezone_name=TIMEZONE_NAME,
                month_day=11,
            ),
            reject_past_heading=("Первое напоминание должно быть в будущем."),
            reject_past_show_candidate=True,
        ),
    ),
]


@pytest.fixture(autouse=True)
def patch_chat_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get_chat_timezone_name(chat_id: int) -> str:
        assert chat_id == CHAT_ID
        return TIMEZONE_NAME

    monkeypatch.setattr(
        handlers,
        "get_chat_timezone_name",
        fake_get_chat_timezone_name,
    )


@pytest.mark.parametrize(
    "case",
    CREATE_COMMAND_CASES,
    ids=[case.handler_name for case in CREATE_COMMAND_CASES],
)
def test_create_commands_use_parser_result(
    monkeypatch: pytest.MonkeyPatch,
    case: CreateCommandCase,
) -> None:
    captured_data: list[ReminderCreateData] = []
    captured_reject_calls: list[dict[str, object]] = []
    message = FakeMessage(case.command_text)

    def fake_parser(
        command_text: str | None,
        timezone_name: str,
    ) -> ReminderParseResult:
        assert command_text == case.command_text
        assert timezone_name == TIMEZONE_NAME
        return case.parse_result

    async def fake_reject_past_datetime(
        message_arg: FakeMessage,
        *,
        start_at: datetime,
        heading: str,
        timezone_name: str,
        show_candidate: bool = False,
    ) -> bool:
        assert message_arg is message
        captured_reject_calls.append(
            {
                "start_at": start_at,
                "heading": heading,
                "timezone_name": timezone_name,
                "show_candidate": show_candidate,
            }
        )
        return False

    async def fake_create_schedule_and_confirm(
        message_arg: FakeMessage,
        bot: object,
        *,
        data: ReminderCreateData,
    ) -> None:
        assert message_arg is message
        assert bot is BOT
        captured_data.append(data)

    monkeypatch.setattr(handlers, case.parser_name, fake_parser)
    monkeypatch.setattr(
        handlers,
        "reject_past_datetime",
        fake_reject_past_datetime,
    )
    monkeypatch.setattr(
        handlers,
        "create_schedule_and_confirm",
        fake_create_schedule_and_confirm,
    )

    handler = getattr(handlers, case.handler_name)

    asyncio.run(handler(message, bot=BOT))

    assert captured_data == [case.parse_result.data]
    assert message.answers == []

    if case.parse_result.reject_past_heading:
        assert captured_reject_calls == [
            {
                "start_at": case.parse_result.data.start_at,
                "heading": case.parse_result.reject_past_heading,
                "timezone_name": TIMEZONE_NAME,
                "show_candidate": case.parse_result.reject_past_show_candidate,
            }
        ]
    else:
        assert captured_reject_calls == []


def test_create_command_answers_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = FakeMessage("/every_days")

    def fake_parser(
        command_text: str | None,
        timezone_name: str,
    ) -> ReminderParseResult:
        assert command_text == "/every_days"
        assert timezone_name == TIMEZONE_NAME
        raise ReminderParseError("Не хватает данных.")

    async def fake_create_schedule_and_confirm(
        message_arg: FakeMessage,
        bot: object,
        *,
        data: ReminderCreateData,
    ) -> None:
        raise AssertionError("Reminder must not be created after parse error.")

    monkeypatch.setattr(handlers, "parse_every_days_command", fake_parser)
    monkeypatch.setattr(
        handlers,
        "create_schedule_and_confirm",
        fake_create_schedule_and_confirm,
    )

    asyncio.run(handlers.every_days(message, bot=BOT))

    assert message.answers == [
        (
            "Не хватает данных.\n\n"
            "/every_days ДНИ ЧЧ:ММ Текст\n\n"
            "Раз в 3 дня\n"
            "/every_days 3 12:12 Полить цветы",
            {},
        )
    ]


def test_create_schedule_and_confirm_explains_text_limit() -> None:
    message = FakeMessage("/remind")
    data = ReminderCreateData(
        reminder_text="я" * 501,
        schedule_type="once",
        start_at=make_datetime(2099, 6, 10),
        timezone_name=TIMEZONE_NAME,
    )
    asyncio.run(handlers.create_schedule_and_confirm(message, BOT, data=data))

    assert message.answers == [("Сократи текст напоминания до 500 символов.", {})]


def test_create_schedule_and_confirm_sends_all_confirmation_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = FakeMessage("/remind")
    reminder_data = ReminderCreateData(
        reminder_text="Проверить релиз",
        schedule_type="once",
        start_at=make_datetime(2099, 6, 10),
        timezone_name=TIMEZONE_NAME,
    )
    created = []

    def fake_create_scheduled_reminder(*, bot, chat_id, data):
        assert bot is BOT
        assert data is reminder_data
        created.append(chat_id)
        return 42

    monkeypatch.setattr(
        handlers,
        "create_scheduled_reminder",
        fake_create_scheduled_reminder,
    )

    def fake_build_created_reminder_messages(
        *,
        reminder_id: int,
        data: ReminderCreateData,
    ) -> tuple[str, ...]:
        assert reminder_id == 42
        assert data is reminder_data
        return "Напоминание создано.", "Текст: полный текст"

    monkeypatch.setattr(
        handlers,
        "build_created_reminder_messages",
        fake_build_created_reminder_messages,
    )

    asyncio.run(handlers.create_schedule_and_confirm(message, BOT, data=reminder_data))

    assert created == [CHAT_ID]
    assert message.answers == [
        ("Напоминание создано.", {}),
        ("Текст: полный текст", {}),
    ]


@pytest.mark.parametrize("seconds_from_now", [-1, 0, 1])
def test_reject_past_datetime_includes_present_boundary(
    monkeypatch: pytest.MonkeyPatch, seconds_from_now: int
) -> None:
    now = make_datetime(2026, 6, 8)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(handlers, "datetime", FrozenDateTime)
    message = FakeMessage("/remind")

    rejected = asyncio.run(
        handlers.reject_past_datetime(
            message,
            start_at=now + timedelta(seconds=seconds_from_now),
            heading="Дата и время должны быть в будущем.",
            timezone_name=TIMEZONE_NAME,
        )
    )

    assert rejected is (seconds_from_now <= 0)
    if rejected:
        assert message.answers == [
            (
                "Дата и время должны быть в будущем.\n\n"
                "Сейчас (Asia/Yekaterinburg) — 08 июня 2026 года в 12:12.",
                {},
            )
        ]
    else:
        assert message.answers == []


@pytest.mark.parametrize(
    ("error", "expected_answer"),
    [
        (
            ValueError("start_at must be in the future."),
            "Не удалось создать напоминание. Проверь текст, дату, время и повтор.",
        ),
        (
            handlers.ReminderSchedulingError("scheduler unavailable"),
            "Не удалось запланировать напоминание. Попробуй ещё раз чуть позже.",
        ),
    ],
)
def test_create_schedule_and_confirm_answers_expected_service_error(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_answer: str,
) -> None:
    message = FakeMessage("/remind")
    data = ReminderCreateData(
        reminder_text="Проверить релиз",
        schedule_type="once",
        start_at=make_datetime(2099, 6, 10),
        timezone_name=TIMEZONE_NAME,
    )

    def fail_create(**kwargs: object) -> int:
        raise error

    monkeypatch.setattr(handlers, "create_scheduled_reminder", fail_create)
    monkeypatch.setattr(
        handlers,
        "build_created_reminder_messages",
        lambda **kwargs: pytest.fail("Confirmation must not be built after an error."),
    )

    asyncio.run(handlers.create_schedule_and_confirm(message, BOT, data=data))

    assert message.answers == [(expected_answer, {})]


def test_timezone_command_answers_current_timezone() -> None:
    message = FakeMessage("/timezone")

    asyncio.run(handlers.timezone_command(message))

    assert len(message.answers) == 1

    answer_text, kwargs = message.answers[0]
    assert "Часовой пояс чата — " in answer_text
    assert TIMEZONE_NAME in answer_text
    assert "/timezone Asia/Yekaterinburg" in answer_text
    assert "link_preview_options" in kwargs


def test_timezone_command_updates_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_calls: list[dict[str, object]] = []

    def fake_set_chat_timezone_for_chat(
        *,
        chat_id: int,
        timezone_name: str,
    ) -> bool:
        captured_calls.append(
            {
                "chat_id": chat_id,
                "timezone_name": timezone_name,
            }
        )
        return True

    monkeypatch.setattr(
        handlers,
        "set_chat_timezone_for_chat",
        fake_set_chat_timezone_for_chat,
    )

    message = FakeMessage("/timezone Europe/Moscow")

    asyncio.run(handlers.timezone_command(message))

    assert captured_calls == [
        {
            "chat_id": CHAT_ID,
            "timezone_name": "Europe/Moscow",
        }
    ]
    assert message.answers == [
        (
            "Часовой пояс чата изменён на Europe/Moscow.\n"
            "Изменение действует только для новых напоминаний.",
            {},
        )
    ]


def test_timezone_command_answers_invalid_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_set_chat_timezone_for_chat(
        *,
        chat_id: int,
        timezone_name: str,
    ) -> bool:
        assert chat_id == CHAT_ID
        assert timezone_name == "Wrong/Timezone"
        return False

    monkeypatch.setattr(
        handlers,
        "set_chat_timezone_for_chat",
        fake_set_chat_timezone_for_chat,
    )

    message = FakeMessage("/timezone Wrong/Timezone")

    asyncio.run(handlers.timezone_command(message))

    assert len(message.answers) == 1

    answer_text, kwargs = message.answers[0]
    assert answer_text.startswith(
        "Не удалось распознать часовой пояс. Проверь название."
    )
    assert "/timezone Asia/Yekaterinburg" in answer_text
    assert "link_preview_options" in kwargs


def test_app_command_answers_not_configured(
    monkeypatch: pytest.MonkeyPatch,
    register_button: Mock,
) -> None:
    monkeypatch.setattr(handlers, "TMA_DIRECT_URL", None)

    message = FakeMessage("/app")

    asyncio.run(handlers.app_command(message))

    register_button.assert_not_called()
    assert message.answers == [
        (
            "Сейчас не удаётся открыть Незабудку.\n\n"
            "/list — активные напоминания\n/examples — примеры команд",
            {},
        )
    ]


def test_app_command_has_no_launch_button_without_bot_token(
    monkeypatch: pytest.MonkeyPatch,
    register_button: Mock,
) -> None:
    monkeypatch.setattr(
        handlers,
        "TMA_DIRECT_URL",
        "https://t.me/ZhpchshtsReminderBot?startapp=",
    )
    message = FakeMessage("/app", bot_token=None)

    asyncio.run(handlers.app_command(message))

    register_button.assert_not_called()
    assert message.answers == [
        (
            "Сейчас не удаётся открыть Незабудку.\n\n"
            "/list — активные напоминания\n/examples — примеры команд",
            {},
        )
    ]


def test_app_command_sends_direct_link_button(
    monkeypatch: pytest.MonkeyPatch,
    register_button: Mock,
    sign_button: Mock,
) -> None:
    monkeypatch.setattr(
        handlers,
        "TMA_DIRECT_URL",
        "https://t.me/ZhpchshtsReminderBot?startapp=",
    )

    message = FakeMessage(
        "/app",
        chat_type="supergroup",
        chat_title="Home",
    )

    asyncio.run(handlers.app_command(message))

    assert_button_signed_and_registered(message, sign_button, register_button)
    assert message.answers[0][0] == f"<b>Напоминания этого чата</b>\n\n{LINK_WARNING}"


def test_app_command_issues_button_without_sender(
    monkeypatch: pytest.MonkeyPatch,
    register_button: Mock,
) -> None:
    direct_url = "https://t.me/ZhpchshtsReminderBot?startapp="
    monkeypatch.setattr(
        handlers,
        "TMA_DIRECT_URL",
        direct_url,
    )
    message = FakeMessage("/app", from_user_id=None)

    asyncio.run(handlers.app_command(message))

    answer_text, kwargs = message.answers[0]
    assert answer_text == f"<b>Напоминания этого чата</b>\n\n{LINK_WARNING}"
    launch_url = kwargs["reply_markup"].inline_keyboard[0][0].url
    assert launch_url is not None
    context = validate_tma_launch_token(
        launch_url.removeprefix(direct_url),
        secret="test-bot-token",
    )
    assert context.chat_id == CHAT_ID
    register_button.assert_called_once()


def test_app_command_handles_max_length_emoji_chat_title(
    monkeypatch: pytest.MonkeyPatch,
    register_button: Mock,
) -> None:
    direct_url = "https://t.me/ZhpchshtsReminderBot?startapp="
    monkeypatch.setattr(handlers, "TMA_DIRECT_URL", direct_url)
    message = FakeMessage(
        "/app",
        chat_type="supergroup",
        chat_title="😀" * 128,
    )

    asyncio.run(handlers.app_command(message))

    reply_markup = message.answers[0][1]["reply_markup"]
    launch_url = reply_markup.inline_keyboard[0][0].url
    assert launch_url is not None
    context = validate_tma_launch_token(
        launch_url.removeprefix(direct_url),
        secret="test-bot-token",
    )
    assert context.chat_id == CHAT_ID
    assert context.chat_type == "supergroup"
    assert context.chat_title is None
    register_button.assert_called_once()


def test_app_command_does_not_register_failed_send(register_button: Mock) -> None:
    message = FakeMessage("/app")
    message.answer = AsyncMock(side_effect=RuntimeError("send failed"))

    with pytest.raises(RuntimeError, match="send failed"):
        asyncio.run(handlers.app_command(message))

    register_button.assert_not_called()


def test_app_command_does_not_register_unaddressable_message(
    register_button: Mock,
) -> None:
    message = FakeMessage("/app", sent_message_id=0)
    asyncio.run(handlers.app_command(message))
    register_button.assert_not_called()


@pytest.mark.parametrize(
    ("handler_name", "command_text", "expected_text_parts"),
    [
        (
            "start",
            "/start",
            (
                "<b>Привет! Я Незабудка.</b>",
                "Помогу вовремя вспомнить о важных делах.",
                "Создавай разовые и повторяющиеся напоминания, "
                "следи за выполнением и получай прогноз погоды.",
                "/help — справка",
                "/examples — примеры команд",
                "Нажми кнопку ниже, чтобы начать.",
            ),
        ),
        (
            "help_command",
            "/help",
            (
                "<b>Напоминания этого чата</b>",
                "/app — открыть Незабудку",
                "/list — показать активные напоминания",
                "/delete НОМЕР — сразу удалить напоминание для всего чата",
                "/examples — примеры команд",
                "<b>Создать напоминание командой</b>",
                "<b>Часовой пояс чата</b>",
                "/timezone — узнать текущий пояс",
                "<code>/timezone Asia/Yekaterinburg</code>",
                f'<a href="{handlers.TIMEZONE_LOOKUP_URL}">Узнать свой часовой пояс</a>',
            ),
        ),
    ],
)
def test_mini_app_first_commands_send_direct_link_button(
    monkeypatch: pytest.MonkeyPatch,
    handler_name: str,
    command_text: str,
    expected_text_parts: tuple[str, ...],
    register_button: Mock,
    sign_button: Mock,
) -> None:
    monkeypatch.setattr(
        handlers,
        "TMA_DIRECT_URL",
        "https://t.me/ZhpchshtsReminderBot?startapp=",
    )

    message = FakeMessage(
        command_text,
        chat_type="supergroup",
        chat_title="Home",
    )

    handler = getattr(handlers, handler_name)

    asyncio.run(handler(message))

    assert_button_signed_and_registered(message, sign_button, register_button)
    answer_text, kwargs = message.answers[0]
    for expected_text_part in expected_text_parts:
        assert expected_text_part in answer_text
    if handler_name == "help_command":
        assert kwargs["link_preview_options"].is_disabled


@pytest.mark.parametrize(
    ("handler", "command"),
    [(handlers.start, "/start"), (handlers.help_command, "/help")],
)
def test_formatted_commands_without_app_do_not_register_a_button(
    monkeypatch, register_button, handler, command
):
    monkeypatch.setattr(handlers, "TMA_DIRECT_URL", None)
    message = FakeMessage(command)

    asyncio.run(handler(message))

    [(text, options)] = message.answers
    assert text.startswith("<b>")
    assert LINK_WARNING not in text
    assert "Нажми кнопку" not in text
    assert options["parse_mode"] == "HTML"
    assert options.get("reply_markup") is None
    register_button.assert_not_called()


def test_unknown_message_ignores_plain_reply_to_any_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_build_tma_keyboard_for_message(_: object, *, issued_at: int) -> None:
        pytest.fail("Keyboard should not be built for ignored replies")

    monkeypatch.setattr(
        handlers,
        "build_tma_keyboard_for_message",
        fake_build_tma_keyboard_for_message,
    )

    message = FakeMessage(
        "ок",
        reply_to_message=SimpleNamespace(
            from_user=SimpleNamespace(
                id=777,
                is_bot=False,
            ),
        ),
    )

    asyncio.run(handlers.unknown_message(message))

    assert message.answers == []


def test_unknown_message_does_not_ignore_command_reply_to_any_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        handlers,
        "build_tma_keyboard_for_message",
        lambda _, *, issued_at: None,
    )

    message = FakeMessage(
        "/unknown",
        reply_to_message=SimpleNamespace(
            from_user=SimpleNamespace(
                id=777,
                is_bot=False,
            ),
        ),
    )

    asyncio.run(handlers.unknown_message(message))

    assert len(message.answers) == 1
    assert message.answers[0][0].startswith("Не знаю такую команду.")


@pytest.mark.parametrize(
    ("message_text", "heading"),
    [
        (
            "создай напоминание",
            "Хочешь создать напоминание? Открой Незабудку и укажи, о чём и когда напомнить.",
        ),
        ("/wrong", "Не знаю такую команду."),
    ],
)
def test_unknown_message_sends_direct_link_button(
    monkeypatch: pytest.MonkeyPatch,
    message_text: str,
    heading: str,
    register_button: Mock,
    sign_button: Mock,
) -> None:
    sign_button.return_value = "SIGNEDTOKEN"
    monkeypatch.setattr(
        handlers,
        "TMA_DIRECT_URL",
        "https://t.me/ZhpchshtsReminderBot?startapp=",
    )

    message = FakeMessage(
        message_text,
        chat_type="supergroup",
        chat_title="Home",
    )

    asyncio.run(handlers.unknown_message(message))

    assert_button_signed_and_registered(message, sign_button, register_button)
    assert (
        message.answers[0][0]
        == f"{heading}\n\n/help — справка\n/examples — примеры команд\n\n{LINK_WARNING}"
    )


def test_list_reminders_sends_each_html_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested_chat_ids: list[int] = []

    def fake_build_active_reminders_list_messages_for_chat(
        chat_id: int,
    ) -> tuple[str, ...]:
        requested_chat_ids.append(chat_id)
        return "<b>Первая страница</b>", "<b>Вторая страница</b>"

    monkeypatch.setattr(
        handlers,
        "build_active_reminders_list_messages_for_chat",
        fake_build_active_reminders_list_messages_for_chat,
    )
    message = FakeMessage("/list")

    asyncio.run(handlers.list_reminders(message))

    assert requested_chat_ids == [CHAT_ID]
    assert message.answers == [
        ("<b>Первая страница</b>", {"parse_mode": "HTML"}),
        ("<b>Вторая страница</b>", {"parse_mode": "HTML"}),
    ]


def test_delete_reminder_deletes_active_reminder_for_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_calls: list[dict[str, int]] = []

    def fake_delete_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
    ) -> bool:
        captured_calls.append(
            {
                "reminder_id": reminder_id,
                "chat_id": chat_id,
            }
        )
        return True

    monkeypatch.setattr(
        handlers,
        "delete_active_reminder_for_chat",
        fake_delete_active_reminder_for_chat,
    )

    message = FakeMessage("/delete 123")

    asyncio.run(handlers.delete_reminder(message))

    assert captured_calls == [
        {
            "reminder_id": 123,
            "chat_id": CHAT_ID,
        }
    ]
    assert message.answers == [("Напоминание №123 удалено.", {})]


def test_delete_reminder_answers_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_delete_active_reminder_for_chat(
        *,
        reminder_id: int,
        chat_id: int,
    ) -> bool:
        assert reminder_id == 123
        assert chat_id == CHAT_ID
        return False

    monkeypatch.setattr(
        handlers,
        "delete_active_reminder_for_chat",
        fake_delete_active_reminder_for_chat,
    )

    message = FakeMessage("/delete 123")

    asyncio.run(handlers.delete_reminder(message))

    assert message.answers == [
        ("В этом чате нет активного напоминания №123. Проверь номер в /list.", {})
    ]


def test_delete_reminder_answers_missing_id() -> None:
    message = FakeMessage("/delete")

    asyncio.run(handlers.delete_reminder(message))

    assert message.answers == [
        (
            "Найди номер напоминания с помощью /list и отправь /delete с этим номером.\n"
            "Напоминание удалится сразу для всего чата.",
            {},
        )
    ]


def test_delete_reminder_answers_non_integer_id() -> None:
    message = FakeMessage("/delete abc")

    asyncio.run(handlers.delete_reminder(message))

    assert message.answers == [
        (
            "Укажи номер цифрами.\n\n"
            "Найди номер напоминания с помощью /list и отправь /delete с этим номером.\n"
            "Напоминание удалится сразу для всего чата.",
            {},
        )
    ]
