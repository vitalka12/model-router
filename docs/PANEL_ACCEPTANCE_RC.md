# Панель MODEL-ROUTER: браузерная приёмка RC

Дата: 01.12.2026. Стенд: изолированная копия acceptance-БД во временном
каталоге, отдельный owner-пароль, отдельные runtime/runner/memory/integration
каталоги. Рабочая БД и `CLINER24-prod-copy` не затрагивались.

Инструмент: Microsoft Edge headless + DevTools Protocol, реальные HTTP-формы,
cookie-сессия, CSRF.

## Результат

Все разделы вернули HTTP 200:

`tasks, errors, finance, statistics, scores, analytics, memory, queue,
network, localhost, projects, employees, executor, approvals, timeweb,
settings, security, guardian`, а также `/`, `/providers`, `/models`,
`/providers/new`, `/models/tariff?model_id=deepseek-flash`.

Выполнены реальные действия:

- вход владельца и переход на главную;
- создание внешнего проекта `accept-rc` (секрет показан один раз);
- отключение/включение проекта;
- создание сотрудника `accept-rc` с моделью `deepseek-flash`;
- изменение бюджета/лимитов сотрудника;
- отключение сотрудника;
- запуск и остановка синтетического исполнителя;
- аварийная остановка (состояние `Активно` отображается);
- Guardian: раздел открывается, аномалии/уведомления читаются;
- Timeweb: раздел открывается, readiness отображается.

## Исправлено по итогам приёмки

- `/activity/timeweb` всегда 503: `app.state.timeweb` не был создан.
- `/activity/guardian` 503: runtime запрашивался через owner-proxy; добавлен
  owner-метод `guardian.check`.
- Malformed таблица провайдеров: 8 заголовков против 6 ячеек, незакрытый
  `<td>`; добавлены приоритет/резервный провайдер.
- Статус платных запросов на главной теперь берётся из
  `dashboard.paid_requests_allowed`, а не жёстко «Запрещены».
- Ошибки разделов логируются в stderr, а не только общий 503.

## Остаточные замечания

- Часть диагностических методов (`projects.check/budget`,
  `employees.memory_list/chat`, finance operation) не имеет UI-ссылок.
- Панель принимает только `127.0.0.1:8765`; `localhost`/другой порт
  отклоняются middleware.
- `POST /activity/projects/create|rotate` отвечает 200 HTML без PRG;
  обновление страницы повторяет отправку.
- Кнопки executor показаны независимо от состояния; неверное действие
  возвращает страницу ошибки.
- Guardian detail выводится JSON-строкой (информативно, без отдельного
  шаблона).

Ни одна из остаточных проблем не блокирует чтение/управление, но две
(диагностические ссылки и PRG) внесены в `RELEASE_READINESS.md`.
