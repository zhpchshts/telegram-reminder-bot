# Deploy

Инструкция по развёртыванию и эксплуатации `telegram-reminder-bot` / Telegram Mini App «Незабудка» на VPS.

## Production-контур

Приложение работает на VPS через Docker Compose.

```text
Runtime: Docker Compose
Container: telegram-reminder-bot
Image: ghcr.io/zhpchshts/telegram-reminder-bot@sha256:<digest>
Local recovery tags: telegram-reminder-bot:latest, telegram-reminder-bot:rollback
Database: SQLite, persistent bind mount ./data -> /data
Bot mode: long polling
HTTP API: FastAPI / Uvicorn
Mini App static: /tma
Mini App static runtime: /app/tma inside Docker image
Local API port: 127.0.0.1:8000
```

Webhook не используется. Бот работает через long polling, поэтому серверу нужен исходящий доступ к Telegram Bot API:

```text
api.telegram.org:443
```

Публичный HTTPS-домен проксирует запросы к backend runtime на VPS:

```text
127.0.0.1:8000
```

Текущий публичный адрес Mini App:

```text
Domain: nezabudka.zhpchshts.ru
Mini App URL: https://nezabudka.zhpchshts.ru/tma/
```

Не хранить в этом файле реальные токены, IP-адреса, chat_id, значения `.env` и приватные SSH-детали.

## Основные пути на сервере

```text
Project dir: /opt/telegram-reminder-bot
.env: /opt/telegram-reminder-bot/.env
SQLite data dir: /opt/telegram-reminder-bot/data
SQLite DB: /opt/telegram-reminder-bot/data/reminders.db
TMA source: /opt/telegram-reminder-bot/tma
TMA runtime: /app/tma inside Docker image
Backups: /opt/telegram-reminder-bot-backups
Deploy script: /opt/deploy-telegram-reminder-bot.sh
Backup script: /opt/backup-telegram-reminder-bot.sh
Backup script source: scripts/backup-database.sh
Compose file: /opt/telegram-reminder-bot/docker-compose.yml
```

## Подключение к серверу

```bash
ssh USER@SERVER
cd /opt/telegram-reminder-bot
```

`USER` и `SERVER` нужно заменить на актуальные значения из личных заметок.

## Быстрая диагностика

Проверить контейнер:

```bash
cd /opt/telegram-reminder-bot
docker compose ps
```

Посмотреть последние логи:

```bash
docker logs --tail 100 telegram-reminder-bot
```

Посмотреть логи в режиме live:

```bash
docker logs -f telegram-reminder-bot
```

Проверить локальные liveness и readiness:

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
```

Ожидаемые ответы:

```json
{"status":"ok"}
{"status":"ready"}
```

`/health` подтверждает, что HTTP-процесс отвечает. `/ready` дополнительно
проверяет запуск bot/scheduler, завершение восстановления напоминаний и наличие
обязательных таблиц SQLite и фоновых scheduler jobs; именно `/ready` используется
healthcheck контейнера.

Проверить, что backend отдаёт Mini App:

```bash
curl -fsSI http://127.0.0.1:8000/tma/
```

Проверить публичный HTTPS-доступ:

```bash
curl -fsS https://nezabudka.zhpchshts.ru/health
curl -fsS https://nezabudka.zhpchshts.ru/ready
curl -fsSI https://nezabudka.zhpchshts.ru/tma/
```

## Deploy Mini App

Frontend-only deploy не поддерживается. Файлы `tma/` копируются в Docker image,
поэтому любое изменение `tma/app.js`, `tma/styles.css` или `tma/index.html`
требует полного deploy.

Это сохраняет одну совместимую версию API и Mini App. Обновление репозитория не меняет
статику работающего контейнера, а новый backend и новые assets становятся
доступны вместе при пересоздании контейнера. В частности, frontend с
`expected_revision` и `Idempotency-Key` не должен преждевременно работать со
старым backend без этих гарантий.

## Сборка и публикация в GHCR

При push в `main` по путям из [backend.yml](.github/workflows/backend.yml)
или ручном запуске **Backend checks** для `main` GitHub Actions собирает образ
один раз. Задание `backend` проверяет Compose, запускает Ruff и pytest в образе
и на runner. Параллельно [frontend.yml](.github/workflows/frontend.yml)
запускает браузерные сценарии. В pull request проверки сохраняют раздельные
фильтры путей, публикация отключена.

Только после успеха обеих проверок задание `publish` загружает архив образа
из этого же запуска, сверяет локальный ID с результатом сборки и публикует
образ с тегом `sha-<полный SHA коммита>`. Право `packages: write` есть только
у этого задания. Для входа используется временный `GITHUB_TOKEN`. Если пакет
уже существует, проверьте доступ репозитория к нему в настройках пакета.
Архив Actions хранится один день. Для повторной публикации после его удаления
нужно заново запустить весь workflow.

В **Summary** и в логе `publish` указаны коммит, ссылка на образ и команда
с digest манифеста из ответа GHCR. Берите команду из успешного запуска
для нужного коммита. Один и тот же тег при повторной сборке может указывать
на другой образ. Локальный ID Docker и контрольная сумма архива для деплоя
не подходят. Публикация сама по себе не меняет VPS.

## Подготовка VPS перед первым деплоем из GHCR

1. Проверьте доступ VPS к `ghcr.io` по HTTPS и совместимость платформы
   с образом CI (`linux/amd64`). Убедитесь, что Docker Compose поддерживает
   `config --images` и `up --no-build --pull never`.
2. По умолчанию новый пакет GHCR приватный. Для чтения нужен доступ к пакету
   у аккаунта GitHub и токен classic с `read:packages`. Под пользователем,
   который будет выполнять деплой, запустите `docker login ghcr.io -u USERNAME`
   и введите токен в скрытом приглашении. Для публичного пакета вход не нужен.
   Храните доступ в менеджере учётных данных Docker. Не передавайте токен
   в параметрах команд, чате или файлах приложения.
   См. [документацию GHCR](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry).
3. Сверьте установленный скрипт с эталоном из **выбранного коммита**.
   Старая версия игнорирует аргумент digest и пытается собрать образ на VPS.
   Если установленный файл отличается, проверьте локальные изменения и способ
   установки. Для обычной копии файла после проверки используйте команды ниже.
   Повторяйте сверку при изменении `scripts/deploy-docker.sh`.

При замене скрипта убедитесь, что он сохраняет общую с обслуживанием VPS
блокировку `/opt/.deploy-telegram-reminder-bot.lock`. Для неё нужен `flock`
из `util-linux`. Блокировка действует до завершения деплоя. Если она занята,
скрипт завершится с кодом 75 до обращения к Git и Docker. Повторите запуск
позже. Не удаляйте и не заменяйте файл блокировки.

Выполнять в Bash на VPS с правами root. Подставьте полный SHA из успешного
запуска CI. Команды получают скрипт без переключения рабочей ветки.

```bash
(
  set -euo pipefail
  cd /opt/telegram-reminder-bot
  revision='<полный SHA коммита из CI>'
  [[ "$revision" =~ ^[0-9a-f]{40}$ ]]
  runuser -u reminderbot -- git fetch --no-tags origin main
  runuser -u reminderbot -- git merge-base --is-ancestor "$revision" FETCH_HEAD
  runuser -u reminderbot -- git merge-base --is-ancestor HEAD "$revision"
  target=/opt/deploy-telegram-reminder-bot.sh
  test ! -L "$target"
  candidate="$(mktemp)"
  trap 'rm -f -- "$candidate"' EXIT
  runuser -u reminderbot -- git show "$revision:scripts/deploy-docker.sh" > "$candidate"
  test -s "$candidate"
  bash -n "$candidate"
  install -o root -g root -m 0755 "$candidate" "$target"
  cmp "$candidate" "$target"
)
```

## Полный deploy

Полный deploy нужен, если менялись:

* Python/backend-код;
* зависимости;
* Dockerfile;
* `docker-compose.yml`;
* файлы Mini App в `tma/`;
* runtime-настройки;
* структура базы или миграции.

После разрешения на деплой выполните на VPS команду из **Summary**.
В примере вместо `<digest>` должны стоять 64 строчные шестнадцатеричные цифры.

```bash
/opt/deploy-telegram-reminder-bot.sh 'sha256:<digest>'
```

Скрипт скачивает образ из фиксированного репозитория GHCR по digest, проверяет
метки источника и ревизии и сверяет ревизию с Git. Затем делает проверенный
backup базы и обновляет файлы до точного коммита образа. Если ветка уже ушла
вперёд, более поздние изменения в этот деплой не попадут.

Скрипт передаёт `REMINDER_BOT_IMAGE` только для подстановки в Compose.
В конфигурацию приложения её добавлять не нужно. Перед переключением скрипт
проверяет ссылку из `docker compose config --images` и по возможности сохраняет
образ для [отката](#rollback-образа).
Контейнер пересоздаётся с `--no-build --pull never`. На VPS нет
повторной сборки, Ruff или pytest. При ошибке скачивания, несоответствии
ревизии, сбое backup или проверок Compose работающий контейнер остаётся на месте.

После запуска скрипт сверяет ID образа контейнера со скачанным, ждёт `/ready`
и проверяет локальные и публичные HTTP-адреса. Ожидание ограничено 10 минутами.
При обоснованно более долгом восстановлении его можно увеличить через
`REMINDER_BOT_READINESS_TIMEOUT_SECONDS`.

По умолчанию deploy разрешён только из ветки `main`. Если production-процесс
намеренно переведён на другую ветку, её нужно явно указать через
`REMINDER_BOT_DEPLOY_BRANCH`. Ожидаемый remote по умолчанию — `origin`, при
необходимости он задаётся через `REMINDER_BOT_DEPLOY_REMOTE`. Скрипт требует
точное соответствие upstream паре remote/branch и чистое рабочее дерево.
После `git fetch` скрипт разрешает только `git merge --ff-only` до ревизии
из истории этой ветки. Штатная публикация в CI настроена только для `main`.

### Одноразовая миграция старого file-bind

Старый Compose монтировал только `./reminders.db` в `/data/reminders.db`.
SQLite создаёт rollback journal, WAL и SHM рядом с файлом; при таком file-bind
они оставались в writable layer контейнера и могли исчезнуть при recreate.
Новый Compose монтирует каталог `./data` целиком.

Эталонный deploy-скрипт намеренно завершается с ошибкой, если находит старый
`/opt/telegram-reminder-bot/reminders.db`: перенос production-базы нельзя делать
вслепую. Для первого deploy этой версии требуется отдельное согласованное окно и
прямое разрешение на доступ к production. Перед началом проверить фактический
Compose, установленный deploy/backup-скрипт и процесс backup на VPS. Также нужно
подтвердить, что Nginx проксирует `/tma/` в runtime, а не продолжает отдавать
статику из host-каталога; иначе атомарное переключение image не гарантируется.

Безопасная последовательность миграции:

1. Остановить сервис бота, чтобы SQLite завершила текущую транзакцию и закрыла
   rollback journal; не запускать второй экземпляр с тем же токеном.
2. Выполнить backup старой базы и проверить backup через `PRAGMA quick_check`.
3. Записать в переменную `revision` полный SHA коммита из успешного запуска CI.
   Команды Git выполнять от имени `reminderbot`. При любой ошибке остановиться.
   Выполнить `git fetch` и обе проверки `git merge-base --is-ancestor` из раздела
   [подготовки VPS](#подготовка-vps-перед-первым-деплоем-из-ghcr). Проверить diff
   Compose, выполнить `git merge --ff-only "$revision"` и убедиться, что `HEAD`
   совпадает с `revision`. Установить эталонные
   deploy/backup-скрипты из этого коммита. Подтвердить, что установленная копия
   `/opt/backup-telegram-reminder-bot.sh` и systemd timer теперь используют
   `data/reminders.db`, иначе автоматические backup после миграции прекратятся.
4. Создать `/opt/telegram-reminder-bot/data` с закрытыми правами, переместить туда
   `reminders.db` и существующие `reminders.db-wal`, `-shm`, `-journal`, если они
   фактически присутствуют, затем снова выполнить `PRAGMA quick_check`.
5. Запустить полный deploy с digest из того же запуска CI и пройти локальные,
   публичные и Telegram-проверки.

Точные команды выполнять только после проверки фактического состояния VPS. Не
удалять исходный backup и не запускать Compose, если одновременно существуют две
разные копии базы: сначала определить каноническую.

Bind mount использует `create_host_path: false`: отсутствие каталога `data` не
должно молча создавать пустое хранилище. Перед миграцией нужно проверить, что
установленная версия Docker Compose поддерживает эту опцию. Для остановки дать
SQLite время завершить работу (`docker compose stop --timeout 120 bot`) и
убедиться, что контейнер действительно остановлен. Если остановка была жёсткой
или `quick_check` не выводит `ok`, старый контейнер не удалять: сначала сохранить
его состояние и согласовать восстановление.

После полного deploy проверить:

```bash
cd /opt/telegram-reminder-bot
docker compose ps
docker logs --tail 80 telegram-reminder-bot
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
curl -fsSI http://127.0.0.1:8000/tma/
curl -fsS https://nezabudka.zhpchshts.ru/health
curl -fsS https://nezabudka.zhpchshts.ru/ready
curl -fsSI https://nezabudka.zhpchshts.ru/tma/
```

В Telegram проверить:

```text
/app
/list
```

В Mini App проверить, что приложение открывается, список напоминаний загружается, preview строится и сохранение изменений работает.

Уже открытая до deploy Mini App может продолжить выполнять старый JavaScript.
После переключения нужно закрыть её и открыть заново из свежей кнопки `/app`, а
изменённые сценарии проверять только в новом WebView. Новый backend отклоняет
старые edit/delete запросы без `expected_revision`, не ослабляй эту защиту ради
совместимости; повтор create после неизвестного сетевого результата безопасен
только в новой версии frontend, отправляющей `Idempotency-Key`.

Если менялась только документация, deploy не нужен.

Если менялись только тесты, deploy не нужен.

## Ручное управление контейнером

Перезапустить приложение:

```bash
cd /opt/telegram-reminder-bot
docker compose restart
```

После перезапуска проверить:

```bash
docker compose ps
docker logs --tail 80 telegram-reminder-bot
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
```

## Backup

Эталонный backup-скрипт хранится в `scripts/backup-database.sh`. Установленная
копия на VPS должна совпадать с ним:

```bash
install -o root -g root -m 0755 \
  /opt/telegram-reminder-bot/scripts/backup-database.sh \
  /opt/backup-telegram-reminder-bot.sh
```

Сделать backup базы вручную:

```bash
/opt/backup-telegram-reminder-bot.sh
```

Проверить backup-файлы:

```bash
ls -la /opt/telegram-reminder-bot-backups
```

Проверить размер папки с backup-файлами:

```bash
du -sh /opt/telegram-reminder-bot-backups
```

Автоматический backup запускается через systemd timer.

Проверить timer:

```bash
systemctl status telegram-reminder-bot-backup.timer
systemctl list-timers telegram-reminder-bot-backup.timer
```

После миграции data-каталога обязательно проверить фактический `ExecStart`
backup-сервиса через `systemctl cat telegram-reminder-bot-backup.service`,
запустить `/opt/backup-telegram-reminder-bot.sh` вручную и проверить новый файл
через `PRAGMA quick_check` и наличие таблиц `reminders`, `chat_settings`. Одного
статуса timer недостаточно.

Посмотреть логи backup-сервиса:

```bash
journalctl -u telegram-reminder-bot-backup.service -n 50 --no-pager
```

Backup создаётся через online backup API SQLite, проверяется командой
`PRAGMA quick_check` и только после успешной проверки получает итоговое имя.
Отсутствующая база, `sqlite3` или неуспешная проверка завершают скрипт с ошибкой,
поэтому deploy в таком состоянии не продолжается. Backup-файлы старше 14 дней
удаляются только после создания нового проверенного backup.

Локальные backup на том же VPS защищают от ошибки deploy, но не от потери самого
сервера или диска. Для полного disaster recovery нужен отдельно согласованный
off-host backup или snapshot; его фактическое наличие проверяется только на VPS.

### Проверка восстановления

До остановки контейнера убедитесь, что `docker compose up` поддерживает
`--wait --wait-timeout 600`. При запуске Compose будет ждать готовности
по `/ready` до 10 минут.

Восстановление всегда выполняется при остановленном контейнере. Оно не входит в
обычный deploy и не запускается автоматически при ошибке readiness. Указать
фактически существующий backup вместо `<точный-файл>`; скрипт ниже работает в
fail-fast subshell, проверяет пути, целостность и обязательные таблицы до замены.
Текущая база и SQLite sidecar-файлы архивируются, а не удаляются:

```bash
export BACKUP_FILE=/opt/telegram-reminder-bot-backups/<точный-файл>.db
bash <<'SCRIPT'
set -euo pipefail

PROJECT_DIR=/opt/telegram-reminder-bot
BACKUP_DIR=/opt/telegram-reminder-bot-backups
CONTAINER_NAME=telegram-reminder-bot
cd "$PROJECT_DIR"

: "${BACKUP_FILE:?Set BACKUP_FILE to an exact verified backup path}"
RESOLVED_BACKUP="$(realpath -e -- "$BACKUP_FILE")"
case "$RESOLVED_BACKUP" in
  "$BACKUP_DIR"/reminders_*.db) ;;
  *) echo "Backup path is outside $BACKUP_DIR" >&2; exit 1 ;;
esac
if [ -L "$BACKUP_FILE" ] || [ ! -f "$BACKUP_FILE" ] || [ ! -s "$BACKUP_FILE" ]; then
  echo "Backup must be a non-empty regular file." >&2
  exit 1
fi
test "$(sqlite3 "$BACKUP_FILE" 'PRAGMA quick_check;')" = "ok"
test "$(sqlite3 "$BACKUP_FILE" \
  "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('reminders','chat_settings');")" = "2"

DATA_DIR="$(realpath -e -- "$PROJECT_DIR/data")"
test "$DATA_DIR" = "$PROJECT_DIR/data"
DB_FILE="$DATA_DIR/reminders.db"
RESTORE_FILE="$DATA_DIR/reminders.db.restore"
if [ -L "$DB_FILE" ] || [ ! -f "$DB_FILE" ] || [ ! -s "$DB_FILE" ] \
  || [ -e "$RESTORE_FILE" ]; then
  echo "Current database layout is unsafe for restore." >&2
  exit 1
fi

RESTORE_STAMP="$(date +'%Y-%m-%d_%H-%M-%S')"
docker compose stop --timeout 120 bot
test "$(docker inspect --format '{{.State.Status}}' "$CONTAINER_NAME")" = "exited"
install -m 0600 "$BACKUP_FILE" "$RESTORE_FILE"
test "$(sqlite3 "$RESTORE_FILE" 'PRAGMA quick_check;')" = "ok"
test "$(sqlite3 "$RESTORE_FILE" \
  "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('reminders','chat_settings');")" = "2"

for sidecar in "$DB_FILE-wal" "$DB_FILE-shm" "$DB_FILE-journal"; do
  if [ -e "$sidecar" ]; then
    mv -- "$sidecar" "$sidecar.before-restore_$RESTORE_STAMP"
  fi
done
mv -- "$DB_FILE" "$DB_FILE.before-restore_$RESTORE_STAMP"
mv -- "$RESTORE_FILE" "$DB_FILE"
REMINDER_BOT_IMAGE=telegram-reminder-bot:latest docker compose up -d --no-build --pull never --wait --wait-timeout 600
curl -fsS http://127.0.0.1:8000/ready
SCRIPT
```

После восстановления проверить логи, `/health`, `/ready`, `/tma/` и один
существующий пользовательский сценарий. Архив исходной базы не удалять до
подтверждения результата.

## Rollback образа

Перед переключением скрипт присваивает тег `telegram-reminder-bot:rollback`
образу текущего контейнера, если образ доступен локально, его ID отличается
от нового и локальная проверка `/ready` прошла. В остальных случаях скрипт
оставляет существующий тег. Если тега нет, скрипт присваивает его доступному
образу текущего контейнера даже при совпадении ID или без подтверждения
готовности. Если и этот образ недоступен, деплой продолжается без тега для отката.

Локальный тег `telegram-reminder-bot:latest` обновляется только после успешных
проверок. Для штатного деплоя используется digest из GHCR.

После изучения логов и согласования отката убедитесь, что тег `:rollback`
указывает на нужный рабочий образ и что текущий Compose совместим с ним.
Тогда можно выполнить откат без обращения к GHCR. Рабочая ветка и постоянная
база останутся на месте.

```bash
(
  set -euo pipefail
  cd /opt/telegram-reminder-bot
  export REMINDER_BOT_IMAGE=telegram-reminder-bot:rollback
  previous="$(docker image inspect --format '{{.Id}}' "$REMINDER_BOT_IMAGE")"
  docker compose up -d --force-recreate --no-build --pull never --wait --wait-timeout 600
  test "$(docker inspect --format '{{.Image}}' telegram-reminder-bot)" = "$previous"
  curl -fsS http://127.0.0.1:8000/ready
  curl -fsS https://nezabudka.zhpchshts.ru/ready
  docker image tag "$previous" telegram-reminder-bot:latest
)
```

Этот rollback допустим только для обратно совместимых аддитивных миграций. Базу
из backup автоматически не восстанавливать: сначала определить причину сбоя и
согласовать восстановление отдельно.

## `.env`

Файл находится здесь:

```text
/opt/telegram-reminder-bot/.env
```

Важные переменные:

```text
BOT_TOKEN
APP_TIMEZONE
DB_PATH
HEALTHCHECK_CHAT_ID
API_ALLOWED_ORIGINS
TMA_BOT_USERNAME
TMA_DIRECT_URL
```

На сервере для Docker Compose `DB_PATH`, `API_HOST` и `API_PORT` переопределяются в `docker-compose.yml`.

Не выводить содержимое `.env` в консоль и не отправлять его в чаты.

## Стартовое healthcheck-сообщение в Telegram

Если `HEALTHCHECK_CHAT_ID` задан, бот отправляет одно healthcheck-сообщение при
каждом запуске процесса. Периодические healthcheck-сообщения не отправляются.

Если `HEALTHCHECK_CHAT_ID` не задан, стартовое сообщение отключено.

## Troubleshooting

Проверить доступ до Telegram API:

```bash
python3 - << 'PY'
import socket

socket.create_connection(("api.telegram.org", 443), timeout=10)
print("ok")
PY
```

Если команда не возвращает `ok`, бот не сможет работать через long polling.

Проверить свободное место:

```bash
df -h
du -sh /opt/telegram-reminder-bot
du -sh /opt/telegram-reminder-bot-backups
```

Проверить Docker-образы и контейнеры:

```bash
docker images
docker ps -a
```

Проверить firewall:

```bash
ufw status verbose
```

Порт `8000` не должен быть открыт наружу. Он должен быть доступен только локально на VPS:

```text
127.0.0.1:8000
```

## Важное правило

Не запускать одновременно два экземпляра бота с одним `BOT_TOKEN`.

Production runtime — Docker Compose.
