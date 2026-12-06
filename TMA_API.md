# TMA API contract

Контракт HTTP API действующей Telegram Mini App.

Канонический production runtime — `python -m app.main_with_api`: polling бота,
FastAPI и APScheduler работают в одном процессе. Отдельный API-процесс не
поддерживается, потому что изменения SQLite должны сразу синхронизироваться с
scheduler jobs.

## Auth и кэширование

Все `/api/tma/...` endpoints требуют заголовок:

```http
X-Telegram-Init-Data: <Telegram WebApp initData>
```

Backend проверяет подпись Telegram Mini App `initData` и срок `auth_date`.
`initData` принимается в течение 24 часов от подписанного `auth_date`, включая
ровно 86 400 секунд. Повторные запросы и действия пользователя этот срок не
продлевают. При превышении срока возвращается `401`; пользователь должен
заново открыть Mini App для нового подтверждения входа Telegram.
Контекст чата берётся из подписанного launch token, созданного ботом;
`chat_id` из frontend не считается доверенным.
Если Telegram передал signed `chat`, его id/type также должны совпасть с launch
context. Ссылка `/app` действует 30 дней и не привязана к конкретному
пользователю, поэтому одну кнопку могут открыть разные пользователи. Такая
ссылка является временным ключом доступа к контексту чата, и её нельзя
пересылать за пределы этого чата.
Срок ссылки и 24-часовой срок `initData` проверяются независимо.

API не принимает `chat_id` от клиента: все chat-scoped операции используют
контекст, полученный только из проверенного launch token.

Ошибки авторизации:

- `401` — initData отсутствует, устарел или невалиден;
- `403` — signed chat не совпадает с launch context.
- `503` — обязательный bot token не настроен на сервере.

Все ответы `/api/...`, включая ошибки, возвращаются с
`Cache-Control: private, no-store` и `Vary: X-Telegram-Init-Data`.

## Состояние процесса

```http
GET|HEAD /health
GET|HEAD /ready
```

`/health` — минимальный liveness и отвечает `200 {"status":"ok"}` без метрик
и пользовательских данных. `/ready` отвечает `200 {"status":"ready"}` только
после запуска bot/scheduler, восстановления напоминаний, проверки обязательных
фоновых jobs и таблиц SQLite; до этого возвращает `503`.

## Основные TMA endpoints

```http
GET    /api/tma/bootstrap

GET    /api/tma/reminders
POST   /api/tma/reminders
PUT    /api/tma/reminders/{reminder_id}
DELETE /api/tma/reminders/{reminder_id}?expected_revision={revision}

POST   /api/tma/reminder-preview

PUT    /api/tma/timezone
```

## Bootstrap

```http
GET /api/tma/bootstrap
```

Возвращает подписанный контекст, ограничения формы и активные напоминания:

```json
{
  "context": {
    "chat_id": -1001234567890,
    "timezone_name": "Asia/Yekaterinburg",
    "chat_type": "group",
    "start_param": "signed-launch-token",
    "user": {"id": 123, "first_name": "Eugene"},
    "chat": {"id": -1001234567890, "type": "group", "title": "Дом"},
    "auth_date": 1781352000
  },
  "reminder_options": {
    "schedule_types": [],
    "weekdays": [],
    "month_week_numbers": [],
    "month_days": [],
    "completion_repeat_intervals": [],
    "completion_reminder_text_max_length": 0,
    "reminder_text_max_length": 0,
    "weather_reminder_text_max_length": 0,
    "weather_location_max_length": 0,
    "weather_location_max_count": 0
  },
  "active_reminders": []
}
```

Числовые лимиты в примере намеренно не дублируют конфигурацию backend: frontend
должен брать фактические значения из `reminder_options`.

Для `reminder_kind: "weather"` frontend применяет одновременно общий
`reminder_text_max_length`, специальный `weather_reminder_text_max_length`,
максимальную длину каждого названия `weather_location_max_length` и число
уникальных названий `weather_location_max_count`. Для совместимости со старым
bootstrap безопасные fallback равны соответственно 3900, 600, 100 и 5.

## ReminderResponse

List/create/update возвращают напоминания в одном формате:

```json
{
  "id": 42,
  "chat_id": -1001234567890,
  "reminder_text": "Заказать воду",
  "reminder_kind": "text",
  "delete_after_two_days": true,
  "requires_completion": false,
  "repeat_interval_minutes": null,
  "awaiting_completion": false,
  "schedule_type": "every_days",
  "start_at": "2099-06-10T12:12:00+05:00",
  "next_run_at": "2099-06-10T12:12:00+05:00",
  "timezone_name": "Asia/Yekaterinburg",
  "is_repeating": true,
  "period": "каждые 3 дн.",
  "interval_days": 3,
  "interval_weeks": null,
  "day_of_week": null,
  "month_week_number": null,
  "month_day": null,
  "revision": 1
}
```

`next_run_at` может быть `null` или отсутствовать, когда scheduler job ещё не
доступен. Frontend использует готовые display fields `is_repeating` и `period`,
а `revision` — для защиты от перезаписи изменений из другого окна.

`start_at` сохраняет выбранную локальную опору расписания. Если ближайшее
срабатывание попало в пропущенное при переводе часов время, `next_run_at` содержит фактический
ближайший момент, а необязательная строка `next_run_notice` объясняет перенос.
Например, для `Europe/Berlin` выбранное `2026-03-29T02:30:00+01:00` остаётся
в `start_at`, а `next_run_at` равен `2026-03-29T03:00:00+02:00`.
Предупреждение: «Из-за перевода часов 29.03.2026 время 02:30 пропускается.
Напоминание запланировано на 03:00 (Europe/Berlin).» Если перенос меняет дату,
предупреждение также указывает фактическую дату срабатывания.

`next_run_notice` доступен в ответах создания, изменения, списка/bootstrap и preview.
При отсутствии предупреждения поле обычно опущено; клиент также должен
принимать `null`. Это готовый текст для отображения, а не параметр запроса.
При редактировании форма сохраняет локальные дату и время из `start_at`,
не заменяя их фактическим временем из `next_run_at`.

Для расписания `monthly_day` значение `month_day: 0` означает последний
календарный день месяца.

## Создание

```http
POST /api/tma/reminders
Idempotency-Key: <8..128 ASCII-символов [A-Za-z0-9._:-]>
```

```json
{
  "reminder_text": "Заказать воду",
  "reminder_kind": "text",
  "delete_after_two_days": true,
  "requires_completion": false,
  "repeat_interval_minutes": null,
  "schedule_type": "every_days",
  "start_at": "2099-06-10T12:12:00",
  "timezone_name": "Asia/Yekaterinburg",
  "interval_days": 3,
  "interval_weeks": null,
  "day_of_week": null,
  "month_week_number": null,
  "month_day": null
}
```

Успех возвращает `201`. Повтор с тем же ключом и тем же payload возвращает то
же сохранённое напоминание, поэтому после timeout/network/5xx безопасно повторить
неизменённый запрос с прежним ключом. Возможные специальные ответы:

- `409` — тот же ключ уже связан с другим payload;
- `425` — первый запрос ещё завершает постановку в scheduler; повторить позже;
- `503` — запись не подтверждена scheduler и создание отменено.

Без `Idempotency-Key` endpoint сохраняет обратную совместимость, но не защищает
повтор POST после неизвестного сетевого результата.

## Редактирование и удаление

```http
PUT /api/tma/reminders/{reminder_id}
DELETE /api/tma/reminders/{reminder_id}?expected_revision={revision}
```

При редактировании `yearly_date` форма передаёт месяц, день и время с техническим
годом 2000, чтобы можно было выбрать и 29 февраля. API ищет первое совпадение
начиная с сохранённой календарной даты в часовом поясе напоминания. Например,
при изменении времени с 13:00 на 12:30 для первого запуска 15.11.2027 дата
остаётся 15.11.2027. Правка текста или опции «Повторять до выполнения» также
сохраняет дату первого запуска, в том числе намеренно отложенного. Для уже
начавшегося расписания `next_run_at` показывает ближайшее срабатывание с учётом
текущего времени.

PUT принимает тот же payload, что POST, и обязательное поле:

```json
{
  "expected_revision": 3
}
```

Это поле входит в полный JSON PUT рядом с остальными полями. Успешное изменение
увеличивает `revision`. Для PUT, DELETE и preview редактирования несовпавшая
revision возвращает `409`. Для edit preview/PUT клиент сохраняет открытый draft,
загружает свежий список и новую `revision`, но не повторяет изменяющий запрос
автоматически: пользователь сначала заново проверяет preview и явно сохраняет
форму. Для DELETE клиент остаётся в списке, обновляет его и предлагает повторить
удаление по свежей версии. Удаление возвращает:

```json
{"id": 42, "chat_id": -1001234567890, "deleted": true}
```

## Preview

```http
POST /api/tma/reminder-preview
```

Для новой записи endpoint принимает payload создания. При редактировании к нему
добавляются обязательные для этого сценария `reminder_id` и
`expected_revision`. Preview валидирует форму и рассчитывает отображаемые поля,
не создавая запись в SQLite и не изменяя scheduler jobs.

```json
{
  "reminder_text": "Заказать воду",
  "reminder_kind": "text",
  "delete_after_two_days": true,
  "requires_completion": false,
  "repeat_interval_minutes": null,
  "schedule_type": "every_days",
  "start_at": "2099-06-10T12:12:00+05:00",
  "timezone_name": "Asia/Yekaterinburg",
  "is_repeating": true,
  "period": "каждые 3 дн.",
  "next_run_at": "2099-06-10T12:12:00+05:00"
}
```

Preview как нового, так и редактируемого напоминания возвращает `next_run_at`,
если ближайшее срабатывание можно рассчитать, и `next_run_notice` при переносе
из пропущенного времени. Для первого срабатывания интерфейс показывает
`next_run_at`, сохраняя выбранное время в форме.

## Расписания и валидация

Поддерживаются `once`, `yearly_date`, `every_days`, `every_week`,
`monthly_weekday` и `monthly_day`. Обязательные поля каждого типа приходят в
`reminder_options.schedule_types[].required_fields`.

`every_days` и `every_week` означают N календарных дней/недель с сохранением
выбранного местного времени в `timezone_name`. Это не фиксированный интервал
из N × 24 часов или N × 7 × 24 часов. Для `once` и календарных повторов
несуществующее местное время переносится на первый существующий момент:
02:30 → 03:00 при переводе часов с 02:00 на 03:00. Если местное время
встречается дважды, используется только первое вхождение. Перенос одного
срабатывания не меняет выбранное местное время следующих повторов.

`reminder_kind` принимает `text` или `weather`. Для напоминания с подтверждением
используются `requires_completion: true` и один из разрешённых
`repeat_interval_minutes`; варианты возвращает
`bootstrap.reminder_options`.

Request models строгие: неизвестные поля, неверные типы, превышение лимитов и
несовместимые комбинации отклоняются. Если `start_at` приходит без offset,
backend интерпретирует его в `timezone_name` и возвращает нормализованное значение
с timezone offset.

`delete_after_two_days` — строго булева настройка автоудаления сообщения,
отправленного ботом:

- Без `requires_completion` сообщение, для которого настройка была включена
  в момент успешной отправки, попадает в постоянную очередь удаления на
  47 часов 45 минут после фактической отправки.
- С `requires_completion` текущее сообщение сохраняется до выполнения;
  очередной успешный повтор заменяет предыдущую копию. При включённом
  автоудалении после успешной публикации итогового сообщения «Выполнено»
  исходные копии ставятся на немедленное удаление, а итоговое — на удаление
  через 47 часов 45 минут после его собственной отправки.

Изменение настройки или удаление напоминания не отменяет уже поставленные
в очередь сообщения.

При `requires_completion: true` вместе с `delete_after_two_days: true` публикация
итога выполняется сразу после подтверждения выполнения. При неудаче
предусмотрены попытки через 1 минуту, 10 минут и 1 час от момента
подтверждения. Последняя неудача оставляет задачу выполненной без возобновления
напоминаний, редактирования старого сообщения или постоянного сообщения об ошибке.
Подтверждённая разовая задача сразу исключается из активного списка, даже если
публикация итога ещё ожидается. По завершении попыток не сохраняются отдельный
статус неудачной публикации, описание ошибки или счётчик попыток.
После перезапуска или ограничения Telegram пропущенные попытки не выполняются
серией: допускается одна просроченная попытка, затем только будущий разрешённый
слот. Если его нет и попытка неуспешна, дальнейших отправок не будет.

Для погодных напоминаний дата и периоды прогноза определяются по местному времени
каждого населённого пункта. Начиная ровно с 21:00 сводка включает текущую погоду,
дневной максимум завтра и осадки ближайших ночи и утра. Пропущенное погодное
срабатывание при задержке до шести часов включительно от планового времени
отправляется со свежим прогнозом; при большей задержке оно пропускается без
отправки.

## Timezone

```http
PUT /api/tma/timezone
```

PUT request:

```json
{"timezone_name": "Europe/Moscow"}
```

Response:

```json
{"chat_id": -1001234567890, "timezone_name": "Europe/Moscow"}
```

## Frontend integration notes

1. Получить исходную строку `initData` из `tgWebAppData` в hash/query URL и
   передавать её без пересборки во все API-запросы в `X-Telegram-Init-Data`.
   Mini App работает без загрузки Telegram SDK; уже доступный
   `window.Telegram.WebApp.initData` поддерживается для совместимости.
2. При старте вызвать `GET /api/tma/bootstrap` и брать ограничения формы из
   `reminder_options`.
3. Для create хранить случайный `Idempotency-Key` до подтверждённого успеха или
   фактического изменения payload.
4. Для edit/delete хранить snapshot `revision`. При `409` edit preview/PUT не
   закрывать форму и не терять draft: загрузить свежий список/revision, попросить
   проверить preview и повторить сохранение вручную. DELETE после `409` обновляет
   список без автоматического повтора.
5. Для отображения расписаний использовать `period` и `next_run_at` из backend.
6. Считать любой ответ не-2xx ошибкой и не кэшировать API-ответы локально.
7. `401` и `403` показывать как необходимость заново открыть Mini App из нужного
   Telegram-чата; диагностический backend detail для `403` пользователю не
   показывать.
