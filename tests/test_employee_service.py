import tempfile
import unittest
from src.employee_service import EmployeeService


class EmployeeServiceTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.service = EmployeeService(d.name)
        self.service.create("cliner24", "anna", "director", models=("m1",), tools=("crm",), budget_kopecks=100)

    def test_01_status_and_disable(self):
        self.assertTrue(self.service.status("cliner24")["agents"])
        self.service.set_active("cliner24", "anna", False)
        self.assertFalse(self.service.status("cliner24")["agents"][0]["active"])

    def test_02_project_isolation(self):
        self.assertEqual(self.service.status("other")["agents"], [])
