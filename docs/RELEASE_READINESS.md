# RELEASE READINESS — MODEL-ROUTER + CLINER24

Дата: 01.12.2026. Статус: **release candidate, не production-ready**.
Реальные платные запросы, production, рабочая БД и ключи не затрагивались.

## 1. Что готово

- Agent Runtime: проекты, иерархия, scopes, бюджеты, lease, восстановление.
- AgentExecutor: локальные и внешние tool requests, сохранение состояния,
  `waiting_tool`, `inflight`, `tool_timeout`, финансовый резерв/settle.
- GatewayService: внешние проекты, заявки, tool endpoints, paid model tasks
  только через router executor, owner actions с assertion.
- ModelPolicy: auto/manual, primary/fallback, TaskRouter/Classifier,
  capabilities, провайдеры, локальные модели, стоимость, cooldown.
- FinanceController/ApprovalGateway: обязательные approval, резерв, settle,
  отказ от неопределённого повтора.
- Guardian: read-only аномалии и уведомления владельцу; self-grant запрещён
  программно.
- CLINER24 worker: 12 read-only инструментов, 5 синтетических R2–R4,
  подтверждения, идемпотентность, emergency gate (Stage 2).
- Stage 2 на отдельной ветке `stage2/emergency-import`: гейты в
  `ai/content/tiktok/tasks/finance/service`, запуск/снятие, Telegram/веб,
  остановка worker'а; **ветка не слита**.
- Панель MODEL-ROUTER: браузерная приёмка 40/40 на изолированной копии БД;
  диагностические ссылки, PRG, состояние кнопок исполнителя, бюджеты.
- 23 сотрудника: синтетическая регистрация всех ролей, проверка инструкций,
  иерархии, tools/scopes, памяти, бюджета, model policy, остановки,
  восстановления, делегирования; отдельные E2E маркетинга и temp-помощника.
- Linux CI: обязательный `linux-smoke` без continue-on-error; focused
  CLINER24; media-job с ffmpeg.

## 1a. Проверки на момент RC

- MODEL-ROUTER: **1101 тест, 1100 успешных, 0 ошибок, 1 прежний пропуск**
  (305 с).
- CLINER24 `integration/model-router`: 557 passed, 7 failed (только
  отсутствие ffmpeg локально), 21 skipped; в GitHub Actions job
  `media-ffmpeg` эти тесты проходят.
- CLINER24 `stage2/emergency-import`: **603 passed, 7 failed (ffmpeg),
  21 skipped**, 422.69 с; `test_emergency*` — 46 зелёных.
- Linux CI: обязательный `linux-smoke` (vault, Unix socket, SO_PEERCRED,
  gateway service) и CLINER24 focused/media jobs; последний успешный run —
  `ac7d287`. Новые тесты в список добавлены, новый run не запускался.
- Браузерная приёмка панели: **40/40** проверок на изолированной копии БД.
- Реальные платные запросы: не выполнялись.

## 2. Оставшиеся блокирующие проблемы

1. **Первый реальный запрос DeepSeek не выполнен** (запрещено условиями).
   Готовность подтверждена только синтетическим провайдером.
2. **Фактический API model ID не подтверждён.** В acceptance-каталоге модель
   `deepseek-flash` имеет `api_model_id=deepseek-flash`. Документация запуска
   предполагает `deepseek-chat`/`deepseek-reasoner`. До сверки с аккаунтом
   провайдера первый запрос может получить 400/404; это блокер.
3. **test_load.py::test_hundred_clients_at_once** стабильно выше порога в
   изолированных прогонах: 30.25, 31.23, 31.94 с (среднее 31.14, порог 30).
   Даже при нулевой искусственной latency — 30.36 с. Порог не увеличен;
   причина — aiogram/event loop/Windows IOCP/сериализация SQLite, не
   доказанный функциональный регресс. Нужен perf-бюджет или оптимизация.
4. **23 сотрудника не активированы** в рабочей системе; проверен
   синтетический план, регистрация всех 23 ролей, остановка/восстановление,
   делегирование, маркетинговый и временный сценарии.
5. **Полный Linux-набор** содержит Windows-only панельные/MCP/owner-pipe
   тесты; обязательный набор зелёный, широкий discover — нет.
6. **Реальный ключ и реальный ответ провайдера не проверялись.** Ключ
   DeepSeek `present` в acceptance-vault, но сетевой вызов не выполнялся;
   cooldown и ошибки проверены синтетически.
7. **Аудит/уведомления Guardian**: уведомления формируются как данные, но
   реальный канал доставки владельцу не включён.
8. **Старые тестовые задачи**: 5 queued jobs в acceptance-runtime отменены
   при подготовке (backup: `/tmp/acceptance-runtime-backup`); запись
   `shared-test-001` в таблице `tasks` осталась `pending`, попыток по ней нет.
   Перед запуском убедиться, что она не мешает выбранному сценарию.

## 3. Первый реальный запрос DeepSeek — проверенное состояние

Проверено 01.12.2026 на `data/acceptance` (без сетевого вызова):

- провайдер `deepseek`: active, verified, protocol `openai_compatible`,
  base URL `https://api.deepseek.com`;
- ключ: `present` в `data/acceptance/key-vault` (не читался и не печатался);
- модель `deepseek-flash`: active, verified, context 1 048 576, output 4096,
  capabilities tools/streaming/reasoning/json/text;
- действующий тариф (последний по `effective_at`): input 3, output 12,
  cache_read 1, cache_write 0, reasoning 12, multiplier 1 — копейки за 1000
  токенов; старая строка 2469/9873 × 0.001 остаётся в истории, но не
  применяется;
- консервативная оценка одного шага (32 000 входных + 2 048 выходных):
  **121 копейка**;
- дневной лимит на 01.12.2026: **500 копеек**;
- paid policy: **выключена**; approvals — 0, reservations — 0,
  financial_operations — 0, provider_requests — 0, financial_lock — нет;
- исполнитель: `stopped`, control `desired=stop`, live-процесса нет;
- старые queued jobs отменены; попыток и approvals по ним нет.

### Точный порядок (выполняет владелец)

1. Открыть `http://127.0.0.1:8765` и войти owner-паролем.
2. `/models/configuration`: **сверить с аккаунтом DeepSeek фактический
   `api_model_id`**. Если это не `deepseek-flash`, исправить/создать модель,
   проверить и активировать; без этого шага не продолжать.
3. `/models/tariff?model_id=deepseek-flash`: убедиться, что действует
   ровно один актуальный тариф (3/12/1/0/12, множитель 1). Старую строку не
   удалять без решения владельца, но помнить, что применяется последняя.
4. `/activity/settings`: проверить лимит 500, paid = «Запрещены»; включить
   paid-запросы **только на один запрос**, подтвердив операцию.
5. `/activity/employees?project=cliner24`: отправить Анне короткое сообщение
   без инструментов и делегирования, например:
   «Ответь одним коротким предложением: проверка связи. Не вызывай
   инструменты, не делегируй, не создавай помощников.»
   Затем нажать «Создать задачу» у этого сообщения.
6. `/activity/executor`: выбрать «Реальный OpenAI-совместимый», автовосстановление
   выключить, запустить. Если статус `blocked`, прочитать причину и не
   обходить.
7. `/activity/approvals`: открыть новую заявку, проверить DeepSeek,
   `deepseek-flash`, максимальную стоимость ≤ 121 копейки и остаток ≥ 121;
   одобрить ровно одну заявку с подтверждением.
8. Дождаться, пока задача перейдёт `waiting → running → done`. Проверить:
   `/activity/tasks` (результат), `/activity/finance` (ссылка на операцию),
   `/activity/analytics` (usage), `/activity/scores` (стоимость модели).
   Фактическое списание должно быть ≤ 121 копейки, settle — один.
9. Немедленно вернуть `/activity/settings` paid = «Запрещены» и остановить
   исполнителя.
10. При ошибке/неопределённом ответе: **не повторять**, проверить
    `financial_lock`, reservations и журнал; сверить с провайдером вручную.

TTL approval и одноразовость проверяются в заявке; точные байты запроса
видны в финансовой операции/аудите, не в HTML-карточке заявки.

## 4. Развёртывание на Linux

1. Python 3.12, отдельный venv, `pip install -r requirements.txt`.
2. Каталог данных `0700`; SQLite WAL; резервная копия перед миграцией.
3. Ключи — file-vault (`vault.key` 0600) или внешний секрет-менеджер.
4. Панель — только loopback; owner Unix socket `0700/0600`.
5. Gateway — loopback HTTP или Unix socket; наружу не публиковать.
6. systemd units: `model-router-panel`, `model-router-gateway`,
   `model-router-runner`; `Restart=on-failure`, отдельный пользователь.
7. `scripts/linux_smoke.py` и обязательный CI-набор — до запуска.
8. Emergency stop и финансовые подтверждения не отключать.

### Linux CI: состояние и Windows-only тесты

Последний успешный `linux-integration` — run 46661788712 на `ac7d287`:
обязательный `linux-smoke` (vault, Unix socket, `SO_PEERCRED`, gateway) и
focused-набор зелёные. Новые коммиты с `test_executor_finance` и
`test_acceptance_company23` добавлены в обязательный список, но новый запуск
GitHub Actions **не выполнялся** без разрешения владельца на минуты.

Windows-only тесты, которые на Linux пропускаются (не удалены):

| Тест | Причина skip |
|---|---|
| `test_approval_gateway` (4 теста named pipes) | Windows named pipes / SID/ACL |
| `test_controller_ipc` | Windows named pipes |
| `test_executor_vault` | Windows DPAPI |
| `test_integration_transport` (1) | Windows named pipe |
| `test_owner_ipc` (3) | Windows named pipes |
| `test_runner` (1) | Windows DPAPI |
| `test_secret_store` (5) | Windows DPAPI |

POSIX-only тесты, наоборот, пропускаются на Windows и входят в Linux-набор.
CLINER24 media-тесты (7) требуют `ffmpeg`; job `media-ffmpeg` успешно
установил его и прошёл на run 46661765728 (`a868912`).

## 5. Резервное копирование

- SQLite: `sqlite3 .backup` или остановка writers + копия файла; проверять
  целостность `PRAGMA integrity_check`.
- Vault: `vault.key` + ciphertext-файлы; хранить отдельно от БД.
- Конфигурация: `.env` без секретов, unit-файлы, версия.
- Периодичность: перед миграцией, ежедневно, перед активацией сотрудников.
- Восстановление: остановить службы, восстановить БД и vault, запустить
  smoke, проверить owner assertion/approval.

## 6. Откат

1. Остановить runner/gateway.
2. Вернуть предыдущий SQLite backup и vault.
3. Вернуть предыдущий commit/архив; не выполнять миграции вниз без проверки.
4. Запустить `linux-smoke` и обязательный CI-набор.
5. Проверить, что paid policy выключена, emergency state normal.
6. Зафиксировать инцидент в журнале владельца.

## 7. Порядок активации сотрудников

1. Синтетическая среда: 23 роли, инструкции, иерархия, инструменты.
2. Проверить каждого: бюджет, лимиты, память, остановку/восстановление.
3. Активировать Анну отдельно; проверить делегирование и отчёты.
4. Активировать 2–3 роли с read-only инструментами.
5. Расширять по одной роли; после каждой — Guardian и финансовая сверка.
6. Не включать R3/R4 инструменты без owner assertion и outbox.

## 8. Подключение CLINER24

1. В `integration/model-router`: `MODEL_ROUTER_ENABLED=true`, режим
   `shadow`, секрет только в env.
2. Синхронизировать сотрудников dry-run, затем явная активация.
3. Включить worker только для read-only агентов.
4. Проверить `/v1/status`, задачу `orders.view`, результат и аналитику.
5. Перейти в canary только после разрешённого model execution.
6. Frontend CLINER24 не менять; редизайн ведётся отдельно.

## 9. Финансовая безопасность

- Суммы только в копейках.
- Один approval = один точный запрос, TTL, одноразовость.
- Paid policy по умолчанию выключена.
- Неопределённый результат не повторяется автоматически.
- Лимит 500 копеек сохраняется; увеличение — только владельцем.
- Guardian показывает аномалии, но не двигает деньги.

## 10. Решения владельца перед production

- [ ] Подтвердить фактический API model ID DeepSeek (`deepseek-flash` против
      документации `deepseek-chat`) и актуальный тариф.
- [ ] Разрешить первый реальный запрос DeepSeek и его бюджет.
- [ ] Утвердить порядок активации 23 сотрудников.
- [ ] Утвердить Linux-хост, systemd, резервное копирование и откат.
- [ ] Разрешить запуск GitHub Actions для нового обязательного Linux-набора.
- [ ] Утвердить подключение CLINER24 и режим canary/active.
- [ ] Решить судьбу Stage 2 и слияния ветки (сейчас gates зелёные, ветка не слита).
- [ ] Подтвердить, что нагрузочный порог 30 с остаётся критерием, несмотря на
      30.25–31.94 с в трёх изолированных прогонах.
