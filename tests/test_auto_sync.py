import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from decrypt import auto_sync


class AutoSyncTests(unittest.TestCase):
    def setUp(self):
        auto_sync._reset_state_for_tests()

    def tearDown(self):
        auto_sync._reset_state_for_tests()

    def test_disabled_when_ttl_not_set(self):
        with mock.patch.dict(os.environ, {"WECOM_AUTO_SYNC_TTL": "0"}, clear=False):
            res = auto_sync.maybe_sync_before_read()
        self.assertEqual(res["action"], "disabled")
        self.assertTrue(res["ok"])

    def test_fast_path_skips_socket_within_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = os.path.join(tmp, "sync_status.json")
            sock_path = os.path.join(tmp, "sync.sock")
            with open(status_file, "w", encoding="utf-8") as f:
                json.dump({"ok": True, "last_sync_ts": 1000.0}, f)

            env = {
                "WECOM_AUTO_SYNC_TTL": "180",
                "WECOM_SYNC_STATUS_FILE": status_file,
                "WECOM_SYNC_SOCKET": sock_path,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch.object(auto_sync, "_request_sync_over_socket") as req:
                    res = auto_sync.maybe_sync_before_read(now=1120.0, monotonic_now=50.0)
                    req.assert_not_called()

            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "skipped")
            self.assertEqual(res["reason"], "cooldown")
            self.assertAlmostEqual(res["age_sec"], 120.0, places=1)

    def test_triggers_socket_when_cooldown_expired(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not available")

        with tempfile.TemporaryDirectory() as tmp:
            status_file = os.path.join(tmp, "sync_status.json")
            sock_path = os.path.join(tmp, "sync.sock")
            with open(status_file, "w", encoding="utf-8") as f:
                json.dump({"ok": True, "last_sync_ts": 1000.0}, f)

            received = []
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(2)

            def serve_once():
                conn, _ = srv.accept()
                try:
                    data = conn.recv(128).decode("utf-8").strip()
                    received.append(data)
                    conn.sendall(b'{"ok":true,"action":"synced","new_messages":2,"last_sync_ts":1200.0}\n')
                finally:
                    conn.close()
                    srv.close()

            t = threading.Thread(target=serve_once, daemon=True)
            t.start()

            env = {
                "WECOM_AUTO_SYNC_TTL": "180",
                "WECOM_SYNC_STATUS_FILE": status_file,
                "WECOM_SYNC_SOCKET": sock_path,
                "WECOM_AUTO_SYNC_TIMEOUT": "5",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                res = auto_sync.maybe_sync_before_read(now=1200.0, monotonic_now=100.0)

            t.join(timeout=2)
            self.assertEqual(received, ["SYNC"])
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "synced")
            self.assertEqual(res["new_messages"], 2)

    def test_missing_socket_degrades_gracefully_with_failure_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_file = os.path.join(tmp, "sync_status.json")
            sock_path = os.path.join(tmp, "missing.sock")
            env = {
                "WECOM_AUTO_SYNC_TTL": "180",
                "WECOM_SYNC_STATUS_FILE": status_file,
                "WECOM_SYNC_SOCKET": sock_path,
            }
            with mock.patch.dict(os.environ, env, clear=False):
                res1 = auto_sync.maybe_sync_before_read(now=2000.0, monotonic_now=100.0)
                self.assertFalse(res1["ok"])
                self.assertEqual(res1["action"], "unavailable")

                # 30 秒内再次调用应直接命中 failure_cooldown，不重复尝试
                with mock.patch.object(auto_sync, "_request_sync_over_socket") as req:
                    res2 = auto_sync.maybe_sync_before_read(now=2005.0, monotonic_now=105.0)
                    req.assert_not_called()
                self.assertEqual(res2["reason"], "failure_cooldown")

    def test_socket_timeout_degrades_gracefully(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not available")

        with tempfile.TemporaryDirectory() as tmp:
            status_file = os.path.join(tmp, "sync_status.json")
            sock_path = os.path.join(tmp, "slow.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            stop_evt = threading.Event()

            def hang_once():
                conn, _ = srv.accept()
                try:
                    conn.recv(64)
                    stop_evt.wait(timeout=2.0)
                finally:
                    conn.close()
                    srv.close()

            t = threading.Thread(target=hang_once, daemon=True)
            t.start()

            env = {
                "WECOM_AUTO_SYNC_TTL": "180",
                "WECOM_SYNC_STATUS_FILE": status_file,
                "WECOM_SYNC_SOCKET": sock_path,
                "WECOM_AUTO_SYNC_TIMEOUT": "0.15",
            }
            try:
                with mock.patch.dict(os.environ, env, clear=False):
                    res = auto_sync.maybe_sync_before_read(now=time.time(), monotonic_now=500.0)
                self.assertFalse(res["ok"])
                self.assertEqual(res["action"], "timeout")
            finally:
                stop_evt.set()
                t.join(timeout=2)

    def test_private_mkdir_survives_restrictive_umask_and_heals_0600_dir(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions test")
        from decrypt.local_io import private_mkdir

        with tempfile.TemporaryDirectory() as tmp:
            old_mask = os.umask(0o177)
            try:
                nested = os.path.join(tmp, "a", "b")
                private_mkdir(nested)
                self.assertEqual(os.stat(os.path.join(tmp, "a")).st_mode & 0o777, 0o700)
                self.assertEqual(os.stat(nested).st_mode & 0o777, 0o700)
                # Confirm files can be created inside the directory
                probe = os.path.join(nested, "ok.txt")
                with open(probe, "w", encoding="utf-8") as f:
                    f.write("ok")
                self.assertTrue(os.path.exists(probe))

                # Confirm pre-existing 0600 directory is healed to 0700
                broken = os.path.join(tmp, "broken")
                os.mkdir(broken)
                os.chmod(broken, 0o600)
                private_mkdir(broken)
                self.assertEqual(os.stat(broken).st_mode & 0o777, 0o700)
            finally:
                os.umask(old_mask)


if __name__ == "__main__":
    unittest.main()
