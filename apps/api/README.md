# API

Два FastAPI-приложения запускаются общим `python run.py`: `public.create_public_app` на порту 8000 и `admin.create_admin_app` на 8001. Общие правила находятся в `packages/core`; административные маршруты не монтируются в публичном приложении.

| Приложение | Маршруты |
| --- | --- |
| Оба | `GET /health/live`, `GET /health/ready` |
| Публичное | `GET /api/v1/status`: признак паузы продаж |
| Публичное, клиент | `/api/v1/auth/*`, `GET /api/v1/me`; точные методы в [контракте входа](../../docs/authentication.md) |
| Административное | `GET /api/admin/status`, `PUT /api/admin/sales-state` |

Изменение паузы требует `paused`, причины и `expected_revision`. Конфликт версии возвращает 409; успешное изменение сохраняет состояние и аудит одной транзакцией.

Admin API проверяет Cloudflare Access JWT по подписи, issuer, audience и разрешённому email. Без конфигурации доступ закрыт. В production проверяется Host соответствующего домена. При локальном healthcheck нужен правильный Host — это учтено в Compose.

Клиентский вход подключён с отдельными сессиями, проверкой Origin и одноразовыми запросами. Финансовые операции, каталог и платёжные callbacks пока не подключены. Подробнее — [архитектура](../../docs/architecture.md).
