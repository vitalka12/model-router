"""MCP-сервер MODEL ROUTER через STDIO (официальный SDK FastMCP).

Служебные логи направляются в stderr. stdout зарезервирован для JSON-RPC ответов.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from src.database import DatabaseManager
from src.finance import FinanceController

from mcp.server.fastmcp import FastMCP

from router_mcp.config import RouterConfig, CONFIG_PATH
from router_mcp.tools import make_tools

# Настройка логирования только в stderr, кодировка UTF-8
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [model-router] %(message)s",
    encoding="utf-8",
)
logger = logging.getLogger("model-router")

config = RouterConfig.load(CONFIG_PATH)
mcp = FastMCP(config.name)


def _register_presence():
    directory = os.environ.get("MODEL_ROUTER_AGENT_REGISTRY_DIR")
    if not directory:
        return
    try:
        import atexit
        from src.agent_registry import AgentRegistry
        registry = AgentRegistry(directory)
        registry.initialize()
        agent_id = "model-router-mcp-" + str(os.getpid())
        db_path = os.environ.get(
            "MODEL_ROUTER_DB_PATH",
            str(Path(__file__).resolve().parents[1] / "data" / "router.sqlite3"),
        )
        registry.register(
            agent_id, "router", "mcp",
            capabilities=("route", "budget", "catalog", "memory", "queue", "analytics"),
            pid=os.getpid(), transport="stdio", db_path=db_path, ttl_seconds=3600,
        )
        atexit.register(lambda: registry.unregister(agent_id))
    except Exception:
        logger.warning("Agent presence registration unavailable")


_register_presence()

_db = DatabaseManager(os.environ.get("MODEL_ROUTER_DB_PATH", str(Path(__file__).resolve().parents[1] / "data" / "router.sqlite3")))
_finance = FinanceController(_db, config.daily_limit_kopecks)
_tools = make_tools(config, _finance)

from router_mcp.routing_tools import register_routing_tools

register_routing_tools(mcp, config, _finance)

from router_mcp.coordination_tools import register_coordination_tools

register_coordination_tools(
    mcp,
    os.environ.get("MODEL_ROUTER_AGENT_REGISTRY_DIR")
    or str(Path(__file__).resolve().parents[1] / "data" / "agents"),
    default_agent_id=os.environ.get("MODEL_ROUTER_AGENT_ID"),
)

from router_mcp.memory_tools import register_memory_tools

_memory_task = os.environ.get("MODEL_ROUTER_MEMORY_WRITE_TASK")
_memory_attempt = os.environ.get("MODEL_ROUTER_MEMORY_WRITE_ATTEMPT")
register_memory_tools(
    mcp, _db, os.environ.get("MODEL_ROUTER_MEMORY_DIR"),
    read_task=os.environ.get("MODEL_ROUTER_MEMORY_READ_TASK"),
    write_directory=os.environ.get("MODEL_ROUTER_MEMORY_WRITE_DIR"),
    submission_scope=(_memory_task, _memory_attempt) if _memory_task and _memory_attempt else None,
)


@mcp.tool()
def get_router_status() -> dict:
    """Вернуть текущее состояние маршрутизатора, бюджет и флаги."""
    return _tools["get_router_status"]()


@mcp.tool()
def list_models(complexity_level: str | None = None) -> dict:
    """Список моделей. При указании complexity_level (L1..L5) фильтрует по уровню."""
    return _tools["list_models"](complexity_level=complexity_level)


@mcp.tool()
def get_budget() -> dict:
    """Вернуть дневной бюджет и остаток (в копейках). Реальные платные запросы запрещены."""
    return _tools["get_budget"]()


@mcp.tool()
def list_providers() -> dict:
    return _tools["list_providers"]()

@mcp.tool()
def get_provider_info(provider_id: str) -> dict:
    return _tools["get_provider_info"](provider_id)

@mcp.tool()
def get_model_info(model_id: str) -> dict:
    return _tools["get_model_info"](model_id)

@mcp.tool()
def estimate_request_cost(model_id: str, input_tokens: int, output_tokens: int,
                          cache_read_tokens: int = 0, cache_write_tokens: int = 0,
                          reasoning_tokens: int = 0) -> dict:
    """Offline estimate only. Token bounds must be non-overlapping billing categories."""
    return _tools["estimate_request_cost"](model_id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens)


def main() -> None:
    logger.info("MCP server %s v%s initialized", config.name, config.version)
    mcp.run()


if __name__ == "__main__":
    main()

