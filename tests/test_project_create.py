import contextlib
import io
import json
import tempfile
import unittest

from scripts.project_create import main
from src.project_service import ProjectService


class ProjectCreateCliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def run_cli(self, *argv):
        standard_out, standard_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(standard_out), \
                contextlib.redirect_stderr(standard_err):
            code = main(["--integration-dir", self.directory, *argv])
        return code, standard_out.getvalue(), standard_err.getvalue()

    def test_01_create_rotate_and_status(self):
        code, out, err = self.run_cli(
            "--project-id", "cliner24", "--name", "CLINER24.RU",
            "--scopes", "status.read,catalog.read", "--budget-kopecks", "500")
        self.assertEqual(code, 0)
        created = json.loads(out)
        self.assertEqual(created["project_id"], "cliner24")
        self.assertGreaterEqual(len(created["secret"]), 32)
        self.assertNotIn("secret", err)
        self.assertTrue(ProjectService(self.directory).check("cliner24")["connected"])

        code, out, _ = self.run_cli("--status")
        self.assertEqual(code, 0)
        rows = json.loads(out)["projects"]
        self.assertEqual(rows[0]["project_id"], "cliner24")
        self.assertNotIn("secret", rows[0])

        code, out, _ = self.run_cli("--project-id", "cliner24", "--rotate")
        self.assertEqual(code, 0)
        self.assertNotEqual(json.loads(out)["secret"], created["secret"])

    def test_02_invalid_project_is_refused(self):
        code, out, err = self.run_cli("--project-id", "Bad Id", "--name", "Bad")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Project refused", err)
        code, _, _ = self.run_cli("--project-id", "missing", "--rotate")
        self.assertEqual(code, 2)

    def test_03_secret_is_not_written_to_disk_in_clear(self):
        code, out, _ = self.run_cli(
            "--project-id", "cliner24", "--name", "CLINER24.RU")
        self.assertEqual(code, 0)
        secret = json.loads(out)["secret"].encode()
        for path in self._files():
            self.assertNotIn(secret, path.read_bytes())

    def _files(self):
        from pathlib import Path

        return [p for p in Path(self.directory).rglob("*") if p.is_file()]


if __name__ == "__main__":
    unittest.main()
