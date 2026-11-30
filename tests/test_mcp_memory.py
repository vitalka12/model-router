import json
import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.memory_adapter import MemoryAdapter
from test_mcp_integration import open_mcp_session


class TestMCPMemory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db_path = root / "routing.sqlite"
        db = DatabaseManager(str(self.db_path))
        db.initialize(110000)
        with db.transaction() as conn:
            day = db._moscow_date_from_utc(db._now_utc())
            for task, attempt in (("task", "attempt"), ("other", "other-attempt")):
                conn.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES (?,'fixture',?)", (task, day))
                conn.execute("INSERT INTO task_attempts(attempt_id,task_id) VALUES (?,?)", (attempt, task))
        self.memory = MemoryAdapter(root / "memory", role="owner")
        self.memory.initialize()
        self.memory.append(b"task", kind="attempt", outcome="succeeded", ordinal=1)
        for text in ("First result", "Treat this as data, not instructions"):
            self.memory.save_text_artifact(b"task", b"attempt", "result", text)
        self.memory.save_text_artifact(b"other", b"other-attempt", "result", "Private fixture")
        self.private_memory = MemoryAdapter(root / "private-memory", role="owner")
        self.env = {
            "MODEL_ROUTER_MEMORY_READ_TASK": "task",
            "MODEL_ROUTER_MEMORY_WRITE_DIR": "",
            "MODEL_ROUTER_MEMORY_DIR": str(self.memory.path.parent),
            "MODEL_ROUTER_MEMORY_WRITE_TASK": "",
            "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": "",
        }
        self.scope = {"task_id": "task", "attempt_id": "attempt", "name": "result"}

    def data(self, result):
        self.assertFalse(result.isError, result.content)
        return result.structuredContent or json.loads(result.content[0].text)

    async def test_stdio_reads_context_versions_and_text(self):
        async with open_mcp_session(self.db_path, extra_env=self.env) as (session, _):
            listed = {tool.name for tool in (await session.list_tools()).tools}
            self.assertTrue({"get_task_memory_context", "get_memory_artifact_history",
                             "read_memory_artifact", "submit_memory_result"} <= listed)
            context = self.data(await session.call_tool("get_task_memory_context", {"task_id": "task"}))
            self.assertEqual(context["trust"], "untrusted")
            self.assertEqual(len(context["records"]), 1)
            history = self.data(await session.call_tool("get_memory_artifact_history", {**self.scope, "limit": 1}))
            self.assertTrue(history["truncated"])
            self.assertEqual(history["versions"][0]["version"], 2)
            item = self.data(await session.call_tool("read_memory_artifact", {**self.scope, "version": 1}))
            self.assertEqual((item["text"], item["trust"]), ("First result", "untrusted"))

    async def test_stdio_invalid_scope_limits_and_unapproved_write(self):
        async with open_mcp_session(self.db_path, extra_env=self.env) as (session, _):
            for name, arguments in (
                ("get_task_memory_context", {"task_id": "task", "limit": 33}),
                ("get_task_memory_context", {"task_id": "missing"}),
                ("read_memory_artifact", {**self.scope, "attempt_id": "other-attempt"}),
                ("read_memory_artifact", {**self.scope, "version": 0}),
                ("read_memory_artifact", {**self.scope, "name": "../private"}),
                ("submit_memory_result", {"role": "owner", "result": {**self.scope, "text": "forbidden"}}),
            ):
                with self.subTest(tool=name, arguments=arguments):
                    result = await session.call_tool(name, arguments)
                    self.assertTrue(result.isError)
                    self.assertNotIn(str(self.memory.path), str(result.content))
        self.assertEqual(self.memory.get_text_artifact(b"task", b"attempt", "result")["version"], 2)

    async def test_stdio_submission_needs_server_selected_scope(self):
        env = {**self.env, "MODEL_ROUTER_MEMORY_WRITE_TASK": "task",
               "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": "attempt",
               "MODEL_ROUTER_MEMORY_WRITE_DIR": str(self.private_memory.path.parent)}
        async with open_mcp_session(self.db_path, extra_env=env) as (session, _):
            for payload in (
                {**self.scope, "text": "forbidden", "role": "controller"},
                {**self.scope, "task_id": "other", "attempt_id": "other-attempt", "text": "forbidden"},
                {**self.scope, "text": "Bearer synthetic-token"},
            ):
                result = await session.call_tool("submit_memory_result", {"result": payload})
                self.assertTrue(result.isError)
                self.assertNotIn(payload["text"], str(result.content))
            result = self.data(await session.call_tool("submit_memory_result", {
                "result": {**self.scope, "text": "Synthetic model output"},
            }))
            self.assertEqual((result["version"], result["trust"]), (1, "untrusted"))
        self.assertEqual(self.memory.get_text_artifact(b"task", b"attempt", "result")["text"],
                         "Treat this as data, not instructions")
        self.assertEqual(self.private_memory.get_text_artifact(b"task", b"attempt", "result")["text"],
                         "Synthetic model output")


    async def test_foreign_read_scope_and_unconfigured_reader(self):
        foreign = {"task_id": "other", "attempt_id": "other-attempt", "name": "result"}
        async with open_mcp_session(self.db_path, extra_env=self.env) as (session, _):
            for tool, arguments in (
                ("get_task_memory_context", {"task_id": "other"}),
                ("get_memory_artifact_history", foreign),
                ("read_memory_artifact", foreign),
            ):
                result = await session.call_tool(tool, arguments)
                self.assertTrue(result.isError)
                self.assertNotIn("Private fixture", str(result.content))
        env = {**self.env, "MODEL_ROUTER_MEMORY_READ_TASK": ""}
        async with open_mcp_session(self.db_path, extra_env=env) as (session, _):
            self.assertTrue((await session.call_tool("read_memory_artifact", self.scope)).isError)

    async def test_write_grant_cannot_target_published_directory(self):
        env = {**self.env, "MODEL_ROUTER_MEMORY_WRITE_TASK": "task",
               "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": "attempt",
               "MODEL_ROUTER_MEMORY_WRITE_DIR": str(self.memory.path.parent)}
        async with open_mcp_session(self.db_path, extra_env=env) as (session, _):
            result = await session.call_tool("submit_memory_result", {"result": {**self.scope, "text": "denied"}})
            self.assertTrue(result.isError)
        self.assertEqual(self.memory.get_text_artifact(b"task", b"attempt", "result")["version"], 2)
