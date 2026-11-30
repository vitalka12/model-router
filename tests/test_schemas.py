"""Тесты базовых схем провайдеров, моделей и задач."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from router_mcp.schemas import (
    ProviderSchema,
    ModelSchema,
    TaskSchema,
    AttemptSchema,
    ErrorEventSchema,
    validate_provider,
    validate_model,
    validate_task,
    VALID_LEVELS,
    VALID_PROTOCOLS,
)


class TestSchemas(unittest.TestCase):
    def test_provider_schema(self):
        p = ProviderSchema(
            id="test-provider",
            name="Test Provider",
            protocol="openai_compatible",
            base_url="http://127.0.0.1:8000",
            is_active=True,
            priority=1,
            daily_limit_kopecks=0,
            individual_limit_kopecks=0,
            backup_provider_id=None,
            verified=False,
        )
        self.assertEqual(p.id, "test-provider")
        self.assertEqual(p.protocol, "openai_compatible")

    def test_model_schema(self):
        m = ModelSchema(
            id="test-model",
            provider_id="test-provider",
            name="Test Model",
            complexity_level="L3",
            cost_per_unit_kopecks=0,
            context_window_tokens=32768,
            verified=False,
        )
        self.assertEqual(m.complexity_level, "L3")
        self.assertIn(m.complexity_level, VALID_LEVELS)

    def test_validate_provider_valid(self):
        errors = validate_provider({
            "id": "p1",
            "name": "P1",
            "protocol": "ollama",
            "is_active": True,
            "priority": 1,
        })
        self.assertEqual(errors, [])

    def test_validate_provider_invalid_protocol(self):
        errors = validate_provider({
            "id": "p1",
            "name": "P1",
            "protocol": "unknown_protocol",
            "is_active": True,
            "priority": 1,
        })
        self.assertGreater(len(errors), 0)

    def test_validate_model_valid(self):
        errors = validate_model({
            "id": "m1",
            "provider_id": "p1",
            "name": "M1",
            "complexity_level": "L5",
        })
        self.assertEqual(errors, [])

    def test_validate_model_invalid_level(self):
        errors = validate_model({
            "id": "m1",
            "provider_id": "p1",
            "name": "M1",
            "complexity_level": "L99",
        })
        self.assertGreater(len(errors), 0)

    def test_validate_task_valid(self):
        errors = validate_task({
            "task_id": "t1",
            "user_query": "hello",
            "status": "pending",
        })
        self.assertEqual(errors, [])

    def test_validate_task_missing_fields(self):
        errors = validate_task({})
        self.assertGreater(len(errors), 0)

    def test_valid_levels(self):
        self.assertEqual(VALID_LEVELS, {"L1", "L2", "L3", "L4", "L5"})

    def test_valid_protocols(self):
        self.assertIn("openai_compatible", VALID_PROTOCOLS)
        self.assertIn("anthropic_messages", VALID_PROTOCOLS)
        self.assertIn("google_gemini", VALID_PROTOCOLS)
        self.assertIn("ollama", VALID_PROTOCOLS)
        self.assertIn("builtin", VALID_PROTOCOLS)


if __name__ == "__main__":
    unittest.main()