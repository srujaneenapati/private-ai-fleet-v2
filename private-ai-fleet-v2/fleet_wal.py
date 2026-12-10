"""
Write-ahead log for the router's durable state (keys and approvals, usage, deployments, learned
state), and its replication to the standby router.

Every change becomes a record {seq, epoch, file, sha256, data}: it is appended to state.wal and
fsync'd BEFORE the file itself is replaced, so a crash at any point leaves either the old file
or a WAL record that restores the new one on the next start. Records are full file contents
(the files are small), so applying one is idempotent and replay is simple.

The standby pulls records after the last one it applied, checks each record's hash, and applies
them in order. If it is too far behind, or its log diverged (it was a leader whose last writes never
reached the new leader), it takes a full snapshot instead and drops its own tail. Each pull reports
the standby's applied position, which is the acknowledgement the leader waits for on
changes that must not be lost (approvals and key changes made through the API).

Guarantees (see README "HA state"):
  API changes to approvals/keys/roles: durable on the leader before the reply; on the standby
      too when it is reachable (the reply says which).
  CLI changes (newkey, revoke, rotate...): durable on disk at once; the leader notices them within
      WATCH_S and replicates them like any other change.
  Usage counters, learned speeds: replicated asynchronously; a failover can lose the last ~1 s.
  In-flight requests: not replicated. Streams on a router that dies are cut; clients retry.
"""
import hashlib
import json
import os
import time
from collections import deque

WATCH_S = 0.5
KEEP_IN_MEMORY = 5000
COMPACT_BYTES = 8 * 1024 * 1024


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _fsync_write(path, text, mode=0o600):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class StateLog:
    def __init__(self, files, path="state.wal"):
        self.files, self.path = list(files), path
        self.seq, self.epoch_of = 0, {}                 # seq -> epoch of the leader that wrote it
        self.sha_of = {}                                # seq -> content hash: proves two logs agree
        self.recent = deque(maxlen=KEEP_IN_MEMORY)
        self.last_hash = {}                             # file -> sha256 of its last logged content
        self.enabled = False                            # only the serving router process writes the WAL
        self.standby_acked = 0
        self._load()

    # ---- startup: read the log, repair files a crash left behind -------------------------------
    def _load(self):
        if not os.path.exists(self.path):
            return
        last = {}
        with open(self.path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    break                               # a torn last line from a crash: ignore it
                if _digest(r["data"]) != r["sha256"]:
                    break
                self.seq = max(self.seq, r["seq"])
                self.epoch_of[r["seq"]] = r["epoch"]
                self.sha_of[r["seq"]] = r["sha256"]
                self.recent.append(r)
                last[r["file"]] = r
        for path, r in last.items():                    # the file must match its newest record
            self.last_hash[path] = r["sha256"]
            try:
                cur = open(path).read()
            except OSError:
                cur = None
            if cur is None or _digest(cur) != r["sha256"]:
                _fsync_write(path, r["data"])

    # ---- writing --------------------------------------------------------------------------------
    def record(self, path, text, epoch):
        """Log a new content for `path` (durably), then the caller replaces the file."""
        h = _digest(text)
        if self.last_hash.get(path) == h:
            return self.seq
        self.seq += 1
        r = {"seq": self.seq, "epoch": epoch, "t": round(time.time(), 3), "file": path, "sha256": h, "data": text}
        line = json.dumps(r) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        self.recent.append(r)
        self.epoch_of[self.seq] = epoch
        self.sha_of[self.seq] = h
        self.last_hash[path] = h
        if os.path.getsize(self.path) > COMPACT_BYTES:
            self.compact()
        return self.seq

    def watch(self, epoch):
        """Pick up changes made by other processes (the CLI) since the last look."""
        for path in self.files:
            try:
                text = open(path).read()
            except OSError:
                continue
            if self.last_hash.get(path) != _digest(text):
                self.record(path, text, epoch)

    def compact(self):
        """Rewrite the log as one record per file (current content), keeping sequence numbers rising."""
        keep = {}
        for r in self.recent:
            keep[r["file"]] = r
        text = "".join(json.dumps(r) + "\n" for r in sorted(keep.values(), key=lambda r: r["seq"]))
        _fsync_write(self.path, text)

    # ---- replication ----------------------------------------------------------------------------
    def since(self, seq, sha_at_seq):
        """Records after `seq`, or None if the follower must take a full snapshot instead.
        The follower proves it has the same history by the hash of its record at `seq`."""
        if seq > self.seq:
            return None                                 # follower is ahead: it diverged
        if seq and self.sha_of.get(seq) != sha_at_seq:
            return None                                 # same position, different history (or unknown)
        if self.recent and self.recent[0]["seq"] > seq + 1:
            return None                                 # too old for what we keep in memory
        return [r for r in self.recent if r["seq"] > seq]

    def snapshot(self):
        files = {}
        for p in self.files:
            try:
                files[p] = open(p).read()
            except OSError:
                files[p] = None
        return {"seq": self.seq, "epoch_at_seq": self.epoch_of.get(self.seq, 0),
                "sha_at_seq": self.sha_of.get(self.seq, ""), "files": files}

    def apply(self, records):
        """Follower: apply records in order (verified), keeping our own log identical to the leader's."""
        applied = 0
        for r in records:
            if r["seq"] != self.seq + 1 or _digest(r["data"]) != r["sha256"]:
                break
            line = json.dumps(r) + "\n"
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            _fsync_write(r["file"], r["data"])
            self.seq, self.epoch_of[r["seq"]] = r["seq"], r["epoch"]
            self.sha_of[r["seq"]] = r["sha256"]
            self.last_hash[r["file"]] = r["sha256"]
            self.recent.append(r)
            applied += 1
        return applied

    def install_snapshot(self, snap):
        """Follower: replace everything with the leader's state (drops a divergent tail)."""
        for p, text in snap["files"].items():
            if text is not None:
                _fsync_write(p, text)
                self.last_hash[p] = _digest(text)
        self.seq = snap["seq"]
        self.recent.clear()
        self.epoch_of = {snap["seq"]: snap["epoch_at_seq"]}
        self.sha_of = {snap["seq"]: snap.get("sha_at_seq", "")}
        _fsync_write(self.path, "")                     # our old log no longer describes this state

    def position(self):
        return self.seq, self.sha_of.get(self.seq, "")
