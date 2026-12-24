"""Host-owned scope and evidence inventory for planned reviews."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .git_workspace import GitWorkspace
from .test_gate import CONFIG_PATH, load_test_gate


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def strict_json(text):
    def pairs(items):
        require(len(items) == len(dict(items)), "duplicate JSON field")
        return dict(items)
    def invalid_number(_):
        raise ValueError("nonfinite JSON number")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=invalid_number)
        # Check the same UTF-8 round trip used for hashes and persisted evidence.
        # This also rejects exponent overflow, unpaired surrogates and deep
        # objects that would not survive embedding in a journal record.
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            require(depth <= 128, "JSON nesting exceeds the evidence limit")
            if isinstance(item, (dict, list)):
                children = item.values() if isinstance(item, dict) else item
                pending.extend((child, depth + 1) for child in children)
        encode(value).encode("utf-8")
    except (RecursionError, UnicodeError, OverflowError) as exc:
        raise ValueError("unserializable JSON evidence") from exc
    return value


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _key(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", value)


def _names(items):
    return isinstance(items, list) and all(_text(i) for i in items) and len(set(items)) == len(items)


def validate_plan(plan):
    fields = {"version", "base", "task", "author", "reviewers", "policy", "grant",
              "requirements", "history", "units", "batch_bytes"}
    require(type(plan) is dict and set(plan) == fields and type(plan["version"]) is int
            and plan["version"] == 1, "invalid plan fields or version")
    require(_text(plan["base"]) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", plan["base"])
            and all(_text(plan[k]) for k in ("task", "policy", "grant"))
            and _key(plan["author"]) and type(plan["batch_bytes"]) is int
            and plan["batch_bytes"] > 0, "invalid plan binding")
    for key in ("reviewers", "requirements", "history"):
        table = plan[key]
        require(type(table) is dict and (table or key == "history")
                and all(_key(k) and _text(v) for k, v in table.items()), "invalid " + key)
    require(plan["author"].casefold() not in {k.casefold() for k in plan["reviewers"]},
            "author cannot review")
    units = plan["units"]
    require(isinstance(units, list) and units, "empty inventory")
    seen = set()
    for unit in units:
        lists = ("paths", "requires", "history", "requirements")
        require(type(unit) is dict and set(unit) == {"id", "question", *lists}
                and _key(unit["id"]) and unit["id"] not in seen and _text(unit["question"])
                and all(_names(unit[k]) for k in lists) and unit["paths"], "invalid or duplicate unit")
        seen.add(unit["id"])
    for key in ("history", "requirements"):
        require({name for u in units for name in u[key]} == set(plan[key]), "unmapped " + key)
    return units


class PlannedWorkspace(GitWorkspace):
    """The run ledger is checked separately from the candidate."""

    @classmethod
    def _audit_excluded(cls, path):
        return path == ".airlock/runs" or path.startswith(".airlock/runs/") or super()._audit_excluded(path)

    @staticmethod
    def _git_paths(cwd, *args):
        return [p for p in GitWorkspace._git_paths(cwd, *args) if not p.startswith(".airlock/runs/")]


def _git(root, *args):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True)
    require(result.returncode == 0, "candidate inventory unavailable")
    return result.stdout


def _regular(root, name):
    path = root / name
    require(not Path(name).is_absolute() and ".." not in Path(name).parts
            and path.relative_to(root).as_posix() == name and path.resolve() == path
            and not name.startswith((".git/", ".airlock/runs/")), "unsupported or linked path: " + name)
    if not path.exists():
        return None
    mode = path.lstat().st_mode
    require(stat.S_ISREG(mode), "non-regular evidence: " + name)
    return {"mode": "100755" if mode & stat.S_IXUSR else "100644", "text": path.read_bytes().decode()}


@dataclass(frozen=True)
class Scope:
    identity: dict
    evidence: dict
    order: tuple[str, ...]
    units: dict
    test: object

    @property
    def candidate(self):
        return digest(self.identity)


def ordered(units):
    result = []
    waiting = set(units)
    while waiting:
        ready = sorted(k for k in waiting if set(units[k]["requires"]) <= set(result))
        require(ready, "cyclic or missing dependencies")
        result.extend(ready)
        waiting.difference_update(ready)
    return tuple(result)


def _blobs(root, ids):
    """Read the exact baseline and index versions in a single Git process."""
    ordered_ids = sorted(ids)
    result = subprocess.run(["git", "cat-file", "--batch"], cwd=root, capture_output=True,
                            input=b"".join(oid.encode("ascii") + b"\n" for oid in ordered_ids))
    require(result.returncode == 0, "cannot read inventory")
    stream = io.BytesIO(result.stdout)
    values = {}
    for oid in ordered_ids:
        header = stream.readline().split()
        require(len(header) == 3 and header[:2] == [oid.encode(), b"blob"], "unexpected Git object")
        size = int(header[2])
        values[oid] = stream.read(size)
        require(len(values[oid]) == size and stream.read(1) == b"\n", "incomplete Git object")
    require(not stream.read(), "unexpected inventory data")
    return values


def _check_modes(root, index, dirty):
    # core.fileMode=false can hide even an unplanned chmod from every diff.
    # Dirty planned files are read with their actual mode by _regular.
    for name, (mode, _) in index.items():
        if mode in ("100644", "100755") and name not in dirty:
            try:
                actual = (root / name).lstat().st_mode
            except FileNotFoundError:
                raise ValueError("missing indexed file: " + name) from None
            require(stat.S_ISREG(actual) and bool(actual & stat.S_IXUSR) == (mode == "100755"),
                    "index and worktree mode disagree: " + name)


def _workspace_identity(workspace):
    # Revision reads do not use the index. Finish both independent reads
    # at each boundary before continuing with the inventory or its result.
    with ThreadPoolExecutor(max_workers=1) as pool:
        revision = pool.submit(workspace.revision_identity)
        snapshot = workspace.snapshot()
        return revision.result(), snapshot.fingerprint, snapshot.ignored_fingerprint


def freeze(workspace, plan, *, previous_additions=None):
    units = {u["id"]: u for u in validate_plan(plan)}
    order = ordered(units)
    root = workspace.root
    base = plan["base"]
    require(_git(root, "cat-file", "-t", base).strip() == b"commit", "base must be a commit")
    start = _workspace_identity(workspace)
    paths = {p for u in units.values() for p in u["paths"]}
    require(not previous_additions or previous_additions.keys() <= paths,
            "previous addition omitted from the reviewed scope")
    tracked = set(workspace._git_paths(root, "diff", "--no-renames", "--no-ext-diff", "--ignore-submodules=none",
                                        "--name-only", "-z", base, "--"))
    staged, dirty, untracked = set(), set(), set()
    for item in _git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
                     "--ignore-submodules=none").split(b"\0"):
        if not item:
            continue
        flags, path = item[:2], item[3:].decode()
        if flags == b"??":
            if not path.startswith(".airlock/runs/"):
                untracked.add(path)
            continue
        if flags[:1] != b" ":
            staged.add(path)
        if flags[1:] != b" ":
            dirty.add(path)
        require(flags[:1] != b"D" or not os.path.lexists(root / path),
                "partially staged files must be reconciled")
    index_bytes = _git(root, "ls-files", "-v", "--stage", "-z")
    index = {}
    for entry in index_bytes.split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            flag, mode, oid, stage = meta.decode().split()
            require(stage == "0", "unmerged index")
            require(flag == "H", "hidden index entries require reconciliation")
            index[name.decode()] = (mode, oid)
    require(not staged & dirty, "partially staged files must be reconciled")
    _check_modes(root, index, dirty)
    changed = tracked | untracked | staged | dirty
    require(changed <= paths, "missing changes: " + repr(sorted(changed - paths)))
    require(not any(p == ".airlock/runs" or p.startswith(".airlock/runs/") for p in index), "tracked run artifacts")
    entries = {}
    for line in _git(root, "ls-tree", "-rz", base).split(b"\0"):
        if line:
            meta, raw = line.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            entries[raw.decode()] = (mode, kind, oid)
    require(not any(p.startswith(".airlock/runs/") for p in entries), "baseline contains run artifacts")
    require(all(index[p][0] in ("100644", "100755") for p in paths & index.keys()),
            "unsupported index object")
    blobs = _blobs(root, {entries[p][2] for p in paths & entries.keys() if entries[p][1] == "blob"}
                   | {index[p][1] for p in paths & index.keys()})
    evidence, additions = {}, {}
    for path in sorted(paths):
        before = None
        if path in entries:
            mode, kind, oid = entries[path]
            require(kind == "blob" and mode in {"100644", "100755"}, "unsupported base object")
            before = {"mode": mode, "text": blobs[oid].decode()}
        after = _regular(root, path)
        if path not in index and after is not None:
            require(before is None and path in untracked,
                    "non-inventoried copy or recreated baseline deletion: " + path)
        if path in index:
            mode, oid = index[path]
            require(b"\0" not in blobs[oid], "binary index evidence: " + path)
            try:
                indexed = {"mode": mode, "text": blobs[oid].decode()}
            except UnicodeDecodeError as exc:
                raise ValueError("unsupported index encoding: " + path) from exc
            if path not in dirty:
                require(indexed == after, "index and worktree disagree: " + path)
        if before is None:
            if after is None:
                # A removal proof only covers an absent path. It cannot
                # stand in for a third, indexed version of this source.
                require(path not in index, "unreviewed intermediate index version: " + path)
                require(previous_additions and path in previous_additions, "missing evidence: " + path)
                additions[path] = previous_additions[path]
                evidence[path] = {"before": None, "after": None, "removed_addition": additions[path]}
                continue
            additions[path] = digest(after)
        require(all("\0" not in v["text"] for v in (before, after) if v), "binary evidence: " + path)
        evidence[path] = {"before": before, "after": after}
        if path in index and indexed != before and indexed != after:
            evidence[path]["index"] = indexed
    config = _regular(root, CONFIG_PATH.as_posix())
    gate = load_test_gate(root)
    require(gate is not None, "planned review requires a configured test gate")
    end = _workspace_identity(workspace)
    _check_modes(root, index, dirty)
    require(start == end and index_bytes == _git(root, "ls-files", "-v", "--stage", "-z"),
            "candidate or index changed while freezing")
    identity = {"root": str(root), "base": base, "revision": start[0], "workspace": start[1],
                "ignored": start[2],
                "index": {p: list(index[p]) for p in sorted(paths & index.keys())},
                "plan": digest(plan), "gate": digest(config), "changes": sorted(changed),
                # Provenance binds audit and cache receipts. Veto and progress
                # comparisons use only the present state, including absence.
                "additions": additions, "evidence": digest(evidence),
                "objects": {p: digest([v["after"], v.get("index")]) for p, v in evidence.items()}}
    return Scope(identity, evidence, order, units, gate)
