"""One POSIX lifetime owner for configured gates and planned providers."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Owner:
    process: subprocess.Popen
    live: object
    channel: object
    deadline: float

    def stop(self):
        self.live.close()
        if self.process.returncode is None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                # The unreaped leader still reserves this session ID.
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait()

    def status(self):
        self.channel.seek(0)
        fields = self.channel.read().split()
        if self.process.returncode == -signal.SIGKILL and len(fields) == 2:
            return int(fields[0]), int(fields[1]), False
        return None, None, time.monotonic() >= self.deadline


@contextmanager
def owned_process(command, cwd, deadline, *, launch=None, permit=nullcontext, **options):
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as watch, os.fdopen(writer, "wb") as live, tempfile.TemporaryFile() as channel:
        executable, fd = launch or ("", -1)
        args = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_provider_group.py").resolve()),
                str(channel.fileno()), str(watch.fileno()), str(deadline), executable, str(fd), *command]
        passed = (channel.fileno(), reader) + ((fd,) if fd >= 0 else ())
        process = subprocess.Popen(args, cwd=cwd, start_new_session=True, pass_fds=passed,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        watch.close()
        owner = Owner(process, live, channel, deadline)
        try:
            # The isolated owner cannot start the target until this permit.
            with permit() as binding:
                live.write(json.dumps(binding).encode("ascii") + b"\n")
                live.flush()
            yield owner
        finally:
            owner.stop()
