"""Read-only isolated review packets and explicitly selected, bounded writer."""
from __future__ import annotations

import hashlib
import os
import sys
from contextlib import contextmanager
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .adapters import ClaudeAdapter, CodexAdapter
from .execution import run_child
from .inventory import encode, require
from .schema import parse_provider_payload
from .models import AgentMode, AgentRequest
from .repair import _artifact_fingerprint


@contextmanager
def _verified_launch(path, sha):
    # Isolate the checked bytes from both replacement and in-place updates
    # of the installed provider between authorization and exec.
    with TemporaryDirectory(prefix="airlock-exec-") as folder:
        directory = Path(folder).resolve()
        snapshot = directory / path.name
        with path.open("rb") as source, snapshot.open("xb") as target:
            shutil.copyfileobj(source, target)
        snapshot.chmod(0o500)
        with snapshot.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == sha, "provider binary changed")
            stream.seek(0)
            if sys.platform == "linux":
                snapshot.unlink()
                yield f"/proc/self/fd/{stream.fileno()}", stream.fileno()
            else:
                # Darwin cannot exec /dev/fd. Only the trusted host account
                # can change permissions on this private read-only directory.
                directory.chmod(0o500)
                try:
                    yield str(snapshot), -1
                finally:
                    directory.chmod(0o700)


class LocalProvider:
    def __init__(self, name, model=None):
        require(name in ("claude", "codex"), "unsupported provider")
        self.adapter = {"claude": ClaudeAdapter, "codex": CodexAdapter}[name]()
        self.name = name
        self._binary = None
        if model is not None:
            require(re.fullmatch(r"[a-zA-Z0-9][\w./:-]*", model), "invalid model")
        self.model = model

    def identity(self):
        binary = shutil.which(self.adapter.executable)
        require(binary, "provider unavailable")
        path = Path(binary).resolve()
        stat = path.stat()
        current = (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if self._binary != current:
            with path.open("rb") as stream:
                self._sha = hashlib.file_digest(stream, "sha256").hexdigest()
            self._binary = current
        return {"provider": self.name, "model": self.model, "path": str(path), "sha256": self._sha}

    def invoke(self, run, key, request):
        require(self._binary is not None, "provider identity must be verified before dispatch")
        path = self._binary[0]
        stat = path.stat()
        require(self._binary == (path, stat.st_dev, stat.st_ino, stat.st_size,
                                 stat.st_mtime_ns, stat.st_ctime_ns), "provider binary changed")
        command = self.adapter.command(request)
        command[0] = str(path)
        if self.model:
            index = -1 if command[-1] == "-" else len(command)
            command[index:index] = ["--model", self.model]
        with _verified_launch(path, self._sha) as launch:
            return run_child(run, key, request, command, launch=launch)


def _invoke(run, key, provider, request):
    # Built-in commands wait for Journal.launch in the isolated owner.
    # An injected adapter has no subprocess permit, so check at its boundary.
    if type(provider) is not LocalProvider:
        run.preflight()
    return provider.invoke(run, key, request)


def read_packet(run, key, provider, prompt, schema, timeout, attachment):
    with TemporaryDirectory(prefix="airlock-review-") as directory:
        root = Path(directory).resolve()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        if attachment is not None:
            (root / "inventory.json").write_text(encode(attachment), encoding="utf-8")
        path = root / "schema.json"
        path.write_text(encode(schema), encoding="utf-8")
        before = _artifact_fingerprint((root,))
        request = AgentRequest(prompt, root, path, timeout)
        try:
            evidence = _invoke(run, key, provider, request)
        finally:
            require(before == _artifact_fingerprint((root,)), "reviewer changed packet")
        return evidence


def output(evidence):
    return parse_provider_payload(evidence["output"])


def write_repair(run, key, provider, root, prompt, timeout):
    request = AgentRequest(prompt, root, None, timeout, AgentMode.WRITE)
    return _invoke(run, key, provider, request)
