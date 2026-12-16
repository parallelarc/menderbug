"""Bounded per-project queues for the single review worker."""

import logging
import threading
import time
from collections import OrderedDict

log = logging.getLogger("review")


class ReviewQueue:
    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = OrderedDict()
        self.running = None
        self.last_attempt = {}

    def discard(self, project, iid):
        with self.changed:
            self.waiting.pop((project.id, iid), None)

    def batch(self, project, candidates, unchecked, previous):
        limit = project.policy.queue_limit
        outstanding = {iid for iid, _ in candidates} | unchecked.keys()
        # Keep the running head recoverable on disk, behind every actual
        # waiter. A newer head of that same request still needs a queue slot.
        with self.changed:
            queued = {iid for pid, iid in self.waiting if pid == project.id}
            # Partial scans must retain retry order for unchecked requests.
            # Forget completed requests so a long-lived listener stays bounded.
            attempts = self.last_attempt.get(project.id, {})
            self.last_attempt[project.id] = {
                iid: stamp for iid, stamp in attempts.items() if iid in outstanding
            }
            active = (
                self.running[1:3]
                if self.running and self.running[0].id == project.id
                else None
            )
        if active or queued or attempts or len(candidates) > limit:
            # Restore waiting requests before breaking ties by request number.
            saved = {iid for iid, _ in previous}
            candidates.sort(
                key=lambda pair: (
                    tuple(pair) == active,
                    pair[0] not in queued,
                    attempts.get(pair[0], 0),
                    pair[0] not in saved,
                    int(pair[0]),
                )
            )
        waiting, deferred = candidates[:limit], dict(candidates[limit:])
        if deferred:
            log.info(
                "REVIEW_DEFERRED project=%s count=%d reason=queue_limit",
                project.id,
                len(deferred),
            )
        return waiting, deferred

    def submit(self, project, iid, sha, path, *, recovery=False):
        key = project.id, iid
        with self.changed:
            if self.running and self.running[3] == path:
                if not recovery:
                    self.waiting.pop(key, None)
                return
            if key in self.waiting:
                # A pending note for an older revision must not displace the live head.
                if recovery or self.waiting[key][2] == sha:
                    return
                log.info(
                    "REVIEW_COALESCED project=%s mr=%s sha=%s", project.id, iid, sha
                )
            elif (
                sum(pid == project.id for pid, _ in self.waiting)
                >= project.policy.queue_limit
            ):
                log.info(
                    "REVIEW_DEFERRED project=%s mr=%s reason=queue_limit",
                    project.id,
                    iid,
                )
                return
            self.waiting[key] = project, iid, sha, path
            self.changed.notify()

    def get(self):
        with self.changed:
            self.changed.wait_for(lambda: self.waiting)
            _, job = self.waiting.popitem(last=False)
            self.running = job
            return job

    def task_done(self):
        with self.changed:
            project, iid, _, _ = self.running
            self.last_attempt.setdefault(project.id, {})[iid] = time.monotonic_ns()
            self.running = None
