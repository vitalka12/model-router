# MODEL ROUTER

Локальный маршрутизатор ИИ-моделей для Cline и внешних ИИ-агентов.

## Состояние

- Локальная часть этапов 01–11 и внутренняя интеграция этапа 12 завершены.
- Актуальная контрольная точка, число тестов и архивы — в [docs/PROJECT_STATE.md](docs/PROJECT_STATE.md).
- SQLite v9, 24 MCP-инструмента.
- Реальные API, Cline, независимые Windows SID, реальный биллинг и платное исполнение закрыты до отдельной внешней приёмки.

## Возможности

- Классификация задач L1–L5 и рекомендации моделей в пяти режимах.
- Каталог провайдеров и моделей, тарифы, бесплатные квоты, история ставок.
- Финансовый контроллер: атомарные резервы, сверка, лимиты, аварийная остановка.
- Защищённый IPC, синтетический контроллер и исполнитель, DPAPI-хранилище ключей.
- Офлайн-адаптеры OpenAI Chat/Responses, Anthropic Messages, Gemini, Ollama.
- Бюджет токенов, приоритетный контекст, память с retention, очередь и аналитика.
- Локальная панель владельца: каталог, финансы, задачи, оценки, очередь, память, аналитика, безопасность.

## Структура

```
config/       конфигурация (config.yaml, config.synthetic.yaml)
docs/         архитектура, решения, дорожная карта, журналы
panel/        локальная панель владельца
router_mcp/   MCP-сервер (STDIO), инструменты, схемы
scripts/      служебные проверки
src/          бизнес-логика
tests/        unittest
```

## Запуск

```powershell
python router_mcp\server.py
```

MCP-сервер читает JSON-RPC из stdin и пишет ответы в stdout; служебные логи идут в stderr.

## Тесты

```powershell
python -m unittest discover -s tests
```

Тесты на `unittest`, без внешних пакетов. Реальные сетевые запросы запрещены; используются стабы и временные БД.

## Документация

- [docs/PROJECT_STATE.md](docs/PROJECT_STATE.md) — текущее состояние.
- [docs/ROADMAP.md](docs/ROADMAP.md) — дорожная карта.
- [docs/FINANCIAL_BOUNDARY.md](docs/FINANCIAL_BOUNDARY.md) — финансовая граница.
- [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) — открытые вопросы.
- [docs/LOCAL_ACCEPTANCE_GUIDE.md](docs/LOCAL_ACCEPTANCE_GUIDE.md) — локальная приёмка через VS Code и Cline.
- [docs/CODEX_PROGRESS.md](docs/CODEX_PROGRESS.md) и [docs/CODEX_NIGHT_REPORT.md](docs/CODEX_NIGHT_REPORT.md) — журналы разработки.

Платное исполнение остаётся запрещённым.
