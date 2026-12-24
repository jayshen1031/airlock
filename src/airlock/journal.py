"""Single-host, fenced runs. A completed record and its payload commit together."""
from __future__ import annotations

import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .inventory import PlannedWorkspace, digest, encode, require, strict_json
from .run_store import RunStore


def same_record(left, right):
    """Use the exact type-sensitive representation used by journal digests."""
    return encode(left) == encode(right)


class InvalidRecord(ValueError):
    """The proposed value cannot survive durable serialization."""


class Halt(Exception):
    """A known interruption, never a verdict."""


def _db(store, *, create=False, readonly=False):
    store._verify_directory()
    path = store.path / "journal.sqlite3"
    if create:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid journal")
    conn = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True)
    if create:
        with conn:
            conn.execute("CREATE TABLE owner(run TEXT PRIMARY KEY, token TEXT, pid INTEGER,"
                         " canceled INTEGER, status TEXT, head TEXT)")
            conn.execute("INSERT INTO owner VALUES(?, '', 0, 0, 'new', '')", (store.run_id,))
            conn.execute("CREATE TABLE log(seq INTEGER PRIMARY KEY, name TEXT UNIQUE, body TEXT,"
                         " created REAL, token TEXT, fingerprint TEXT)")
    return conn, (info.st_dev, info.st_ino)


def cancel(repository, run_id):
    """Only the owner may stop the child it launched. Never signal a stored PID."""
    root = PlannedWorkspace(Path(repository)).root
    store = RunStore(root, resume=run_id)
    conn, _ = _db(store)
    try:
        with conn:
            updated = conn.execute("UPDATE owner SET canceled=1 WHERE run=? AND status NOT IN "
                                   "('approve','reject','blocked')", (run_id,))
            require(updated.rowcount == 1, "unknown or finished run")
    finally:
        conn.close()


class Journal:
    def __init__(self, store, conn, identity, token, *, audit=False):
        self.authorize = self.check
        self.preflight = self.check
        self.store = store
        self.conn = conn
        self.identity = identity
        self.token = token
        self.records = {}
        self.head = ""
        self._read(audit=audit)

    def _owner(self, *, audit=False):
        self.store._verify_directory()
        info = (self.store.path / "journal.sqlite3").lstat()
        require((info.st_dev, info.st_ino) == self.identity, "journal replaced")
        row = self.conn.execute("SELECT token,canceled,head,status FROM owner WHERE run=?",
                                (self.store.run_id,)).fetchone()
        require(row and (self.token is None or self.token == row[0]), "stale run owner")
        self.canceled = bool(row[1])
        self.status = "canceled" if self.canceled else row[3]
        if self.canceled and not audit:
            raise Halt("canceled")
        return row[2]

    def check(self, *, audit=False):
        require(self._owner(audit=audit) == self.head, "journal changed")

    def _read(self, *, audit):
        for seq, name, body, created, token, fingerprint in self.conn.execute(
                "SELECT * FROM log ORDER BY seq"):
            require(seq == len(self.records) + 1 and fingerprint == digest(
                [self.store.run_id, self.head, seq, name, body, created, token]), "invalid checkpoint")
            self.records[name] = strict_json(body)
            self.head = fingerprint
        self.check(audit=audit)

    def verify(self, *, audit=False):
        fresh = Journal(self.store, self.conn, self.identity, self.token, audit=audit)
        require(fresh.head == self.head and same_record(fresh.records, self.records), "checkpoint changed")
        return fresh

    @contextmanager
    def launch(self):
        # Serialize the launch permit and cancel transaction. Never hold the
        # database lock for the duration of a test or model invocation.
        self.preflight()
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.check()
            self.authorize()
            self.check()
            # This private control pipe belongs to one launch only. The
            # isolated owner must observe cancel even if we are suspended.
            path = self.store.path / "journal.sqlite3"
            yield [str(path), path.as_uri() + "?mode=ro", self.identity, self.store.run_id, self.token]

    def put(self, name, value, *, status="running"):
        require(self.token is not None, "strict replay has no such evidence: " + name)
        require(name not in self.records, "checkpoint already committed")
        try:
            body = encode(value)
            validated = strict_json(body)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise InvalidRecord("invalid checkpoint evidence") from exc
        created = time.time()
        seq = len(self.records) + 1
        fingerprint = digest([self.store.run_id, self.head, seq, name, body, created, self.token])
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.check()
            self.conn.execute("INSERT INTO log VALUES(?,?,?,?,?,?)",
                              (seq, name, body, created, self.token, fingerprint))
            self.conn.execute("UPDATE owner SET head=?, status=?", (fingerprint, status))
        self.records[name] = validated
        self.head = fingerprint
        return self.records[name]


@contextmanager
def lease(store, *, create=False, readonly=False):
    """Kernel-held lock expires on process death, not on a wall-clock timeout."""
    try:
        import fcntl
    except ImportError as exc:
        raise Halt("planned runs require local POSIX locking") from exc
    flags = ((os.O_RDONLY if readonly else os.O_RDWR) | os.O_NOFOLLOW
             | (os.O_CREAT | os.O_EXCL if create else 0))
    fd = os.open("owner.lock", flags, 0o600, dir_fd=store._run_fd)
    conn = None
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Halt("active run owner") from exc
        conn, identity = _db(store, create=create, readonly=readonly)
        token = None
        if not readonly:
            token = uuid.uuid4().hex
            with conn:
                changed = conn.execute("UPDATE owner SET token=?,pid=? WHERE run=? AND canceled=0",
                                       (token, os.getpid(), store.run_id))
                if not changed.rowcount:
                    raise Halt("canceled or missing run")
        run = Journal(store, conn, identity, token, audit=readonly)
        yield run
    finally:
        if conn:
            conn.close()
        os.close(fd)


def _receipt(run):
    end = run.records["end"]
    return {"run": run.store.run_id, "journal": run.head, "candidate": end["candidate"],
            "binding": digest(run.records["start"]), "result": end["result"],
            "inventories": {k: digest(v) for k, v in run.records.items() if k.endswith("/inventory")},
            "finals": {k: digest(v) for k, v in run.records.items()
                       if "/final/" in k and k.endswith("/commit")}}


def receipt_status(run):
    """A journal decision and the independently published receipt are separate facts."""
    if "end" not in run.records:
        return "pending"
    try:
        run.store._verify_directory()
        fd = os.open("review.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=run.store._run_fd)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "invalid"
            stored = strict_json(stream.read())
        return "verified" if same_record(stored, _receipt(run)) else "invalid"
    except FileNotFoundError:
        return "missing"
    except (OSError, TypeError, ValueError, KeyError, RecursionError):
        return "invalid"


def _check_receipt(run):
    require(receipt_status(run) == "verified", "receipt missing or changed")


def inspect_checkpoint(repository, run_id):
    """Read verified facts only. Never claim a lease, repair or issue a verdict."""
    from .accounting import metrics, progress
    root = PlannedWorkspace(Path(repository)).root
    require(type(run_id) is str and run_id, "missing run identity")
    with lease(RunStore(root, resume=run_id), readonly=True) as run:
        protocol = run.records.get("start", {}).get("runtime", {}).get("protocol")
        return {"run": run_id, "protocol": protocol, "head": run.head, "canceled": run.canceled,
                "status": run.status, "metrics": metrics(run), "coverage": progress(run)}


def _binding(run, key):
    return {"request": digest(run.records[key + "/intent"]),
            "response": digest(run.records[key + "/response"])}


def commit(run, key, request, result):
    """Only a durable, scoped response can become a completed call."""
    run.verify()
    require(key + "/intent" in run.records and key + "/response" in run.records
            and same_record(run.records[key + "/intent"], request)
            and same_record(run.records[key + "/response"], result), "unbound response")
    return run.put(key + "/commit", _binding(run, key))


def restore(run, key, request):
    run.verify()
    if key + "/intent" not in run.records:
        require(run.token is not None, "missing replay checkpoint")
        return None
    intent = run.records[key + "/intent"]
    require(same_record(intent, request), "request identity changed")
    result = run.records.get(key + "/response")
    if result is None:
        raise Halt("outcome unknown, reconcile before continuing: " + key)
    receipt = run.records.get(key + "/commit")
    if receipt is None:
        commit(run, key, intent, result)
    else:
        require(same_record(receipt, _binding(run, key)), "receipt mismatch")
    return result
