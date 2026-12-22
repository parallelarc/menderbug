"""Incremental, untrusted feedback for an already authorized Issue cycle."""

from copy import deepcopy
import hashlib
from itertools import count, islice

from menderbug.issues.acknowledgements import acknowledgement
from menderbug.projects import Failure
from menderbug.review.discussions import Evidence, visible


MAX_FEEDBACK_BYTES = 64 * 1024


def finding_numbers(cycle):
    """Keep references stable even when a queued finding is withdrawn."""
    last = max((int(key[1:]) for key in cycle["findings"]), default=0)
    return count(max(last, cycle.get("feedback", {}).get("withdrawn_through", 0)) + 1)


class FeedbackTooLarge(Exception):
    """The full batch needs operator input. Do not commit any of its cursor."""


def version(body, state=""):
    return hashlib.sha256((state + "\0" + body.strip()).encode()).hexdigest()


def posting(cycle, kind, target, body):
    if "feedback" in cycle:
        cycle["feedback"].setdefault("posting", {})[version(body)] = [kind, target]


def _confirm(cursor, ref, digest):
    cursor.setdefault("versions", {})[ref] = digest
    intent = cursor.get("posting", {}).pop(digest, None)
    if intent and intent[1] == "request":
        # The final scan can save a receipt before the corresponding outbox
        # entry is removed. Keep that proof across a crash or stale read.
        cursor.setdefault("receipts", {})[digest] = ref


def confirmed(cycle, body):
    return version(body) in cycle.get("feedback", {}).get("receipts", {})


def delivered(cycle, body):
    cycle.get("feedback", {}).get("receipts", {}).pop(version(body), None)


def published(cycle, ref, body):
    # Only called after platform read-back, including recovery of a lost POST.
    if "feedback" in cycle:
        _confirm(cycle["feedback"], ref, version(body))


class IncompleteFeedback(ValueError):
    """Feedback was observed, but cannot be committed with a reliable cursor yet."""


class PageShift(IncompleteFeedback):
    """A crossed page changed before the scan could finish."""


def comment_rows(read, size, cutoff=""):
    """Recheck crossed page boundaries before committing an offset-based scan."""
    def snapshot(row):
        return row["id"], visible(row), version(row.get("body") or "")

    records = []
    for row in read():
        stamp = row.get("updated_at") or row.get("created_at")
        if cutoff and stamp and stamp < cutoff:
            break
        records.append(snapshot(row))
        yield row
    crossed = len(records) // size * size
    if crossed:
        # Check even when the next page was empty: its only row may have
        # shifted onto the preceding page. Never re-read beyond the delta.
        reread = iter(read())
        for expected in islice(records, crossed):
            row = next(reread, None)
            if row is None or snapshot(row) != expected:
                raise PageShift("comment page shifted")


class Inbox:
    def __init__(self, project, cycle):
        self.cycle = cycle
        self.baseline = "feedback" not in cycle
        self.cursor = cycle.setdefault("feedback", {})
        self.versions = self.cursor.setdefault("versions", {})
        self.project = project
        self.clean = None
        # An edit can arrive after other new notes in the same scan. Charge
        # unchanged queued bodies only once we know which ones were replaced.
        self.unchanged = {key: cycle["sources"][key] for key in cycle.get("feedback_pending", ())}
        self.queued = {ref: key for key, ref in self.unchanged.items()}
        self.withdrawn = set()
        self.numbers = finding_numbers(cycle)
        self.remaining = MAX_FEEDBACK_BYTES
        self.added = False
        self.observed = False

    def withdraw(self, ref):
        if self.queued.pop(ref, None):
            self.withdrawn.add(ref)

    def take(self, ref, note, state=""):
        if not visible(note):
            if ref in self.queued:
                self.withdraw(ref)
                self.versions.pop(ref, None)
            return False
        body = note.get("body") or ""
        digest = version(body, state)
        if self.versions.get(ref) == digest:
            return False
        self.versions[ref] = digest
        if self.baseline:
            return False
        actionable = state == "CHANGES_REQUESTED" or (state != "DISMISSED" and not acknowledgement(body))
        if not actionable:
            self.withdraw(ref)
        self.observed |= actionable
        return actionable

    def recovered(self, ref, note, root=None):
        """Match a lost POST even after a later revision replaced the outbox."""
        posting = self.cursor.get("posting", {})
        digest = self.versions[ref]
        if digest not in posting:
            return False
        kind, target = posting[digest]
        if not ref.startswith(kind + "-") or self.project.policy.author_id(note) != self.cycle["bot_id"]:
            return False
        if root is not None:
            if self.cycle["threads"].get(target, root) != root:
                return False
            self.cycle["threads"][target] = root
        _confirm(self.cursor, ref, digest)
        return True

    def _charge(self, ref, detail):
        self.remaining -= len(detail.encode("utf-8"))
        if self.remaining < 0:
            raise FeedbackTooLarge(ref)

    def finish(self):
        # Account by finding ID: older queues may contain several versions
        # of one source, all of which would be sent to the developer.
        c = self.cycle
        for key, ref in self.unchanged.items():
            if ref in self.withdrawn:
                self.cursor["withdrawn_through"] = max(self.cursor.get("withdrawn_through", 0), int(key[1:]))
                del c["sources"][key], c["findings"][key]
                c["threads"].pop(key, None)
            else:
                self._charge(ref, c["findings"][key]["detail"])
        if self.withdrawn:
            c["feedback_pending"] = [key for key in c["feedback_pending"] if key in c["findings"]]

    def add(self, ref, note, *, root=None, parent=None, path="", line=None, side="new"):
        if self.recovered(ref, note, root):
            return
        c = self.cycle
        if self.clean is None:
            self.clean = Evidence(self.project).clean
        detail = self.clean(note.get("body")) or "审查者请求修改，未附说明。"
        if parent and visible(parent):
            detail += "\n讨论原文：" + self.clean(parent.get("body"))
        # A digest covers the full body. Never mark a partial copy as read.
        self._charge(ref, detail)
        key = self.queued.pop(ref, None)
        if key is None:
            key = f"F{next(self.numbers)}"
            c.setdefault("sources", {})[key] = ref
            c.setdefault("feedback_pending", []).append(key)
        else:
            del self.unchanged[key]
        item = {
            "id": key, "status": "new", "sha": c["head"],
            "criterion": f"核实外部审查意见 {ref}", "detail": detail,
            "file": self.clean(path)[:300] or "请求讨论",
            "line": line if type(line) is int and line > 0 else 1, "side": side,
        }
        # Re-reading a pending thread may yield exactly the same context.
        if c["findings"].get(key) == item and c["threads"].get(key) == root:
            return
        c["findings"][key] = item
        if root is not None:
            c["threads"][key] = root
        self.added = True


def sync(project, number, cycle):
    """Commit the cursor and its findings together, only after all reads succeed."""
    if project.policy.provider == "github":
        from menderbug.github.discussions import changes
    else:
        from menderbug.gitlab.discussions import changes

    # Stage only the fields Inbox uses. History and requirements can be large.
    fields = ("head", "bot_id", "feedback", "findings", "sources", "threads", "feedback_pending")
    for attempt in range(2):
        staged = {key: deepcopy(cycle[key]) for key in fields if key in cycle}
        inbox = Inbox(project, staged)
        try:
            changes(project, int(number), inbox)
            inbox.finish()
            break
        except PageShift:
            if attempt:
                raise
        except (Failure, OSError, ValueError, KeyError, TypeError) as error:
            if (attempt or inbox.observed) and cycle.get("phase") == "ready":
                raise IncompleteFeedback("new feedback needs confirmation") from error
            raise
    cycle.update(staged)
    return inbox.added
