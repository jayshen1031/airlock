"""Internal POSIX group owner. Run in an isolated interpreter in a new session."""
from __future__ import annotations

import os
import selectors
import signal
import subprocess
import sys
import time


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
            if not monitor.select(max(0, deadline - time.monotonic())) or os.read(controller, 1) != b"1":
                return
            if monitor.select(0) or time.monotonic() >= deadline:
                return
            executable, descriptor = sys.argv[4], int(sys.argv[5])
            provider = subprocess.Popen(sys.argv[6:], executable=executable or None,
                                        pass_fds=(descriptor,) if descriptor >= 0 else ())
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or monitor.select(0):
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
