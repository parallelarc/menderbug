"""Bounded, per-review discussion evidence. Never follow links in user text."""

import json
import re
from contextlib import contextmanager
from itertools import islice

from menderbug.issues import agent
from menderbug.projects import Failure

MAX_ISSUES = 3
MAX_PAGES = 3
MAX_ROWS = 100 * MAX_PAGES
LINK = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]{0,15}://|www\.)[^\s<>`]+")
SECRET = re.compile(
    r"(?i)\b(?:bearer\s+|(?:[\w-]{0,50}(?:token|secret|password|api[_-]?key)|authorization)"
    r"[\"']?\s*[:=]\s*).*"
)


def visible(row):
    return not any(
        row.get(k) for k in ("internal", "confidential", "system", "private")
    )


def number(value):
    if type(value) is not int or value <= 0:
        raise ValueError("invalid discussion reference")
    return value


class Evidence:
    def __init__(self, project):
        self.policy = project.policy
        self.secrets = agent.collect_live_secrets()
        token = project.token
        if isinstance(token, str) and token:
            self.secrets.add(token)
        self.groups = {}
        self.missing = set()
        self.limited = set()
        self.issues = set()

    @contextmanager
    def source(self, scope):
        # A denied endpoint or malformed page must not discard other sources.
        try:
            yield
        except (
            Failure,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
        ):
            self.missing.add(scope)

    def rows(self, scope, rows):
        for index, row in enumerate(islice(rows, MAX_ROWS), 1):
            if index == MAX_ROWS:
                self.limited.add(scope)
            yield row

    def include_issue(self, iid):
        if iid in self.issues:
            return False
        if len(self.issues) >= MAX_ISSUES:
            self.limited.add("关联 Issue")
            return False
        self.issues.add(iid)
        return True

    def clean(self, value):
        text = agent.redact_known(value, self.secrets)
        text = SECRET.sub("[REDACTED]", LINK.sub("[link]", text))
        return text.encode("utf-8", "replace").decode()

    def add(self, scope, ref, row, *, body=None, reply_to=None, **fields):
        if not visible(row):
            return
        text = self.clean(row.get("body") if body is None else body)
        if len(text) > 1600:
            self.limited.add(scope)
            text = text[:800] + " […] " + text[-800:]
        item = {"ref": ref, "author": self.clean(self.policy.author_name(row))[:100]}
        for key, value in dict(
            created_at=row.get("submitted_at") or row.get("created_at"),
            updated_at=row.get("updated_at"),
            reply_to=reply_to,
            **fields,
        ).items():
            if isinstance(value, str) and value:
                item[key] = self.clean(value)[:300]
            elif type(value) in (int, bool) and key not in ("created_at", "updated_at"):
                item[key] = value
        if text:
            item["body"] = text
        threads = self.groups.setdefault(scope, {})
        threads.setdefault(reply_to or ref, {})[ref] = item

    def select(self, scope, threads):
        # Keep the root and latest response together, then fill in earlier replies.
        def activity(item):
            return item.get("updated_at") or item.get("created_at") or ""

        budget = 16000 if scope == "行内讨论" else 8000
        pairs, rest = [], []
        for root, notes in threads.items():
            first = notes.get(root)
            if first is None:
                self.missing.add(scope)
            replies = sorted(
                (n for key, n in notes.items() if key != root), key=lambda n: n.get("created_at") or activity(n)
            )
            pair = ([first] if first else []) + replies[-1:]
            pairs.append(pair)
            rest.extend(replies[:-1])
        pairs.sort(
            key=lambda pair: (
                pair[0]["ref"].startswith("issue-"),
                len(pair) > 1,
                activity(pair[-1]),
            ),
            reverse=True,
        )
        selected = {}

        def include(group):
            nonlocal budget
            cost = len(json.dumps(group, ensure_ascii=False))
            if cost > budget:
                self.limited.add(scope)
                return
            budget -= cost
            selected.update((item["ref"], item) for item in group)

        for pair in pairs:
            include(pair)
        for note in sorted(rest, key=activity, reverse=True):
            if note["reply_to"] in selected:
                include([note])
        return sorted(selected.values(), key=lambda n: n.get("created_at") or activity(n))

    def result(self, request):
        items = {key: self.select(key, value) for key, value in self.groups.items()}
        return {
            "request_author": self.clean(self.policy.author_name(request))[:100],
            "sources": items,
            "missing": sorted(self.missing),
            "truncated": sorted(self.limited),
        }


def collect(project, iid, request):
    if project.policy.provider == "github":
        from menderbug.github.discussions import read
    else:
        from menderbug.gitlab.discussions import read

    evidence = Evidence(project)
    read(project, int(iid), evidence)
    return evidence.result(request)


def report_header(evidence, result):
    """Only surface references generated for this review, never raw model text."""
    available = {}
    for scope, items in evidence["sources"].items():
        for item in items:
            ref = item["ref"]
            available[ref] = f"{scope} {ref}" if scope.startswith("Issue #") else ref
    refs = [
        available[ref]
        for ref in result.get("open_discussion_refs", [])
        if isinstance(ref, str) and ref in available
    ]
    header = ""
    if refs:
        header += "- 待核实讨论 " + "、".join(list(dict.fromkeys(refs))[:10]) + "\n"
    notices = []
    for key, label in (("missing", "未能完整读取"), ("truncated", "已截取")):
        if evidence[key]:
            notices.append(label + " " + "、".join(evidence[key]))
    if notices:
        header += "- 讨论范围 " + "，".join(notices) + "。缺失信息不代表共识。\n"
    return header
