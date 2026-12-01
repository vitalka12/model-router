# Интеграционный шлюз MODEL-ROUTER

Шлюз предназначен для внешних проектов (CLINER24.RU и других). Он не открывает
бизнес-БД вызывающего проекта, не хранит его секреты и не исполняет модели.

## Транспорт

- Loopback HTTP `127.0.0.1:8766` — по умолчанию.
- Unix socket — Linux/macOS, только при явном `--unix-socket`.
- Windows named pipe — существующий ACL-механизм для доверенных сценариев.

Публикация порта наружу запрещена. Внешний проект вызывает шлюз только со своего
сервера, браузер секрет не получает.

## Подпись

Строка подписи — переводы строк:

```
project_id
method
path
timestamp
nonce
body_sha256
```

`signature = hex(HMAC-SHA256(secret, message))`. `body_sha256` считается по
каноническому JSON: ключи отсортированы рекурсивно, разделители `,` и `:` без
пробелов, UTF-8. Окно времени ±60 с, nonce одноразовый.

Клиенты: `clients/integration_client.py` и `clients/integration_client.js`
используют тот же формат, что и сервер.

## Маршруты и scopes

| Метод | Путь | Scope |
|---|---|---|
| POST | `/v1/status` | `status.read` |
| POST | `/v1/catalog` | `catalog.read` |
| POST | `/v1/route/estimate` | `route.estimate` |
| POST | `/v1/tasks` | `task.create` |
| POST | `/v1/tasks/status` | `task.read` |
| POST | `/v1/tasks/list` | `task.read` |
| POST | `/v1/tasks/claim` | `task.claim` |
| POST | `/v1/tasks/result` | `task.result` |
| POST | `/v1/tasks/cancel` | `task.create` |
| POST | `/v1/tasks/delegate` | `task.delegate` |
| POST | `/v1/employees` | `employee.manage` |
| POST | `/v1/employees/list` | `employee.manage` |
| POST | `/v1/employees/revoke` | `employee.manage` |
| POST | `/v1/tools/claim` | `tool.claim` |
| POST | `/v1/tools/result` | `tool.result` |
| POST | `/v1/tools/cancel` | `tool.call` |
| POST | `/v1/admin/action` | `employee.manage` + owner assertion |
| POST | `/v1/analytics` | `analytics.read` |

`/v1/memory/read` и `/v1/tools/call` остаются объявленными для следующих этапов.

## Задачи

Внешняя задача — это job существующего `AgentRuntime`, а не отдельная запись
исполнения. `GatewayService` хранит только связь `task_id ↔ job_id`,
idempotency и routing-метаданные. Жизненный цикл job:
`queued → running → done/failed`, либо `cancelled`; внешний вид статуса —
`queued/claimed/done/failed/cancelled`.

Доверенный worker проекта забирает задачу через `/v1/tasks/claim`, выполняет
свои локальные allowlisted инструменты и возвращает `/v1/tasks/result` вместе
с `lease_token`. Аренда 300 с; после истечения задача возвращается в очередь,
а старый worker получает `stale lease` и не может записать результат.
Повторная доставка возможна (at-least-once), поэтому инструменты worker'а
обязаны быть идемпотентными и, на первом этапе, только read-only.

Внешние задачи с `max_cost_kopecks=0` — локальные (`kind=tool`), их
исполняет worker проекта. Задачи с `max_cost_kopecks>0` — модельные
(`kind=model`), их исполняет только AgentExecutor и только при
`paid_execution=True`; worker не может их забрать или завершить. Платное
исполнение по умолчанию выключено. Фактическую стоимость назначает роутер
(`AgentRuntime`/`FinanceController`), клиент не может её передать: поле
`cost_kopecks` в результате отклоняется. Это исключает подмену финансового
результата и двойное списание.

Повтор с тем же idempotency key возвращает прежний ответ; другое тело с тем же
ключом — `idempotency conflict`. Делегирование создаёт дочернюю задачу с
`parent_task_id`; родитель обязан принадлежать тому же проекту, а Agent Runtime
проверяет иерархию сотрудников. Отмена переводит job в `cancelled`.

Модельное исполнение (Anthropic/OpenAI-совместимый вызов, approval, резерв,
settle) остаётся в `AgentExecutor` + `AgentFinanceBridge` + `FinanceController`.
Шлюз не создаёт параллельный финансовый учёт и не резервирует деньги.

Модельные задачи помечены `source='router'`, локальные — `source='gateway'`;
внутренний `AgentExecutor`
вызывает `claim`/`recover` с `source='internal'` по умолчанию и не может
забрать внешнюю задачу. Если процесс упал между записью link и созданием job,
`/v1/tasks/status` пересоздаёт job с тем же `job_id`; job без link закрывается
как `failed`, чтобы не застревать в очереди. При недоступном или активном
аварийном состоянии шлюз закрывается (fail closed) для создания и claim.

## Сотрудники

`/v1/employees` создаёт или обновляет сотрудника в `AgentRuntime`: роль,
модели, инструменты, scopes, бюджет, TTL, руководитель. Ребёнок не может
превысить модели/инструменты/scopes/бюджет родителя; это проверяет сам runtime.
Scopes сотрудника — только scopes Agent Runtime (`job.submit`, `memory.*`,
`chat.*`). Проектные scopes вроде `task.claim` выдаются проекту при регистрации
и не могут быть выданы сотруднику. `revoke` переводит в `disabled`; задачи
такому сотруднику не выдаются.

## Бюджет

Проектный бюджет в integration-БД — это квота интеграции, а не бухгалтерия.
Он не резервируется под нулевые задачи и не заменяет финансовое одобрение.
Деньги двигает только `FinanceController`; внешний клиент не может ни
указать стоимость, ни обойти approval. Платные вызовы моделей запрещены до
отдельного решения владельца.

## Диагностика

```powershell
python scripts/run_integration_gateway.py --db data\router.sqlite3 `
  --integration-dir data\integration --diagnostics
```

Показывает инициализацию, наличие БД, число провайдеров/моделей/проектов и
маршруты. Секреты и ключи не выводятся.

## Linux

Ключи провайдеров хранятся в AES-256-GCM file-vault: мастер-ключ `vault.key`
создаётся с правами `0600` в каталоге `0700`, ciphertext привязан к провайдеру и
ссылке через authenticated data. Windows продолжает использовать DPAPI.
Шлюз запускается через Unix socket с правами группы сервиса. Изолированная
Linux-проверка должна выполняться в отдельной среде; рабочий сервер не
затрагивается. В текущем окружении WSL-дистрибутив и Docker недоступны,
поэтому file-vault проверен на Windows-совместимом пути (шифрование,
аутентификация, права), а реальный Linux-прогон остаётся отдельным шагом.

## Ограничения текущего этапа

- Шлюз не исполняет модели и не создаёт approval; это следующий слой.
- Vision/JSON адаптер расширен для прямых запросов, но AgentExecutor пока
  передаёт только текст и tool-loop.
- `memory/read` и `tools/call` требуют отдельного безопасного дизайна.
