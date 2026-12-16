"""Per-project review budgets and bounded waiting work for the single worker."""

import json
import logging
import threading
from collections import OrderedDict
from datetime import date

import projects
from projects import Failure

log = logging.getLogger("review")


def usage(policy, *, reserve=False):
    # The listener owns the state lock and only its review worker reserves slots.
    # Write before starting work, so a crash cannot silently refund a paid call.
    path = projects.DATA / f"{policy.key}-usage.json"
    today = date.today()
    count = 0
    try:
        entry = json.loads(path.read_text())
    except FileNotFoundError:
        pass
    except ValueError as exc:
        raise Failure("invalid_review_usage") from exc
    else:
        try:
            previous = date.fromisoformat(entry["day"])
            used = entry["used"]
            if type(used) is not int or used < 0 or previous > today:
                raise ValueError
        except (ValueError, TypeError, KeyError) as exc:
            raise Failure("invalid_review_usage") from exc
        if previous == today:
            count = used
    if reserve:
        if count >= policy.daily_limit:
            raise Failure("daily_limit")
        count += 1
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"day": today.isoformat(), "used": count}))
        tmp.replace(path)
    return count


class ReviewQueue:
    def __init__(self):
        self.changed = threading.Condition()
        self.waiting = OrderedDict()
        self.running = None
        self.last_started = {}

    def discard(self, project, iid):
        with self.changed:
            self.waiting.pop((project.id, iid), None)

    def batch(self, project, candidates):
        limit = project.policy.queue_limit
        if len(candidates) <= limit:
            return candidates, []
        # Refresh queued heads first. Rotate the rest past the last attempt so
        # repeatedly failing requests cannot monopolize the next scan.
        with self.changed:
            queued = {iid for pid, iid in self.waiting if pid == project.id}
            cursor = self.last_started.get(project.id, 0)
        ordered = sorted(
            candidates,
            key=lambda pair: (
                pair[0] not in queued,
                int(pair[0]) <= cursor,
                int(pair[0]),
            ),
        )
        return ordered[:limit], ordered[limit:]

    def submit(self, project, iid, sha, path, *, recovery=False):
        key = project.id, iid
        with self.changed:
            if self.running == path:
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
            self.running = job[3]
            self.last_started[job[0].id] = int(job[1])
            return job

    def task_done(self):
        with self.changed:
            self.running = None
