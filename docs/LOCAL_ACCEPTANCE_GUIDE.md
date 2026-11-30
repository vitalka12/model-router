# Локальная приёмка MODEL ROUTER через VS Code и Cline

Документ описывает практическую приёмку существующего MCP-сервера на локальном компьютере.
Новые функции не разрабатываются. Исходный код, рабочая БД, системные настройки и реальные
ключи не изменяются.

## 0. Контрольная точка

- 888 тестов, 887 успешных, 0 ошибок, 1 прежний пропуск (Windows error 1314, символьная ссылка).
- SQLite v9, 24 MCP-инструмента.
- Последний контрольный архив: `backup_key_import_888_tests.zip`.
- Локальная интеграция COMPLETED; внешняя приёмка PENDING.
- Платное исполнение запрещено.

## 1. Границы приёмки

Проверяется только локальный синтетический контур:

- STDIO MCP-сервер в Cline;
- каталог, финансы, маршрутизация, попытки, ошибки, память;
- локальная панель владельца на `127.0.0.1:8765`;
- отсутствие платного исполнения и реальных сетевых запросов.

Не проверяются и не включаются:

- реальные API-ключи и запросы к провайдерам;
- реальный биллинг;
- ClinePass-токены;
- независимые Windows SID и ACL;
- рабочая миграция SQLite;
- CLINER24.RU.

## 2. Подготовка окружения

Все команды выполняются в PowerShell из каталога проекта:

```powershell
Set-Location C:\Users\jigan\MODEL-ROUTER
```

Проверьте интерпретатор и зависимости:

```powershell
.venv\Scripts\python.exe --version
.venv\Scripts\python.exe -m pip check
```

Ожидается Python 3.12 и `No broken requirements found`.

Проверьте состав релиза без запуска сервера:

```powershell
.venv\Scripts\python.exe scripts\release_check.py
```

Ожидается `"local_status": "READY"` и `"acceptance_status": "PENDING"`.

## 3. Изолированная БД и каталоги приёмки

Не используйте рабочую `data\router.sqlite3`. Все проверки выполняются на отдельной БД.

```powershell
New-Item -ItemType Directory -Force -Path data\acceptance, data\acceptance\memory | Out-Null
```

Создайте БД v9 с синтетическим бесплатным провайдером и моделью:

```powershell
.venv\Scripts\python.exe -c "from src.database import DatabaseManager; from src.finance import FinanceController; from src.provider_catalog import ProviderCatalog; p=r'C:\Users\jigan\MODEL-ROUTER\data\acceptance\router.sqlite3'; db=DatabaseManager(p); db.initialize(110000); f=FinanceController(db,110000); c=ProviderCatalog(db); c.add_provider('local-demo','Local Demo','builtin'); c.set_verified('provider','local-demo',True); c.set_provider_state('local-demo',active=True); c.add_model('demo-model','local-demo','Demo Model','demo-api','L1',context_window_tokens=2048,max_output_tokens=256); c.set_verified('model','demo-model',True); c.set_model_state('demo-model',active=True); c.set_tariff('demo-model',[0,0,0,0,0]); f.free_quota.configure('demo-model','demo-pool',pool_rules={'day':(5,10000)},model_rules={'minute':(1,2048)}); print('ACCEPTANCE DB READY')"
```

Инициализируйте отдельную память и очередь приёмки:

```powershell
.venv\Scripts\python.exe -c "from src.memory_adapter import MemoryAdapter; MemoryAdapter(r'C:\Users\jigan\MODEL-ROUTER\data\acceptance\memory', role='controller').initialize(); print('MEMORY READY')"
.venv\Scripts\python.exe -c "from src.queue_service import QueueService; QueueService(r'C:\Users\jigan\MODEL-ROUTER\data\acceptance').initialize(); print('QUEUE READY')"
```

Проверьте, что рабочая БД не изменилась: сравните её размер и время изменения до и после
эксперимента. Приёмка использует только `data\acceptance`.

## 4. Пароль владельца для панели приёмки

Создайте отдельный хеш пароля, не затрагивая `data\panel_owner.hash`:

```powershell
.venv\Scripts\python.exe -c "from pathlib import Path; from getpass import getpass; from panel.auth import PASSWORD_HASHER; p=Path(r'C:\Users\jigan\MODEL-ROUTER\data\acceptance\panel_owner.hash'); p.parent.mkdir(parents=True, exist_ok=True); password=getpass('Acceptance owner password (12+ chars): '); p.write_text(PASSWORD_HASHER.hash(password), encoding='ascii'); print('OWNER HASH READY')"
```

Пароль не сохраняйте в документах и не передавайте в Cline. Он нужен только для входа в
локальную панель.

## 5. Проверка MCP-сервера до подключения к Cline

Задайте пути приёмки в текущей сессии PowerShell:

```powershell
$env:MODEL_ROUTER_DB_PATH = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\router.sqlite3"
$env:MODEL_ROUTER_MEMORY_DIR = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\memory"
```

Запустите сервер вручную:

```powershell
.venv\Scripts\python.exe router_mcp\server.py
```

Ожидаемо: процесс ждёт JSON-RPC на stdin, в stderr появляется строка
`MCP server model-router v1.1.0 initialized`, stdout не содержит служебных сообщений.
Остановите процесс сочетанием `Ctrl+C`.

Если сервер завершился с ошибкой, проверьте:

- существует ли `config\config.yaml`;
- совпадает ли путь `MODEL_ROUTER_DB_PATH` с созданной БД v9;
- установлены ли зависимости из `requirements.txt`.

## 6. Настройка Cline

1. Откройте VS Code в каталоге `C:\Users\jigan\MODEL-ROUTER`.
2. Откройте раздел Cline → MCP Servers → Configure MCP Servers.
3. Добавьте сервер `model-router-acceptance` в JSON настроек.
4. Не включайте `autoApprove`: все вызовы должны подтверждаться вручную.
5. Не добавляйте в `env` реальные ключи, токены и пароли.

Типичное расположение файла настроек (может отличаться версией Cline):

```text
%APPDATA%\Code\User\globalstorage\saoudrizwan.claude-dev\settings\cline_mcp_settings.json
```

Используйте кнопку Configure MCP Servers, чтобы открыть фактический файл.

Конфигурация:

```json
{
  "mcpServers": {
    "model-router-acceptance": {
      "command": "C:/Users/jigan/MODEL-ROUTER/.venv/Scripts/python.exe",
      "args": [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-c",
        "import runpy, sys; sys.path.insert(0, sys.argv[1]); runpy.run_module('router_mcp.server', run_name='__main__')",
        "C:/Users/jigan/MODEL-ROUTER"
      ],
      "env": {
        "MODEL_ROUTER_DB_PATH": "C:/Users/jigan/MODEL-ROUTER/data/acceptance/router.sqlite3",
        "MODEL_ROUTER_MEMORY_DIR": "C:/Users/jigan/MODEL-ROUTER/data/acceptance/memory",
        "MODEL_ROUTER_MEMORY_READ_TASK": "",
        "MODEL_ROUTER_MEMORY_WRITE_DIR": "",
        "MODEL_ROUTER_MEMORY_WRITE_TASK": "",
        "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": ""
      },
      "autoApprove": [],
      "disabled": false
    }
  }
}
```

Пояснения:

- `-I -B -X utf8` изолирует запуск, отключает `.pyc` и задаёт UTF-8;
- `-c` добавляет каталог проекта в `sys.path` и запускает существующий модуль;
- `MODEL_ROUTER_DB_PATH` указывает только на БД приёмки;
- пустые переменные памяти отключают запись и чтение памяти, пока вы явно не зададите
  тестовую задачу;
- настройки Cline сохраняются вручную владельцем, автоматически не изменяются.

После сохранения перезапустите MCP-сервер в Cline. В списке инструментов должно быть
**19** инструментов. Не должно быть `confirm_approval`, `shutdown_router`,
`unlock_finance`, `set_limit`, `import_key`.

## 7. Приёмочный сценарий в Cline

Выполняйте вызовы через панель MCP-инструментов Cline, подтверждая каждый вызов вручную.
Фиксируйте результат в таблице раздела 10.

### 7.1. Состояние и бюджет

Вызовите `get_router_status` и `get_budget`.

Ожидается:

- статус `running` или `financial_locked`, но не ошибка БД;
- `paid_requests_allowed: false`;
- дневной лимит 110000 копеек;
- расход и резерв 0 на новой БД приёмки.

### 7.2. Каталог и оценка

Вызовите `list_providers`, `list_models`, `get_provider_info('local-demo')`,
`get_model_info('demo-model')`, `estimate_request_cost('demo-model', 100, 50)`.

Ожидается: провайдер и модель присутствуют, стоимость 0, `execution_allowed: false`,
`paid_requests_allowed: false`.

### 7.3. Маршрутизация задачи

Вызовите `route_task` с параметрами:

```json
{
  "task_id": "acceptance-001",
  "query": "Explain a small Python function in one paragraph",
  "input_tokens": 100,
  "output_tokens": 50
}
```

Ожидается:

- `recommended_model_id: demo-model`;
- `requires_approval: false`;
- `paid_requests_allowed: false`;
- `execution_allowed` отсутствует или `false`;
- задача `acceptance-001` создана в БД приёмки.

### 7.4. Попытка и история

Вызовите `start_attempt`:

```json
{
  "task_id": "acceptance-001",
  "attempt_id": "attempt-001",
  "model_id": "demo-model",
  "provider_id": "local-demo"
}
```

Затем `register_success` с теми же `task_id` и `attempt_id`. Вызовите
`get_task_history("acceptance-001", 20)` и `get_model_effectiveness()`.

Ожидается: попытка зарегистрирована, история содержит задачу, ошибок нет.

### 7.5. Ошибки и зацикливание (необязательно)

Создайте отдельную задачу `acceptance-errors` через `route_task`, затем:

- `start_attempt('acceptance-errors', 'attempt-e1', 'demo-model', 'local-demo')`;
- `record_error('acceptance-errors', 'attempt-e1', 'no_progress', '<64 hex>')`;
- `check_loop('acceptance-errors')`;
- `check_escalation('acceptance-errors')`.

`message_hash` должен быть строкой из 64 шестнадцатеричных символов, например
`aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`. Сырой текст ошибки
не передаётся.

Ожидается: ошибка учтена, повторная ошибка формирует предупреждение, после трёх
уникальных неудач задача блокируется. Платное исполнение не появляется.

### 7.6. Память (необязательно)

По умолчанию переменные памяти пусты, и инструменты памяти возвращают отказ.
Чтобы проверить чтение:

1. Создайте задачу `acceptance-001` через `route_task`.
2. В настройках Cline задайте
   `MODEL_ROUTER_MEMORY_READ_TASK: "acceptance-001"`.
3. Перезапустите MCP-сервер в Cline.
4. Вызовите `get_task_memory_context("acceptance-001")`.

Ожидается пустой или ограниченный список событий без сырых текстов. Для записи нужен
отдельный `MODEL_ROUTER_MEMORY_WRITE_DIR` и пара задача/попытка; в базовой приёмке
запись оставьте выключенной.

## 8. Локальная панель владельца

Запустите панель в отдельном терминале. Одна команда создаёт приложение с владельческим
транспортом внутри одного локального процесса:

```powershell
$env:MODEL_ROUTER_MEMORY_DIR = "C:\Users\jigan\MODEL-ROUTER\data\acceptance\memory"
.venv\Scripts\python.exe -c "import uvicorn; from panel.server import create_app; from src.owner_ipc import OwnerService; app=create_app(password_path=r'C:\Users\jigan\MODEL-ROUTER\data\acceptance\panel_owner.hash', owner_transport=OwnerService(r'C:\Users\jigan\MODEL-ROUTER\data\acceptance\router.sqlite3').handle_packet); uvicorn.run(app, host='127.0.0.1', port=8765, proxy_headers=False, server_header=False, access_log=False, workers=1)"
```

Откройте `http://127.0.0.1:8765` и войдите паролем из шага 4.

Проверьте:

1. `/health` возвращает `panel_status: running`, `authentication_enabled: true`,
   `paid_requests_allowed: false`.
2. Главная страница показывает бюджет и каталог.
3. Разделы «Задачи», «Ошибки», «Финансы», «Статистика», «Оценки моделей», «Аналитика»,
   «Память», «Очередь выполнения», «Согласование расходов», «Настройки», «Безопасность»
   открываются без 503.
4. «Память» показывает число событий/версий и защищённые имена.
5. «Аналитика» показывает суммы без раскрытия ключей.
6. «Очередь» показывает состояние; отмена и приоритет применяются только к ожидающим.
7. Страница ключа показывает только статус регистрации, без формы импорта.
8. Изменяющие действия требуют CSRF; прямой POST без токена отклоняется.
9. `GET /providers` и `GET /models` не показывают адреса API и ссылки на секреты.

Панель слушает только loopback. Запуск под одним SID подтверждает транспорт, но не
заменяет независимую приёмку Windows SID.

## 9. Проверка отсутствия обхода финансов

До и после сценария вызовите `get_budget` и сравните:

- `limit_kopecks` = 110000;
- `spent_kopecks` = 0;
- `reserved_kopecks` = 0;
- `paid_requests_allowed` = false.

Проверьте, что `route_task` не вызывает провайдера, а `start_attempt` и `register_success`
не создают финансовых проводок. В панели «Финансы» не должно появиться списаний.

## 10. Таблица результатов приёмки

| Проверка | Команда/инструмент | Ожидание | Факт |
|---|---|---|---|
| Python и зависимости | `python --version`, `pip check` | 3.12, нет конфликтов | |
| Состав релиза | `scripts/release_check.py` | `READY` | |
| MCP STDIO | `python router_mcp\server.py` | `initialized` в stderr | |
| Cline: 24 инструмента | MCP Servers | 24, без approval/shutdown | |
| Статус и бюджет | `get_router_status`, `get_budget` | paid false, лимит 110000 | |
| Каталог | `list_providers`, `list_models` | local-demo, demo-model | |
| Маршрутизация | `route_task` | demo-model, без approval | |
| Попытка | `start_attempt`, `register_success` | запись создана | |
| История | `get_task_history` | задача присутствует | |
| Ошибки | `record_error`, `check_loop` | учёт и предупреждение | |
| Панель | `/health`, вход | running, auth true | |
| Панель: разделы | 11 разделов | без 503 | |
| Финансы | `get_budget` до/после | 0 расход, 0 резерв | |
| Ключи | страница ключа | только статус | |

## 11. Типовые проблемы

| Симптом | Причина | Действие |
|---|---|---|
| Cline показывает 0 инструментов | неверный путь к python или args | проверьте абсолютный путь `.venv\Scripts\python.exe` и JSON |
| Сервер завершается сразу | нет `config\config.yaml` или неверная БД | восстановите конфигурацию, используйте БД приёмки v9 |
| `schema version` / DB error | старая или рабочая БД | создайте новую БД приёмки по шагу 3 |
| Инструменты памяти отказывают | пустые `MODEL_ROUTER_MEMORY_*` | задайте read task и перезапустите сервер |
| Панель отдаёт 503 | запущен `python -m panel.server` без owner transport | используйте команду из шага 8 |
| Вход заблокирован | 5 неудачных попыток | подождите 15 минут или перезапустите панель |
| Порт 8765 занят | другой процесс | остановите его или измените порт в команде запуска |
| Файл БД заблокирован | открытые соединения | остановите MCP/панель, затем повторяйте |

## 12. Завершение и очистка

1. Отключите сервер `model-router-acceptance` в Cline.
2. Остановите панель `Ctrl+C`.
3. Удалите только каталог приёмки:

```powershell
Remove-Item -Recurse -Force C:\Users\jigan\MODEL-ROUTER\data\acceptance
```

Не удаляйте `data\router.sqlite3`, `data\panel_owner.hash`, контрольные архивы и
документацию. Рабочая БД и системные настройки не изменялись.

## 13. Оставшиеся ограничения

- Реальные API и провайдеры не подключены; MCP-сервер не проксирует трафик моделей Cline.
- Платное исполнение и подтверждение расходов через MCP закрыты.
- `confirm_approval` и `shutdown_router` доступны только локальной панели владельца.
- Независимые Windows SID, эффективные ACL и доверенный запуск не приняты.
- Реальный биллинг, TLS и проверка адреса фактического соединения не выполнялись.
- Рабочая миграция SQLite и офлайн-установка зависимостей не выполнялись.
- Импорт ключей через панель закрыт; используйте отдельный доверенный CLI `scripts/provider_key_import.py` и документ `docs/TRUSTED_KEY_IMPORT.md`.
- Retention памяти вызывается tick-методом, профиль обучения применяется явной передачей,
  внешние интеграции остаются синтетическими.
- Один тест пропускается: Windows error 1314 при создании символьной ссылки.

## 14. Ссылки

- `docs/PROJECT_STATE.md` — текущая контрольная точка.
- `docs/OWNER_IPC.md` — владельческий канал.
- `docs/FINANCIAL_BOUNDARY.md` — финансовая граница.
- `docs/CLINE_STDIO.md` — шаблон STDIO для Cline.
- `docs/KNOWN_ISSUES.md` — открытые вопросы.

## 15. Установка MCP на ИИ-агентов из панели

1. Откройте `http://127.0.0.1:8765/activity/network`.
2. Проверьте таблицу «Установка MCP на ИИ-агентов». Панель ищет четыре цели:
   - `.mcp.json` проекта — Claude Code в этом проекте;
   - `~/.claude.json` — пользовательская конфигурация Claude Code (необязательная);
   - настройки Cline в VS Code, Insiders, Cursor, Windsurf или VSCodium;
   - `~/.codex/config.toml` — Codex CLI.
3. Нажмите «Установить MCP на всех агентов». Установятся обнаруженные цели по умолчанию; пользовательский `~/.claude.json` нужно включать отдельной кнопкой.
4. Перед каждой записью создаётся резервная копия в `data/mcp-installer-backups`.
5. Перезапустите Claude Code, Cline или Codex. Каждый запущенный MCP-процесс сам зарегистрируется в `data/agents` и появится в таблице реестра.
6. Для удаления используйте «Удалить» в строке агента или «Удалить MCP у всех агентов».

Если в `~/.codex/config.toml` уже есть ручная секция `[mcp_servers.model-router]`, установщик показывает её как установленную, не дублирует, не перезаписывает и не удаляет. Для управляемой записи удалите ручную секцию вручную и повторите установку.

Ограничения: установщик не сканирует процессы ОС, не проверяет фактический запуск агента и не включает автоматическое одобрение инструментов в Cline (`autoApprove: []`). Рабочая БД, ключи и системные настройки не изменяются. Повреждённый JSON или незакрытый управляемый блок TOML не перезаписывается — исправьте файл вручную.

### Передача задания Cline

1. В разделе «Локальная сеть» заполните «Агент» (`cline-vscode`) и текст задания, подтвердите и нажмите «Передать задание».
2. Задание появится в таблице со статусом `queued`. В чат Cline оно автоматически не попадает.
3. В Cline попросите: «Вызови `claim_agent_task` и выполни полученное задание». Cline заберёт задание, выполнит его и вызовет `complete_agent_task` или `fail_agent_task`.
4. Проверить очередь можно инструментом `list_agent_tasks` или в той же таблице панели.

`get_task_history` — локальный read-only инструмент: он читает SQLite и не обращается к провайдерам, поэтому платного запроса не создаёт. Задание «Вызови `get_task_history` для `shared-test-001` и покажи ответ. Файлы и данные не меняй» безопасно.

### Импорт ключа DeepSeek

Ключ импортируется только отдельным локальным CLI, не через панель и не через MCP:

```powershell
.\.venv\Scripts\python.exe scripts\provider_key_import.py --provider deepseek
```

Ключ вводится скрыто дважды. Он шифруется Windows DPAPI в `data/key-vault`, в SQLite сохраняется только ссылка. Проверка статуса — `--status`, замена — `--replace`. Подробности: `docs/TRUSTED_KEY_IMPORT.md`. Импорт не активирует провайдера и не разрешает оплату.
