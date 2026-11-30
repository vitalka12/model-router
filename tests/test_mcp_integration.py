
"""Интеграционные тесты MCP-сервера через STDIO."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def open_mcp_session(db_path, *, extra_env=None):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-X", "utf8", "-m", "router_mcp.server"],
        cwd=str(PROJECT_ROOT),
        env={**os.environ, "MODEL_ROUTER_DB_PATH": str(db_path), **(extra_env or {})},
    )

    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                yield session, initialized


class TestMCPIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "test.sqlite3"
        DatabaseManager(str(self.db_path)).initialize(110000)
        cat = ProviderCatalog(DatabaseManager(str(self.db_path)))
        cat.add_provider("fixture-provider", "Fixture provider", "builtin")
        cat.add_model("fixture-model", "fixture-provider", "Fixture model", "fixture-api", "L1")


    def _extract_content(self, result) -> dict:
        self.assertIsNotNone(result)
        self.assertFalse(
            result.isError,
            f"MCP tool error: {result}",
        )

        structured = getattr(result, "structuredContent", None)

        if structured is not None:
            self.assertIsInstance(structured, dict)
            return structured

        for item in result.content:
            text = getattr(item, "text", None)

            if text:
                data = json.loads(text)
                self.assertIsInstance(data, dict)
                return data

        self.fail("MCP response contains no structured data")

    async def test_cline_stdio_command_from_another_directory(self):
        directory = str(self.db_path.parent)
        bootstrap = "import runpy, sys; sys.path.insert(0, sys.argv[1]); runpy.run_module('router_mcp.server', run_name='__main__')"
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", "-X", "utf8", "-c", bootstrap, str(PROJECT_ROOT)],
            cwd=directory,
            env={**os.environ, "MODEL_ROUTER_DB_PATH": str(self.db_path),
                 "MODEL_ROUTER_MEMORY_WRITE_TASK": "", "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": ""},
        )
        async with asyncio.timeout(30):
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertIn("get_router_status", tools)
                    self.assertIn("get_task_memory_context", tools)
                    self.assertFalse({"confirm_approval", "execute_approved_request", "unlock_finance"} & tools)
                    status = self._extract_content(await session.call_tool("get_router_status", {}))
                    self.assertFalse(status["paid_requests_allowed"])

    async def test_mcp_initialization(self):
        async with open_mcp_session(self.db_path) as (session, initialized):
            self.assertIsNotNone(session)
            self.assertIsNotNone(initialized)
            self.assertTrue(initialized.protocolVersion)
            self.assertEqual(
                initialized.serverInfo.name,
                "model-router",
            )

    async def test_tools_list_contains_coordination_tools(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.list_tools()

            self.assertEqual(
                {tool.name for tool in result.tools},
                {
                    "get_router_status",
                    "list_models",
                    "get_budget",
                    "list_providers",
                    "get_provider_info",
                    "get_model_info",
                    "estimate_request_cost",
                    "route_task",
                    "start_attempt",
                    "record_error",
                    "check_loop",
                    "check_escalation",
                    "register_success",
                    "get_task_history",
                    "get_model_effectiveness",
                    "get_task_memory_context",
                    "get_memory_artifact_history",
                    "read_memory_artifact",
                    "submit_memory_result",
                    "assign_agent_task",
                    "claim_agent_task",
                    "complete_agent_task",
                    "fail_agent_task",
                    "list_agent_tasks",
                },
            )

            self.assertEqual(len(result.tools), 24)

            for tool in result.tools:
                self.assertIsInstance(tool.inputSchema, dict)

    async def test_get_router_status(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool(
                "get_router_status", {}
            )
            data = self._extract_content(result)

            self.assertEqual(
                data["name"], "model-router"
            )
            self.assertEqual(data["status"], "running")
            self.assertEqual(data["daily_limit_kopecks"], 110000)
            self.assertFalse(data["paid_requests_allowed"])
            self.assertTrue(data["required_for_paid"])
            self.assertFalse(data["unknown_cost_allowed"])
            self.assertEqual(data["local_panel_host"], "127.0.0.1")

    async def test_list_models_all(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool("list_models", {})
            data = self._extract_content(result)

            self.assertGreaterEqual(data["count"], 1)
            self.assertEqual(data["count"], len(data["models"]))

            for model in data["models"]:
                self.assertIn("id", model)
                self.assertIn("name", model)
                self.assertIn("complexity_level", model)
                self.assertIn("verified", model)
                self.assertIn(
                    model["complexity_level"],
                    {"L1", "L2", "L3", "L4", "L5"},
                )

    async def test_list_models_filter_l1(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool(
                "list_models",
                {"complexity_level": "L1"},
            )
            data = self._extract_content(result)

            self.assertGreaterEqual(data["count"], 1)
            self.assertEqual(data["count"], len(data["models"]))

            for model in data["models"]:
                self.assertEqual(
                    model["complexity_level"], "L1"
                )

    async def test_list_models_filter_nonexistent_level(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool(
                "list_models",
                {"complexity_level": "L99"},
            )
            data = self._extract_content(result)

            self.assertEqual(data["count"], 0)
            self.assertEqual(data["models"], [])

    async def test_get_budget(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool("get_budget", {})
            data = self._extract_content(result)

            self.assertEqual(data["daily_limit_kopecks"], 110000)
            self.assertEqual(data["spent_kopecks"], 0)
            self.assertEqual(data["reserved_kopecks"], 0)
            self.assertEqual(data["remaining_kopecks"], 110000)
            self.assertEqual(data["timezone"], "Europe/Moscow")
            self.assertFalse(data["paid_requests_allowed"])
            self.assertTrue(data["recovery"]["healthy"])

    async def test_unknown_tool_returns_error(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool(
                "nonexistent_tool", {}
            )
            self.assertTrue(result.isError)

    async def test_invalid_parameter_type(self):
        async with open_mcp_session(self.db_path) as (session, _):
            result = await session.call_tool(
                "list_models",
                {"complexity_level": 123},
            )
            self.assertTrue(result.isError)

    async def test_stdout_cleanliness(self):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "router_mcp.server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(PROJECT_ROOT),
            env={**os.environ, "MODEL_ROUTER_DB_PATH": str(self.db_path)},
        )

        stderr_task = asyncio.create_task(proc.stderr.read())
        messages = []

        async def send(message):
            payload = (
                json.dumps(message, ensure_ascii=False) + "\n"
            ).encode("utf-8")

            proc.stdin.write(payload)
            await proc.stdin.drain()

        def parse_line(raw):
            self.assertTrue(raw, "Empty MCP response")

            message = json.loads(raw.decode("utf-8"))

            self.assertIsInstance(message, dict)
            self.assertEqual(message.get("jsonrpc"), "2.0")

            if "method" in message:
                self.assertIsInstance(message["method"], str)
            else:
                self.assertIn("id", message)
                self.assertNotEqual(
                    "result" in message,
                    "error" in message,
                )

            messages.append(message)
            return message

        async def receive(response_id):
            async with asyncio.timeout(15):
                while True:
                    raw = await proc.stdout.readline()
                    message = parse_line(raw)

                    if message.get("id") == response_id:
                        self.assertIn("result", message)
                        return message["result"]

        try:
            async with asyncio.timeout(30):
                await send({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {
                            "name": "stdout-test",
                            "version": "1.0",
                        },
                    },
                })

                initialized = await receive(1)
                self.assertIn("protocolVersion", initialized)

                await send({
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                })

                await send({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/list",
                    "params": {},
                })

                tools = await receive(2)
                self.assertEqual(len(tools["tools"]), 24)

                await send({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "get_budget",
                        "arguments": {},
                    },
                })

                result = await receive(3)
                self.assertFalse(result.get("isError", False))

                proc.stdin.close()
                await proc.stdin.wait_closed()

                remaining = await proc.stdout.read()

                for raw in remaining.splitlines():
                    parse_line(raw)

                await proc.wait()

                stderr = await stderr_task

                self.assertEqual(
                    proc.returncode,
                    0,
                    stderr.decode("utf-8", errors="replace"),
                )

                self.assertGreaterEqual(len(messages), 3)

        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

            await proc.wait()

            if not stderr_task.done():
                stderr_task.cancel()

            await asyncio.gather(
                stderr_task,
                return_exceptions=True,
            )


if __name__ == "__main__":
    unittest.main()


