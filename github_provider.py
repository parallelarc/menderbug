"""GitHub.com repository access and durable tracking of observed PR heads."""

import fcntl
import hashlib
import http.client
import json
import logging
import math
import re
import ssl
import time

import projects
from projects import Failure, secret

log = logging.getLogger("review.github")
INTERVAL = 300
BACKOFF = {}


class RateLimited(Failure):
    def __init__(self, until):
        self.retry_seconds = max(1, math.ceil(until - time.time()))
        super().__init__(f"github_rate_limited_wait_{self.retry_seconds}s")


def sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise Failure("invalid_github_sha")
    return value


def request(token, path, payload=None, method=None, cache=None):
    quota = hashlib.sha256(token.encode()).digest()
    if BACKOFF.get(quota, 0) > time.time():
        raise RateLimited(BACKOFF[quota])
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "local-review-bot",
        "Content-Type": "application/json",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if cache is not None and path in cache:
        headers["If-None-Match"] = cache[path][0]
    # A TLS EOF during setup cannot have submitted a comment. After request()
    # starts, leave ambiguous writes to the existing read-back and queue logic.
    for attempt in range(1, 4):
        conn = http.client.HTTPSConnection("api.github.com", timeout=30)
        try:
            conn.connect()
            break
        except OSError as exc:
            conn.close()
            if not isinstance(exc, ssl.SSLEOFError) or attempt == 3:
                raise
            log.warning("GITHUB_TLS_RETRY delay_seconds=%d", attempt)
            time.sleep(attempt)
    try:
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
                raise RateLimited(until)
        if not 200 <= res.status < 300:
            raise Failure(f"github_http_{res.status}")
        data = json.load(res)
        if cache is not None and res.getheader("ETag"):
            cache[path] = (res.getheader("ETag"), data)
        return data
    except http.client.HTTPException as exc:
        raise Failure("github_protocol_error") from exc
    finally:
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
        self.state_file = projects.DATA / f"{self.id}.json"

    def api(self, endpoint, payload=None, method=None, cache=None):
        return request(self.token, self.root + endpoint, payload, method, cache)

    def pages(self, endpoint, cache=None):
        sep = "&" if "?" in endpoint else "?"
        page = 1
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

    def identity(self):
        expected = self.policy.github_bot_login
        if not expected or not self.token:
            raise Failure("github_bot_login_required")
        user = request(self.token, "/user")
        if user["login"].casefold() != expected.casefold():
            raise Failure("github_bot_login_mismatch")
        return user

    def verify(self):
        info = self.api("")
        if (
            info["id"] != self.policy.project_id
            or info["full_name"].casefold() != self.policy.path.casefold()
        ):
            raise Failure("github_repository_mismatch")
        if self.policy.github_bot_login:
            self.identity()
        return self

    def check(self):
        self.api("/pulls?state=open&per_page=1")
        if self.policy.webhook:
            secret(f"GITHUB_WEBHOOK_SECRET_{self.policy.project_id}")

    def pull(self, iid):
        pr = self.api(f"/pulls/{int(iid)}")
        if (
            pr["number"] != int(iid)
            or pr["base"]["repo"]["id"] != self.policy.project_id
        ):
            raise Failure("github_pull_mismatch")
        return pr

    def require_head(self, iid, head):
        self.policy.require_head(iid, head, self.pull(iid))

    def record(self, pr, resolve=None):
        # GitHub has no GitLab-style MR versions. Persist the merge base for each observed head.
        number = int(pr["number"])
        head = sha(pr["head"]["sha"])
        base = sha(pr["base"]["sha"])
        path = projects.DATA / f"{self.id}-pr-{number}-versions.json"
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
        self.policy.require_head(iid, current, pr)
        return self.record(pr, current)

    def scan(self, review):
        snapshot = (
            json.loads(self.state_file.read_text())
            if self.state_file.exists()
            else None
        )
        last = snapshot["open"] if snapshot else {}
        # Older snapshots may have several revisions of the same PR.
        pending = dict((snapshot or {}).get("pending", []))
        opened = {}
        skipped = set()
        for row in self.pages("/pulls?state=open", self.cache):
            iid = str(int(row["number"]))
            head = sha(row["head"]["sha"])
            prior = last.get(iid)
            draft = projects.is_draft(row)
            opened[iid] = {"head": head, "updated": row["updated_at"], "draft": draft}
            if draft:
                skipped.add(iid)
                if not prior or not prior.get("draft") or prior["head"] != head:
                    log.info("DRAFT_SKIPPED project=%s #%s sha=%s", self.id, iid, head)
                continue
            if not self.policy.trusted(iid, head, row):
                opened[iid]["blocked"] = True
                skipped.add(iid)
                if not prior or not prior.get("blocked") or prior["head"] != head:
                    log.info("SOURCE_SKIPPED project=%s #%s sha=%s", self.id, iid, head)
                continue
            approved = self.policy.fork_approvals.get(iid) == head
            if snapshot is None and not approved:
                continue
            ready = prior and (prior.get("draft") or prior.get("blocked"))
            if prior and not ready and head == prior["head"]:
                if approved or iid in pending or prior.get("deferred"):
                    pending[iid] = head
                if row["updated_at"] != prior["updated"]:
                    log.info("PR_UPDATED project=%s #%s unchanged_head", self.id, iid)
                continue
            log.info(
                "%s project=%s #%s sha=%s",
                "PR_NEW" if not prior else "PR_READY" if ready else "HEAD_CHANGED",
                self.id,
                iid,
                head,
            )
            if self.policy.allows(iid):
                pending[iid] = head
        for iid in last.keys() - opened.keys():
            log.info("PR_NO_LONGER_OPEN project=%s #%s", self.id, iid)
        for iid in skipped | (last.keys() - opened.keys()):
            review.jobs.discard(self, iid)
        candidates = []
        for iid, head in pending.items():
            if iid not in opened or iid in skipped or not self.policy.allows(iid):
                continue
            if not review.needs_work(self, iid, head):
                review.jobs.discard(self, iid)
                continue
            candidates.append([iid, head])
        waiting, deferred = review.jobs.batch(self, candidates)
        for iid, _ in deferred:
            opened[iid]["deferred"] = True
        state = {"open": opened, "pending": waiting}
        if state != snapshot:
            save(self.state_file, state)
        for iid, head in waiting:
            review.enqueue(self, iid, head)
        review.resume_notes(self, skipped)
        if deferred:
            log.info(
                "REVIEW_DEFERRED project=%s count=%d reason=queue_limit",
                self.id,
                len(deferred),
            )
        return len(opened)

    def listen(self, review, ready, wake):
        initial = True
        while True:
            wake.clear()
            count = self.scan(review)
            ready[self.policy.label] = time.monotonic()
            log.info(
                "%s project=%s pulls=%d",
                "READY" if initial else "RECONCILED",
                self.id,
                count,
            )
            initial = False
            if wake.wait(INTERVAL):
                self.cache.clear()
