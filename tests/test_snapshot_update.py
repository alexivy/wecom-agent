import contextlib
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from decrypt import snapshot_update, wxwork_crypto
from decrypt.local_io import connect_readonly


@unittest.skipUnless(snapshot_update.page_shell(), "requires writable SQLite dbpage shell")
class SnapshotUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "source.db"
        self.dest = Path(temp.name) / "snapshot.db"
        self.db = sqlite3.connect(self.source)
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY, body TEXT)")
            self.db.execute("CREATE INDEX by_body ON sample(body)")
            self.db.executemany("INSERT INTO sample(body) VALUES(?)",
                                [(f"{i:05d}" + "x" * 100,) for i in range(1000)])
        self.refresh()

    def refresh(self):
        return wxwork_crypto.decrypt_database(self.source, self.dest, None, incremental_output=True)

    def rows(self):
        with contextlib.closing(connect_readonly(self.dest)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return db.execute("SELECT count(*) FROM sample").fetchone()[0]

    def test_only_changed_pages_and_no_second_write(self):
        with self.db:
            self.db.execute("INSERT INTO sample(body) VALUES('one more')")
        changed = self.refresh()
        self.assertGreater(changed, 0)
        self.assertLess(changed * 4096, self.dest.stat().st_size // 5)
        self.assertEqual(self.rows(), 1001)
        stamp = self.dest.stat().st_mtime_ns
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.dest.stat().st_mtime_ns, stamp)

    def test_invalid_candidate_leaves_previous_snapshot_readable(self):
        before = self.dest.read_bytes()
        broken = bytearray(before)
        broken[100] = 0xff
        with self.assertRaises((sqlite3.DatabaseError, ValueError)):
            snapshot_update.update_snapshot(self.dest, broken, 4096)
        self.assertEqual(self.dest.read_bytes(), before)
        self.assertEqual(self.rows(), 1000)

    def test_growth_shrink_schema_change_and_shell_fallback(self):
        with self.db:
            self.db.execute("CREATE TABLE extra(data)")
            self.db.execute("INSERT INTO extra VALUES(zeroblob(200000))")
        self.refresh()
        with contextlib.closing(connect_readonly(self.dest)) as db:
            self.assertEqual(db.execute("SELECT length(data) FROM extra").fetchone()[0], 200000)
        self.db.execute("DROP TABLE extra")
        self.db.execute("VACUUM")
        self.refresh()
        self.assertEqual(self.dest.stat().st_size, self.source.stat().st_size)
        self.assertEqual(self.rows(), 1000)
        with patch.object(wxwork_crypto, "page_shell", return_value=None):
            with self.db:
                self.db.execute("DELETE FROM sample WHERE id=10")
            self.assertIsNone(self.refresh())
        self.assertEqual(self.rows(), 999)

    def test_existing_reader_keeps_its_wal_snapshot(self):
        with contextlib.closing(sqlite3.connect(self.dest)) as setup:
            self.assertEqual(setup.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        with contextlib.closing(connect_readonly(self.dest)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("SELECT count(*) FROM sample").fetchone()[0], 1000)
            with self.db:
                self.db.execute("INSERT INTO sample(body) VALUES('added')")
            self.refresh()
            self.assertEqual(reader.execute("SELECT count(*) FROM sample").fetchone()[0], 1000)
            self.assertEqual(self.rows(), 1001)

    def test_writer_killed_after_changes_before_commit(self):
        with self.db:
            self.db.execute("UPDATE sample SET body='changed' || id")
        real_popen = subprocess.Popen

        class InterruptedWriter(real_popen):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                send = self.stdin.write

                def intercept(data):
                    if data == b"COMMIT;\n":
                        send(b".print CHANGES_APPLIED\n")
                        self.stdin.flush()
                        if self.stdout.readline().strip() != b"CHANGES_APPLIED":
                            raise AssertionError("writer did not finish applying changes")
                        self.kill()
                        self.wait()
                        raise InterruptedError("before commit")
                    return send(data)
                self.stdin.write = intercept

        with patch.object(snapshot_update.subprocess, "Popen", InterruptedWriter):
            with self.assertRaises(InterruptedError):
                self.refresh()
        self.assertEqual(self.rows(), 1000)
        with contextlib.closing(connect_readonly(self.dest)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sample WHERE body LIKE 'changed%'").fetchone()[0], 0)
        self.refresh()
        with contextlib.closing(connect_readonly(self.dest)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sample WHERE body LIKE 'changed%'").fetchone()[0], 1000)

    def test_wal_stale_in_header_page_count_is_synced(self):
        with contextlib.closing(sqlite3.connect(self.source)) as wal_db:
            self.assertEqual(wal_db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            wal_db.execute("PRAGMA wal_autocheckpoint=0")
            wal_db.executemany("INSERT INTO sample(body) VALUES(?)",
                               [(f"wal-{i:04d}" + "y" * 200,) for i in range(100)])
            wal_db.commit()

        # Simulate a WAL-merged image whose page 1 in-header database size lags
        # behind the WAL-committed page count while change_counter == version_valid_for.
        merged = bytearray(wxwork_crypto.read_snapshot(self.source))
        total_pages = len(merged) // wxwork_crypto.PAGE_SZ
        self.assertEqual(merged[18:20], b"\x02\x02")
        stale_pages = total_pages - 5
        merged[28:32] = stale_pages.to_bytes(4, "big")
        merged[92:96] = merged[24:28]

        with patch.object(wxwork_crypto, "read_snapshot", return_value=bytes(merged)):
            changed = self.refresh()
            self.assertGreater(changed, 0)
            self.assertEqual(self.rows(), 1100)
            self.assertEqual(self.refresh(), 0)

        # Genuinely truncated images (fewer pages than page 1 claims) must still fail.
        truncated = bytes(merged[:-wxwork_crypto.PAGE_SZ])
        merged_exact = bytearray(truncated)
        merged_exact[28:32] = total_pages.to_bytes(4, "big")
        with patch.object(wxwork_crypto, "read_snapshot", return_value=bytes(merged_exact)):
            with self.assertRaises((sqlite3.DatabaseError, ValueError)):
                self.refresh()
