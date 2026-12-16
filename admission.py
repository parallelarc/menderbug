"""Per-project review budgets and bounded waiting work for the single worker."""

import json
import logging
import threading
import time
from collections import OrderedDict
from datetime import date

import projects
from projects import Failure

log = logging.getLogger("review")


def _budget(policy):
    path = projects.DATA / f"{policy.key}-usage.json"
    today = date.today()
    try:
        entry = json.loads(path.read_text())
    except FileNotFoundError:
        return path, today, 0, 0
    except ValueError as exc:
        raise Failure("invalid_review_usage") from exc
    try:
        previous = date.fromisoformat(entry["day"])
        used = entry["used"]
        last = entry.get("last", 0)
        if previous > today or any(type(n) is not int or n < 0 for n in (used, last)):
            raise ValueError
    except (ValueError, TypeError, KeyError) as exc:
        raise Failure("invalid_review_usage") from exc
    # Reset only the count at midnight. A failing first request must not
    # repeatedly spend the last slot before the next request gets a turn.
    return path, today, used if previous == today else 0, last


def usage(policy, *, reserve_for=None):
    path, today, count, _ = _budget(policy)
    if reserve_for is None:
        return count
    if count >= policy.daily_limit:
        raise Failure("daily_limit")
    # Only the worker under the listener lock writes. Persist the count and
    # rotation point together before starting tests or calling the model.
    entry = {"day": today.isoformat(), "used": count + 1, "last": int(reserve_for)}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entry))
    tmp.replace(path)
    return count + 1


class ReviewQueue:
    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = OrderedDict()
        self.running = None
        self.last_attempt = {}

    def discard(self, project, iid):
        with self.changed:
            self.waiting.pop((project.id, iid), None)

    def batch(self, project, candidates, cached):
        if not candidates:
            return [], {}
        policy = project.policy
        try:
            _, today, used, last = _budget(policy)
            remaining = max(0, policy.daily_limit - used)
        except (OSError, Failure):
            log.error("REVIEW_DEFERRED project=%s reason=usage_unavailable", project.id)
            today = date.today()
            remaining = last = 0
        # Keep the running head recoverable on disk, behind every actual
        # waiter. A newer head of that same request still needs a queue slot.
        with self.changed:
            queued = {iid for pid, iid in self.waiting if pid == project.id}
            # Each scan sees a different subset of closed requests. Prefer
            # the least recently attempted one even if it missed a scan.
            day, recent = self.last_attempt.get(project.id, (None, {}))
            attempts = recent.copy() if day == today else {}
            active = (
                self.running[1:3]
                if self.running and self.running[0].id == project.id
                else None
            )
        if active or attempts or last or len(candidates) > policy.queue_limit:
            candidates.sort(
                key=lambda pair: (
                    tuple(pair) == active,
                    pair[0] not in queued,
                    attempts.get(pair[0], 0),
                    int(pair[0]) <= last,
                    int(pair[0]),
                )
            )
        waiting, deferred = [], {}
        for iid, sha in candidates:
            fresh = iid not in cached
            if len(waiting) == policy.queue_limit or (fresh and not remaining):
                deferred[iid] = sha
                continue
            waiting.append([iid, sha])
            if fresh:
                remaining -= 1
        if deferred:
            log.info(
                "REVIEW_DEFERRED project=%s count=%d reason=%s",
                project.id,
                len(deferred),
                "queue_limit" if len(waiting) == policy.queue_limit else "daily_limit",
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

    def task_done(self, *, advance=True):
        with self.changed:
            if advance:
                project, iid, _, _ = self.running
                today = date.today()
                day, recent = self.last_attempt.get(project.id, (today, {}))
                if day != today:
                    recent = {}
                recent[iid] = time.monotonic_ns()
                self.last_attempt[project.id] = today, recent
            self.running = None
