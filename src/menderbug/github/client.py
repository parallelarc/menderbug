"""GitHub.com repository access and durable tracking of observed PR heads."""

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import fcntl
import hashlib
import http.client
import json
import logging
import math
import re
import ssl
import threading
import time
from urllib.parse import quote

from menderbug import paths
from menderbug.github.assignment import assign_new
from menderbug.projects import WEBHOOK_SECRET_PATTERN, Failure, is_draft, secret

log = logging.getLogger("menderbug.github")
INTERVAL = 20
ANON_INTERVAL = 300
HEARTBEAT_INTERVAL = 300
IDENTITY_TTL = 300
MAX_CACHE_ENTRIES = 256
BACKOFF = {}
_READ_CONNECTIONS = ContextVar("github_read_connections", default=None)


@contextmanager
def read_batch():
    """Reuse an HTTPS connection for live GETs within one synchronous delivery."""
    connections = {}
    scope = _READ_CONNECTIONS.set(connections)
    try:
        yield
    finally:
        _READ_CONNECTIONS.reset(scope)
        for connection in connections.values():
            connection.close()


class _StaleConnection(Exception):
    """GitHub closed a previously used read connection."""


class RateLimited(Failure):
    def __init__(self, until):
        self.retry_seconds = max(1, math.ceil(until - time.time()))
        super().__init__(f"github_rate_limited_wait_{self.retry_seconds}s")


def sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise Failure("invalid_github_sha")
    return value


class Page(list):
    """Only carry a page number. Never follow a response-provided URL."""

    def __init__(self, rows, links):
        super().__init__(rows)
        match = re.search(r'<[^>]*[?&]page=(\d+)(?:&[^>]*)?>;\s*rel="last"', links)
        self.last = int(match[1]) if match else None


def request(token, path, payload=None, method=None, cache=None):
    read_only = payload is None and method in (None, "GET")
    for attempt in range(1, 4):
        try:
            return _request_once(token, path, payload, method, cache)
        except _StaleConnection as exc:
            if attempt > 1:
                raise Failure("github_protocol_error") from exc
        except (TimeoutError, ssl.SSLEOFError) as exc:
            # After request() starts only a read is safe to replay. Ambiguous
            # writes go back to the caller for reconciliation by receipt.
            before_send = getattr(exc, "before_send", False)
            if not before_send and not read_only:
                raise
            if isinstance(exc, TimeoutError):
                if attempt > 1:
                    raise
                log.warning("GITHUB_TIMEOUT_RETRY delay_seconds=%d", attempt)
            else:
                if not before_send or attempt == 3:
                    raise
                log.warning("GITHUB_TLS_RETRY delay_seconds=%d", attempt)
            time.sleep(attempt)


def _request_once(token, path, payload, method, cache):
    quota = hashlib.sha256(token.encode()).digest()
    if BACKOFF.get(quota, 0) > time.time():
        error = RateLimited(BACKOFF[quota])
        error.before_send = True
        raise error
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "menderbug",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if cache is not None and path in cache:
        headers["If-None-Match"] = cache[path][0]
    pool = _READ_CONNECTIONS.get() if payload is None and method in (None, "GET") else None
    conn = pool.pop(quota, None) if pool is not None else None
    reused = conn is not None
    if not reused:
        conn = http.client.HTTPSConnection("api.github.com", timeout=30)
    try:
        if not reused:
            try:
                conn.connect()
            except OSError as exc:
                exc.before_send = True
                raise
        conn.request(
            method or ("GET" if payload is None else "POST"),
            path,
            body=None if payload is None else json.dumps(payload).encode(),
            headers=headers,
        )
        res = conn.getresponse()
        if res.status == 304 and cache is not None and path in cache:
            return cache[path][1]
        if res.status in (403, 429):
            retry = res.getheader("Retry-After") or ""
            reset = res.getheader("X-RateLimit-Reset") or ""
            if (
                res.status == 429
                or retry.isdecimal()
                or res.getheader("X-RateLimit-Remaining") == "0"
                # Secondary limits can return 403 without a Retry-After header.
                or b"rate limit" in res.read(8192).lower()
            ):
                until = time.time() + (int(retry) if retry.isdecimal() else 60)
                if reset.isdecimal() and res.getheader("X-RateLimit-Remaining") == "0":
                    until = max(until, int(reset) + 1)
                BACKOFF[quota] = until
                error = RateLimited(until)
                error.before_send = True
                raise error
        if not 200 <= res.status < 300:
            raise Failure(f"github_http_{res.status}")
        data = json.load(res)
        if isinstance(data, list) and isinstance(links := res.getheader("Link"), str):
            data = Page(data, links)
        if cache is not None and res.getheader("ETag"):
            if path in cache:
                cache.pop(path, None)
            elif len(cache) >= MAX_CACHE_ENTRIES:
                cache.pop(next(iter(cache)), None)
            cache[path] = (res.getheader("ETag"), data)
        # Only return a fully consumed, successful read to this batch.
        if pool is not None and not res.will_close:
            pool[quota] = conn
        return data
    except (ConnectionError, ssl.SSLEOFError, http.client.HTTPException) as exc:
        if reused and isinstance(exc, (ConnectionError, ssl.SSLEOFError)):
            raise _StaleConnection from exc
        if isinstance(exc, http.client.HTTPException):
            raise Failure("github_protocol_error") from exc
        raise
    finally:
        if pool is None or quota not in pool:
            conn.close()


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


class GitHubProject:
    def __init__(self, policy):
        self.policy = policy
        self.id = policy.key
        self.token = secret(
            f"GITHUB_TOKEN_{policy.project_id}", optional=not policy.github_bot_login
        )
        self.root = "/repos/" + policy.path
        self.cache = {}
        self.state_file = paths.DATA / f"{self.id}.json"
        self._scan_local = threading.local()
        self._identity_cache = None

    @property
    def _use_read_cache(self):
        return bool(getattr(self._scan_local, "use_read_cache", False))

    @_use_read_cache.setter
    def _use_read_cache(self, value):
        self._scan_local.use_read_cache = bool(value)

    def api(self, endpoint, payload=None, method=None, cache=None):
        return request(self.token, self.root + endpoint, payload, method, cache)

    def pages(self, endpoint, cache=None, *, page=1):
        sep = "&" if "?" in endpoint else "?"
        while True:
            rows = self.api(f"{endpoint}{sep}per_page=100&page={page}", cache=cache)
            if not isinstance(rows, list):
                raise Failure("invalid_github_page")
            yield from rows
            if len(rows) < 100:
                return
            page += 1

    def graphql(self, query, variables):
        result = request(
            self.token, "/graphql", {"query": query, "variables": variables}
        )
        errors = result.get("errors")
        if errors and all(e.get("type") == "FORBIDDEN" for e in errors):
            raise Failure("github_graphql_forbidden")
        if errors or not result.get("data"):
            raise Failure("github_graphql_error")
        return result["data"]

    def _live_identity(self):
        expected = self.policy.github_bot_login
        if not expected or not self.token:
            raise Failure("github_bot_login_required")
        user = request(self.token, "/user")
        if user["login"].casefold() != expected.casefold():
            raise Failure("github_bot_login_mismatch")
        self._identity_cache = (time.monotonic() + IDENTITY_TTL, user)
        return user

    def identity(self):
        expected = self.policy.github_bot_login
        if not expected or not self.token:
            raise Failure("github_bot_login_required")
        now = time.monotonic()
        if (
            self._use_read_cache
            and self._identity_cache is not None
            and now < self._identity_cache[0]
        ):
            return self._identity_cache[1]
        return self._live_identity()

    def bot_account(self):
        if self.token and self.policy.github_bot_login:
            now = time.monotonic()
            if self._identity_cache is not None and now < self._identity_cache[0]:
                return self._identity_cache[1]
            return self._live_identity()
        if self.policy.github_bot_login:
            return {"login": self.policy.github_bot_login}
        return None

    def is_assigned(self, row, *, bot=None):
        resolved = bot if bot is not None else self.bot_account()
        return self.policy.is_assigned(row, bot=resolved)

    def verify(self, *, bot_id=None):
        info = self.api("")
        if (
            info["id"] != self.policy.project_id
            or info["full_name"].casefold() != self.policy.path.casefold()
        ):
            raise Failure("github_repository_mismatch")
        if self.policy.github_bot_login or bot_id is not None:
            user = self._live_identity()
            if bot_id is not None and user["id"] != bot_id:
                raise Failure("bot_identity_changed")
        return self

    def check(self):
        self.api("/pulls?state=open&per_page=1")
        if self.policy.auto_issues:
            self.identity()
            self.api("/issues?state=open&per_page=1")
        if self.policy.webhook:
            secret(
                f"GITHUB_WEBHOOK_SECRET_{self.policy.project_id}",
                pattern=WEBHOOK_SECRET_PATTERN,
                error="github_webhook_secret_missing_or_invalid",
            )

    def default_branch(self):
        info = self.api("")
        if (
            info.get("id") != self.policy.project_id
            or str(info.get("full_name", "")).casefold()
            != self.policy.path.casefold()
        ):
            raise Failure("github_repository_mismatch")
        branch = info.get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise Failure("github_default_branch_missing")
        ref = self.api(f"/git/ref/heads/{quote(branch, safe='/')}")
        return branch, sha((ref.get("object") or {}).get("sha"))

    def default_lock_digest(self):
        branch, head = self.default_branch()
        try:
            blob = self.api(f"/contents/uv.lock?ref={head}")
        except Failure as exc:
            if str(exc) == "github_http_404":
                return branch, head, None
            raise
        if not isinstance(blob, dict) or blob.get("encoding") != "base64":
            return branch, head, None
        raw = base64.b64decode(blob.get("content") or "")
        return branch, head, hashlib.sha256(raw).hexdigest()

    def remote_branch_sha(self, branch):
        try:
            ref = self.api(f"/git/ref/heads/{quote(branch, safe='/')}")
            return sha((ref.get("object") or {}).get("sha"))
        except Failure as exc:
            if str(exc) == "github_http_404":
                return None
            raise

    def remote_branch_exists(self, branch):
        return self.remote_branch_sha(branch) is not None

    def verify_pull_request(
        self, number, branch, expected_sha, target_branch, *, newly_created=False
    ):
        pr = self.pull(number)
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        if (
            pr.get("state") != "open"
            or is_draft(pr)
            or head.get("ref") != branch
            or (expected_sha is not None and head.get("sha") != expected_sha)
            or (head.get("repo") or {}).get("id") != self.policy.project_id
            or base.get("ref") != target_branch
            or (base.get("repo") or {}).get("id") != self.policy.project_id
        ):
            raise Failure("pull_request_verification_failed")
        if newly_created and self.policy.auto_assign:
            assign_new(self, pr, self.bot_account())
        return str(pr["number"]), pr["html_url"]

    def find_pull_request(self, branch, *, expected_sha=None, target_branch=None):
        found = self.find_any_pull_request(
            branch, expected_sha=expected_sha, target_branch=target_branch, open_only=True
        )
        return (found[0], found[1]) if found is not None else None

    def find_any_pull_request(
        self, branch, *, expected_sha=None, target_branch=None, open_only=False
    ):
        owner = self.policy.path.split("/", 1)[0]
        state = "open" if open_only else "all"
        for row in self.pages(
            f"/pulls?state={state}&head={quote(f'{owner}:{branch}', safe='')}"
        ):
            head = row.get("head") or {}
            base = row.get("base") or {}
            row_state = "merged" if row.get("merged_at") else row.get("state")
            if open_only and (row_state != "open" or is_draft(row)):
                continue
            if (
                head.get("ref") == branch
                and (head.get("repo") or {}).get("id") == self.policy.project_id
                and (base.get("repo") or {}).get("id") == self.policy.project_id
                and (expected_sha is None or head.get("sha") == expected_sha)
                and (target_branch is None or base.get("ref") == target_branch)
            ):
                return str(row["number"]), row["html_url"], row_state
        return None

    def _prune_issue_comment_cache(self, active_issue_ids):
        prefix = f"{self.root}/issues/"
        stale = []
        for cached_path in list(self.cache):
            if not cached_path.startswith(prefix):
                continue
            rest = cached_path[len(prefix) :]
            iid_part, sep, tail = rest.partition("/comments")
            # The incremental PR comment feed shares this endpoint. Its
            # entries expire through the bounded ETag cache instead.
            if sep and not tail.startswith("?since=") and iid_part.isdecimal() and iid_part not in active_issue_ids:
                stale.append(cached_path)
        for key in stale:
            self.cache.pop(key, None)

    def assigned_issues(self, bot):
        login = bot["login"]
        bot_id = bot["id"]
        cache = self.cache if self._use_read_cache else None
        result = []
        active_ids = set()
        for row in self.pages(
            f"/issues?state=open&assignee={quote(login, safe='')}", cache
        ):
            if "pull_request" in row:
                continue
            assignees = row.get("assignees") or []
            if any(a.get("id") == bot_id for a in assignees if isinstance(a, dict)):
                result.append(row)
                if isinstance(row.get("number"), int):
                    active_ids.add(str(row["number"]))
        if self._use_read_cache:
            self._prune_issue_comment_cache(active_ids)
        return result

    def issue(self, iid):
        row = self.api(f"/issues/{int(iid)}")
        if "pull_request" in row or row.get("number") != int(iid):
            raise Failure("github_issue_mismatch")
        return row

    def issue_comments(self, iid):
        cache = self.cache if self._use_read_cache else None
        return list(self.pages(f"/issues/{int(iid)}/comments", cache))

    def is_trusted_commenter(self, comment, bot_id):
        user = comment.get("user") or {}
        if user.get("id") == bot_id:
            return False
        assoc = comment.get("author_association")
        if assoc == "OWNER":
            return True
        if assoc in ("COLLABORATOR", "MEMBER") and isinstance(user.get("login"), str) and user["login"]:
            # Organization membership or outside-collaborator Read access alone does not authorize agent control.
            try:
                perm = self.api(
                    f"/collaborators/{quote(user['login'], safe='')}/permission"
                )
            except Failure as exc:
                if str(exc) in ("github_http_403", "github_http_404"):
                    return False
                raise
            return isinstance(perm, dict) and (
                perm.get("permission") in ("admin", "maintain", "write", "triage")
                or perm.get("role_name") in ("admin", "maintain", "write", "triage")
            )
        return False

    def post_issue_comment(self, iid, body, *, bot_id=None):
        self.verify(bot_id=bot_id)
        res = self.api(f"/issues/{int(iid)}/comments", {"body": body}, "POST")
        cid = str(res["id"])
        saved = self.api(f"/issues/comments/{cid}")
        if (
            saved.get("body", "").strip() != body.strip()
            or (bot_id is not None and (saved.get("user") or {}).get("id") != bot_id)
        ):
            raise Failure("issue_comment_mismatch")
        return cid, saved.get("html_url", "")

    def react_issue(self, iid, emoji="eyes", *, comment_id=None):
        self.verify()
        path = (
            f"/issues/comments/{int(comment_id)}/reactions"
            if comment_id is not None
            else f"/issues/{int(iid)}/reactions"
        )
        self.api(path, {"content": emoji}, "POST")
        return True

    def react_request(self, iid, emoji="eyes", *, expected_sha=None):
        if not self.token:
            return None
        self.verify()
        account = self._identity_cache[1] if self._identity_cache else self._live_identity()
        if expected_sha is not None:
            pr = self.pull(iid)
            if pr.get("state") != "open":
                raise Failure("stale_or_closed_mr")
            self.policy.require_head(iid, expected_sha, pr, bot=account)
        res = self.api(f"/issues/{int(iid)}/reactions", {"content": emoji}, "POST")
        if (
            not isinstance(res, dict)
            or not res.get("id")
            or (res.get("content") and res.get("content") != emoji)
            or ("user" in res and (res.get("user") or {}).get("id") != account["id"])
        ):
            raise Failure("reaction_verification_failed")
        return True

    def request_source(self, row):
        return (
            (row["head"].get("repo") or {}).get("id"), row["head"]["ref"], row["base"]["ref"]
        )

    def conflicted(self, row):
        return row.get("mergeable") is False or row.get("mergeable_state") == "dirty"

    def assign_request(self, iid, bot, *, guard):
        # The cycle already persisted its one allowed attempt. Do not
        # override an intervening assignment removal or incomplete history.
        for event in self.pages(f"/issues/{int(iid)}/events"):
            if not isinstance(event, dict):
                raise Failure("invalid_assignment_event")
            if event.get("event") == "unassigned":
                account = event.get("assignee")
                if not isinstance(account, dict) or account.get("id") in (None, bot["id"]):
                    raise Failure("assignment_removed")
        # Pagination can take long enough for the Issue or PR to change.
        if guard():
            self.api(f"/issues/{int(iid)}/assignees", {"assignees": [bot["login"]]}, "POST")

    def review_base(self, row):
        base, head = sha(row["base"]["sha"]), sha(row["head"]["sha"])
        comparison = self.api(f"/compare/{base}...{head}?per_page=1")
        return sha(comparison["merge_base_commit"]["sha"])

    def request_comments(self, iid):
        return self.issue_comments(iid)

    def post_request_comment(self, iid, body, *, bot_id):
        return self.post_issue_comment(iid, body, bot_id=bot_id)

    def discuss(self, iid, bot_id, body, guard, *, root=None, finding=None):
        path = f"/pulls/{int(iid)}/comments"
        for note in self.pages(path):
            if (
                self.policy.author_id(note) == bot_id and note["body"].strip() == body
                and note.get("in_reply_to_id") == root
            ):
                return note["id"]
        if root is None:
            data = {"commit_id": finding["sha"], "path": finding["file"], "subject_type": "file"}
        else:
            data = {"in_reply_to": int(root)}
        guard()
        created = self.api(path, {"body": body, **data}, "POST")
        saved = self.api(f"/pulls/comments/{int(created['id'])}")
        if (
            self.policy.author_id(saved) != bot_id or saved["body"].strip() != body
            or saved.get("in_reply_to_id") != root
            or (root is None and (
                saved.get("path") != finding["file"] or saved.get("commit_id") != finding["sha"]
            ))
        ):
            raise Failure("discussion_mismatch")
        return saved["id"]

    def create_pull_request(
        self, title, head_branch, base_branch, body, *, expected_sha=None, managed=False
    ):
        try:
            self.verify()
        except (Failure, OSError) as exc:
            exc.creation_rejected = True
            raise
        try:
            res = self.api(
                "/pulls",
                {
                    "title": title,
                    "head": head_branch,
                    "base": base_branch,
                    "body": body,
                    "draft": False,
                },
                "POST",
            )
        except (Failure, OSError) as exc:
            # Only explicit rejections here. A later read-back failure cannot
            # tell us whether creation succeeded.
            if getattr(exc, "before_send", False) or str(exc) in {f"github_http_{n}" for n in (400, 401, 403, 404, 422, 429)}:
                exc.creation_rejected = True
            raise
        if self.policy.author_id(res) != self.identity()["id"]:
            raise Failure("pull_request_author_mismatch")
        number = str(res["number"])
        return self.verify_pull_request(
            number, head_branch, expected_sha, base_branch, newly_created=True
        )

    def pull(self, iid):
        pr = self.api(f"/pulls/{int(iid)}")
        if (
            pr["number"] != int(iid)
            or pr["base"]["repo"]["id"] != self.policy.project_id
        ):
            raise Failure("github_pull_mismatch")
        return pr

    def require_head(self, iid, head):
        row = self.pull(iid)
        self.policy.require_head(iid, head, row, bot=self.bot_account())
        return row

    def record(self, pr, resolve=None):
        # GitHub has no GitLab-style MR versions. Persist the merge base for each observed head.
        number = int(pr["number"])
        head = sha(pr["head"]["sha"])
        base = sha(pr["base"]["sha"])
        path = paths.DATA / f"{self.id}-pr-{number}-versions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = json.loads(path.read_text()) if path.exists() else []
            if not any(row["head_commit_sha"] == head for row in rows):
                rows.append(
                    {
                        "id": len(rows) + 1,
                        "head_commit_sha": head,
                        "target_sha": base,
                    }
                )
                save(path, rows)
            # Resolve comparisons in the worker. One unavailable diff must not block the scanner.
            for row in rows:
                if row["head_commit_sha"] == resolve and "base_commit_sha" not in row:
                    target = sha(row["target_sha"])
                    comparison = self.api(f"/compare/{target}...{resolve}?per_page=1")
                    row["base_commit_sha"] = sha(comparison["merge_base_commit"]["sha"])
                    save(path, rows)
            return rows

    def versions(self, iid, head=None):
        pr = self.pull(iid)
        current = head or pr["head"]["sha"]
        self.policy.require_head(iid, current, pr, bot=self.bot_account())
        return self.record(pr, current)

    def scan(self, review):
        from menderbug import sessions
        sessions.sweep(self)
        opened = {}
        self._use_read_cache = True
        try:
            # Preserve PR event collection for listen-only (features=[]) as well as review-enabled repos;
            # skip open-PR polling only for issue-only repositories.
            try:
                snapshot = json.loads(self.state_file.read_text()) if self.state_file.exists() else None
                if snapshot is not None and not isinstance(snapshot, dict):
                    raise Failure("invalid_pr_snapshot")
            except (Failure, OSError, ValueError):
                if self.policy.auto_review or not self.policy.auto_issues:
                    raise
                log.warning("PR_SNAPSHOT_UNREADABLE project=%s", self.id)
                snapshot = None
            if snapshot and not self.policy.auto_assign:
                if {"auto_assign_since", "auto_assign_through", "legacy_assign_since"} & snapshot.keys():
                    snapshot.pop("auto_assign_since", None)
                    snapshot.pop("legacy_assign_since", None)
                    snapshot.pop("auto_assign_through", None)
                    save(self.state_file, snapshot)
            if self.policy.auto_review or not self.policy.auto_issues:
                last = snapshot["open"] if snapshot else {}
                # PR numbers are repository-local and monotonic. Include closed
                # requests so reopening an old PR cannot turn it into a new one.
                through = (snapshot or {}).get("auto_assign_through")
                legacy = (snapshot or {}).get("legacy_assign_since", (snapshot or {}).get("auto_assign_since"))
                if type(through) is not int or through < 0:
                    through = None
                if legacy is not None and (type(legacy) not in (int, float)
                                           or not 0 < legacy < 253402300800):
                    log.warning("AUTO_ASSIGN_INVALID_BASELINE project=%s", self.id)
                    legacy = None
                if self.policy.auto_assign and through is None:
                    # Only read the newest creation second, including ties
                    # across pages. Never walk the history back to activation.
                    through = 0
                    newest = None
                    for existing in self.pages("/pulls?state=all&sort=created&direction=desc"):
                        if newest is None:
                            newest = existing["created_at"]
                        if existing["created_at"] != newest:
                            break
                        through = max(through, int(existing["number"]))
                # Older snapshots may have several revisions of the same PR.
                pending = {
                    iid: row["head"] for iid, row in last.items() if row.get("deferred")
                }
                pending.update((snapshot or {}).get("pending", []))
                pending.update((snapshot or {}).get("deferred", {}))
                skipped = set()
                bot = self.bot_account() if self.policy.auto_review else None
                for row in self.pages("/pulls?state=open", self.cache):
                    iid = str(int(row["number"]))
                    head = sha(row["head"]["sha"])
                    prior = last.get(iid)
                    draft = is_draft(row)
                    new_request = self.policy.auto_assign and int(iid) > through
                    if self.policy.auto_assign and not new_request and legacy is not None:
                        # Preserve the old rule solely for requests that existed
                        # at migration (including closed and draft requests).
                        created = datetime.fromisoformat(row["created_at"])
                        new_request = created.tzinfo is not None and created.timestamp() > legacy
                    if new_request and not draft:
                        row = assign_new(self, row, bot)
                    assigned = (
                        self.is_assigned(row, bot=bot)
                        if self.policy.auto_review
                        else True
                    )
                    opened[iid] = {
                        "head": head,
                        "updated": row["updated_at"],
                        "draft": draft,
                    }
                    if draft:
                        skipped.add(iid)
                        if not prior or not prior.get("draft") or prior["head"] != head:
                            log.info(
                                "DRAFT_SKIPPED project=%s #%s sha=%s",
                                self.id,
                                iid,
                                head,
                            )
                        continue
                    if not assigned:
                        opened[iid]["unassigned"] = True
                        skipped.add(iid)
                        if (
                            not prior
                            or not prior.get("unassigned")
                            or prior["head"] != head
                        ):
                            log.info(
                                "UNASSIGNED_SKIPPED project=%s #%s sha=%s",
                                self.id,
                                iid,
                                head,
                            )
                        continue
                    if not self.policy.trusted(iid, head, row):
                        opened[iid]["blocked"] = True
                        skipped.add(iid)
                        if (
                            not prior
                            or not prior.get("blocked")
                            or prior["head"] != head
                        ):
                            log.info(
                                "SOURCE_SKIPPED project=%s #%s sha=%s",
                                self.id,
                                iid,
                                head,
                            )
                        continue
                    approved = self.policy.fork_approvals.get(iid) == head
                    if snapshot is None and not approved and not new_request:
                        continue
                    was_unassigned = bool(prior and prior.get("unassigned"))
                    ready = prior and (
                        prior.get("draft") or was_unassigned or prior.get("blocked")
                    )
                    if prior and not ready and head == prior["head"]:
                        if approved or iid in pending:
                            pending[iid] = head
                        if row["updated_at"] != prior["updated"]:
                            log.info(
                                "PR_UPDATED project=%s #%s unchanged_head", self.id, iid
                            )
                        continue
                    log.info(
                        "%s project=%s #%s sha=%s",
                        "PR_NEW"
                        if not prior
                        else "PR_ASSIGNED"
                        if was_unassigned
                        else "PR_READY"
                        if ready
                        else "HEAD_CHANGED",
                        self.id,
                        iid,
                        head,
                    )
                    if self.policy.allows(iid):
                        pending[iid] = head
                for iid in last.keys() - opened.keys():
                    log.info("PR_NO_LONGER_OPEN project=%s #%s", self.id, iid)
                state = review.plan(
                    self,
                    pending,
                    opened.keys(),
                    skipped,
                    checkpoint=snapshot or {},
                )
                state["open"] = opened
                if self.policy.auto_assign:
                    state["auto_assign_through"] = through
                    if legacy is not None:
                        state["legacy_assign_since"] = legacy
                if state != snapshot:
                    save(self.state_file, state)
                for iid, head in state["pending"]:
                    review.enqueue(self, iid, head)
                review.resume_notes(self, skipped)
            if self.policy.auto_issues:
                from menderbug.issues import worker as issue_worker

                if not self.policy.auto_review:
                    return issue_worker.scan(self)
                try:
                    issue_worker.scan(self)
                except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
                    reason = (
                        str(exc) if isinstance(exc, Failure) else type(exc).__name__
                    )
                    log.warning(
                        "ISSUE_SCAN_FAILED project=%s reason=%s", self.id, reason
                    )
            return len(opened)
        finally:
            self._use_read_cache = False

    def listen(self, review, ready, wake):
        initial = True
        last_log = 0.0
        last_count = None
        poll_seconds = INTERVAL if self.token else ANON_INTERVAL
        noun = (
            "issues"
            if (self.policy.auto_issues and not self.policy.auto_review)
            else "pulls"
        )
        while True:
            wake.clear()
            count = self.scan(review)
            now = time.monotonic()
            ready[self.policy.label] = now
            if initial or count != last_count or now - last_log >= HEARTBEAT_INTERVAL:
                log.info(
                    "%s project=%s %s=%d",
                    "READY" if initial else "RECONCILED",
                    self.id,
                    noun,
                    count,
                )
                last_log = now
                last_count = count
            initial = False
            if wake.wait(poll_seconds):
                self.cache.clear()
