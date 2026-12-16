"""Provider-specific note publishers. Never expose the write identity to a reviewer."""

import logging
import re
import time
from contextlib import contextmanager

from context import Snapshot
from notes import REPORTS, Plan, checked, prose, translate
from projects import Failure, bot_token, gitlab, is_draft


def identity(project):
    token = bot_token(project.id)
    account = gitlab("user", token)
    if account.get("bot") is not True or not account["username"].startswith(
        f"project_{project.id}_bot_"
    ):
        raise Failure("bot_identity_required")
    return account, token


log = logging.getLogger("review")


def position(diff, refs, line, deleted):
    """Match a GitLab hunk exactly, including both coordinates for context."""
    old = new = None
    for row in diff["diff"].splitlines():
        if row.startswith("@@"):
            h = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", row)
            if not h:
                return None
            old, new = int(h[1]), int(h[2])
            continue
        if old is None or not row or row[0] not in " +-":
            continue
        coords = {}
        if row[0] != "+":
            coords["old_line"] = old
            old += 1
        if row[0] != "-":
            coords["new_line"] = new
            new += 1
        if (deleted and row[0] == "-" and line == coords["old_line"]) or (
            not deleted and line == coords.get("new_line")
        ):
            return dict(
                position_type="text",
                old_path=diff["old_path"],
                new_path=diff["new_path"],
                **refs,
                **coords,
            )
    return None


class Publisher:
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
        if mr["state"] != "opened" or mr["sha"] != self.plan.sha:
            raise Failure("stale_or_closed_mr")
        if is_draft(mr):
            raise Failure("draft_mr")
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

    def change_marker(self, f):
        return f"<!-- {self.plan.tag}:change:{f.key}:{f.sha} -->"

    def updated_body(self, f, root):
        marker = self.plan.thread_marker(f)
        old = root["body"].rstrip()
        if (
            root["author"]["id"] != self.account["id"]
            or root.get("type") != "DiffNote"
            or not old.endswith(marker)
        ):
            raise Failure("unexpected_discussion_root")
        if not f.detail.strip():
            raise Failure("missing_change_evidence")

        # Keep the original finding and replace only the section owned by this bot.
        divider = f"<!-- {self.plan.tag}:status:{f.key} -->"
        original = old.removesuffix(marker).partition(divider)[0].rstrip()
        commit = f"[`{f.sha[:12]}`]({self.plan.root}/commit/{f.sha})"
        label = "✓ 已修复" if f.fixed else f"[{f.priority}] {f.kind}"
        reason = "修复依据" if f.fixed else "变更依据"
        return checked(
            f"{original}\n\n{divider}\n\n---\n\n"
            f"**{label}** · 提交 {commit} · [查看代码]({self.plan.link(f)})\n\n"
            f"**{reason}**　{prose(f.detail)}\n\n{self.change_marker(f)}\n{marker}",
            self.plan.project.policy.host,
        )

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

    def run(self):
        links = {}
        fallback = []
        unresolved = set()
        for f in self.plan.items:
            d = self.threads.get(f.key)
            if not d:
                if f.fixed:
                    continue
                pos = self.anchor(f)
                if not pos:
                    fallback.append(f)
                    continue
                d = self.create(f, pos)
            elif not self.update(f, d):
                unresolved.add(f.key)
            links[f.key] = int(d["notes"][0]["id"])
        body = self.plan.summary(links, fallback, unresolved)
        return self.finish(body)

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


def stage_note(plan, pending):
    body = plan.preview()
    if pending.is_file():
        saved = pending.read_text().strip()
        if saved == body:
            return
        # Accept only the exact preview generated before the GitHub format change.
        if not plan.github or saved != plan.preview(legacy=True):
            raise Failure("pending_note_changed")
    tmp = pending.with_suffix(".tmp")
    tmp.write_text(body + "\n")
    tmp.replace(pending)


@contextmanager
def publication_lock(home):
    # Docker Desktop and macOS may both acquire flock on the same bind mount.
    # mkdir is atomic across the two kernels. Never evict a slow publisher.
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = home / ".publishing"
    deadline = time.monotonic() + 180
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise Failure("publication_busy") from None
            time.sleep(0.25)
    try:
        yield
    finally:
        lock.rmdir()


def publish(project, iid, sha, path, *, automatic=False):
    iid = str(int(iid))
    home = REPORTS / str(project.id) / f"mr-{iid}"
    pending = home / f"{sha}.pending.md"
    sent = home / f"{sha}.sent.md"
    with publication_lock(home):
        # A manual publication may have completed while the worker was waiting.
        if automatic and sent.is_file():
            return
        plan = Plan(project, iid, sha, path)
        if automatic:
            stage_note(plan, pending)
            if not project.policy.publishes(iid):
                log.info("NOTE_QUEUED project=%s mr=%s sha=%s", project.id, iid, sha)
                return
        elif plan.github:
            # An explicit replay can differ from the queued report for this SHA.
            preview = plan.preview()
            if path.parent == home and pending.is_file():
                stage_note(plan, pending)
        try:
            if plan.github:
                from github_publish import GitHubPublisher

                publisher = GitHubPublisher(plan)
            else:
                publisher = Publisher(plan)
            result = publisher.run()
        except Failure as exc:
            if not automatic:
                raise
            if str(exc) == "draft_mr":
                log.info(
                    "NOTE_DEFERRED project=%s mr=%s sha=%s draft", project.id, iid, sha
                )
                return
            if str(exc) != "stale_or_closed_mr":
                raise
            pending.replace(home / f"{sha}.stale.md")
            log.info(
                "NOTE_SKIPPED project=%s mr=%s sha=%s stale_or_closed",
                project.id,
                iid,
                sha,
            )
            return

        # Promoted replay versions take precedence over same-SHA legacy reports.
        if path.parent != home:
            for r in plan.series:
                src = path.with_name(r.sha + ".md")
                dest = (home / src.name).with_suffix(".published.md")
                tmp = dest.with_suffix(".tmp")
                tmp.write_bytes(src.read_bytes())
                tmp.replace(dest)
        if automatic:
            pending.replace(sent)
        elif plan.github:
            tmp = sent.with_suffix(".tmp")
            tmp.write_text(preview + "\n")
            tmp.replace(sent)
            pending.unlink(missing_ok=True)
        log.info(
            "NOTE_VERIFIED project=%s mr=%s sha=%s url=%s", project.id, iid, sha, result
        )
        return result
