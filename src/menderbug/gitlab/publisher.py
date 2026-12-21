"""Create and update GitLab discussions and the summary note."""

import logging
import re

from menderbug.gitlab.client import gitlab, identity
from menderbug.projects import Failure
from menderbug.publication.notes import checked, translate
from menderbug.publication.threads import Publisher, position
from menderbug.review.context import Snapshot

log = logging.getLogger("menderbug")


class GitLabPublisher(Publisher):
    def __init__(self, plan):
        self.plan = plan
        self.account, self.token = identity(plan.project)
        self.base = f"projects/{plan.project.id}/merge_requests/{plan.iid}"
        self.refs = self.head()
        self.threads = {}
        self.summary = None
        self.diffs = None
        for d in self.pages("/discussions"):
            n = d["notes"][0]
            if n["author"]["id"] != self.account["id"] or n["system"]:
                continue
            if n.get("type") != "DiffNote" and n["body"].rstrip().endswith(plan.marker):
                if self.summary:
                    raise Failure("multiple_bot_summaries")
                self.summary = n
            if not d["individual_note"] and n.get("type") == "DiffNote":
                match = re.search(
                    rf"<!-- {re.escape(plan.tag)}:issue:([VS]\d+-\d+) -->\s*$",
                    n["body"],
                )
                if match:
                    if match[1] in self.threads:
                        raise Failure("multiple_bot_threads")
                    self.threads[match[1]] = d

    def pages(self, suffix):
        page = 1
        while True:
            batch = gitlab(
                self.base + suffix + f"?per_page=100&page={page}", self.token
            )
            if not isinstance(batch, list):
                raise Failure("invalid_gitlab_page")
            yield from batch
            if len(batch) < 100:
                break
            page += 1

    def head(self):
        mr = gitlab(self.base, self.token)
        if mr["state"] == "locked":
            # A failing merge can return to opened with the very same head.
            raise Failure("locked_mr")
        if mr["state"] != "opened" or mr["sha"] != self.plan.sha:
            raise Failure("stale_or_closed_mr")
        self.plan.project.policy.require_head(
            self.plan.iid, self.plan.sha, mr, bot=self.account
        )
        refs = mr.get("diff_refs") or {}
        if (
            refs.get("head_sha") != self.plan.sha
            or not refs.get("base_sha")
            or not refs.get("start_sha")
        ):
            raise Failure("diff_not_ready")
        return {key: refs[key] for key in ("base_sha", "start_sha", "head_sha")}

    def write(self, suffix, data, method="POST"):
        if "body" in data:
            checked(data["body"])
        if self.head() != self.refs:
            raise Failure("diff_refs_changed")
        return gitlab(self.base + suffix, self.token, data, method)

    def verify(self, note, body):
        if (
            note["body"].strip() != body.strip()
            or note["author"]["id"] != self.account["id"]
        ):
            raise Failure("published_note_mismatch")

    def anchor(self, f):
        ref, num = self.plan.locations[f.key]
        if f.deleted:
            base = self.refs["base_sha"]
            if ref != base:
                num = translate(
                    Snapshot(self.plan.project, ref, base), f.file, num, ref, base
                )
        elif ref != self.plan.sha:
            return None
        if not num:
            return None
        if self.diffs is None:
            self.diffs = {d["new_path"]: d for d in self.pages("/diffs")}
        diff = self.diffs.get(f.file)
        if diff and diff.get("diff"):
            return position(diff, self.refs, num, f.deleted)
        return None

    def create(self, f, pos):
        body = f.message() + "\n\n" + self.plan.thread_marker(f)
        d = self.write("/discussions", {"body": body, "position": pos})
        actual = gitlab(self.base + "/discussions/" + d["id"], self.token)
        root = actual["notes"][0]
        self.verify(root, body)
        if not root.get("resolvable") or not all(
            (root.get("position") or {}).get(k) == v for k, v in pos.items()
        ):
            raise Failure("published_position_mismatch")
        self.threads[f.key] = actual
        return actual

    def update(self, f, d):
        if f.kind == "新增":
            return True
        root = d["notes"][0]
        path = "/discussions/" + d["id"]
        body = self.updated_body(f, root)
        # A previously processed finding must not override a later manual decision.
        if f.sha != self.plan.sha and self.change_marker(f) in root["body"]:
            return root.get("resolved") == f.fixed

        def read_root():
            current = gitlab(self.base + path, self.token)["notes"][0]
            if current["id"] != root["id"]:
                raise Failure("discussion_root_mismatch")
            self.verify(current, body)
            return current

        if root["body"].strip() != body:
            self.write(path + "/notes/" + str(root["id"]), {"body": body}, "PUT")
        # A retry may already have written the note but not resolved the thread.
        current = read_root()
        if current.get("resolved") == f.fixed:
            return True
        try:
            self.write(path, {"resolved": f.fixed}, "PUT")
        except Failure as exc:
            if str(exc) != "gitlab_http_403":
                raise
            log.warning(
                "NOTE_RESOLVE_FORBIDDEN project=%s mr=%s issue=%s",
                self.plan.project.id,
                self.plan.iid,
                f.key,
            )
            return False
        if read_root().get("resolved") != f.fixed:
            raise Failure("discussion_state_mismatch")
        return True

    def finish(self, body):
        note = self.summary
        if not note:
            note = self.write("/notes", {"body": body})
        elif note["body"].strip() != body.strip():
            self.write("/notes/" + str(note["id"]), {"body": body}, "PUT")
        saved = gitlab(self.base + "/notes/" + str(note["id"]), self.token)
        self.verify(saved, body)
        self.head()
        return f"{self.plan.url}#note_{saved['id']}"
