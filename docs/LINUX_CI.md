# Linux-проверка и CI

## Что подготовлено

- `.github/workflows/linux-integration.yml`:
  - `linux-smoke`: Ubuntu 24.04, Python 3.12, focused unittest и
    `scripts/linux_smoke.py`;
  - `full-suite`: полный `unittest discover`, не блокирует merge
    (`continue-on-error`), пока Linux-совместимость не подтверждена.
- `scripts/linux_smoke.py`:
  - file-vault AES-256-GCM: сохранение/чтение/удаление, мастер-ключ 32 байта,
    права `0600`, каталог `0700`, отсутствие plaintext в БД и ciphertext;
  - секрет проекта интеграционного шлюза на Linux хранится в `.vault`, а не
    в DPAPI (`IntegrationGateway` выбирает backend по платформе);
  - запуск шлюза на Unix socket: каталог `0700`, сокет `0600`, подписанный
    запрос `/v1/status` → 200, удаление сокета при закрытии;
  - Unix owner socket: `SO_PEERCRED`, подписанный пакет `finance.get_budget`,
    ответ `ok`.
- CLINER24: `.github/workflows/model-router-integration.yml` запускает только
  клиент/worker/admin-тесты и read-only диагностику.

## Локальная блокировка

Реальный Linux-прогон на этой машине невозможен:

- WSL-дистрибутив не установлен;
- Docker недоступен;
- Windows-сборка Python не предоставляет `AF_UNIX` для проверки owner
  IPC, а `SO_PEERCRED` есть только в Linux.

Установка WSL/Docker/системных компонентов не выполнялась: это системное
изменение требует отдельного разрешения владельца. `linux_smoke.py` на
Windows завершается `skipped (POSIX only)`; CI — единственный безопасный
способ проверить Linux без изменения машины.

## Что проверит CI

1. Файловое хранилище: шифрование, целостность, права.
2. Unix socket: права, peer UID, кадрирование, ответ сервиса.
3. Интеграционные тесты: HMAC, replay, project isolation, lease, chain.
4. Запуск шлюза как службы на Unix socket с проверкой прав и одного
   подписанного запроса.
5. Read-only диагностика CLINER24 остаётся выключенной по умолчанию.
