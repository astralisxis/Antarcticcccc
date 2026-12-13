# Размещение на VPS

Подготовлены Dockerfile и Compose: приложение запускается одним `python run.py`, рядом работают PostgreSQL, Redis и необязательный Cloudflare Tunnel. Клиентский домен обслуживает простые страницы входа и кабинета. Визуальный магазин и веб-панель появятся следующим этапом; административный домен пока ведёт на закрытое API.

## Первый запуск

Нужен Linux VPS с Docker Engine и Compose plugin. Перенесите проект в отдельную папку, например `/opt/antarctic`. Команды выполняются из неё; существующий `.env` не перезаписывается.

```bash
cp -n .env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_hex(32))'
```

Сохраните сгенерированное значение как `POSTGRES_PASSWORD`. Hex-пароль подходит для URL базы без дополнительного кодирования. Заполните:

- `PUBLIC_SITE_URL=https://antarctic.cfd` и `ADMIN_SITE_URL=https://<отдельный-домен>`;
- `CLOUDFLARE_ACCESS_TEAM_DOMAIN`, `CLOUDFLARE_ACCESS_ADMIN_AUDIENCE`, `ADMIN_EMAILS`;
- при необходимости `CUSTOMER_BOT_TOKEN`, `ADMIN_BOT_TOKEN`, `ADMIN_TELEGRAM_IDS`;
- `LZT_API_TOKEN`, порог остатка и интервал проверки.

Для клиентского Telegram-входа задайте `CUSTOMER_BOT_TOKEN` и `CUSTOMER_BOT_USERNAME`. Для Google создайте OAuth client типа Web application, задайте `GOOGLE_CLIENT_ID` и `GOOGLE_CLIENT_SECRET`, зарегистрируйте точный Redirect URI `https://antarctic.cfd/api/v1/auth/google/callback`. Подробности — в [описании входа](../docs/authentication.md). Настоящий внешний вход проверяется после настройки этих реквизитов.

Сначала настройте приложение Cloudflare Access для административного домена, чтобы получить Audience (AUD). Не используйте поддомен магазина для панели.

```bash
docker compose build app
docker compose up -d postgres redis
docker compose run --rm app python run.py --check
docker compose run --rm app python run.py --migrate
docker compose run --rm app python run.py --check-services
docker compose up -d app
docker compose ps
curl --fail -H 'Host: antarctic.cfd' http://127.0.0.1:8000/health/ready
```

`--migrate` изменяет схему БД и выполняется явно. Обычный запуск проверяет зависимости и не применяет миграции. Первоначальная пауза продаж включена и хранится в БД. Пустой токен отключает соответствующего бота. Без настроенного административного входа admin API не открывает доступ.

Compose заменяет `DATABASE_URL` и `REDIS_URL` на адреса контейнеров и задаёт production-режим. PostgreSQL и Redis не публикуют порты VPS. API доступны на хосте только через `127.0.0.1:8000/8001`; Tunnel обращается к ним внутри Docker-сети.

## Cloudflare Tunnel и отдельная панель

Создайте именованный remotely managed Tunnel. Настройте два Published application routes / Public Hostnames:

| Hostname | Service в Docker-сети | Защита |
| --- | --- | --- |
| `antarctic.cfd` | `http://app:8000` | Клиентское API; будущие callbacks проверяют собственные подписи |
| Отдельный административный домен | `http://app:8001` | Cloudflare Access с разрешёнными администраторами и MFA |

[cloudflare-routes.example.yaml](cloudflare-routes.example.yaml) — справочник маршрутов, он не загружается автоматически: remotely managed ingress сохраняется в Dashboard. Для административного приложения настройте Access policy с точными email и требованием MFA у identity provider. `ADMIN_EMAILS` на сервере должен содержать тех же разрешённых пользователей.

Скопируйте токен коннектора в `CLOUDFLARE_TUNNEL_TOKEN` внутри `.env`, затем:

```bash
docker compose --profile tunnel up -d cloudflared
docker compose logs --tail 50 cloudflared
```

Не создавайте обходной публичный маршрут admin API. Клиентский домен не закрывайте интерактивным Access: платёжные callbacks не смогут его пройти. Сам admin API проверяет подпись JWT, issuer, audience и allowlist; подставленный заголовок с email не является авторизацией.

Внутри контейнера Tunnel `localhost` означает сам коннектор, поэтому origin — `app`. Если `cloudflared` установлен на VPS без Docker, origin меняется на `http://127.0.0.1:8000` и `http://127.0.0.1:8001`.

Официальные инструкции: [Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/), [Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/), [Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).

## Python на VPS без контейнера приложения

Нужны Python 3.12+ и PostgreSQL / Redis по адресам `.env`. Compose не публикует их порты: используйте локальные сервисы или отдельную конфигурацию с привязкой портов только к localhost. В `.env` задайте `APP_ENV=production`.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python run.py --check
.venv/bin/python run.py --migrate
.venv/bin/python run.py --check-services
.venv/bin/python run.py
```

Один файл управляет API, ботами и worker; дополнительные команды для их запуска не нужны. SIGTERM / Ctrl+C завершают компоненты и закрывают соединения. Для круглосуточной работы есть [пример systemd](antarctic.service.example). Он предполагает пользователя `antarctic`, проект `/opt/antarctic`, доступный ему `.env` и уже применённые миграции. Unit устанавливается на VPS после настройки окружения.

## Обновление и диагностика

### Ohoster: `Failed to find attribute 'app' in 'run'`

Шаблон хостинга может запускать `gunicorn run:app`, даже если главным файлом выбран `run.py`. В проект добавлен корневой `gunicorn.conf.py`: его `on_starting` до создания HTTP-сокета и workers заменяет процесс Gunicorn на `python run.py`. Все API, polling-боты и worker запускаются обычным runner; `run:app` больше не импортируется. Выделенный хостингом адрес и порт передаются в `API_HOST` и `API_PORT`, переопределяя локальные значения `.env`.

Загрузите обновлённые `run.py` и `gunicorn.conf.py` в корень проекта, рядом с `requirements.txt`, и перезапустите сервис. Главным файлом остаётся `run.py`. Ожидаемая строка лога: `Antarctic: switching hosting Gunicorn to python run.py`, затем лог runner. Если файл конфигурации не загружен, эта строка отсутствует. Собственный `--config` хостинга может заменить корневой config; в таком случае используйте команду `python run.py` или Dockerfile проекта. Для платформ с Procfile добавлена явная команда `web: python run.py`.

Совместимость рассчитана на обычный TCP-запуск Gunicorn без `--preload`, `--check-config`, `--print-config`, daemon, pidfile и socket activation. После передачи управления действуют настройки runner; параметры workers, TLS и смены пользователя Gunicorn не применяются. TLS и пользователь процесса задаются инфраструктурой хостинга. Несколько TCP-bind и Unix-сокеты этим адаптером не поддерживаются. Проверка такого запуска включена в Linux CI; настоящий Ohoster из локальной среды не управляется.

Для прямого native-запуска сначала установите зависимости `python -m pip install -r requirements.txt`, проверьте конфигурацию и явно примените миграции. На платформе с внешним HTTP-прокси задайте `API_HOST=0.0.0.0` и `API_PORT` равным выданному порту. Административный порт должен отличаться от публичного и оставаться доступным только через защищённый маршрут отдельного домена. Приложению нужны доступные PostgreSQL и Redis с применёнными миграциями. Ошибка `No module named 'start'` означает, что главный модуль всё ещё задан как `start`, а не `run`.

До обновления схемы создайте backup. Остановите приложение и коннектор, сохранив PostgreSQL и Redis:

```bash
docker compose stop cloudflared app
docker compose build app
docker compose run --rm app python run.py --migrate
docker compose run --rm app python run.py --check-services
docker compose up -d app
docker compose --profile tunnel up -d cloudflared
```

Если Tunnel не используется, пропустите его команды. Не запускайте миграции параллельно. Для polling-ботов запускается один экземпляр приложения; горизонтальное масштабирование ботов пока не поддерживается.

```bash
docker compose logs --tail 100 app
docker compose exec app python run.py --check-services
curl --fail -H 'Host: antarctic.cfd' http://127.0.0.1:8000/health/live
curl --fail -H 'Host: antarctic.cfd' http://127.0.0.1:8000/health/ready
```

Liveness показывает ответ API; readiness проверяет БД, Redis и схему. Он не доказывает готовность внешнего Google/Telegram-входа, будущих платежей и выдачи. Restart policy перезапускает завершившийся процесс, но статус `unhealthy` сам по себе контейнер не перезапускает. Логи ограничены по размеру в Compose.

## Backup и проверка восстановления

PostgreSQL хранит финансовую историю и настройки. Redis не является источником истины для денег. Пример использует `age`: публичный ключ можно хранить на VPS, приватный — отдельно. Нужны установленный `age` и Bash с `pipefail`.

```bash
set -euo pipefail
umask 077
mkdir -p backups
backup_file="backups/antarctic-$(date -u +%Y%m%dT%H%M%SZ).dump.age"
docker compose exec -T postgres sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' \
  | age --recipient '<AGE_PUBLIC_RECIPIENT>' --output "$backup_file"
```

При ненулевом коде команды backup считается неполным. Переносите копии в отдельное защищённое хранилище. Расписание и место хранения настраиваются на VPS; автоматически команды не выполняются.

Восстановление проверяйте в **новую пустую БД** отдельного Compose project. Live-БД не очищайте:

```bash
docker compose -p antarctic-restore up -d postgres redis
age --decrypt --identity /secure/offline-backup-key.txt "$backup_file" \
  | docker compose -p antarctic-restore exec -T postgres sh -c 'exec pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-acl --exit-on-error'
docker compose -p antarctic-restore run --rm app python run.py --check-services
```

После проверки остановите test project, не удаляя volumes рабочего проекта. Временные сессии аккаунтов не должны попадать в бессрочные backup; отдельное хранение и TTL реализуются на этапе выдачи.

Docker-сборка и настоящее восстановление требуют Docker/VPS. Проверка Python-кода не заменяет эти операции.
