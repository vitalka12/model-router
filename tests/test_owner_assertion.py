"""Owner assertions: binding, expiry, tamper and single-use replay."""

import tempfile
import unittest

from src.owner_assertion import OwnerAssertionError, OwnerAuthority


class OwnerAssertionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = [1000]
        self.authority = OwnerAuthority(directory.name, clock=lambda: self.clock[0])
        self.authority.initialize()

    def test_01_action_and_parameters_are_bound(self):
        params = {"agent_id": "anna", "budget_kopecks": 500}
        token = self.authority.issue("cliner24", "set_budget", params)
        self.assertTrue(self.authority.verify(token, "cliner24", "set_budget", params))
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(token, "other", "set_budget", params)
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(token, "cliner24", "assign_model", params)
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(token, "cliner24", "set_budget",
                                  {"agent_id": "anna", "budget_kopecks": 1})

    def test_02_expiry(self):
        token = self.authority.issue("cliner24", "stop_employee",
                                     {"agent_id": "anna"}, ttl_seconds=30)
        self.clock[0] += 31
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(token, "cliner24", "stop_employee",
                                  {"agent_id": "anna"})

    def test_03_tamper_and_replay(self):
        params = {"agent_id": "anna"}
        token = self.authority.issue("cliner24", "stop_employee", params)
        payload, signature = token.rsplit(".", 1)
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(payload + "." + "0" * 64, "cliner24",
                                  "stop_employee", params)
        self.assertTrue(self.authority.verify(token, "cliner24",
                                              "stop_employee", params))
        with self.assertRaises(OwnerAssertionError):
            self.authority.verify(token, "cliner24", "stop_employee", params)

    def test_04_unknown_action(self):
        with self.assertRaises(OwnerAssertionError):
            self.authority.issue("cliner24", "drop_database", {})


if __name__ == "__main__":
    unittest.main()
