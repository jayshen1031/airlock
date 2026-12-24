"""Internal POSIX group owner. Run in an isolated interpreter in a new session."""
from __future__ import annotations

import os
import signal
import subprocess
import sys


def main():
    leader = os.getpid()
    if os.getpgrp() != leader or os.getsid(0) != leader:
        raise RuntimeError("expected a private provider process group")
    channel = int(sys.argv[1])
    try:
        # The launcher can exit with redirected descendants still alive. Keep
        # the group ID reserved until all members receive the terminal signal.
        with subprocess.Popen(sys.argv[2:], close_fds=True) as provider:
            status = provider.wait()
            os.write(channel, f"{provider.pid} {status}\n".encode("ascii"))
    finally:
        # This is our own new session, never a PID recovered from a journal.
        os.killpg(leader, signal.SIGKILL)


if __name__ == "__main__":
    main()
