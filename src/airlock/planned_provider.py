"""Read-only isolated review packets and explicitly selected, bounded writer."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .adapters import ClaudeAdapter, CodexAdapter
from .execution import run_child
from .inventory import encode, require, strict_json
from .models import AgentMode, AgentRequest
from .repair import _artifact_fingerprint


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
        command = self.adapter.command(request)
        if self.model:
            index = -1 if command[-1] == "-" else len(command)
            command[index:index] = ["--model", self.model]
        return run_child(run, key, request, command)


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
            evidence = provider.invoke(run, key, request)
        finally:
            require(before == _artifact_fingerprint((root,)), "reviewer changed packet")
        require(evidence["exit_code"] == 0 and not evidence["timed_out"], "provider failed")
        return evidence


def output(evidence):
    value = strict_json(evidence["output"])
    require(type(value) is dict and not value.get("is_error"), "invalid provider response")
    if "structured_output" in value:
        value = value["structured_output"]
    elif isinstance(value.get("result"), str):
        value = strict_json(value["result"])
    require(type(value) is dict, "invalid object")
    return value


def write_repair(run, key, provider, root, prompt, timeout):
    request = AgentRequest(prompt, root, None, timeout, AgentMode.WRITE)
    return provider.invoke(run, key, request)
