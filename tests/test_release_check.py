import tempfile
import unittest
import zipfile
from hashlib import sha256
from pathlib import Path

from src import release_check


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self._write_project()

    def _write_project(self):
        for name in release_check.REQUIRED:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name == "src/database.py":
                path.write_text("SCHEMA_VERSION = 9\n", encoding="utf-8")
            else:
                path.write_text("fixture\n", encoding="utf-8")

    def test_structure_and_schema(self):
        structure = release_check.check_structure(self.root)
        self.assertTrue(structure["ok"])
        self.assertEqual(structure["missing"], [])
        self.assertEqual(structure["forbidden"], [])
        self.assertEqual(release_check.check_schema(self.root),
                         {"ok": True, "expected": 9, "actual": 9})

    def test_missing_and_forbidden_files_fail(self):
        (self.root / "src" / "learning.py").unlink()
        self.assertFalse(release_check.check_structure(self.root)["ok"])
        (self.root / ".env").write_text("SECRET=fixture", encoding="utf-8")
        structure = release_check.check_structure(self.root)
        self.assertFalse(structure["ok"])
        self.assertIn(".env", structure["forbidden"])
        (self.root / "src" / "database.py").write_text("SCHEMA_VERSION = 8\n", encoding="utf-8")
        self.assertFalse(release_check.check_schema(self.root)["ok"])

    def test_archive_crc_and_sidecar(self):
        archive = self.root / "backup_fixture.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("AGENTS.md", "fixture")
        digest = sha256(archive.read_bytes()).hexdigest()
        (self.root / "backup_fixture.zip.sha256").write_text(
            f"{digest}  backup_fixture.zip\n", encoding="ascii",
        )
        result = release_check.check_archive(archive)
        self.assertTrue(result["ok"])
        self.assertEqual(result["entries"], 1)
        self.assertTrue(result["sidecar_match"])
        self.assertTrue(release_check.check_archive(archive, expected_sha=digest)["ok"])
        self.assertFalse(release_check.check_archive(archive, expected_sha="0" * 64)["ok"])
        with self.assertRaises(release_check.ReleaseCheckError):
            release_check.check_archive(self.root / "missing.zip")

    def test_release_report_lists_blocked_acceptance(self):
        report = release_check.release_report(self.root)
        self.assertTrue(report["ok"])
        self.assertEqual(report["local_status"], "READY")
        self.assertEqual(report["acceptance_status"], "PENDING")
        self.assertIn("real billing reconciliation", report["blocked"])
        self.assertIn("independent Windows SIDs and effective ACL acceptance", report["blocked"])

    def test_invalid_root_fails(self):
        with self.assertRaises(release_check.ReleaseCheckError):
            release_check.check_structure(self.root / "missing")


if __name__ == "__main__":
    unittest.main()
