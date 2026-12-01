# Локальный owner admin-канал

Дата: 01.12.2026. Канал позволяет панели CLINER24 управлять MODEL-ROUTER
целиком: каталог, ключи провайдеров, бюджет и лимиты, платная политика,
согласования расходов, аварийная остановка и остальные owner-команды.

## Модель прав

Канал доступен только по loopback (`127.0.0.1`) и требует отдельный
bearer-токен. Токен по правам **эквивалентен владельцу роутера** и не должен
попадать в браузер, журналы, MCP, модели или проектную БД. Он хранится:

- на стороне роутера — в файле `0600`, читаемом только процессом шлюза;
- на стороне CLINER24 — в защищённом окружении (`deploy/secret.sh`).

CLINER24 вызывает канал со своего сервера. Раздел панели `/model-router`
доступен владельцу; изменяющие формы требуют подтверждения браузера владельца
в `/profile`. Браузер видит только отрисованные данные и никогда — токен,
ключи или base URL провайдеров.

Компрометация процесса CLINER24 и его окружения означает компрометацию
owner-прав роутера. Поэтому: только HTTPS, сильный пароль панели, CSP,
подтверждение владельца, изоляция процессов. Ключи и БД остаются в
защищённом хранилище роутера; канал их не раскрывает.

## Запуск

Канал поднимается в процессе шлюза:

```bash
scripts/run_integration_gateway.py \
  --db data/router.sqlite3 --integration-dir data/integration \
  --host 127.0.0.1 --port 8766 \
  --admin-port 8767 --admin-token-file data/admin.token
```

```bash
openssl rand -hex 32 > /opt/model-router/data/admin.token
chmod 600 /opt/model-router/data/admin.token
chown model-router:model-router /opt/model-router/data/admin.token
```

Файл с правами шире `0600` отклоняется. Без параметров канал не поднимается.

## Протокол

`POST` на `127.0.0.1:8767`, `Content-Type: application/json`,
`Authorization: Bearer <token>`, тело до 64 КиБ. Успех:
`{"ok": true, "result": ...}`; ошибка: `{"ok": false, "error": "..."}`.

### Каталог (узкие действия)

| Путь | Что делает |
|---|---|
| `/admin/catalog/list` | провайдеры, модели и текущий тариф |
| `/admin/provider/upsert` | создать/обновить провайдера |
| `/admin/model/upsert` | создать/обновить модель |
| `/admin/tariff/set` | тариф: 5 целых ставок в копейках за 1000 токенов |
| `/admin/state/set` | включить/выключить провайдера или модель |
| `/admin/verify/set` | явная отметка проверки |

Валидация провайдера: HTTPS, публичное DNS-имя или публичный IP, без логина,
параметров и фрагментов.

### Owner-команды

`/admin/owner/call` с телом
`{"group": "...", "method": "...", "args": [...], "kwargs": {...}}`.

Запрос передаётся штатному `OwnerService.handle_packet`: он проверяет
whitelist команд, аргументы, свежесть (`issued` ±60 с), для записи — одноразовый
nonce; ошибки возвращаются именами классов. Через канал доступны те же группы,
что у владельческой панели: `catalog`, `catalog_management`, `dashboard`,
`finance`, `keys`, `approvals`, `shutdown`, `projects`, `employees`, `queue`,
`runner`, `installer`, `mailbox`, `timeweb`, `transfer`, `guardian`.

Примеры, которые использует панель CLINER24:

- `finance.settings_view`, `finance.set_daily_limit`, `finance.set_paid_requests`;
- `keys.key_storage_status`, `keys.provider_key_status`, `keys.import_key`,
  `keys.delete_key`;
- `approvals.get_approval_status`, `approvals.decide`;
- `shutdown.state`, `shutdown.trigger`, `shutdown.resume`;
- `dashboard.get_section` (`approvals` и др.).

## Панель CLINER24

Переменные окружения (через `deploy/secret.sh set`):

- `MODEL_ROUTER_ADMIN_URL=http://127.0.0.1:8767`
- `MODEL_ROUTER_ADMIN_TOKEN=<токен>`

Раздел `/model-router/manage` (только подтверждённый владелец):

- каталог: провайдеры, модели, тарифы, состояние, проверка;
- ключи: статус хранилища, импорт скрытым вводом, удаление;
- деньги: дневной лимит, платная политика, бюджетные показатели;
- согласования: список заявок, одобрение/отклонение с подтверждением;
- аварийная остановка: состояние и остановка/возобновление с подтверждением.

Ключ вводится скрыто, в HTML обратно не возвращается и не пишется в журналы.

## Проверки

- `tests/test_catalog_admin.py` — токен, loopback, каталог, тариф, состояния,
  проверка, owner-команды, whitelist, отказ неизвестных методов.
- CLINER24 `tests/test_model_router_manage.py` — URL/токен, bearer, ошибки,
  доступ только владельцу, формы каталога, лимита, платной политики,
  согласований, остановки и ключей; отсутствие ключа и токена в HTML.
