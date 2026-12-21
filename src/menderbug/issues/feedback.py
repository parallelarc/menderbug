"""Incremental, untrusted feedback for an already authorized Issue cycle."""

from copy import deepcopy
import hashlib
import re

from menderbug.review.discussions import Evidence, visible


# Ignore acknowledgements only when they account for the entire comment.
REACTION = re.compile(
    r"(?:[+-]1|:thumbsup:|:tada:|:heart:|:rocket:|:white_check_mark:|"
    r"lgtm|looks good(?: to me)?|approved?|thanks?(?: you)?|ok(?:ay)?|"
    r"great(?: job| work)?|nice(?: work)?|ship it|done|resolved|fixed|收到|已阅|同意|赞同?|谢谢|感谢|辛苦了|"
    r"没问题|没有问题|通过|已解决|已修复|可以合并|支持|好的?|[\W_])*+", re.I,
)


def version(body, state=""):
    return hashlib.sha256((state + "\0" + body.strip()).encode()).hexdigest()


def published(cycle, ref, body):
    # Only called after platform read-back, including recovery of a lost POST.
    if "feedback" in cycle:
        cycle["feedback"].setdefault("versions", {})[ref] = version(body)


class Inbox:
    def __init__(self, project, cycle):
        self.cycle = cycle
        self.baseline = "feedback" not in cycle
        self.cursor = cycle.setdefault("feedback", {})
        self.versions = self.cursor.setdefault("versions", {})
        self.project = project
        self.clean = None
        self.added = False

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
        return state == "CHANGES_REQUESTED" or not REACTION.fullmatch(body.strip())

    def add(self, ref, note, *, root=None, parent=None, path="", line=None, side="new"):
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
    fields = ("head", "feedback", "findings", "sources", "threads", "feedback_pending")
    staged = {key: deepcopy(cycle[key]) for key in fields if key in cycle}
    inbox = Inbox(project, staged)
    changes(project, int(number), inbox)
    cycle.update(staged)
    return inbox.added
