"""Exercise installer PostgreSQL with a new, disposable service only."""

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent
assert (root / ".evileye-test").is_file()
sys.path.insert(0, str(root))
from site_setup import connect, local_database


def test_database():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    work = root / "db-trial"
    work.mkdir(exist_ok=True)
    with local_database(root / "postgresql.zip", work, port) as cfg:
        with contextlib.closing(connect(cfg)) as conn:
            with conn.cursor() as cursor:
                cursor.execute("CREATE TABLE a8_test (n integer)")
                cursor.execute("INSERT INTO a8_test VALUES (42)")
            conn.commit()
        with contextlib.closing(connect(cfg)) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT n FROM a8_test")
            assert cursor.fetchone() == (42,)
    receipt = json.loads((work / "local-postgresql.json").read_text())
    name = receipt["service"]
    path = Path(receipt["directory"]).resolve()
    assert re.fullmatch("EvilEyePG_[0-9a-f]{12}", name)
    assert path == Path(os.environ["ProgramFiles"]) / "EvilEye PostgreSQL" / name[10:]
    ctl = path / "pgsql/bin/pg_ctl.exe"
    subprocess.run([ctl, "stop", "-D", path / "data", "-m", "fast", "-w"], check=True)
    subprocess.run([ctl, "unregister", "-N", name], check=True)
    for i in range(20):
        try:
            shutil.rmtree(path)
            break
        except PermissionError:
            time.sleep(0.5)
    assert not path.exists()
    print("New PostgreSQL: create, connect, commit, read, cleanup OK")


if __name__ == "__main__":
    test_database()
