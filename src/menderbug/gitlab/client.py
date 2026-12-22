"""GitLab project access and verification of the configured bot identity."""

import base64
import hashlib
import http.client
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from menderbug.paths import DATA
from menderbug.projects import HOST, Failure, Policy, bot_token, is_draft, secret

IDENTITY_TTL = 300
_BOT_CACHE = {}


def gitlab(endpoint, token, payload=None, method=None):
    return _request("/api/v4/" + endpoint, token, payload, method)


def _request(path, token, payload=None, method=None):
    # Never follow redirects with project credentials.
    conn = http.client.HTTPSConnection(HOST, timeout=30)
    try:
        try:
            conn.connect()
        except OSError as exc:
            exc.before_send = True
            raise
        conn.request(
            method or ("GET" if payload is None else "POST"),
            path,
            body=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise Failure(f"gitlab_http_{response.status}")
        return json.load(response)
    except http.client.HTTPException as exc:
        raise Failure("gitlab_protocol_error") from exc
    finally:
        conn.close()


def _service_account(service_id, token):
    # GitLab exposes the exact account type on GraphQL currentUser.
    result = _request(
        "/api/graphql",
        token,
        {"query": "query { currentUser { id username name type state } }"},
    )
    data = result.get("data") if isinstance(result, dict) else None
    user = data.get("currentUser") if isinstance(data, dict) else None
    if (
        not isinstance(user, dict)
        or result.get("errors")
        or user.get("type") != "SERVICE_ACCOUNT"
        or user.get("state") != "active"
        or user.get("id") != f"gid://gitlab/User/{service_id}"
        or not isinstance(user.get("username"), str)
        or not user["username"]
    ):
        raise Failure("gitlab_service_account_mismatch")
    return {**user, "id": service_id}


def _has_access(grant, minimum):
    return (
        isinstance(grant, dict)
        and type(grant.get("access_level")) is int
        and grant["access_level"] >= minimum
    )


def _cache_key(project, token):
    digest = hashlib.sha256(token.encode()).digest()
    return project.id, project.policy.gitlab_service_account_id, digest


def identity(project):
    token = project.token
    service_id = project.policy.gitlab_service_account_id
    if service_id is not None:
        account = _service_account(service_id, token)
    else:
        account = gitlab("user", token)
        if account.get("bot") is not True or not account["username"].startswith(
            f"project_{project.id}_bot_"
        ):
            raise Failure("bot_identity_required")
    key = _cache_key(project, token)
    _BOT_CACHE[key] = (time.monotonic() + IDENTITY_TTL, account)
    return account, token


@dataclass(frozen=True)
class GitLabProject:
    policy: Policy
    id: int

    @property
    def token(self):
        service_id = self.policy.gitlab_service_account_id
        if service_id is not None:
            return secret(f"GITLAB_SERVICE_TOKEN_{service_id}")
        return bot_token(self.id)

    def verify(self):
        info = gitlab("projects/" + quote(self.policy.path, safe=""), self.token)
        if info["id"] != self.id:
            raise Failure("configured project ID does not match path")
        if (
            info["path_with_namespace"] != self.policy.path
            or type(info["id"]) is not int
        ):
            raise Failure("unexpected project identity")
        if self.policy.gitlab_service_account_id is not None:
            self.bot_account()
            minimum = 30 if self.policy.auto_issues else 20
            permissions = info.get("permissions")
            if not isinstance(permissions, dict) or not any(
                _has_access(permissions.get(role), minimum)
                for role in ("project_access", "group_access")
            ):
                raise Failure("gitlab_service_account_access")
        return self

    @property
    def state_file(self):
        return DATA / f"{self.id}.json"

    def recent_version(self, iid, head, since):
        cutoff = datetime.fromisoformat(since)
        for version in self.pages(f"/{iid}/versions"):
            sha = version.get("head_commit_sha") if isinstance(version, dict) else None
            if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
                raise Failure("invalid_gitlab_version")
            if sha == head and datetime.fromisoformat(version["created_at"]) >= cutoff:
                return True
        return False

    def versions(self, iid, head=None):
        return self.pages(f"/{iid}/versions")

    def require_head(self, iid, head):
        row = self.get(f"/{iid}")
        self.policy.require_head(iid, head, row, bot=self.bot_account())
        return row

    def check(self):
        self.get("?state=opened&per_page=1")
        identity(self)
        if self.policy.auto_issues:
            gitlab(f"projects/{self.id}/issues?state=opened&per_page=1", self.token)

    def identity(self):
        account, _ = identity(self)
        return account

    def bot_account(self):
        key = _cache_key(self, self.token)
        cached = _BOT_CACHE.get(key)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        account, _ = identity(self)
        return account

    def is_assigned(self, row, *, bot=None):
        resolved = bot if bot is not None else self.bot_account()
        return self.policy.is_assigned(row, bot=resolved)

    def default_branch(self):
        info = gitlab(f"projects/{self.id}", self.token)
        branch = info.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise Failure("gitlab_default_branch_missing")
        ref = gitlab(
            f"projects/{self.id}/repository/branches/{quote(branch, safe='')}",
            self.token,
        )
        head = (ref.get("commit") or {}).get("id", "")
        if not isinstance(head, str) or len(head) != 40:
            raise Failure("gitlab_default_branch_sha_missing")
        return branch, head

    def default_lock_digest(self):
        branch, head = self.default_branch()
        try:
            blob = gitlab(
                f"projects/{self.id}/repository/files/uv.lock?ref={head}",
                self.token,
            )
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return branch, head, None
            raise
        raw = base64.b64decode(blob.get("content") or "")
        return branch, head, hashlib.sha256(raw).hexdigest()

    def remote_branch_sha(self, branch):
        try:
            ref = gitlab(
                f"projects/{self.id}/repository/branches/{quote(branch, safe='')}",
                self.token,
            )
            head = (ref.get("commit") or {}).get("id", "")
            return head if isinstance(head, str) and len(head) == 40 else None
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return None
            raise

    def remote_branch_exists(self, branch):
        return self.remote_branch_sha(branch) is not None

    def verify_pull_request(
        self, number, branch, expected_sha, target_branch, *, expected_assignee=None
    ):
        mr = self.get(f"/{int(number)}")
        if (
            mr.get("iid") != int(number)
            or mr.get("state") != "opened"
            or is_draft(mr)
            or mr.get("source_branch") != branch
            or (expected_sha is not None and mr.get("sha") != expected_sha)
            or mr.get("target_branch") != target_branch
            or mr.get("source_project_id") != self.id
            or mr.get("target_project_id") != self.id
        ):
            raise Failure("pull_request_verification_failed")
        if expected_assignee is not None:
            log = logging.getLogger("menderbug.gitlab")
            if self.is_assigned(mr, bot=expected_assignee):
                log.info("AUTO_ASSIGNED project=%s !%s", self.id, number)
            else:
                # Do not recreate the MR or overwrite a manual change.
                log.warning("AUTO_ASSIGN_FAILED project=%s !%s reason=not_assigned", self.id, number)
        return str(mr["iid"]), mr["web_url"]

    def find_pull_request(self, branch, *, expected_sha=None, target_branch=None):
        found = self.find_any_pull_request(
            branch, expected_sha=expected_sha, target_branch=target_branch, open_only=True
        )
        return (found[0], found[1]) if found is not None else None

    def find_any_pull_request(
        self, branch, *, expected_sha=None, target_branch=None, open_only=False
    ):
        state = "opened" if open_only else "all"
        token = self.token
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/merge_requests?state={state}&source_branch={quote(branch, safe='')}&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            for row in rows:
                row_state = row.get("state")
                if open_only and (row_state != "opened" or is_draft(row)):
                    continue
                if (
                    row.get("source_branch") == branch
                    and row.get("source_project_id") == self.id
                    and row.get("target_project_id") == self.id
                    and (expected_sha is None or row.get("sha") == expected_sha)
                    and (
                        target_branch is None
                        or row.get("target_branch") == target_branch
                    )
                ):
                    return str(row["iid"]), row["web_url"], row_state
            if len(rows) < 100:
                return None
            page += 1

    def assigned_issues(self, bot):
        bot_id = int(bot["id"])
        token = self.token
        result = []
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/issues?state=opened&assignee_id={bot_id}&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            for row in rows:
                if row.get("confidential"):
                    continue
                assignees = row.get("assignees") or []
                if any(a.get("id") == bot_id for a in assignees if isinstance(a, dict)):
                    result.append(row)
            if len(rows) < 100:
                return result
            page += 1

    def issue(self, iid):
        row = gitlab(f"projects/{self.id}/issues/{int(iid)}", self.token)
        if row.get("iid") != int(iid):
            raise Failure("gitlab_issue_mismatch")
        return row

    def issue_comments(self, iid):
        token = self.token
        result = []
        page = 1
        while True:
            rows = gitlab(
                f"projects/{self.id}/issues/{int(iid)}/notes?sort=asc&order_by=created_at&per_page=100&page={page}",
                token,
            )
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            result.extend(
                r
                for r in rows
                if not r.get("system")
                and not r.get("internal")
                and not r.get("confidential")
            )
            if len(rows) < 100:
                return result
            page += 1

    def is_trusted_commenter(self, comment, bot_id):
        author = comment.get("author") or {}
        uid = author.get("id")
        if not isinstance(uid, int) or uid == bot_id or comment.get("system"):
            return False
        try:
            member = gitlab(
                f"projects/{self.id}/members/all/{uid}", self.token
            )
        except Failure as exc:
            if str(exc) == "gitlab_http_404":
                return False
            raise
        return _has_access(member, 20)

    def post_issue_comment(self, iid, body, *, bot_id=None):
        self.verify()
        account, token = identity(self)
        if bot_id is not None and account["id"] != bot_id:
            raise Failure("bot_identity_changed")
        res = gitlab(
            f"projects/{self.id}/issues/{int(iid)}/notes",
            token,
            {"body": body},
            "POST",
        )
        cid = str(res["id"])
        saved = gitlab(f"projects/{self.id}/issues/{int(iid)}/notes/{cid}", token)
        if (
            saved.get("body", "").strip() != body.strip()
            or (
                bot_id is not None
                and (saved.get("author") or {}).get("id") != bot_id
            )
        ):
            raise Failure("issue_comment_mismatch")
        return cid, ""

    def react_issue(self, iid, emoji="eyes", *, comment_id=None):
        if self.policy.gitlab_service_account_id is not None:
            self.verify()
            _, token = identity(self)
        else:
            token = self.token
        path = (
            f"projects/{self.id}/issues/{int(iid)}/notes/{int(comment_id)}/award_emoji"
            if comment_id is not None
            else f"projects/{self.id}/issues/{int(iid)}/award_emoji"
        )
        try:
            gitlab(path, token, {"name": emoji}, "POST")
        except Failure as exc:
            # GitLab returns 400/404/409 when this bot already awarded the same emoji.
            if str(exc) in ("gitlab_http_400", "gitlab_http_404", "gitlab_http_409"):
                return False
            raise
        return True

    def react_request(self, iid, emoji="eyes", *, expected_sha=None):
        self.verify()
        account, token = identity(self)
        if expected_sha is not None:
            mr = self.get(f"/{int(iid)}")
            if mr.get("state") != "opened":
                raise Failure("stale_or_closed_mr")
            self.policy.require_head(iid, expected_sha, mr, bot=account)
        path = f"projects/{self.id}/merge_requests/{int(iid)}/award_emoji"
        try:
            res = gitlab(path, token, {"name": emoji}, "POST")
        except Failure as exc:
            if str(exc) in ("gitlab_http_400", "gitlab_http_404", "gitlab_http_409"):
                awards = gitlab(path, token)
                if isinstance(awards, list) and any(
                    isinstance(a, dict)
                    and a.get("name") == emoji
                    and (a.get("user") or {}).get("id") == account["id"]
                    for a in awards
                ):
                    return True
            raise
        if (
            not isinstance(res, dict)
            or not res.get("id")
            or (res.get("name") and res.get("name") != emoji)
            or ("user" in res and (res.get("user") or {}).get("id") != account["id"])
        ):
            raise Failure("reaction_verification_failed")
        return True

    def pull(self, iid):
        row = self.get(f"/{int(iid)}")
        if row.get("iid") != int(iid) or row.get("target_project_id") != self.id:
            raise Failure("gitlab_mr_mismatch")
        return row

    def request_source(self, row):
        return row.get("source_project_id"), row["source_branch"], row["target_branch"]

    def conflicted(self, row):
        return row.get("has_conflicts") is True or row.get("detailed_merge_status") == "conflict"

    def assign_request(self, iid, bot):
        gitlab(
            f"projects/{self.id}/merge_requests/{int(iid)}",
            self.token, {"assignee_ids": [bot["id"]]}, "PUT",
        )

    def review_base(self, row):
        refs = row.get("diff_refs") or {}
        if refs.get("head_sha") != row["sha"] or not refs.get("base_sha"):
            raise Failure("diff_not_ready")
        return refs["base_sha"]

    def request_comments(self, iid):
        return self.pages(f"/{int(iid)}/notes")

    def post_request_comment(self, iid, body, *, bot_id):
        path = f"projects/{self.id}/merge_requests/{int(iid)}/notes"
        created = gitlab(path, self.token, {"body": body}, "POST")
        saved = gitlab(f"{path}/{int(created['id'])}", self.token)
        if self.policy.author_id(saved) != bot_id or saved["body"].strip() != body.strip():
            raise Failure("request_comment_mismatch")
        return saved["id"], ""

    def discuss(self, iid, bot_id, body, guard, *, root=None, finding=None, with_note_id=False):
        suffix = f"/{int(iid)}/discussions"

        def match(discussion):
            for note in discussion["notes"]:
                if self.policy.author_id(note) == bot_id and note["body"].strip() == body:
                    if with_note_id:
                        return discussion["id"], int(note["id"])
                    return discussion["id"]

        for discussion in self.pages(suffix):
            if root is not None and discussion["id"] != root:
                continue
            found = match(discussion)
            if found:
                return found
        path = f"projects/{self.id}/merge_requests{suffix}"
        guard()
        if root is None:
            created = gitlab(path, self.token, {"body": body}, "POST")
            root = created["id"]
        else:
            gitlab(f"{path}/{quote(root, safe='')}/notes", self.token, {"body": body}, "POST")
        saved = gitlab(f"{path}/{quote(root, safe='')}", self.token)
        found = match(saved)
        if saved["id"] != root or not found:
            raise Failure("discussion_mismatch")
        return found

    def create_pull_request(
        self, title, head_branch, base_branch, body, *, expected_sha=None, managed=False
    ):
        try:
            self.verify()
            account, token = identity(self)
        except (Failure, OSError) as exc:
            exc.creation_rejected = True
            raise
        fields = {
            "title": title,
            "source_branch": head_branch,
            "target_branch": base_branch,
            "description": body,
        }
        # Legacy deliveries have no local ownership record for follow-up.
        assign = managed or self.policy.auto_assign
        if assign:
            fields["assignee_ids"] = [account["id"]]
        try:
            res = gitlab(f"projects/{self.id}/merge_requests", token, fields, "POST")
        except (Failure, OSError) as exc:
            # Only explicit rejections here. A later read-back failure cannot
            # tell us whether creation succeeded.
            if getattr(exc, "before_send", False) or str(exc) in {f"gitlab_http_{n}" for n in (400, 401, 403, 404, 422, 429)}:
                exc.creation_rejected = True
            raise
        if self.policy.author_id(res) != account["id"]:
            raise Failure("pull_request_author_mismatch")
        number = str(res["iid"])
        return self.verify_pull_request(
            number, head_branch, expected_sha, base_branch,
            expected_assignee=account if assign else None,
        )

    def get(self, endpoint):
        return gitlab(f"projects/{self.id}/merge_requests{endpoint}", self.token)

    def pages(self, endpoint, *, issue=None, per_page=100):
        sep = "&" if "?" in endpoint else "?"
        page = 1
        while True:
            path = f"{endpoint}{sep}per_page={per_page}&page={page}"
            if issue is None:
                rows = self.get(path)
            else:
                rows = gitlab(f"projects/{self.id}/issues/{int(issue)}{path}", self.token)
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            yield from rows
            if len(rows) < per_page:
                return
            page += 1
