# MODEL ROUTER в Cline через STDIO

Шаблон для будущего согласованного теста. Он использует локальный сервер с явными command и args. Укажите абсолютные пути к доверенной копии проекта, интерпретатору и отдельной тестовой SQLite. Значения в примере служат заполнителями. Сначала создайте тестовую БД и предоставьте безопасную конфигурацию MODEL ROUTER из доверенного источника.

```json
{
  "mcpServers": {
    "model-router-test": {
      "command": "C:/lab/model-router/.venv/Scripts/python.exe",
      "args": ["-I", "-B", "-X", "utf8", "-c", "import runpy, sys; sys.path.insert(0, sys.argv[1]); runpy.run_module('router_mcp.server', run_name='__main__')", "C:/lab/model-router"],
      "env": {
        "MODEL_ROUTER_DB_PATH": "C:/lab/test-data/router.sqlite",
        "MODEL_ROUTER_MEMORY_DIR": "",
        "MODEL_ROUTER_MEMORY_READ_TASK": "",
        "MODEL_ROUTER_MEMORY_WRITE_DIR": "",
        "MODEL_ROUTER_MEMORY_WRITE_TASK": "",
        "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": ""
      },
      "autoApprove": []
    }
  }
}
```

В проверке через MCP STDIO запустить из другого рабочего каталога и сверить список инструментов. В Cline после отдельного согласования проверить get_router_status, затем тестовые инструменты рекомендаций. Платные инструменты недоступны. Конфигурация MCP подключает инструменты к текущей модели Cline. Механизма автоматической смены модели или передачи ClinePass-токенов этот шаблон не использует.

Источник: [официальная документация Cline MCP](https://docs.cline.bot/mcp/mcp-overview).
