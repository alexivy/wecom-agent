"""Publish changed pages of an already-decoded SQLite snapshot in one transaction."""
import contextlib
import functools
import hashlib
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

try:
    from .local_io import validate_connection
except ImportError:
    from local_io import validate_connection


@functools.lru_cache(maxsize=1)
def page_shell():
    """Probe an in-memory database. SQLite shells vary in their optional features."""
    path = shutil.which("sqlite3")
    if not path or not hasattr(sqlite3.Connection, "deserialize"):
        return None
    args = [path, "-batch", "-bail", "-init", os.devnull]
    sql = ("CREATE TABLE sample(value); BEGIN; "
           "UPDATE sqlite_dbpage SET data=data WHERE pgno=2; "
           "INSERT INTO sqlite_dbpage(pgno,data) VALUES(3,NULL); "
           "SELECT length(sha3(data,256)) FROM sqlite_dbpage WHERE pgno=1; ROLLBACK;")
    probe = subprocess.run([*args, ":memory:", sql], capture_output=True)
    return args if probe.returncode == 0 and probe.stdout.strip() == b"32" else None


def comparable_header(page):
    # SQLite owns the local journal mode, change counter and version-valid-for fields.
    return page[:18] + page[20:24] + page[28:92] + page[100:]


def update_snapshot(path, image, page_size):
    """Return changed page count. The input is a complete, committed database image."""
    path = Path(path)
    count = len(image) // page_size
    if not count or len(image) % page_size or image[:16] != b"SQLite format 3\0":
        raise ValueError("Invalid snapshot image")
    if int.from_bytes(image[16:18], "big") != page_size:
        raise ValueError("Unexpected snapshot page size")

    # An in-memory connection has no WAL companion. Use rollback-format bytes
    # for validation only, preserving the snapshot supplied by the caller.
    mode = image[18:20]
    if mode not in (b"\1\1", b"\2\2"):
        raise ValueError("Invalid snapshot journal format")
    with contextlib.closing(sqlite3.connect(":memory:")) as check:
        try:
            image[18:20] = b"\1\1"
            check.deserialize(image)
        finally:
            image[18:20] = mode
        check.execute("PRAGMA query_only=ON")
        if check.execute("PRAGMA page_count").fetchone()[0] != count:
            raise ValueError("Snapshot length does not match its database page count")
        validate_connection(check)

    # Read page fingerprints and apply differences under the SAME SQLite write
    # transaction. A client exit before COMMIT rolls it back through the pager.
    args = page_shell()
    if args is None:
        raise RuntimeError("SQLite page writer is unavailable")
    # Keep the writable pager virtual table in a clean main schema. The source
    # application's database may define tables/triggers with arbitrary names.
    uri = (path.resolve().as_uri() + "?mode=rw").replace("'", "''")
    with subprocess.Popen([*args, ":memory:"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=-1) as shell:
        try:
            shell.stdin.write(f".timeout 10000\nATTACH '{uri}' AS snap;\n".encode())
            shell.stdin.write(b"PRAGMA temp_store=MEMORY; PRAGMA trusted_schema=OFF; PRAGMA snap.synchronous=FULL; BEGIN IMMEDIATE;\n"
                              b"SELECT hex(data) FROM main.sqlite_dbpage('snap') WHERE pgno=1;\n"
                              b"SELECT pgno,hex(sha3(data,256)) FROM main.sqlite_dbpage('snap') "
                              b"WHERE pgno>1 ORDER BY pgno;\n.print END\n")
            shell.stdin.flush()
            first = bytes.fromhex(shell.stdout.readline().decode().strip())
            if len(first) != page_size:
                raise ValueError("Cannot read compatible destination snapshot")
            header = bytearray(image[:page_size])
            header[18:20] = first[18:20]
            changed = [1] if comparable_header(header) != comparable_header(first) else []
            previous = 1
            view = memoryview(image)
            for line in shell.stdout:
                if line == b"END\n":
                    break
                number, fingerprint = line.split(b"|")
                number = int(number)
                if number != previous + 1:
                    raise ValueError("Incomplete destination page index")
                previous = number
                if number <= count:
                    data = view[(number - 1) * page_size:number * page_size]
                    if hashlib.sha3_256(data).hexdigest().upper().encode() != fingerprint.strip():
                        changed.append(number)
            else:
                raise RuntimeError("SQLite could not lock or inspect the snapshot")

            changed.extend(range(previous + 1, count + 1))
            for number in changed:
                if number == 0x40000000 // page_size + 1:
                    continue  # SQLite reserves this page for its file locks.
                data = header if number == 1 else view[(number - 1) * page_size:number * page_size]
                shell.stdin.write(f"INSERT INTO main.sqlite_dbpage(pgno,data,schema) VALUES({number},x'{data.hex()}','snap');\n".encode())
            if previous > count:
                shell.stdin.write(f"INSERT INTO main.sqlite_dbpage(pgno,data,schema) VALUES({count + 1},NULL,'snap');\n".encode())
            shell.stdin.write(b"COMMIT;\n")
            shell.stdin.close()
            if shell.wait():
                raise RuntimeError("SQLite failed to commit the snapshot")
            return len(changed)
        finally:
            if not shell.stdin.closed:
                shell.stdin.close()
            shell.stdout.close()
