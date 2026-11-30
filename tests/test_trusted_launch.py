import hashlib
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.database import DatabaseManager
from src.trusted_launch import LabRun, PIN_ACCESS, clean_environment, duplicate_controller_pin, verify_release


def _observe_pin(conn):
    import win32api
    import win32process

    handle = conn.recv()
    try:
        conn.send((win32process.GetProcessId(handle), win32api.GetHandleInformation(handle)))
    finally:
        win32api.CloseHandle(handle)
        conn.close()


class TrustedLaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = self.root / "runtime"
        for item in ("python", "app/src", "app/config", "deps/pywin32_system32"):
            (self.runtime / item).mkdir(parents=True)
        self.manifest = {}
        for item in ("python/python.exe", "python/python312.dll", "python/python312.zip",
                     "app/src/trusted_role.py", "app/config/config.yaml",
                     "deps/trusted.py", "deps/pywin32_system32/native.dll"):
            data = item.encode()
            (self.runtime / item).write_bytes(data)
            self.manifest[item] = hashlib.sha256(data).hexdigest()

    def test_manifest_rejects_changed_and_unlisted_runtime_files(self):
        self.assertEqual(verify_release(self.runtime, self.manifest), self.runtime)
        extra = self.runtime / "deps/unknown.pth"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "Unapproved"):
            verify_release(self.runtime, self.manifest)
        extra.unlink()
        redirect = b"../../external"
        (self.runtime / "python/python312._pth").write_bytes(redirect)
        with self.assertRaisesRegex(ValueError, "escapes release"):
            verify_release(self.runtime, {**self.manifest, "python/python312._pth": hashlib.sha256(redirect).hexdigest()})
        (self.runtime / "python/python312._pth").unlink()
        (self.runtime / "app/config/config.yaml").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            verify_release(self.runtime, self.manifest)

    def test_runtime_rejects_hardlinked_dependency(self):
        outside = self.root / "writable.py"
        (self.runtime / "deps/trusted.py").rename(outside)
        os.link(outside, self.runtime / "deps/trusted.py")
        with self.assertRaisesRegex(ValueError, "unlinked file"):
            verify_release(self.runtime, self.manifest)

    def test_launch_environment_ignores_inherited_overrides(self):
        system = self.root / "Windows" / "System32"
        system.mkdir(parents=True)
        with patch.dict(os.environ, {"PYTHONPATH": "untrusted", "MODEL_ROUTER_DB_PATH": "wrong", "PATH": "override"}):
            env = clean_environment(system, self.runtime / "python")
        self.assertEqual(set(env), {"WINDIR", "SystemRoot", "PATH"})
        self.assertEqual(env["PATH"].split(os.pathsep), [str(system), str(self.runtime / "python")])

    def test_distinct_roles_required_before_process_launch(self):
        with self.assertRaisesRegex(PermissionError, "Four distinct"):
            LabRun().start(self.root, {}, {}, {}, {})

    def test_parent_duplicates_only_minimum_rights_into_recipient(self):
        handle = Mock()
        handle.Detach.return_value = 321
        with patch("win32api.GetCurrentProcess", return_value=100), patch(
            "win32api.DuplicateHandle", return_value=handle
        ) as duplicate:
            self.assertEqual(duplicate_controller_pin(200, 300), 321)
        duplicate.assert_called_once_with(100, 200, 300, PIN_ACCESS, False, 0)

    def test_real_child_receives_noninheritable_controller_pin(self):
        import win32api

        ctx = multiprocessing.get_context("spawn")
        local, remote = ctx.Pipe()
        child = ctx.Process(target=_observe_pin, args=(remote,))
        child.start()
        remote.close()
        try:
            target = win32api.OpenProcess(0x0040, False, child.pid)
            try:
                value = duplicate_controller_pin(win32api.GetCurrentProcess(), target)
            finally:
                target.Close()
            local.send(value)
            self.assertTrue(local.poll(10))
            pid, flags = local.recv()
            self.assertEqual(pid, os.getpid())
            self.assertEqual(flags & 1, 0)
            child.join(5)
            self.assertEqual(child.exitcode, 0)
        finally:
            local.close()
            if child.is_alive():
                child.terminate()
                child.join(5)
            child.close()

    def test_rollback_order_continues_after_failure(self):
        run = LabRun()
        order = []
        for role in ("controller", "owner", "executor", "model"):
            def stop(role=role):
                order.append(role)
                if role == "owner":
                    raise OSError("fixture")
            run.processes[role] = Mock(stop=stop)
        with self.assertRaises(RuntimeError):
            run.stop()
        self.assertEqual(order, ["model", "owner", "executor", "controller"])
        self.assertEqual(set(run.processes), {"owner"})

    def test_synthetic_dpapi_fixture_has_separate_registration(self):
        import win32api
        import win32con
        import win32security
        from src.executor_vault import ExecutorVault
        from src.lab_keys import create_executor_fixture, register_controller_fixture
        from src.provider_catalog import ProviderCatalog
        from src.trusted_launch import _sid

        lab_id = "a" * 32
        lab = self.root / ("MODEL-ROUTER-ISO-" + lab_id)
        for name in ("finance", "vault"):
            (lab / name).mkdir(parents=True)
        # The provisioning roles cannot read the administrator-only marker.
        db = DatabaseManager(str(lab / "finance/router.sqlite"))
        db.initialize(110000)
        ProviderCatalog(db).add_provider("fixture", "Fixture", "builtin")
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = _sid(token)
        finally:
            token.Close()
        with self.assertRaises(PermissionError):
            create_executor_fixture(lab / "vault", "fixture", "S-1-5-7")
        reference = create_executor_fixture(lab / "vault", "fixture", sid)
        with db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM provider_api_keys").fetchone()[0], 0)
        register_controller_fixture(db, "fixture", reference, sid)
        self.assertTrue(ExecutorVault(lab / "vault").get_secret("fixture", reference).startswith("synthetic-lab-"))
        self.assertNotIn(b"synthetic-lab-", (lab / "vault" / (reference + ".dpapi")).read_bytes())


    def test_launch_is_suspended_until_job_and_ticket_are_ready(self):
        from src.trusted_launch import launch_role

        process, thread, job = (Mock() for _ in range(3))
        controller = Mock(pid=42)
        steps = []
        system = self.root / "Windows" / "System32"
        system.mkdir(parents=True)
        tickets = self.root / "tickets"
        tickets.mkdir()
        with patch("src.trusted_launch._sid", return_value="fixture"), patch("src.trusted_launch.protected_acl"), patch(
            "win32process.CreateProcessAsUser", return_value=(process, thread, 123, 456)
        ) as create, patch("win32job.CreateJobObject", return_value=job), patch(
            "win32job.QueryInformationJobObject", return_value={"BasicLimitInformation": {"LimitFlags": 0}}
        ), patch("win32job.SetInformationJobObject"), patch(
            "win32job.AssignProcessToJobObject", side_effect=lambda *_: steps.append("job")
        ), patch("src.trusted_launch.duplicate_controller_pin", side_effect=lambda *_: steps.append("pin") or 21), patch(
            "src.trusted_launch._issue_ticket", side_effect=lambda *_: steps.append("ticket")
        ) as issue, patch("win32process.ResumeThread", side_effect=lambda *_: steps.append("resume")):
            child = launch_role("owner", object(), "fixture", self.runtime, tickets, {}, system, controller=controller)
        self.assertEqual(steps, ["job", "pin", "ticket", "resume"])
        self.assertEqual(child.pid, 123)
        self.assertEqual(issue.call_args.args[2]["pin"], 21)
        self.assertFalse(create.call_args.args[5])
        self.assertEqual(create.call_args.args[6] & 4, 4)
        self.assertIn("-I -S -B", create.call_args.args[2])
