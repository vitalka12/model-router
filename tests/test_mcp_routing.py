"""Stage 06 routing integration tests over MCP STDIO."""

import json
import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from test_mcp_integration import open_mcp_session


class TestMCPRouting(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        self.db_path = Path(directory.name) / "routing.sqlite3"
        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)

        catalog = ProviderCatalog(self.db)

        catalog.add_provider(
            "fixture-provider",
            "Fixture provider",
            "builtin",
        )

        catalog.add_model(
            "fixture-model",
            "fixture-provider",
            "Fixture model",
            "fixture-api",
            "L1",
        )

    async def call(self, session, name, **arguments):
        result = await session.call_tool(name, arguments)

        self.assertFalse(
            result.isError,
            f"{name}: {result}",
        )

        data = getattr(result, "structuredContent", None)

        if data is None:
            for item in result.content:
                raw = getattr(item, "text", None)
                if raw:
                    data = json.loads(raw)
                    break
        self.assertIsInstance(data, dict)
        self.assertFalse(data["paid_requests_allowed"])
        self.assertFalse(data["execution_allowed"])

        return data

    async def route(self, session, task_id="t1", query="pytest"):
        return await self.call(
            session,
            "route_task",
            task_id=task_id,
            query=query,
            input_tokens=1000,
            output_tokens=500,
        )

    async def start(self, session, attempt_id="a1", model=False):
        args = {
            "task_id": "t1",
            "attempt_id": attempt_id,
        }

        if model:
            args.update(
                model_id="fixture-model",
                provider_id="fixture-provider",
            )

        return await self.call(
            session, "start_attempt", **args
        )

    async def fail_attempt(self, session, attempt_id):
        return await self.call(
            session,
            "record_error",
            task_id="t1",
            attempt_id=attempt_id,
            error_type="tool_error",
            message_hash="a" * 64,
        )

    async def test_01_route_task(self):
        async with open_mcp_session(self.db_path) as (s, _):
            result = await self.route(s)

            self.assertEqual(result["task_id"], "t1")
            self.assertEqual(result["complexity_level"], "L3")

            history = await self.call(
                s, "get_task_history", task_id="t1"
            )

            self.assertEqual(history["task"]["status"], "pending")
            self.assertEqual(history["attempts"], [])

    async def test_history_of_missing_task(self):
        async with open_mcp_session(self.db_path) as (session, _):
            history = await self.call(
                session, "get_task_history", task_id="missing"
            )

        self.assertIsNone(history["task"])
        self.assertEqual(history["reason"], "task_not_found")
        self.assertEqual(history["attempts"], [])
        self.assertEqual(history["errors"], [])
        self.assertEqual(history["failed_attempts"], 0)
        self.assertFalse(history["attempts_truncated"])
        self.assertFalse(history["errors_truncated"])

    async def test_history_of_task_without_eligible_model(self):
        async with open_mcp_session(self.db_path) as (session, _):
            route = await self.route(session)
            self.assertEqual(route["reason"], "no_eligible_model")
            self.assertIsNone(route["recommended_model_id"])

            history = await self.call(
                session, "get_task_history", task_id="t1"
            )

        self.assertEqual(history["task"]["task_id"], "t1")
        self.assertEqual(history["task"]["status"], "pending")
        self.assertEqual(history["task"]["complexity_level"], route["complexity_level"])
        self.assertIsNone(history["task"]["recommended_model_id"])
        self.assertEqual(history["attempts"], [])
        self.assertEqual(history["errors"], [])

    async def test_history_shared_by_two_mcp_instances(self):
        async with open_mcp_session(self.db_path) as (writer, _):
            async with open_mcp_session(self.db_path) as (reader, _):
                await self.route(writer)
                await self.start(writer)

                local_history = await self.call(
                    writer, "get_task_history", task_id="t1"
                )
                shared_history = await self.call(
                    reader, "get_task_history", task_id="t1"
                )

        self.assertEqual(shared_history, local_history)
        self.assertEqual(shared_history["task"]["task_id"], "t1")
        self.assertEqual(
            [attempt["attempt_id"] for attempt in shared_history["attempts"]],
            ["a1"],
        )

    async def test_02_task_id_conflict(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            result = await s.call_tool(
                "route_task",
                {
                    "task_id": "t1",
                    "query": "different query",
                    "input_tokens": 1000,
                    "output_tokens": 500,
                },
            )

            self.assertTrue(result.isError)

    async def test_03_invalid_token_bounds(self):
        async with open_mcp_session(self.db_path) as (s, _):
            result = await s.call_tool(
                "route_task",
                {
                    "task_id": "t1",
                    "query": "pytest",
                    "input_tokens": -1,
                    "output_tokens": 500,
                },
            )

            self.assertTrue(result.isError)

    async def test_04_duplicate_attempt(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            first = await self.start(s)
            second = await self.start(s)

            self.assertTrue(first["created"])
            self.assertFalse(second["created"])
            self.assertTrue(second["deduplicated"])

    async def test_05_parallel_attempt_denied(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)
            await self.start(s)

            result = await self.start(s, "a2")

            self.assertFalse(result["created"])
            self.assertEqual(
                result["reason"], "attempt_already_pending"
            )

    async def test_06_error_deduplication(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)
            await self.start(s)

            first = await self.fail_attempt(s, "a1")
            second = await self.fail_attempt(s, "a1")

            self.assertEqual(
                first["error_id"], second["error_id"]
            )

            self.assertTrue(second["deduplicated"])
            self.assertEqual(second["error_count"], 1)

    async def test_07_loop_detection(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            for aid in ("a1", "a2"):
                await self.start(s, aid)
                await self.fail_attempt(s, aid)

            result = await self.call(
                s, "check_loop", task_id="t1"
            )

            self.assertTrue(result["loop_detected"])
            self.assertEqual(result["repeated_attempts"], 2)
            self.assertFalse(result["escalation_required"])

    async def test_08_escalation_and_block(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            for aid in ("a1", "a2", "a3"):
                await self.start(s, aid)
                await self.fail_attempt(s, aid)

            result = await self.call(
                s, "check_escalation", task_id="t1"
            )

            self.assertTrue(result["escalation_required"])
            self.assertEqual(result["recommended_level"], "L4")
            self.assertTrue(result["requires_owner_decision"])

            denied = await self.start(s, "a4")
            self.assertFalse(denied["created"])

            route = await self.route(s)
            self.assertTrue(route["routing_blocked"])
            self.assertIsNone(route["recommended_model_id"])

    async def test_09_success_and_terminal_task(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)
            await self.start(s)

            result = await self.call(
                s,
                "register_success",
                task_id="t1",
                attempt_id="a1",
            )

            self.assertTrue(result["success"])

            route = await self.route(s)
            self.assertTrue(route["routing_blocked"])

            denied = await self.start(s, "a2")
            self.assertFalse(denied["created"])

    async def test_10_history_and_privacy(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s, query="pytest PRIVATE_MARKER")

            for aid in ("a1", "a2"):
                await self.start(s, aid)
                await self.fail_attempt(s, aid)

            result = await self.call(
                s,
                "get_task_history",
                task_id="t1",
                limit=1,
            )

            self.assertEqual(len(result["attempts"]), 1)
            self.assertEqual(len(result["errors"]), 1)
            self.assertTrue(result["attempts_truncated"])
            self.assertTrue(result["errors_truncated"])
            self.assertEqual(result["failed_attempts"], 2)
            self.assertNotIn("PRIVATE_MARKER", str(result))

            with self.db.transaction() as c:
                task = c.execute(
                    """SELECT user_query_hash, user_query_masked
                       FROM tasks WHERE task_id='t1'"""
                ).fetchone()

                self.assertEqual(len(task[0]), 64)
                self.assertIsNone(task[1])

    async def test_11_model_statistics(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            await self.start(s, "a1", model=True)
            await self.fail_attempt(s, "a1")

            await self.start(s, "a2", model=True)

            await self.call(
                s,
                "register_success",
                task_id="t1",
                attempt_id="a2",
            )

            result = await self.call(
                s,
                "get_model_effectiveness",
                model_id="fixture-model",
            )

            self.assertEqual(result["count"], 1)
            self.assertFalse(result["independently_verified"])

            model = result["models"][0]

            self.assertEqual(model["total_attempts"], 2)
            self.assertEqual(model["successful_attempts"], 1)
            self.assertEqual(model["failed_attempts"], 1)
            self.assertEqual(model["success_rate_percent"], 50.0)
            self.assertFalse(model["sufficient_sample"])

    async def test_12_restart_persistence(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)

            for aid in ("a1", "a2", "a3"):
                await self.start(s, aid)
                await self.fail_attempt(s, aid)

        async with open_mcp_session(self.db_path) as (s, _):
            result = await self.call(
                s, "check_loop", task_id="t1"
            )

            self.assertEqual(result["failed_attempts"], 3)
            self.assertTrue(result["routing_blocked"])

    async def test_13_forbidden_tools(self):
        async with open_mcp_session(self.db_path) as (s, _):
            for name in (
                "confirm_approval",
                "execute_approved_request",
                "set_budget",
                "shutdown",
                "unlock_finance",
            ):
                result = await s.call_tool(name, {})
                self.assertTrue(result.isError)

    async def test_14_no_financial_side_effects(self):
        async with open_mcp_session(self.db_path) as (s, _):
            await self.route(s)
            await self.start(s)
            await self.fail_attempt(s, "a1")

            result = await s.call_tool("get_budget", {})

            self.assertFalse(result.isError)

            budget = getattr(result, "structuredContent", None)

            if budget is None:
                for item in result.content:
                    raw = getattr(item, "text", None)
                    if raw:
                        budget = json.loads(raw)
                        break

            self.assertIsInstance(budget, dict)

            self.assertEqual(budget["spent_kopecks"], 0)
            self.assertEqual(budget["reserved_kopecks"], 0)
            self.assertEqual(budget["remaining_kopecks"], 110000)
            self.assertFalse(budget["paid_requests_allowed"])

            with self.db.transaction() as c:
                for table in (
                    "provider_requests",
                    "reservations",
                    "financial_transactions",
                    "approvals",
                ):
                    count = c.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]

                    self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()

