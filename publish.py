"""Separate GitLab note publisher. Never expose the write identity to a reviewer."""

import fcntl
import json
import logging
import os
import re
import stat
import subprocess
from pathlib import Path

from context import Snapshot
from notes import REPORTS, Plan, checked, prose, translate
from projects import DATA, HOST, Failure


def gitlab(endpoint, env, payload=None, method=None):
    args = [
        "glab",
        "api",
        "--hostname",
        HOST,
        "--method",
        method or ("GET" if payload is None else "POST"),
        endpoint,
    ]
    if payload is not None:
        args.extend(["--input", "-"])
    result = subprocess.run(
        args,
        input="" if payload is None else json.dumps(payload),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        status = re.search(r"HTTP (\d+)", result.stderr)
        raise Failure(
            "gitlab_note_http_" + status[1] if status else "gitlab_note_api_error"
        )
    return json.loads(result.stdout)


ENV_FILE = Path(__file__).resolve().with_name(".env")


def bot_token(project_id):
    key = f"GITLAB_BOT_TOKEN_{project_id}"
    try:
        fd = os.open(ENV_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Failure("bot_env_unavailable") from exc
    with os.fdopen(fd, "r", encoding="utf-8") as source:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise Failure("bot_env_needs_private_permissions")
        values = [
            line.strip().partition("=")[2]
            for line in source
            if line.strip().startswith(key + "=")
        ]
    if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]{16,512}", values[0]):
        raise Failure("bot_token_missing_or_invalid")
    return values[0]


def identity(project):
    env = {k: os.environ[k] for k in ("HOME", "USER", "PATH") if k in os.environ}
    env["GLAB_CHECK_UPDATE"] = "false"
    env["GITLAB_TOKEN"] = bot_token(project.id)
    account = gitlab("user", env)
    if account.get("bot") is not True or not account["username"].startswith(
        f"project_{project.id}_bot_"
    ):
        raise Failure("bot_identity_required")
    return account, env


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
        self.account, self.env = identity(plan.project)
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
            batch = gitlab(self.base + suffix + f"?per_page=100&page={page}", self.env)
            if not isinstance(batch, list):
                raise Failure("invalid_gitlab_page")
            yield from batch
            if len(batch) < 100:
                break
            page += 1

    def head(self):
        mr = gitlab(self.base, self.env)
        if mr["state"] != "opened" or mr["sha"] != self.plan.sha:
            raise Failure("stale_or_closed_mr")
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
        return gitlab(self.base + suffix, self.env, data, method)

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
        actual = gitlab(self.base + "/discussions/" + d["id"], self.env)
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
            f"**{reason}**　{prose(f.detail)}\n\n{self.change_marker(f)}\n{marker}"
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
            current = gitlab(self.base + path, self.env)["notes"][0]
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
            if str(exc) != "gitlab_note_http_403":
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
        note = self.summary
        if not note:
            note = self.write("/notes", {"body": body})
        elif note["body"].strip() != body.strip():
            self.write("/notes/" + str(note["id"]), {"body": body}, "PUT")
        saved = gitlab(self.base + "/notes/" + str(note["id"]), self.env)
        self.verify(saved, body)
        self.head()
        return f"{self.plan.url}#note_{saved['id']}"


def publish(project, iid, sha, path):
    iid = str(int(iid))
    folder = DATA / "publication"
    folder.mkdir(mode=0o700, exist_ok=True)
    with (folder / f"{project.id}-{iid}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = Plan(project, iid, sha, path)
        result = Publisher(plan).run()
        # Promoted replay versions take precedence over same-SHA legacy reports.
        home = REPORTS / str(project.id) / f"mr-{iid}"
        if path.parent != home:
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            for r in plan.series:
                src = path.with_name(r.sha + ".md")
                dest = (home / src.name).with_suffix(".published.md")
                tmp = dest.with_suffix(".tmp")
                tmp.write_bytes(src.read_bytes())
                tmp.replace(dest)
        return result
