import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path

from src.mcp_installer import InstallerError, McpInstaller


class InstallerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / "project"
        self.home = self.root / "home"
        self.appdata = self.root / "appdata"
        self.project.mkdir()
        self.home.mkdir()
        self.cline = (
            self.appdata / "Code" / "User" / "globalStorage"
            / "saoudrizwan.claude-dev" / "settings"
        )
        self.cline.mkdir(parents=True)
        (self.home / ".codex").mkdir()
        (self.home / ".claude.json").write_text(
            json.dumps({"numStartups": 7, "oauthAccount": {"x": 1}}), encoding="utf-8"
        )
        self.python = self.root / "venv" / "python.exe"
        self.installer = McpInstaller(
            self.project, home=self.home, appdata=self.appdata,
            python_executable=self.python,
            db_path=self.project / "data" / "router.sqlite3",
            registry_directory=self.project / "data" / "agents",
            clock=lambda: 1000,
        )

    def test_01_status_detects_all_targets(self):
        status = self.installer.status()
        targets = {target["id"]: target for target in status["targets"]}
        self.assertEqual(set(targets), {"claude-project", "claude-user", "cline", "codex"})
        self.assertEqual(status["detected"], 4)
        self.assertEqual(status["installed"], 0)
        self.assertTrue(targets["cline"]["default"])
        self.assertFalse(targets["claude-user"]["default"])
        self.assertFalse(status["execution_allowed"])
        self.assertFalse(status["paid_requests_allowed"])
        self.assertEqual(status["server"]["args"], ["-m", "router_mcp.server"])
        self.assertEqual(
            status["server"]["env"]["MODEL_ROUTER_AGENT_REGISTRY_DIR"],
            str(self.project / "data" / "agents"),
        )

    def test_02_apply_requires_owner_confirmation(self):
        with self.assertRaises(InstallerError):
            self.installer.apply(["cline"])
        self.assertFalse((self.cline / "cline_mcp_settings.json").exists())

    def test_03_apply_writes_all_selected_configs(self):
        result = self.installer.apply(
            ["claude-project", "claude-user", "cline", "codex"], confirmed=True
        )
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["installed"], 4)

        project = json.loads((self.project / ".mcp.json").read_text(encoding="utf-8"))
        entry = project["mcpServers"]["model-router"]
        self.assertEqual(entry["type"], "stdio")
        self.assertEqual(entry["command"], str(self.python))
        self.assertEqual(entry["args"], ["-m", "router_mcp.server"])
        self.assertEqual(entry["env"]["MODEL_ROUTER_AGENT_ID"], "claude-code")

        user = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(user["numStartups"], 7)
        self.assertIn("model-router", user["mcpServers"])

        cline = json.loads((self.cline / "cline_mcp_settings.json").read_text(encoding="utf-8"))
        self.assertFalse(cline["mcpServers"]["model-router"]["disabled"])
        self.assertEqual(cline["mcpServers"]["model-router"]["autoApprove"], [])
        self.assertEqual(
            cline["mcpServers"]["model-router"]["env"]["MODEL_ROUTER_AGENT_ID"],
            "cline-vscode",
        )

        text = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        parsed = tomllib.loads(text)
        self.assertEqual(
            parsed["mcp_servers"]["model-router"]["args"],
            ["-m", "router_mcp.server"],
        )
        self.assertEqual(
            parsed["mcp_servers"]["model-router"]["env"]["MODEL_ROUTER_DB_PATH"],
            str(self.project / "data" / "router.sqlite3"),
        )
        self.assertEqual(self.installer.status()["installed"], 4)

    def test_04_apply_is_idempotent_and_makes_backups(self):
        self.installer.apply(["codex"], confirmed=True)
        first = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        result = self.installer.apply(["codex"], confirmed=True)
        second = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertEqual(first, second)
        self.assertEqual(second.count(">>> model-router"), 1)
        self.assertIsNotNone(result["results"][0]["backup"])
        self.assertTrue(Path(result["results"][0]["backup"]).is_file())

    def test_05_invalid_json_is_not_overwritten(self):
        broken = self.home / ".claude.json"
        broken.write_text("{not json", encoding="utf-8")
        status = self.installer.status()
        target = {item["id"]: item for item in status["targets"]}["claude-user"]
        self.assertFalse(target["valid"])
        result = self.installer.apply(["claude-user"], confirmed=True)
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertEqual(broken.read_text(encoding="utf-8"), "{not json")

    def test_06_remove_keeps_unrelated_settings(self):
        self.installer.apply(["claude-project", "claude-user", "codex"], confirmed=True)
        result = self.installer.remove(
            ["claude-project", "claude-user", "codex"], confirmed=True
        )
        self.assertEqual(result["removed"], 3)
        project = json.loads((self.project / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(project["mcpServers"], {})
        user = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(user, {"numStartups": 7, "oauthAccount": {"x": 1},
                                "mcpServers": {}})
        text = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertNotIn("model-router", text)
        self.assertEqual(self.installer.status()["installed"], 0)

    def test_07_unknown_target_and_absent_agents(self):
        with self.assertRaises(InstallerError):
            self.installer.apply(["../../etc/passwd"], confirmed=True)
        other = self.root / "empty-home"
        other.mkdir()
        installer = McpInstaller(
            self.project, home=other, appdata=self.root / "empty-appdata",
            python_executable=self.python,
        )
        status = installer.status()
        detected = {item["id"]: item["detected"] for item in status["targets"]}
        self.assertFalse(detected["cline"])
        self.assertFalse(detected["codex"])
        result = installer.apply(["cline", "codex", "claude-project"], confirmed=True)
        statuses = {item["id"]: item["status"] for item in result["results"]}
        self.assertEqual(statuses["cline"], "not_detected")
        self.assertEqual(statuses["codex"], "not_detected")
        self.assertEqual(statuses["claude-project"], "installed")

    def test_08_default_selection_skips_optional_user_config(self):
        result = self.installer.apply(confirmed=True)
        ids = [item["id"] for item in result["results"]]
        self.assertIn("claude-project", ids)
        self.assertIn("cline", ids)
        self.assertIn("codex", ids)
        self.assertNotIn("claude-user", ids)
        self.assertNotIn("mcpServers", json.loads(
            (self.home / ".claude.json").read_text(encoding="utf-8")
        ))

    def test_10_existing_unmanaged_codex_entry_is_preserved(self):
        config = self.home / ".codex" / "config.toml"
        original = (
            '[mcp_servers.model-router]\n'
            'command = "C:/other/python.exe"\n'
            'args = ["-m", "router_mcp.server"]\n'
        )
        config.write_text(original, encoding="utf-8")
        target = {item["id"]: item for item in self.installer.status()["targets"]}["codex"]
        self.assertTrue(target["installed"])
        self.assertFalse(target["managed"])
        result = self.installer.apply(["codex"], confirmed=True)
        self.assertEqual(result["results"][0]["status"], "already_configured")
        self.assertEqual(config.read_text(encoding="utf-8"), original)
        result = self.installer.remove(["codex"], confirmed=True)
        self.assertEqual(result["results"][0]["status"], "unmanaged_entry")
        self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_11_invalid_toml_is_not_overwritten(self):
        config = self.home / ".codex" / "config.toml"
        config.write_text("not = [valid\n", encoding="utf-8")
        target = {item["id"]: item for item in self.installer.status()["targets"]}["codex"]
        self.assertFalse(target["valid"])
        result = self.installer.apply(["codex"], confirmed=True)
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertEqual(config.read_text(encoding="utf-8"), "not = [valid\n")

    def test_09_corrupted_managed_block_is_refused(self):
        config = self.home / ".codex" / "config.toml"
        config.write_text(
            "# >>> model-router MCP (managed by MODEL ROUTER panel) >>>\nfoo = 1\n",
            encoding="utf-8",
        )
        target = {item["id"]: item for item in self.installer.status()["targets"]}["codex"]
        self.assertFalse(target["valid"])
        result = self.installer.apply(["codex"], confirmed=True)
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertIn("foo = 1", config.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
