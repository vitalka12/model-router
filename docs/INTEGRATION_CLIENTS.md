# Клиенты интеграционного шлюза

Сервисный секрет создаётся владельцем при регистрации проекта и хранится только
на серверной стороне. В браузер секрет не передаётся; браузерные запросы идут
через серверную часть сайта.

## Python

```python
from clients.integration_client import HTTPTransport, IntegrationClient

client = IntegrationClient(
    "cliner24", SERVICE_SECRET,
    HTTPTransport("http://127.0.0.1:8766"),
)
status, response = client.call("/v1/tasks", {"task": "synthetic"})
```

## JavaScript

```js
import { call } from "./integration_client.js";
const result = await call("http://127.0.0.1:8766", "cliner24",
  SERVICE_SECRET, "/v1/tasks", { task: "synthetic" });
```

Секрет нельзя помещать в клиентский JavaScript, localStorage или репозиторий.
Шлюз принимает только подписанные запросы с окном времени ±60 секунд и защитой
от повторов. Порт должен быть loopback или Unix socket; публикация в интернет
запрещена.
