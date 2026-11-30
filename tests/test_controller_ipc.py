import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from src.controller_ipc import controller_transport, serve_controller
from src.database import DatabaseManager
from src.ipc_protocol import decode_message, decode_response, encode_message


@unittest.skipUnless(os.name == "nt", "Windows named pipes required")
class ControllerIPCTests(unittest.TestCase):
    def test_real_pipe_reuses_pinned_process_for_multiple_exchanges(self):
        import win32api
        import win32con
        import win32security

        with tempfile.TemporaryDirectory() as directory:
            db = DatabaseManager(str(Path(directory) / "controller.sqlite"))
            db.initialize(110000)
            token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
            finally:
                token.Close()

            context = multiprocessing.get_context("spawn")
            ready = context.Event()
            name = "model-router-controller-" + uuid4().hex
            process = context.Process(target=serve_controller, args=(name, sid, db.db_path, ready),
                                      kwargs={"max_connections": 2, "approval_scope": "a" * 32})
            process.start()
            try:
                self.assertTrue(ready.wait(10))
                exchange = controller_transport(name, process.sentinel)
                for suffix in ("a", "b"):
                    packet = encode_message("status", {"request_id": "sim-" + suffix * 32})
                    response = decode_response(exchange(packet), decode_message(packet))
                    self.assertEqual(response["code"], "operation_not_found")
                process.join(10)
                self.assertEqual(process.exitcode, 0)
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(5)
                process.close()

    def test_controller_refuses_executor_pipe_namespace(self):
        with self.assertRaisesRegex(ValueError, "Invalid controller pipe name"):
            controller_transport("model-router-sim-" + "a" * 32, object())


    def test_idle_peer_cannot_hold_controller_connection(self):
        import win32api
        import win32con
        import win32file
        import win32security
        from src.executor_ipc import _PIPE_CLIENT_ACCESS, _pipe_path

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()
        with tempfile.TemporaryDirectory() as directory:
            context = multiprocessing.get_context("spawn")
            ready = context.Event()
            name = "model-router-controller-" + uuid4().hex
            process = context.Process(
                target=serve_controller,
                args=(name, sid, str(Path(directory) / "unused.sqlite"), ready),
                kwargs={"approval_scope": "a" * 32, "timeout_ms": 100},
            )
            process.start()
            try:
                self.assertTrue(ready.wait(10))
                client = win32file.CreateFile(_pipe_path(name), _PIPE_CLIENT_ACCESS, 0, None, 3, 0, None)
                try:
                    process.join(5)
                    self.assertEqual(process.exitcode, 0)
                finally:
                    client.Close()
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(5)
                process.close()
