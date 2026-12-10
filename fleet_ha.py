"""
Router high availability with majority leases and fencing epochs.

Three voters: router A, router B and a witness (a tiny process on any third computer:
`python router.py witness`). A router may serve ONLY while it holds a lease granted by a
majority (2 of 3) of voters. Each voter grants its vote to one router at a time, for a fixed
time (LEASE_S). So:

  * Two routers can never both hold a majority at once, whatever the network does:
    any two majorities of three share a voter, and a voter only grants to one holder.
  * A router counts its lease from the moment it SENT the request and drops it SAFETY_S
    before it would run out at the voters. It therefore stops serving before any voter
    can hand its vote to the other router (clocks may drift a little, not jump).
  * Every change of leader increases the epoch (a fencing token). Voters remember the
    highest epoch they have seen (the witness writes it to disk). Agents remember it too
    and ignore any router that shows an older epoch, so a deposed router cannot command them.
  * If the witness is down, the two routers still form a majority; if one router is down,
    the other plus the witness do. Any single failure is survived; a router cut off from both
    others steps down instead of carrying on alone.
"""

import json
import os
import random
import time

LEASE_S = float(os.environ.get("HA_LEASE_S", "6"))
SAFETY_S = float(os.environ.get("HA_SAFETY_S", "1.5"))
RENEW_EVERY_S = float(os.environ.get("HA_RENEW_S", "1.5"))


class Voter:
    """One vote. Grants it to one candidate at a time, for LEASE_S seconds.

    Durability: the holder, the lease deadline and the epoch are written to disk (fsync'd file and
    directory, atomic rename) BEFORE a grant is returned. If that write fails, the vote is refused.
    After a restart the voter restores them, and for one full lease period (the restart cooldown)
    it grants only to the holder it had voted for. So even if its state file was lost, it cannot
    hand its vote to a second router while the first may still be relying on it."""

    def __init__(self, state_path=None, lease_s=LEASE_S):
        self.path, self.holder, self.expires, self.epoch, self.last_holder = state_path, None, 0.0, 0, None
        self.cooldown_until = time.time() + lease_s + SAFETY_S     # restart cooldown
        self.restored = False
        if state_path and os.path.exists(state_path):
            try:
                d = json.load(open(state_path))
                self.epoch = int(d.get("epoch", 0))
                self.holder, self.expires = d.get("holder"), float(d.get("expires", 0.0))
                self.last_holder = d.get("last_holder")
                self.restored = True
            except (OSError, ValueError, TypeError):
                pass                                   # unreadable: the cooldown still protects us
        if state_path is None:
            self.cooldown_until = 0.0                  # in-memory voter (tests): nothing to forget
        if os.environ.get("HA_TEST_FORGETFUL_VOTER") == "1":   # test only: behave like the old voter
            self.holder, self.expires, self.last_holder, self.cooldown_until = None, 0.0, None, 0.0

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        data = json.dumps({"epoch": self.epoch, "holder": self.holder, "expires": self.expires,
                           "last_holder": self.last_holder, "saved": time.time()})
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)
        try:                                           # make the rename itself durable
            dfd = os.open(os.path.dirname(os.path.abspath(self.path)), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass                                       # Windows cannot fsync a directory

    def vote(self, candidate, epoch_seen=0, release=False, lease_s=LEASE_S):
        now = time.time()
        old = (self.holder, self.expires, self.epoch, self.last_holder)
        if epoch_seen > self.epoch:
            self.epoch = epoch_seen
        if release:
            if self.holder == candidate:
                self.holder, self.expires = None, 0.0
            self._commit(old)
            return {"granted": False, "epoch": self.epoch, "holder": self.holder}
        if now < self.cooldown_until and candidate != self.holder:
            self._commit(old)
            return {"granted": False, "epoch": self.epoch, "holder": self.holder,
                    "reason": "restart cooldown", "expires_in": round(self.cooldown_until - now, 2)}
        if self.holder not in (None, candidate) and now < self.expires:
            self._commit(old)
            return {"granted": False, "epoch": self.epoch, "holder": self.holder,
                    "expires_in": round(self.expires - now, 2)}
        if candidate != self.last_holder:             # a new leader: new fencing epoch
            self.epoch += 1
            self.last_holder = candidate
        self.holder, self.expires = candidate, now + lease_s
        try:
            self._save()                               # durable BEFORE the grant leaves this voter
        except OSError:
            self.holder, self.expires, self.epoch, self.last_holder = old
            return {"granted": False, "epoch": self.epoch, "holder": self.holder, "reason": "cannot persist"}
        return {"granted": True, "epoch": self.epoch, "holder": candidate}

    def _commit(self, old):
        if (self.holder, self.expires, self.epoch, self.last_holder) != old:
            try:
                self._save()
            except OSError:
                pass


class Elector:
    """Runs on each router. `ask(url, body)` sends a vote request to a remote voter and returns
    the JSON reply or None. Remote voters: the peer router and the witness."""

    def __init__(self, me, own_voter, remotes, ask, log, primary=False):
        self.me, self.own, self.remotes, self.ask, self.log = me, own_voter, remotes, ask, log
        self.primary = primary
        self.lease_until, self.epoch, self.was_active = 0.0, own_voter.epoch, False
        self.isolated = False                         # test hook: pretend the network is cut
        self.blocked = set()                          # test hook: remote URLs we pretend not to reach
        self.backoff_until = 0.0

    def active(self):
        return time.time() < self.lease_until

    async def round(self):
        """Try to get or renew a majority lease. Called every RENEW_EVERY_S."""
        if time.time() < self.backoff_until:
            self._check_change()
            return
        sent = time.time()
        remote = []
        for url in self.remotes:                      # remote votes first, own vote last
            r = None if (self.isolated or url in self.blocked) else await self.ask(
                url, {"candidate": self.me, "epoch": self.epoch})
            remote.append(r)
        replies = remote + [self.own.vote(self.me, max([r["epoch"] for r in remote if r] + [self.epoch]))]
        granted = [r for r in replies if r and r.get("granted")]
        seen = max([r["epoch"] for r in replies if r] + [self.epoch])
        if len(granted) * 2 > len(replies):           # majority
            self.epoch = seen
            self.lease_until = sent + LEASE_S - SAFETY_S
        else:
            # no majority: give back the votes we did get so the other router can win, then wait
            self.own.vote(self.me, seen, release=True)
            for url, r in zip(self.remotes, remote):
                if r and r.get("granted") and not self.isolated and url not in self.blocked:
                    await self.ask(url, {"candidate": self.me, "epoch": seen, "release": True})
            self.epoch = seen
            self.backoff_until = time.time() + (0.3 if self.primary else 1.0) + random.random()
        self._check_change()

    def _check_change(self):
        a = self.active()
        if a != self.was_active:
            self.log(f"HA: this router is now {'ACTIVE' if a else 'STANDBY'} (epoch {self.epoch})")
            self.was_active = a

    async def step_down(self):
        self.lease_until = 0.0
        self.own.vote(self.me, self.epoch, release=True)
        for url in self.remotes:
            await self.ask(url, {"candidate": self.me, "epoch": self.epoch, "release": True})
        self._check_change()
