# Архитектура MODEL ROUTER v1.1

## Общие принципы
- Только локальный MCP-сервер на Python 3.12 под Windows.
- Маршрутизатор не меняет основную модель Cline программно без подтверждения поддержки со стороны Cline.
- ИИ через MCP не может одобрять расходы, менять лимиты, добавлять провайдеры или ключи.
- Все финансовые решения принимаются владельцем через независимую локальную веб-панель.
- Точные идентификаторы моделей, цены и поддержка смены модели в Cline требуют отдельной проверки перед реализацией.

## Структура проекта
```
config/config.yaml
data/router.sqlite3
router_mcp/server.py
router_mcp/tools.py
router_mcp/config.py
router_mcp/schemas.py
router_mcp/key_store.py
src/router.py
src/classifier.py
src/error_tracker.py
src/escalation.py
src/finance.py
src/approval.py
src/memory_adapter.py
src/shutdown.py
src/data_protection.py
src/provider_catalog.py
tests/
docs/
```

## Компоненты
1. Task Classifier — сложность L1–L5 с учётом рисков, зависимостей, кода, финансов, безопасности.
2. Model Registry — реестр моделей с уровнями, стоимостью, контекстом.
3. Error Tracker — учёт ошибок с attempt_id, дедупликация внутри попытки.
4. Escalation Manager — блокировка делегирования после 3 неудач без решения владельца.
5. Approval Gateway — одноразовые заявки с TTL, привязка к содержанию, провайдеру, модели, задаче, стоимости.
6. Financial Controller — атомарное резервирование, копейки, сверка Tokenlavka, лимит 1100 ₽.
7. Provider Catalog — динамическое управление провайдерами через панель без перезапуска.
8. Memory Adapter — только чтение model-router-memory (планируемая интеграция), без записи в memory.jsonl.
9. Emergency Shutdown — только через веб-панель владельца.
10. Data Protection — белый список полей, маскирование секретов.

## Таблицы SQLite
tasks, task_errors, task_attempts, model_registry, providers, provider_api_keys, reservations, provider_requests, financial_transactions, audit_events, approvals, daily_budget.

## Инструменты MCP
get_router_status, list_models, get_budget, route_task, record_error, check_loop, request_approval, execute_approved_request, get_approval_status, register_success, get_task_history.

## Варианты интеграции
A — реальное переключение модели Cline (не подтверждено).
B — делегирование через MCP (рекомендация, не команда).

## Провайдеры
OpenAI Compatible, Anthropic Messages, Google Gemini, Ollama, расширяемые адаптеры.

