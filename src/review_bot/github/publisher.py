"""Publish one GitHub PR summary and keep review threads tied to finding IDs."""

import logging
import re

from review_bot.github.client import sha
from review_bot.projects import Failure
from review_bot.publication.notes import checked, translate
from review_bot.publication.threads import Publisher, position
from review_bot.review.context import Snapshot

log = logging.getLogger("review")

THREADS = """
query Threads($owner:String!, $name:String!, $number:Int!, $after:String) {
  repository(owner:$owner,name:$name) {
    pullRequest(number:$number) {
      reviewThreads(first:100,after:$after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved comments(first:1) { nodes { id } } }
      }
    }
  }
}"""


class GitHubPublisher(Publisher):
    def __init__(self, plan):
        self.plan = plan
        self.project = plan.project
        self.account = self.project.identity()
        self.refs = self.head()
        self.threads = {}
        self.summary = None
        self.diffs = None
        for note in self.project.pages(f"/issues/{plan.iid}/comments"):
            if self.owned(note) and self.marked_body(note).rstrip().endswith(
                plan.marker
            ):
                if self.summary:
                    raise Failure("multiple_bot_summaries")
                self.summary = note
        for note in self.project.pages(f"/pulls/{plan.iid}/comments"):
            if not self.owned(note) or note.get("in_reply_to_id"):
                continue
            match = re.search(
                rf"<!-- {re.escape(plan.tag)}:issue:([VS]\d+-\d+) -->\s*$",
                self.marked_body(note),
            )
            if match:
                if match[1] in self.threads:
                    raise Failure("multiple_bot_threads")
                self.threads[match[1]] = {"notes": [note]}

    def owned(self, note):
        return (note.get("user") or {}).get("id") == self.account["id"]

    def marked_body(self, note):
        # Recognize earlier markers without taking ownership of unrelated personal comments.
        old = f"<!-- codex-mr-review:{self.project.id}:{self.plan.iid}:"
        return note["body"].replace(old, f"<!-- {self.plan.tag}:")

    def head(self):
        pr = self.project.pull(self.plan.iid)
        if pr["state"] != "open" or pr["head"]["sha"] != self.plan.sha:
            raise Failure("stale_or_closed_mr")
        self.project.policy.require_head(
            self.plan.iid, self.plan.sha, pr, bot=self.account
        )
        return {"head_sha": self.plan.sha, "start_sha": pr["base"]["sha"]}

    def guard(self):
        if self.head() != self.refs:
            raise Failure("diff_refs_changed")

    def write(self, path, data, method="POST"):
        checked(data["body"], "github.com")
        self.guard()
        return self.project.api(path, data, method)

    def verify(self, note, body):
        if not self.owned(note) or note["body"].strip() != body.strip():
            raise Failure("published_note_mismatch")

    def anchor(self, f):
        if self.diffs is None:
            self.diffs = {}
            for item in self.project.pages(f"/pulls/{self.plan.iid}/files"):
                diff = {
                    "new_path": item["filename"],
                    "old_path": item.get("previous_filename", item["filename"]),
                    "diff": item.get("patch"),
                }
                self.diffs[diff["new_path"]] = diff
                self.diffs.setdefault(diff["old_path"], diff)
        if f.deleted:
            base = self.refs["start_sha"]
            compare = self.project.api(f"/compare/{base}...{self.plan.sha}?per_page=1")
            merge = sha(compare["merge_base_commit"]["sha"])
            if f.start != merge:
                # Incremental deletion lines can refer to a prior head rather than the PR base.
                line = translate(
                    Snapshot(self.project, f.start, merge),
                    f.file,
                    f.line,
                    f.start,
                    merge,
                )
                if not line:
                    return None
            else:
                line = f.line
        else:
            ref, line = self.plan.locations[f.key]
            if ref != self.plan.sha:
                return None
        diff = self.diffs.get(f.file)
        if not diff or not diff["diff"]:
            return None
        if not position(diff, {}, line, f.deleted):
            return None
        return {
            "path": diff["new_path"],
            "line": line,
            "side": "LEFT" if f.deleted else "RIGHT",
            "commit_id": self.plan.sha,
        }

    def create(self, f, pos):
        body = f.message() + "\n\n" + self.plan.thread_marker(f)
        created = self.write(f"/pulls/{self.plan.iid}/comments", {"body": body, **pos})
        actual = self.project.api(f"/pulls/comments/{created['id']}")
        self.verify(actual, body)
        if any(actual.get(k) != v for k, v in pos.items()):
            raise Failure("published_position_mismatch")
        return {"notes": [actual]}

    def thread(self, node):
        owner, name = self.project.policy.path.split("/")
        variables = {
            "owner": owner,
            "name": name,
            "number": int(self.plan.iid),
            "after": None,
        }
        while True:
            data = self.project.graphql(THREADS, variables)
            page = data["repository"]["pullRequest"]["reviewThreads"]
            for thread in page["nodes"]:
                nodes = thread["comments"]["nodes"]
                if nodes and nodes[0]["id"] == node:
                    return thread
            if not page["pageInfo"]["hasNextPage"]:
                raise Failure("github_thread_not_found")
            variables["after"] = page["pageInfo"]["endCursor"]

    def update(self, f, d):
        if f.kind == "新增":
            return True
        note = d["notes"][0]
        # Preserve the same ownership and status-marker checks as GitLab.
        root = {
            **note,
            "type": "DiffNote",
            "author": note["user"],
            "body": self.marked_body(note),
        }
        body = self.updated_body(f, root)
        if f.sha != self.plan.sha and self.change_marker(f) in root["body"]:
            return self.thread(note["node_id"])["isResolved"] == f.fixed
        path = f"/pulls/comments/{note['id']}"
        if note["body"].strip() != body:
            self.write(path, {"body": body}, "PATCH")
        self.verify(self.project.api(path), body)
        thread = self.thread(note["node_id"])
        if thread["isResolved"] != f.fixed:
            action = "resolveReviewThread" if f.fixed else "unresolveReviewThread"
            query = f"mutation Update($id:ID!) {{ {action}(input:{{threadId:$id}}) {{ thread {{ id isResolved }} }} }}"
            self.guard()
            try:
                updated = self.project.graphql(query, {"id": thread["id"]})[action][
                    "thread"
                ]
            except Failure as exc:
                if str(exc) not in ("github_graphql_forbidden", "github_http_403"):
                    raise
                log.warning(
                    "NOTE_RESOLVE_FORBIDDEN project=%s mr=%s issue=%s action=%s",
                    self.project.id,
                    self.plan.iid,
                    f.key,
                    action,
                )
                return False
            if updated["id"] != thread["id"] or updated["isResolved"] != f.fixed:
                raise Failure("discussion_state_mismatch")
        return True

    def finish(self, body):
        note = self.summary
        if note is None:
            note = self.write(f"/issues/{self.plan.iid}/comments", {"body": body})
        elif note["body"].strip() != body.strip():
            self.write(f"/issues/comments/{note['id']}", {"body": body}, "PATCH")
        saved = self.project.api(f"/issues/comments/{note['id']}")
        self.verify(saved, body)
        self.guard()
        return f"{self.plan.url}#issuecomment-{saved['id']}"
