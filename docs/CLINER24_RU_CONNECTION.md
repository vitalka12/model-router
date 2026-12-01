# Подключение CLINER24.RU к MODEL-ROUTER

Документ описывает только локальную, синтетическую приёмку. Реальные платные API,
рабочая БД, production-ключи и `CLINER24-prod-copy` не используются.

## 1. Что где остаётся

- CLINER24.RU хранит заказы, клиентов, прайсы и переписку.
- MODEL-ROUTER хранит задачи, решения, бюджеты, резервы и память ИИ-сотрудников.
- Браузер не получает сервисный секрет и не вызывает шлюз напрямую.
- CLINER24.RU не открывает SQLite, DPAPI-vault и ключи MODEL-ROUTER.

## 2. Регистрация проекта

1. Откройте панель владельца: `http://127.0.0.1:8765/activity/projects`.
2. Создайте проект, например `cliner24`:
   - scopes: `status.read`, `catalog.read`, `route.estimate`, `task.create`,
     `task.read`, `memory.read`, `analytics.read`, `tool.call`;
   - models, tools, agents — только необходимые;
   - budget_kopecks — верхняя граница;
   - memory_scope — отдельное пространство, например `cliner24:shared`.
3. Секрет показывается один раз. Сохраните его на серверной стороне CLINER24.RU.
   Панель хранит только DPAPI-ссылку и больше секрет не показывает.
4. Отключение или ротация выполняются там же; после отключения новые запросы
   отклоняются.

Второй проект создаётся так же и получает собственный секрет, бюджет, scopes и
memory_scope. Данные проектов изолированы.

Без отдельной панели и туннеля проект создаётся на хосте роутера доверенным
кодом (сеть не используется):

```bash
python scripts/project_create.py --integration-dir data/integration \
  --project-id cliner24 --name "CLINER24.RU" \
  --scopes status.read,catalog.read,route.estimate,task.create,task.read,task.claim,task.result,task.delegate,employee.manage,analytics.read,tool.claim,tool.result
```

Секрет печатается один раз; `--status` показывает проекты без секретов,
`--rotate` заменяет секрет. Секрет вводится в CLINER24 скрыто:
`sudo bash /opt/cleaning-agent/deploy/secret.sh set MODEL_ROUTER_SECRET`.

## 3. Подпись запроса

Строка подписи (переводы строк обязательны):

```
project_id
method
path
timestamp
nonce
body_sha256
```

`signature = hex(HMAC-SHA256(secret, message))`.

- `timestamp` — Unix-секунды, окно ±60 с.
- `nonce` — 32 hex-символа, одноразовый.
- `body_sha256` — SHA-256 канонического JSON тела: ключи отсортированы,
  разделители `,` и `:` без пробелов, UTF-8.
- `deadline` (необязательно) — Unix-секунды, не больше тайм-аута транспорта.

Конверт:

```json
{
  "version": 1,
  "project_id": "cliner24",
  "method": "POST",
  "path": "/v1/tasks",
  "timestamp": 1764547200,
  "nonce": "0123456789abcdef0123456789abcdef",
  "body": {"task": "synthetic"},
  "body_sha256": "...",
  "signature": "..."
}
```

## 4. Транспорты

### Loopback HTTP

```text
POST http://127.0.0.1:8766/v1/tasks
Content-Type: application/json
```

Тело — конверт. Дополнительно можно передать `x-project-id`, `x-timestamp`,
`x-nonce`, `x-signature`, `x-body-sha256`; сервер сверит их с конвертом.
Сервер слушает только loopback и не публикуется в интернет.

### Windows named pipe

`src.integration_transport.serve_named_pipe` принимает тот же конверт в
message-mode pipe с ACL только для SID владельца. Готовые клиенты:
`clients/integration_client.py` и `clients/integration_client.js`.

### Unix socket

`src.integration_transport.serve_unix_socket` — построчный JSON для Linux/macOS.
Права сокета должны исключать посторонних пользователей.

## 5. Маршруты v1

| Метод | Путь | Scope |
|---|---|---|
| POST | `/v1/status` | `status.read` |
| POST | `/v1/catalog` | `catalog.read` |
| POST | `/v1/route/estimate` | `route.estimate` |
| POST | `/v1/tasks` | `task.create` |
| POST | `/v1/tasks/status` | `task.read` |
| POST | `/v1/memory/read` | `memory.read` |
| POST | `/v1/analytics` | `analytics.read` |
| POST | `/v1/tools/call` | `tool.call` |

Ответ: `{"ok": true, "request_id": "...", "version": 1, "result": ...}`.
Ошибки: `403` для отказа в подписи/scope/лимите, `400` для некорректного
конверта. Секреты и ключи в ответы не попадают.

## 6. ИИ-сотрудники CLINER24.RU

1. Панель → `ИИ-сотрудники`, проект `cliner24`.
2. Создайте Анну (роль `director`) и сотрудников с `parent_id=anna`.
3. Модели и инструменты выдаются только из разрешённых; бюджет — не больше
   остатка родителя.
4. Полномочия (`scopes`) можно сузить в разделе «Настройки прав». Ребёнок не
   может получить право, которого нет у родителя.
5. Сообщение владельца можно превратить в задачу кнопкой «Создать задачу».
6. Завершённая задача сохраняет результат, токены (если известны), расход и
   ответ в чат. Неизвестные токены отображаются как «н/д», а не 0.

Память: `agent:<id>` — личная, `project` — общая. Сотрудник читает только свою
личную память и общую память проекта; чужая личная память и чужие проекты
недоступны.

## 7. Timeweb и модели

- Ключ: `/providers/key?provider_id=timeweb`, скрытое поле, DPAPI, без сети.
- Каталог: раздел `Timeweb AI Gateway` → «Получить каталог моделей» (синтетика).
  Новые модели создаются неактивными и непроверенными.
- Тариф: копейки за 1M токенов в форме; внутри — копейки за 1000 токенов.
- Автовыбор: только проверенные активные модели с известным тарифом и в пределах
  лимитов. Подбор не исполняет запрос.
- Назначение сотруднику: поле «Модели» в настройках сотрудника.

## 8. MCP

- STDIO: панель `Локальная сеть` → установка MCP для Claude Code, Cline, Codex.
- Streamable HTTP: `router_mcp/http_transport.py`, только loopback.
  Пример: `configure(mcp, host="127.0.0.1", port=8766)` и
  `mcp.run(transport="streamable-http")`.
- Реальные локальные тесты: `tests.test_mcp_streamable_http`,
  `tests.test_integration_transport`.

## 9. Единая панель CLINER24

- В панели CLINER24 раздел `/model-router` показывает режим, бюджет проекта,
  модели, сотрудников и задачи роутера. Данные собирает сервер подписанным
  loopback-вызовом; секрет, vault и SQLite роутера в браузер не попадают.
- Worker MODEL-ROUTER запускается в основном процессе CLINER24 при
  `MODEL_ROUTER_WORKER_ENABLED=true`; отдельный процесс и туннель не нужны.
- Управление роутером идёт из `/model-router/manage`: каталог, ключи (скрытый
  ввод), дневной лимит, платная политика, согласования, аварийная остановка.
  Сервер вызывает loopback owner-канал `127.0.0.1:8767` по токену из
  `MODEL_ROUTER_ADMIN_TOKEN`; токен в браузер не попадает и по правам
  эквивалентен владельцу — см. `docs/CATALOG_ADMIN.md`.
- Подтверждение расходов, смена лимитов и прав остаются в панели роутера у
  владельца: внешний проект не выпускает owner assertion. Просмотр не требует
  доступа к панели роутера.

## 10. Проверка перед подключением

```powershell
python -m unittest tests.test_acceptance_flow tests.test_integration_gateway tests.test_integration_transport
python -m unittest discover -s tests
```

Ожидается полный успех локальной регрессии. Платные запросы остаются выключены,
пока владелец явно не включит их в панели и не одобрит конкретный запрос.
