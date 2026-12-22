"""Incremental, untrusted feedback for an already authorized Issue cycle."""

from copy import deepcopy
import hashlib
from itertools import islice
import re
import unicodedata

from menderbug.projects import Failure
from menderbug.review.discussions import Evidence, visible


# Match entire acknowledgements. Keep operators and code delimiters out
# of the punctuation and emoji set: an inline suggestion can be all symbols.
REACTION = re.compile(
    r"(?:[+-]1|:[+-]1:|:thumbsup:|:tada:|:heart:|:rocket:|:white_check_mark:|"
    r"lgtm|looks good(?: to me)?|approved?|ok(?:ay)?|"
    r"thanks?(?: you)?(?: (?:very|so) much| a lot)?"
    r"(?: for (?:the (?:fix(?:es)?|updates?|changes?)|fixing (?:this|it)))?|"
    r"great(?: job| work)?|nice(?: work)?|ship it|done|resolved|fixed|收到|已阅|同意|赞同?|"
    r"(?:非常|十分)?(?:谢谢|感谢)(?:修复|修改|更新)?|辛苦了|"
    r"没问题|没有问题|通过|已解决|已修复|可以合并|支持|好的?|"
    r"[ .,:;!?…–—，。！？、：；❤♥❣☺✅✔☑✊✋✌✨⭐♂♀⚧\ufe0f\u200d\U0001F300-\U0001FAFF])*+", re.I,
)
EMPHASIS = re.compile(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)([^*_\n]{1,256}?)(?<!\s)\1(?!\w)")


def acknowledgement(body):
    """Recognize whole acknowledgements without removing code or standalone operators."""
    plain = " ".join(unicodedata.normalize("NFKC", body).split())
    if not plain:
        return True
    plain = EMPHASIS.sub(r"\2", plain)
    # A hyphen between two phrases or a Markdown bullet is not a minus suggestion.
    plain = re.sub(r"(?<!\S)-(?=\s)", " ", plain)
    return bool(REACTION.fullmatch(plain))


def version(body, state=""):
    return hashlib.sha256((state + "\0" + body.strip()).encode()).hexdigest()


def posting(cycle, kind, target, body):
    if "feedback" in cycle:
        cycle["feedback"].setdefault("posting", {})[version(body)] = [kind, target]


def published(cycle, ref, body):
    # Only called after platform read-back, including recovery of a lost POST.
    if "feedback" in cycle:
        cursor = cycle["feedback"]
        digest = version(body)
        cursor.setdefault("versions", {})[ref] = digest
        cursor.get("posting", {}).pop(digest, None)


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
        if [snapshot(row) for row in islice(read(), crossed)] != records[:crossed]:
            raise PageShift("comment page shifted")


class Inbox:
    def __init__(self, project, cycle):
        self.cycle = cycle
        self.baseline = "feedback" not in cycle
        self.cursor = cycle.setdefault("feedback", {})
        self.versions = self.cursor.setdefault("versions", {})
        self.project = project
        self.clean = None
        self.added = False
        self.observed = False

    def take(self, ref, note, state=""):
        if not visible(note):
            return False
        body = note.get("body") or ""
        digest = version(body, state)
        if self.versions.get(ref) == digest:
            return False
        self.versions[ref] = digest
        if self.baseline:
            return False
        actionable = state == "CHANGES_REQUESTED" or not acknowledgement(body)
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
        del posting[digest]
        return True

    def add(self, ref, note, *, root=None, parent=None, path="", line=None, side="new"):
        if self.recovered(ref, note, root):
            return
        c = self.cycle
        if self.clean is None:
            self.clean = Evidence(self.project).clean
        key = f"F{len(c['findings']) + 1}"
        detail = self.clean(note.get("body"))[:4000] or "审查者请求修改，未附说明。"
        if parent and visible(parent):
            detail += "\n讨论原文：" + self.clean(parent.get("body"))[:1600]
        c["findings"][key] = {
            "id": key, "status": "new", "sha": c["head"],
            "criterion": f"核实外部审查意见 {ref}", "detail": detail,
            "file": self.clean(path)[:300] or "请求讨论",
            "line": line if type(line) is int and line > 0 else 1, "side": side,
        }
        c.setdefault("sources", {})[key] = ref
        c.setdefault("feedback_pending", []).append(key)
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
