"""Internal POSIX group owner. Run in an isolated interpreter in a new session."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time


def _active(binding):
    if binding is None:  # legacy test with no planned run
        return lambda: True
    import sqlite3

    path, uri, identity, run, token = binding
    db = sqlite3.connect(uri, uri=True, timeout=.025, isolation_level=None)

    def current():
        info = os.lstat(path)
        if [info.st_dev, info.st_ino] != identity:
            return False
        # Autocommit reads observe committed cancellation without relying
        # on the controller, a cached PID or an old transaction snapshot.
        return db.execute("SELECT canceled FROM owner WHERE run=? AND token=?",
                          (run, token)).fetchone() == (0,)

    return current


def main():
    leader = os.getpid()
    if os.getpgrp() != leader or os.getsid(0) != leader:
        raise RuntimeError("expected a private provider process group")
    channel, controller = map(int, sys.argv[1:3])
    deadline = float(sys.argv[3])
    try:
        # Only the controller owns the write end. EOF is observable even on
        # abrupt death, independent of the provider's stdin and output pipes.
        with selectors.DefaultSelector() as monitor:
            monitor.register(controller, selectors.EVENT_READ)
            permit = bytearray()
            while not permit.endswith(b"\n"):
                if not monitor.select(max(0, deadline - time.monotonic())):
                    return
                chunk = os.read(controller, 4096)
                if not chunk:
                    return
                permit.extend(chunk)
            active = _active(json.loads(permit))
            if not active() or monitor.select(0) or time.monotonic() >= deadline:
                return
            executable, descriptor = sys.argv[4], int(sys.argv[5])
            provider = subprocess.Popen(sys.argv[6:], executable=executable or None,
                                        pass_fds=(descriptor,) if descriptor >= 0 else ())
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or monitor.select(0) or not active():
                    return
                status = provider.poll()
                if status is not None:
                    os.write(channel, f"{provider.pid} {status}\n".encode("ascii"))
                    return
                if monitor.select(min(remaining, .025)):
                    return
    finally:
        # The group ID is still reserved by this leader, including on a
        # normal launcher exit with redirected descendants still alive.
        os.killpg(leader, signal.SIGKILL)


if __name__ == "__main__":
    main()
