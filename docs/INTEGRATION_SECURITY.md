# Проверка безопасности интеграционного шлюза

Дата: 01.12.2026. Проверки автоматические, без production, реальных ключей и
платных запросов.

| Угроза | Защита | Тест |
|---|---|---|
| Повторная отправка запроса | nonce одноразовый, окно ±60 с | `test_14_replay...` |
| Подмена HMAC | новый HMAC-SHA256 по newline-сообщению | `test_integration_client` |
| Повтор nonce | `PRIMARY KEY(project_id, nonce)` + `IntegrityError` | `test_14` |
| Подмена `project_id` | project_id входит в подпись; секрет проекта отдельный | `test_14` |
| Межпроектный доступ | все запросы фильтруются по `project_id` | `test_02`, `test_09` |
| Повышение полномочий | scopes проекта ≠ scopes сотрудника; ребёнок ≤ родителя; бюджет ≤ квоты проекта | `test_10`, `test_11` |
| Подмена финансового результата | `cost_kopecks` от клиента отклоняется; стоимость назначает роутер | `test_06`, `test_01_chain` |
| Двойное списание | оплата внешних задач выключена; деньги двигает только FinanceController | `test_01_chain` |
| Гонка резервирования | бюджет не резервируется шлюзом; задачи нулевые | `test_01_chain` |
| Повтор после истечения lease | lease token; старый worker получает `stale lease` | `test_07`, `test_08` |
| Гонка claim | `BEGIN IMMEDIATE` + один победитель | `test_15` |
| Prompt injection | worker принимает только JSON `{tool, arguments}`, свободный текст отклоняется | `test_worker_rejects_bad_goal` |
| SSRF через vision URL | только https; localhost/private/link-local/loopback запрещены | `test_private_and_loopback...` |
| Утечка PII/секретов | worker отдаёт только белый список колонок; секрет не логируется | `test_orders_view_hides_personal_data` |
| Обход аварийного отключения | при `EmergencyShutdown` создание/claim задач запрещены; результат в полёте принимается | `test_16` |
| Orphan job starvation | job без link закрывается как failed | claim path |
| Повтор платного вызова после сбоя | `inflight` сохраняется до вызова; resume → `model_result_uncertain` | `test_04_inflight...` |
| Потеря external tool request | `requesting` + `tool_request_for_call`; иначе `tool_request_uncertain` | `test_05...` |
| Tool timeout | запрос failed, job queued; executor завершает и освобождает финансы | `test_03_timeout...` |
| Подмена owner-действия | HMAC assertion, project/action/params, TTL, nonce single-use | `test_owner_assertion`, `test_21...` |
| Самоизменение Анны | runtime запрещает `update_agent(actor=self)` | `test_07...` |
| Аномалии | независимый Guardian, read-only | `test_guardian` |
| DNS-rebinding | опциональный resolver проверяет все ответы на private/loopback | `test_dns_resolver...` |
| Prompt injection | tool/model results помечены `untrusted`; запись в память с префиксом | executor |

## Остаточные риски

- Внешний проект с `employee.manage` может сам расширять бюджет сотрудника
  в пределах квоты проекта и выдавать любые имена инструментов. Реальное
  исполнение инструмента всё равно ограничено локальным allowlist worker'а.
- Результат внешней задачи — недоверенные данные. Он попадает в память с
  префиксом задачи; при подстановке в промпт должен обрабатываться как данные.
- Vision-URL проверяется по литеральному хосту; DNS-rebinding остаётся
  ответственностью провайдера, который выполняет загрузку.
- Шлюз не исполняет модели. Платный путь остаётся за
  `AgentExecutor` + `AgentFinanceBridge` + `FinanceController`.
- Linux-проверка запускается в CI; локально недоступна (нет WSL/Docker).
