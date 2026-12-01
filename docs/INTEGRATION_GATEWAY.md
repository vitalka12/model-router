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
| POST | `/v1/analytics` | `analytics.read` |

`/v1/memory/read` и `/v1/tools/call` остаются объявленными для следующих этапов.

## Задачи

Задача — control-plane запись, а не исполнение модели. Жизненный цикл:
`queued → claimed → done/failed`, либо `cancelled`. Доверенный worker проекта
забирает задачу через `/v1/tasks/claim`, выполняет свои инструменты и возвращает
`/v1/tasks/result`. При claim резервируется `max_cost_kopecks`; при результате
резерв корректируется до фактической стоимости. Превышение максимума
отклоняется. Повтор с тем же idempotency key возвращает прежний ответ; другое
тело с тем же ключом — `idempotency conflict`.

Делегирование создаёт дочернюю задачу с `parent_task_id`; родитель обязан
принадлежать тому же проекту. Отмена освобождает резерв.

## Сотрудники

`/v1/employees` создаёт или обновляет project-scoped сотрудника: роль, модели,
инструменты, scopes, бюджет, TTL, руководитель. Ребёнок не может превысить
модели/инструменты/scopes/бюджет родителя. `revoke` переводит в `disabled`;
задачи такому сотруднику не выдаются.

## Бюджет

Бюджет проекта хранится в integration-БД. Он независим от дневного лимита
панели и не заменяет финансовое одобрение. Платные вызовы моделей остаются
запрещены до отдельного решения владельца.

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
