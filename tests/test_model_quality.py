import sqlite3
import unittest

import test_controller_executor_integration as integration
from src.controller_service import ControllerService
from src.ipc_protocol import ProtocolError, encode_message


class ModelQualityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = integration.ControllerExecutorIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.free_fixture()
        self.service = ControllerService(self.fixture.gateway)
        self.db = self.fixture.db
        now = self.db._now_utc().isoformat()
        with self.db.transaction() as conn:
            conn.execute("""UPDATE task_attempts SET started_at_utc=?,finished_at_utc=?,status='success'
                            WHERE attempt_id='free-attempt'""", (now, now))

    def test_observations_are_separated_and_cannot_redirect_routing(self):
        kwargs = {"task_id": "free-task", "tokens": (8, 8, 0, 0, 0), "complexity_level": "L1"}
        before = self.service.recommend_trusted("Synthetic", **kwargs)
        evaluation = {"category": "programming", "metrics": {"correctness": 94, "input_tokens": 11}}
        self.assertTrue(self.service.record_quality_observation("free-attempt", source="synthetic", **evaluation))
        self.assertFalse(self.service.record_quality_observation("free-attempt", source="synthetic", **evaluation))
        self.assertTrue(self.service.record_quality_observation("free-attempt", source="expert",
                         category="programming", metrics={"correctness": 75}))
        after = self.service.recommend_trusted("Synthetic", **kwargs)
        self.assertEqual(before["recommended_model_id"], after["recommended_model_id"])
        self.assertEqual(before["estimated_cost_kopecks"], after["estimated_cost_kopecks"])
        records = after["quality_observations"]
        self.assertEqual({item["source"] for item in records}, {"synthetic", "expert"})
        self.assertTrue(all(item["observations"] == 1 and item["correctness"] == "UNKNOWN" for item in records))
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT DISTINCT model_id FROM model_quality_observations").fetchone()[0], "model")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE model_quality_observations SET category='forged'")

    def test_conflicting_and_untrusted_evidence_is_rejected(self):
        self.service.record_quality_observation("free-attempt", source="automatic",
                                               category="tools", metrics={"errors": 1})
        with self.assertRaises(ValueError):
            self.service.record_quality_observation("free-attempt", source="automatic",
                                                   category="tools", metrics={"errors": 0})
        with self.assertRaises(ValueError):
            self.service.record_quality_observation("free-attempt", source="owner",
                                                   category="tools", metrics={"cost_kopecks": 1})
        with self.assertRaises(TypeError):
            self.service.record_quality_observation("free-attempt", source="expert", category="tools",
                                                   metrics={}, model_id="forged")
        with self.assertRaises(ProtocolError):
            encode_message("record_quality_observation", {"attempt_id": "free-attempt"})

    def test_comparison_keeps_categories_sources_and_kopecks_separate(self):
        from src.model_quality import ModelQuality
        store = ModelQuality(self.db)
        store.record("free-attempt", source="synthetic", category="writing",
                     metrics={"correctness": 80, "cost_kopecks": 9, "rerun_required": True})
        store.record("free-attempt", source="expert", category="writing", metrics={"correctness": 70})
        self.assertEqual(store.compare("programming"), [])
        rows = {row["source"]: row for row in store.compare("writing")}
        self.assertEqual(rows["synthetic"]["metrics"]["cost_kopecks"], {"sum": 9, "count": 1})
        self.assertEqual(rows["expert"]["metrics"]["cost_kopecks"], {"sum": 0, "count": 0})
        self.assertEqual(rows["synthetic"]["metrics"]["rerun_required"], {"sum": 1, "count": 1})
        self.assertEqual(rows["expert"]["sample_state"], "UNKNOWN")
