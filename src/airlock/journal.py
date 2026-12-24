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
    def __init__(self, store, conn, identity, token):
        self.store = store
        self.conn = conn
        self.identity = identity
        self.token = token
        self.records = {}
        self.head = ""
        self._read()

    def _owner(self):
        self.store._verify_directory()
        info = (self.store.path / "journal.sqlite3").lstat()
        require((info.st_dev, info.st_ino) == self.identity, "journal replaced")
        row = self.conn.execute("SELECT token,canceled,head FROM owner WHERE run=?",
                                (self.store.run_id,)).fetchone()
        require(row and (self.token is None or self.token == row[0]), "stale run owner")
        if row[1]:
            raise Halt("canceled")
        return row[2]

    def check(self):
        require(self._owner() == self.head, "journal changed")

    def _read(self):
        for seq, name, body, created, token, fingerprint in self.conn.execute(
                "SELECT * FROM log ORDER BY seq"):
            require(seq == len(self.records) + 1 and fingerprint == digest(
                [self.store.run_id, self.head, seq, name, body, created, token]), "invalid checkpoint")
            self.records[name] = strict_json(body)
            self.head = fingerprint
        self.check()

    def verify(self):
        fresh = Journal(self.store, self.conn, self.identity, self.token)
        require(fresh.head == self.head and fresh.records == self.records, "checkpoint changed")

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
                conn.execute("UPDATE owner SET token=?,pid=? WHERE run=?",
                             (token, os.getpid(), store.run_id))
        run = Journal(store, conn, identity, token)
        yield run
    finally:
        if conn:
            conn.close()
        os.close(fd)


def commit(run, key, request, result):
    """Only a durable, scoped response can become a completed call."""
    require(run.records.get(key + "/intent") == request and run.records.get(key + "/response") == result,
            "unbound response")
    return run.put(key + "/commit", {"request": digest(request), "response": digest(result)})


def restore(run, key, request):
    run.check()
    intent = run.records.get(key + "/intent")
    if intent is None:
        require(run.token is not None, "missing replay checkpoint")
        return None
    require(intent == request, "request identity changed")
    result = run.records.get(key + "/response")
    if result is None:
        raise Halt("outcome unknown, reconcile before continuing: " + key)
    receipt = run.records.get(key + "/commit")
    if receipt is None:
        commit(run, key, request, result)
    else:
        require(receipt == {"request": digest(request), "response": digest(result)}, "receipt mismatch")
    return result
