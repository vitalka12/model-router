# Фоновый исполнитель и практический запуск панели

## 1. Что делает исполнитель

- Раз в интервал читает очередь проекта и забирает задачи атомарно.
- Превращает входящие сообщения сотрудникам в задачи.
- Запускает `AgentExecutor`: контекст памяти и чатов → модель → инструменты →
  результат → ответ в чат → запись памяти.
- Два режима, выбираемые в панели: `synthetic` (по умолчанию) и `real`.
  Synthetic не использует сеть и ключи. Real вызывает только
  OpenAI-совместимые DeepSeek/Timeweb через production-адаптер, но лишь при
  проверенной/активной модели и провайдере, DPAPI-ключе, известном тарифе и
  capability `tools` для инструментов. Переключение режима не включает платные
  запросы.
- Финансовый резерв, approval владельца, paid policy и аварийная остановка
  проверяются в обоих режимах. Real-шаг считается по фактическому usage;
  превышение оценки — финансовый инцидент.
- Один каталог `agents-runner` защищён OS-lock: второй процесс не запускается.
- На Windows исполнитель запускается через `pythonw.exe` с `DETACHED_PROCESS | CREATE_NO_WINDOW`, поэтому отдельное консольное окно не появляется.
- Панель показывает режим, PID, heartbeat, lock-файл, пути SQLite/runtime/runner, последнюю ошибку и журнал. Повторный запуск даёт страницу с объяснением, а не 503.
- Каждая задача забирается один раз; повторная отправка после маркера dispatch
  запрещена. Прерванная операция переводится в `uncertain`.

## 2. Состояния

`stopped`, `starting`, `running`, `blocked`, `stopping`, `error`.

`blocked` означает, что исполнитель жив, но не имеет права работать:
`paid_requests_disabled`, `emergency_stop` или `model_catalog_incomplete`.
Очередь при этом не теряется.

Панель показывает PID, uptime, heartbeat, активные задачи, очередь, последнюю
ошибку, автовосстановление и хвост журнала.

## 3. Запуск панели на Windows

Синтетический контур (рекомендуется для проверки; для реального режима выберите его в панели):

```powershell
cd C:\Users\jigan\MODEL-ROUTER
$env:MODEL_ROUTER_DB_PATH = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\router.sqlite3"
$env:MODEL_ROUTER_RUNTIME_DIR = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\agents-runtime"
$env:MODEL_ROUTER_RUNNER_DIR = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\agents-runner"
.\.venv\Scripts\python.exe scripts\run_local_panel.py --db $env:MODEL_ROUTER_DB_PATH --password-path C:\Users\jigan\MODEL-ROUTER\data\panel_owner.hash
```

Панель: <http://127.0.0.1:8765>. Используется существующий хеш пароля владельца;
сам пароль в документ и Git не попадает. Если нужен отдельный хеш для приёмки,
создайте его командой из `docs/LOCAL_ACCEPTANCE_GUIDE.md`.

Для рабочей БД заменяйте путь только после резервной копии и разрешения
владельца. Панель не публикуется в сеть.

## 4. Запуск исполнителя

Штатный путь — панель:

1. `/activity/executor`.
2. Указать проект (например `cliner24`), включить автовосстановление.
3. «Запустить».
4. Для остановки — «Остановить»; текущая задача завершается безопасно.
5. «Перезапустить» останавливает процесс и поднимает новый PID.

Прямая команда (диагностика; без панели):

```powershell
cd C:\Users\jigan\MODEL-ROUTER
.\.venv\Scripts\python.exe -m src.agent_runner ^
  --db-path C:\Users\jigan\MODEL-ROUTER\data\acceptance\router.sqlite3 ^
  --runtime-dir C:\Users\jigan\MODEL-ROUTER\data\acceptance\agents-runtime ^
  --runner-dir C:\Users\jigan\MODEL-ROUTER\data\acceptance\agents-runner ^
  --project cliner24 --mode synthetic --interval 2
```

Не запускайте вторую копию: lock-файл `agents-runner\executor.lock` не даст
второму процессу работать. Повторный запуск из панели при живом heartbeat
отклоняется.

## 5. Финансовый цикл задачи

1. Исполнитель проверяет paid policy, аварийную остановку и каталог моделей.
2. Задача забирается из очереди.
3. Создаётся approval на верхнюю границу (10 копеек для синтетики).
4. Пока владелец не одобрил, задача возвращается в очередь.
5. После одобрения резервируется сумма, выполняется синтетический шаг, факт
   сверяется с оценкой, выполняется settle.
6. Фактическая стоимость 0, резерв освобождается; токены сохраняются.

Реальный платный провайдер в этом режиме не вызывается.

## 6. Файлы состояния

- `agents-runner\model-router-runner.sqlite3` — control/heartbeat/счётчики.
- `agents-runner\executor.lock` — один процесс.
- `agents-runner\executor.log` — журнал без секретов.
- `agents-runner\finance\agent-finance-outbox.sqlite3` — финансовый outbox.
- `agents-runtime\model-router-agents-runtime.sqlite3` — сотрудники, задачи,
  память, чаты.

## 7. Проверка

```powershell
python -m unittest tests.test_runner tests.test_panel_runner tests.test_executor_finance
python -m unittest discover -s tests
```

`tests.test_panel_runner` проходит пользовательский путь: проект → Анна →
сотрудники → сообщение → approval → результат → делегирование → отзыв прав →
остановка исполнителя.

## 8. Ограничения

- Модель и инструменты синтетические; реальные API не вызываются.
- Остановка происходит между задачами, а не посреди финансовой проводки.
- Если процесс убит после dispatch, следующая попытка не отправляет запрос
  повторно, а завершает задачу как `financial_uncertain_previous_attempt`.
- Автовосстановление возвращает в очередь только зависшие running-задачи старше
  30 секунд; финансовая сверка всё равно выполняется.
