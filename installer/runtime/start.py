"""Run the server in the launcher's child process with valid UTF-8 output streams."""

import os
from pathlib import Path
import runpy
import sys

log = Path(os.environ["EVILEYE_SITE_DIR"]) / "logs"
log.mkdir(exist_ok=True)
sys.stdout = sys.stderr = (log / "server-startup.log").open(
    "a", encoding="utf-8", buffering=1
)
# Signal the event loop in its own process, allowing uvicorn lifespan cleanup.
import signal
import threading
import time
import _thread


def listen():
    request = log.parent / f".stop-{os.getpid()}"
    while True:
        time.sleep(0.5)
        if request.exists():
            request.unlink()
            _thread.interrupt_main(signal.SIGINT)
            return


if __name__ == "__main__":
    threading.Thread(target=listen, daemon=True).start()
    runpy.run_module("evileye.server", run_name="__main__")
