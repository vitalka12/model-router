# Локальный канал управления каталогом

Дата: 01.12.2026. Канал даёт CLINER24 настраивать каталог MODEL-ROUTER из
своей панели: провайдеры, модели, тарифы и явную отметку проверки. Это не
финансовый и не ключевой интерфейс.

## Границы

Канал **не умеет** подтверждать расходы, менять бюджет, включать платные
запросы, импортировать ключи или останавливать роутер. Эти действия остаются
в панели MODEL-ROUTER у владельца.

Он доступен только по loopback (`127.0.0.1`) и требует отдельный bearer-токен
(не сервисный секрет проекта). Токен живёт в защищённом окружении CLINER24 и
в файле `0600` на стороне роутера; браузер его не получает.

## Запуск

Канал поднимается в процессе шлюза (`scripts/run_integration_gateway.py`):

```bash
scripts/run_integration_gateway.py \
  --db data/router.sqlite3 --integration-dir data/integration \
  --host 127.0.0.1 --port 8766 \
  --admin-port 8767 --admin-token-file data/admin.token
```

Токен создаётся владельцем один раз:

```bash
openssl rand -hex 32 > /opt/model-router/data/admin.token
chmod 600 /opt/model-router/data/admin.token
chown model-router:model-router /opt/model-router/data/admin.token
```

Файл с правами шире `0600` отклоняется при старте. Если параметры не заданы,
канал не поднимается.

## Действия

Все запросы — `POST` на `127.0.0.1:8767`, `Content-Type: application/json`,
заголовок `Authorization: Bearer <token>`. Тело — до 64 КиБ. Успех:
`{"ok": true, "result": {...}}`; ошибка: `{"ok": false, "error": "..."}`.

| Путь | Что делает |
|---|---|
| `/admin/catalog/list` | провайдеры, модели и текущий тариф каждой модели |
| `/admin/provider/upsert` | создать или обновить провайдера (`provider_id`, `name`, `protocol`, `base_url`, `priority`, `active`) |
| `/admin/model/upsert` | создать или обновить модель (`model_id`, `provider_id`, `name`, `api_model_id`, `complexity_level`, `context_window_tokens`, `max_output_tokens`, `capabilities`, `priority`, `active`) |
| `/admin/tariff/set` | тариф в копейках за 1000 токенов: `rates` = 5 целых, `multiplier` |
| `/admin/state/set` | включить/выключить провайдера или модель (`kind`, `id`, `active`) |
| `/admin/verify/set` | явная отметка проверки (`kind`, `id`, `verified`) |

Валидация провайдера та же, что у каталога: HTTPS, публичное DNS-имя или
публичный IP, без логина, параметров и фрагментов. Ошибка вроде
`invalid_endpoint:HTTPS required` возвращается как `400`.

## Панель CLINER24

Переменные окружения CLINER24 (через `deploy/secret.sh set`):

- `MODEL_ROUTER_ADMIN_URL=http://127.0.0.1:8767`
- `MODEL_ROUTER_ADMIN_TOKEN=<токен>`

Раздел `/model-router/manage` доступен только подтверждённому владельцу
(профиль панели) и работает с каналом с сервера. В HTML попадают только
данные каталога: без base URL, ключей и токена. Запись выполняется формами
провайдера, модели и тарифа; переключатели включают/выключают записи и
отмечают проверку.

## Проверки

- `tests/test_catalog_admin.py` — токен, loopback-политика, каталог, тариф,
  состояния, проверка, отказ финансовых действий, лимит тела.
- CLINER24 `tests/test_model_router_manage.py` — валидация URL/токена, bearer,
  ошибки роутера, доступ только владельцу, формы и отсутствие токена в HTML.

## Риск компрометации

Если злоумышленник получит доступ к процессу CLINER24 и его окружению, он
сможет менять каталог роутера. Он не получит ключи провайдеров, не подтвердит
расходы и не изменит бюджет. Платные запросы по-прежнему требуют включения
политики и одноразового подтверждения в панели роутера.
