"""Unified GitHub and GitLab REST adapters plus optional GitHub webhook wake server."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from menderbug.config import ProjectConfig

log = logging.getLogger("menderbug.providers")


class ProviderError(RuntimeError):
    """Raised on HTTP, network, or repository identity failures."""

    def __init__(self, message: str, *, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Actor:
    id: int | str
    login: str
    name: str = ""


@dataclass(frozen=True)
class Issue:
    iid: int
    title: str
    body: str
    state: str  # "open" | "closed"
    url: str
    author: Actor
    assignees: tuple[Actor, ...]
    confidential: bool = False


@dataclass(frozen=True)
class ChangeRequest:
    number: int
    title: str
    body: str
    state: str  # Only "open" is actionable. "closed" and "merged" are terminal.
    merged: bool
    draft: bool
    head_sha: str
    head_ref: str
    base_ref: str
    same_repo: bool
    url: str
    author: Actor
    assignees: tuple[Actor, ...]


@dataclass(frozen=True)
class Comment:
    id: int
    author: Actor
    body: str
    created_at: str
    updated_at: str
    url: str = ""


def _parse_next_link(link_header: str) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        segments = [s.strip() for s in part.split(";")]
        if len(segments) >= 2 and segments[0].startswith("<") and segments[0].endswith(">"):
            if any(s in ('rel="next"', "rel=next") for s in segments[1:]):
                return segments[0][1:-1]
    return None


class BaseProvider:
    def __init__(self, config: ProjectConfig):
        self.config = config
        self._etag_cache: dict[str, tuple[str, object, dict[str, str]]] = {}
        self._lock = threading.Lock()
        self._bot: Actor | None = None
        self._default_branch: str = ""
        self._resolved_trusted: frozenset[str] | None = (
            config.trusted_users if config.trusted_users_explicit else None
        )

    def is_trusted_login(self, login: str) -> bool:
        if not login:
            return False
        if self._resolved_trusted is None:
            self.verify_project()
        trusted = self._resolved_trusted if self._resolved_trusted is not None else self.config.trusted_users
        return login.casefold() in trusted

    def trusted_logins(self) -> list[str]:
        if self._resolved_trusted is None:
            self.verify_project()
        trusted = self._resolved_trusted if self._resolved_trusted is not None else self.config.trusted_users
        return sorted(trusted)

    @property
    def default_branch(self) -> str:
        if not self._default_branch:
            self.verify_project()
        return self._default_branch

    def bot_actor(self) -> Actor:
        if self._bot is None:
            self._bot = self.fetch_identity()
        return self._bot

    def is_assigned_to_bot(self, assignees: tuple[Actor, ...]) -> bool:
        bot = self.bot_actor()
        return any(
            str(a.id) == str(bot.id) or (a.login and bot.login and a.login.casefold() == bot.login.casefold())
            for a in assignees
        )

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
        use_etag: bool = False,
        timeout: float = 20.0,
    ) -> tuple[object, dict[str, str]]:
        req_headers = {"User-Agent": "Menderbug/2.0", "Accept": "application/json"}
        req_headers.update(self._auth_headers())
        if headers:
            req_headers.update(headers)
        body_bytes = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json; charset=utf-8"

        cached_entry = None
        if method == "GET" and use_etag:
            with self._lock:
                cached_entry = self._etag_cache.get(url)
            if cached_entry is not None:
                req_headers["If-None-Match"] = cached_entry[0]

        last_exc: Exception | None = None
        for attempt in range(2):
            req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
                    etag = resp_headers.get("etag")
                    if method == "GET" and use_etag and etag:
                        with self._lock:
                            if len(self._etag_cache) > 256:
                                self._etag_cache.clear()
                            self._etag_cache[url] = (etag, parsed, resp_headers)
                    return parsed, resp_headers
            except urllib.error.HTTPError as exc:
                if exc.code == 304 and cached_entry is not None:
                    return cached_entry[1], cached_entry[2]
                if exc.code in (502, 503, 504) and attempt == 0 and method == "GET":
                    time.sleep(1.0)
                    continue
                detail = ""
                try:
                    detail = exc.read(512).decode("utf-8", "replace").strip()
                except OSError:
                    pass
                raise ProviderError(
                    f"{self.config.provider} {method} {url} failed with HTTP {exc.code}: {detail[:200]}",
                    status=exc.code,
                ) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt == 0 and method == "GET":
                    time.sleep(1.0)
                    continue
                break
        raise ProviderError(f"{self.config.provider} {method} {url} network error: {type(last_exc).__name__}")

    def _paginate(self, url: str, *, headers: dict[str, str] | None = None, max_pages: int = 20) -> list[dict]:
        items: list[dict] = []
        next_url: str | None = url
        pages = 0
        while next_url and pages < max_pages:
            pages += 1
            data, resp_headers = self._request_json("GET", next_url, headers=headers, use_etag=(pages == 1))
            if not isinstance(data, list):
                raise ProviderError(f"Expected list response from {next_url}")
            items.extend(row for row in data if isinstance(row, dict))
            next_url = _parse_next_link(resp_headers.get("link", ""))
        return items

    def _auth_headers(self) -> dict[str, str]:
        raise NotImplementedError

    def fetch_identity(self) -> Actor:
        raise NotImplementedError

    def verify_project(self) -> dict[str, object]:
        raise NotImplementedError

    def git_remote_url(self) -> str:
        raise NotImplementedError

    def git_auth_header(self) -> str:
        raise NotImplementedError

    def assigned_issues(self) -> list[Issue]:
        raise NotImplementedError

    def assigned_requests(self) -> list[ChangeRequest]:
        raise NotImplementedError

    def get_issue(self, iid: int) -> Issue:
        raise NotImplementedError

    def get_request(self, number: int) -> ChangeRequest:
        raise NotImplementedError

    def list_issue_comments(self, iid: int) -> list[Comment]:
        raise NotImplementedError

    def list_request_comments(self, number: int) -> list[Comment]:
        raise NotImplementedError

    def post_issue_comment(self, iid: int, body: str) -> Comment:
        raise NotImplementedError

    def post_request_comment(self, number: int, body: str) -> Comment:
        raise NotImplementedError

    def find_or_create_request(
        self, branch: str, base: str, title: str, body: str, *, assign_bot: bool = True
    ) -> ChangeRequest:
        raise NotImplementedError

    def delete_branch(self, branch: str) -> None:
        """Best-effort cleanup restricted to the exact ref format generated for Issues."""
        if not re.fullmatch(r"menderbug/issue-[0-9]+", branch):
            return
        try:
            if branch == self.default_branch:
                return
            self._delete_branch(branch)
        except Exception as exc:
            # Never log the response body, URL or exception text, which may contain credentials.
            status = exc.status if isinstance(exc, ProviderError) else 0
            if status == 404:
                return
            reason = f"HTTP {status}" if status else type(exc).__name__
            log.warning("%s failed to delete branch %s (%s)", self.config.key, branch, reason)

    def _delete_branch(self, branch: str) -> None:
        raise NotImplementedError

    def react_issue(self, iid: int, emoji: str) -> None:
        raise NotImplementedError

    def react_request(self, number: int, emoji: str) -> None:
        raise NotImplementedError


class GitHubProvider(BaseProvider):
    def __init__(self, config: ProjectConfig):
        super().__init__(config)
        self.base_api = config.api_base_url or "https://api.github.com"

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @staticmethod
    def _actor(raw: object) -> Actor:
        if not isinstance(raw, dict):
            return Actor(id=0, login="")
        return Actor(
            id=raw.get("id", 0),
            login=str(raw.get("login") or ""),
            name=str(raw.get("name") or "").strip(),
        )

    def _assignees(self, row: dict) -> tuple[Actor, ...]:
        rows = row.get("assignees") or ([] if not row.get("assignee") else [row["assignee"]])
        return tuple(self._actor(a) for a in rows if isinstance(a, dict))

    def _parse_issue(self, row: dict) -> Issue:
        state = "open" if row.get("state") == "open" else "closed"
        return Issue(
            iid=int(row["number"]),
            title=str(row.get("title") or ""),
            body=str(row.get("body") or ""),
            state=state,
            url=str(row.get("html_url") or ""),
            author=self._actor(row.get("user")),
            assignees=self._assignees(row),
            confidential=False,
        )

    def _parse_pr(self, row: dict) -> ChangeRequest:
        head = row.get("head") or {}
        base = row.get("base") or {}
        head_repo = head.get("repo") or {}
        merged = bool(row.get("merged")) or bool(row.get("merged_at"))
        raw_state = str(row.get("state") or "closed")
        state = "merged" if merged else ("open" if raw_state == "open" else "closed")
        return ChangeRequest(
            number=int(row["number"]),
            title=str(row.get("title") or ""),
            body=str(row.get("body") or ""),
            state=state,
            merged=merged,
            draft=bool(row.get("draft")),
            head_sha=str(head.get("sha") or ""),
            head_ref=str(head.get("ref") or ""),
            base_ref=str(base.get("ref") or ""),
            same_repo=(head_repo.get("id") == self.config.project_id),
            url=str(row.get("html_url") or ""),
            author=self._actor(row.get("user")),
            assignees=self._assignees(row),
        )

    def _parse_comment(self, row: dict) -> Comment:
        created = str(row.get("created_at") or "")
        return Comment(
            id=int(row["id"]),
            author=self._actor(row.get("user")),
            body=str(row.get("body") or ""),
            created_at=created,
            updated_at=str(row.get("updated_at") or created),
            url=str(row.get("html_url") or ""),
        )

    def fetch_identity(self) -> Actor:
        data, _ = self._request_json("GET", f"{self.base_api}/user")
        if not isinstance(data, dict):
            raise ProviderError("Invalid GitHub /user response")
        actor = self._actor(data)
        if self.config.bot_login and actor.login.casefold() != self.config.bot_login.casefold():
            raise ProviderError(
                f"GitHub token belongs to {actor.login!r}, expected bot_login {self.config.bot_login!r}"
            )
        return actor

    def verify_project(self) -> dict[str, object]:
        bot = self.bot_actor()
        data, _ = self._request_json("GET", f"{self.base_api}/repos/{self.config.path}")
        if not isinstance(data, dict):
            raise ProviderError("Invalid GitHub repository response")
        if data.get("id") != self.config.project_id:
            raise ProviderError(
                f"GitHub repo ID mismatch for {self.config.path}: got {data.get('id')}, expected {self.config.project_id}"
            )
        full_name = str(data.get("full_name") or "")
        if full_name.casefold() != self.config.path.casefold():
            raise ProviderError(f"GitHub repo path mismatch: got {full_name!r}, expected {self.config.path!r}")
        self._default_branch = str(data.get("default_branch") or "main")
        if self._resolved_trusted is None:
            owner_obj = data.get("owner") or {}
            discovered = set(self.config.trusted_users)
            if isinstance(owner_obj, dict) and owner_obj.get("type") == "User" and owner_obj.get("login"):
                discovered.add(str(owner_obj["login"]).casefold())
            self._resolved_trusted = frozenset(discovered)
        return {"id": self.config.project_id, "path": full_name, "bot": bot.login, "default_branch": self._default_branch}

    def git_remote_url(self) -> str:
        if self.config.git_url:
            return self.config.git_url
        return f"https://github.com/{self.config.path}.git"

    def git_auth_header(self) -> str:
        raw = base64.b64encode(f"x-access-token:{self.config.token}".encode("utf-8")).decode("ascii")
        return f"Authorization: Basic {raw}"

    def assigned_issues(self) -> list[Issue]:
        bot = urllib.parse.quote(self.bot_actor().login, safe="")
        rows = self._paginate(f"{self.base_api}/repos/{self.config.path}/issues?state=open&assignee={bot}&per_page=100")
        return [self._parse_issue(r) for r in rows if "pull_request" not in r]

    def assigned_requests(self) -> list[ChangeRequest]:
        bot = urllib.parse.quote(self.bot_actor().login, safe="")
        rows = self._paginate(f"{self.base_api}/repos/{self.config.path}/issues?state=open&assignee={bot}&per_page=100")
        prs: list[ChangeRequest] = []
        for r in rows:
            if "pull_request" in r:
                prs.append(self.get_request(int(r["number"])))
        return prs

    def get_issue(self, iid: int) -> Issue:
        data, _ = self._request_json("GET", f"{self.base_api}/repos/{self.config.path}/issues/{iid}")
        if not isinstance(data, dict):
            raise ProviderError(f"Invalid GitHub issue #{iid}")
        return self._parse_issue(data)

    def get_request(self, number: int) -> ChangeRequest:
        data, _ = self._request_json("GET", f"{self.base_api}/repos/{self.config.path}/pulls/{number}")
        if not isinstance(data, dict):
            raise ProviderError(f"Invalid GitHub PR #{number}")
        return self._parse_pr(data)

    def list_issue_comments(self, iid: int) -> list[Comment]:
        rows = self._paginate(f"{self.base_api}/repos/{self.config.path}/issues/{iid}/comments?per_page=100")
        return sorted((self._parse_comment(r) for r in rows), key=lambda c: c.id)

    def list_request_comments(self, number: int) -> list[Comment]:
        return self.list_issue_comments(number)

    def post_issue_comment(self, iid: int, body: str) -> Comment:
        data, _ = self._request_json(
            "POST", f"{self.base_api}/repos/{self.config.path}/issues/{iid}/comments", {"body": body}
        )
        if not isinstance(data, dict):
            raise ProviderError("Invalid GitHub comment creation response")
        return self._parse_comment(data)

    def post_request_comment(self, number: int, body: str) -> Comment:
        return self.post_issue_comment(number, body)

    def find_or_create_request(
        self, branch: str, base: str, title: str, body: str, *, assign_bot: bool = True
    ) -> ChangeRequest:
        owner = self.config.path.split("/", 1)[0]
        head_q = urllib.parse.quote(f"{owner}:{branch}", safe="")
        base_q = urllib.parse.quote(base, safe="")
        existing, _ = self._request_json(
            "GET", f"{self.base_api}/repos/{self.config.path}/pulls?state=open&head={head_q}&base={base_q}"
        )
        same_repo_prs = [
            parsed
            for parsed in (self._parse_pr(r) for r in (existing if isinstance(existing, list) else ()) if isinstance(r, dict))
            if parsed.same_repo
        ]
        if same_repo_prs:
            pr = same_repo_prs[0]
        else:
            created, _ = self._request_json(
                "POST",
                f"{self.base_api}/repos/{self.config.path}/pulls",
                {"title": title, "head": branch, "base": base, "body": body},
            )
            if not isinstance(created, dict):
                raise ProviderError("Failed to create GitHub PR")
            pr = self._parse_pr(created)
            if not pr.same_repo:
                raise ProviderError(f"GitHub PR #{pr.number} is not a same-repository pull request")
        if assign_bot and not self.is_assigned_to_bot(pr.assignees):
            bot = self.bot_actor()
            self._request_json(
                "POST",
                f"{self.base_api}/repos/{self.config.path}/issues/{pr.number}/assignees",
                {"assignees": [bot.login]},
            )
            pr = self.get_request(pr.number)
            if not pr.same_repo:
                raise ProviderError(f"GitHub PR #{pr.number} is not a same-repository pull request")
        return pr

    def _delete_branch(self, branch: str) -> None:
        ref = urllib.parse.quote(branch, safe="/")
        try:
            self._request_json("DELETE", f"{self.base_api}/repos/{self.config.path}/git/refs/heads/{ref}")
        except ProviderError as exc:
            if exc.status == 422 and "reference does not exist" in str(exc).casefold():
                return
            raise

    def react_issue(self, iid: int, emoji: str) -> None:
        try:
            self._request_json(
                "POST", f"{self.base_api}/repos/{self.config.path}/issues/{iid}/reactions", {"content": emoji}
            )
        except ProviderError as exc:
            log.debug("GitHub reaction skipped on #%d: %s", iid, exc)

    def react_request(self, number: int, emoji: str) -> None:
        self.react_issue(number, emoji)


class GitLabProvider(BaseProvider):
    def __init__(self, config: ProjectConfig):
        super().__init__(config)
        self.base_api = config.api_base_url or f"{config.gitlab_scheme}://{config.gitlab_host}/api/v4"

    def _auth_headers(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self.config.token}

    @staticmethod
    def _actor(raw: object) -> Actor:
        if not isinstance(raw, dict):
            return Actor(id=0, login="")
        return Actor(
            id=raw.get("id", 0),
            login=str(raw.get("username") or ""),
            name=str(raw.get("name") or "").strip(),
        )

    def _assignees(self, row: dict) -> tuple[Actor, ...]:
        rows = row.get("assignees") or ([] if not row.get("assignee") else [row["assignee"]])
        return tuple(self._actor(a) for a in rows if isinstance(a, dict))

    def _parse_issue(self, row: dict) -> Issue:
        state = "open" if row.get("state") == "opened" else "closed"
        return Issue(
            iid=int(row["iid"]),
            title=str(row.get("title") or ""),
            body=str(row.get("description") or ""),
            state=state,
            url=str(row.get("web_url") or ""),
            author=self._actor(row.get("author")),
            assignees=self._assignees(row),
            confidential=bool(row.get("confidential")),
        )

    def _parse_mr(self, row: dict) -> ChangeRequest:
        # Preserve transient states such as "locked" so polling waits instead of deleting the branch.
        state = str(row.get("state") or ("merged" if row.get("merged_at") else "unknown"))
        if state == "opened":
            state = "open"
        diff_refs = row.get("diff_refs") or {}
        head_sha = str(row.get("sha") or diff_refs.get("head_sha") or "")
        same_repo = (
            row.get("source_project_id") == self.config.project_id
            and row.get("target_project_id") == self.config.project_id
        )
        return ChangeRequest(
            number=int(row["iid"]),
            title=str(row.get("title") or ""),
            body=str(row.get("description") or ""),
            state=state,
            merged=state == "merged",
            draft=bool(row.get("draft") or row.get("work_in_progress")),
            head_sha=head_sha,
            head_ref=str(row.get("source_branch") or ""),
            base_ref=str(row.get("target_branch") or ""),
            same_repo=same_repo,
            url=str(row.get("web_url") or ""),
            author=self._actor(row.get("author")),
            assignees=self._assignees(row),
        )

    def _parse_note(self, row: dict) -> Comment:
        created = str(row.get("created_at") or "")
        return Comment(
            id=int(row["id"]),
            author=self._actor(row.get("author")),
            body=str(row.get("body") or ""),
            created_at=created,
            updated_at=str(row.get("updated_at") or created),
            url="",
        )

    def fetch_identity(self) -> Actor:
        data, _ = self._request_json("GET", f"{self.base_api}/user")
        if not isinstance(data, dict):
            raise ProviderError("Invalid GitLab /user response")
        actor = self._actor(data)
        if (
            self.config.gitlab_service_account_id is not None
            and actor.id != self.config.gitlab_service_account_id
        ):
            raise ProviderError(
                f"GitLab service token user ID mismatch: got {actor.id}, expected {self.config.gitlab_service_account_id}"
            )
        if self.config.bot_login and actor.login.casefold() != self.config.bot_login.casefold():
            raise ProviderError(
                f"GitLab token belongs to {actor.login!r}, expected bot_login {self.config.bot_login!r}"
            )
        return actor

    def verify_project(self) -> dict[str, object]:
        bot = self.bot_actor()
        data, _ = self._request_json("GET", f"{self.base_api}/projects/{self.config.project_id}")
        if not isinstance(data, dict):
            raise ProviderError("Invalid GitLab project response")
        if data.get("id") != self.config.project_id:
            raise ProviderError(f"GitLab project ID mismatch: got {data.get('id')}")
        ns_path = str(data.get("path_with_namespace") or "")
        if ns_path.casefold() != self.config.path.casefold():
            raise ProviderError(f"GitLab project path mismatch: got {ns_path!r}, expected {self.config.path!r}")
        self._default_branch = str(data.get("default_branch") or "main")
        if self._resolved_trusted is None:
            discovered = set(self.config.trusted_users)
            try:
                members = self._paginate(
                    f"{self.base_api}/projects/{self.config.project_id}/members/all?per_page=100"
                )
                for m in members:
                    uname = str(m.get("username") or "")
                    if (
                        int(m.get("access_level") or 0) >= 30
                        and m.get("state") == "active"
                        and not m.get("bot")
                        and uname
                        and not (uname.startswith("project_") and "_bot_" in uname)
                        and str(m.get("id")) != str(bot.id)
                    ):
                        discovered.add(uname.casefold())
            except ProviderError as exc:
                log.warning("Could not auto-discover GitLab project members for %s: %s", ns_path, exc)
            self._resolved_trusted = frozenset(discovered)
        return {"id": self.config.project_id, "path": ns_path, "bot": bot.login, "default_branch": self._default_branch}

    def git_remote_url(self) -> str:
        if self.config.git_url:
            return self.config.git_url
        return f"{self.config.gitlab_scheme}://{self.config.gitlab_host}/{self.config.path}.git"

    def git_auth_header(self) -> str:
        raw = base64.b64encode(f"oauth2:{self.config.token}".encode("utf-8")).decode("ascii")
        return f"Authorization: Basic {raw}"

    def assigned_issues(self) -> list[Issue]:
        bot = self.bot_actor()
        url = f"{self.base_api}/projects/{self.config.project_id}/issues?state=opened&assignee_id={bot.id}&per_page=100"
        rows = self._paginate(url)
        return [i for i in (self._parse_issue(r) for r in rows) if not i.confidential]

    def assigned_requests(self) -> list[ChangeRequest]:
        bot = self.bot_actor()
        url = (
            f"{self.base_api}/projects/{self.config.project_id}/merge_requests"
            f"?state=opened&assignee_id={bot.id}&per_page=100"
        )
        return [self._parse_mr(r) for r in self._paginate(url)]

    def get_issue(self, iid: int) -> Issue:
        data, _ = self._request_json("GET", f"{self.base_api}/projects/{self.config.project_id}/issues/{iid}")
        if not isinstance(data, dict):
            raise ProviderError(f"Invalid GitLab issue !{iid}")
        return self._parse_issue(data)

    def get_request(self, number: int) -> ChangeRequest:
        data, _ = self._request_json(
            "GET", f"{self.base_api}/projects/{self.config.project_id}/merge_requests/{number}"
        )
        if not isinstance(data, dict):
            raise ProviderError(f"Invalid GitLab MR !{number}")
        return self._parse_mr(data)

    def list_issue_comments(self, iid: int) -> list[Comment]:
        url = (
            f"{self.base_api}/projects/{self.config.project_id}/issues/{iid}/notes"
            "?sort=asc&order_by=created_at&per_page=100"
        )
        rows = [r for r in self._paginate(url) if not r.get("system")]
        return sorted((self._parse_note(r) for r in rows), key=lambda c: c.id)

    def list_request_comments(self, number: int) -> list[Comment]:
        url = (
            f"{self.base_api}/projects/{self.config.project_id}/merge_requests/{number}/notes"
            "?sort=asc&order_by=created_at&per_page=100"
        )
        rows = [r for r in self._paginate(url) if not r.get("system") and r.get("type") != "DiffNote"]
        return sorted((self._parse_note(r) for r in rows), key=lambda c: c.id)

    def post_issue_comment(self, iid: int, body: str) -> Comment:
        data, _ = self._request_json(
            "POST", f"{self.base_api}/projects/{self.config.project_id}/issues/{iid}/notes", {"body": body}
        )
        if not isinstance(data, dict):
            raise ProviderError("Failed to create GitLab issue note")
        return self._parse_note(data)

    def post_request_comment(self, number: int, body: str) -> Comment:
        data, _ = self._request_json(
            "POST", f"{self.base_api}/projects/{self.config.project_id}/merge_requests/{number}/notes", {"body": body}
        )
        if not isinstance(data, dict):
            raise ProviderError("Failed to create GitLab MR note")
        return self._parse_note(data)

    def find_or_create_request(
        self, branch: str, base: str, title: str, body: str, *, assign_bot: bool = True
    ) -> ChangeRequest:
        src_q = urllib.parse.quote(branch, safe="")
        tgt_q = urllib.parse.quote(base, safe="")
        existing, _ = self._request_json(
            "GET",
            f"{self.base_api}/projects/{self.config.project_id}/merge_requests"
            f"?state=opened&source_branch={src_q}&target_branch={tgt_q}",
        )
        bot = self.bot_actor()
        same_repo_mrs = [
            parsed
            for parsed in (self._parse_mr(r) for r in (existing if isinstance(existing, list) else ()) if isinstance(r, dict))
            if parsed.same_repo
        ]
        if same_repo_mrs:
            mr = same_repo_mrs[0]
            if assign_bot and not self.is_assigned_to_bot(mr.assignees):
                updated, _ = self._request_json(
                    "PUT",
                    f"{self.base_api}/projects/{self.config.project_id}/merge_requests/{mr.number}",
                    {"assignee_ids": [bot.id]},
                )
                if isinstance(updated, dict):
                    mr = self._parse_mr(updated)
                    if not mr.same_repo:
                        raise ProviderError(f"GitLab MR !{mr.number} is not a same-repository merge request")
            return mr
        payload: dict[str, object] = {
            "source_branch": branch,
            "target_branch": base,
            "target_project_id": self.config.project_id,
            "remove_source_branch": True,
            "title": title,
            "description": body,
        }
        if assign_bot:
            payload["assignee_ids"] = [bot.id]
        created, _ = self._request_json(
            "POST", f"{self.base_api}/projects/{self.config.project_id}/merge_requests", payload
        )
        if not isinstance(created, dict):
            raise ProviderError("Failed to create GitLab MR")
        mr = self._parse_mr(created)
        if not mr.same_repo:
            raise ProviderError(f"Created GitLab MR !{mr.number} is not a same-repository merge request")
        return mr

    def _delete_branch(self, branch: str) -> None:
        ref = urllib.parse.quote(branch, safe="")
        self._request_json("DELETE", f"{self.base_api}/projects/{self.config.project_id}/repository/branches/{ref}")

    def _award(self, kind: str, iid: int, emoji: str) -> None:
        try:
            self._request_json(
                "POST",
                f"{self.base_api}/projects/{self.config.project_id}/{kind}/{iid}/award_emoji",
                {"name": emoji},
            )
        except ProviderError as exc:
            log.debug("GitLab emoji %s skipped on %s/%d: %s", emoji, kind, iid, exc)

    def react_issue(self, iid: int, emoji: str) -> None:
        self._award("issues", iid, emoji)

    def react_request(self, number: int, emoji: str) -> None:
        self._award("merge_requests", number, emoji)


def make_provider(config: ProjectConfig) -> BaseProvider:
    if config.provider == "github":
        return GitHubProvider(config)
    if config.provider == "gitlab":
        return GitLabProvider(config)
    raise ValueError(f"Unsupported provider: {config.provider}")


def verify_github_webhook(
    routes: dict[int, tuple[ProjectConfig, bytes, threading.Event]],
    path: str,
    signature: str,
    body: bytes,
) -> bool:
    """Validate signed GitHub webhook payload and set the corresponding project's wake event."""
    if path != "/github" or not (0 < len(body) <= 2 * 1024 * 1024):
        return False
    try:
        payload = json.loads(body)
        repo = payload.get("repository") or {}
        entry = routes.get(repo.get("id"))
        if entry is None:
            return False
        cfg, secret_bytes, wake = entry
        expected = "sha256=" + hmac.new(secret_bytes, body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(signature, expected) and str(repo.get("full_name") or "").casefold() == cfg.path.casefold():
            wake.set()
            return True
    except (ValueError, KeyError, TypeError):
        return False
    return False


def start_github_webhook_server(
    configs: list[ProjectConfig],
    wakes: dict[str, threading.Event],
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> HTTPServer | None:
    """Optional signed GitHub webhook listener that only triggers an immediate authenticated scan."""
    routes = {
        cfg.project_id: (cfg, cfg.webhook_secret.encode("utf-8"), wakes[cfg.key])
        for cfg in configs
        if cfg.provider == "github" and cfg.webhook_secret and cfg.key in wakes
    }
    if not routes:
        return None

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:
            ok = False
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if 0 < length <= 2 * 1024 * 1024:
                    body = self.rfile.read(length)
                    if len(body) == length:
                        ok = verify_github_webhook(
                            routes,
                            self.path,
                            self.headers.get("X-Hub-Signature-256", ""),
                            body,
                        )
            except (ValueError, OSError):
                ok = False
            self.send_response(202 if ok else 403)
            self.end_headers()

    server = HTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="github-webhook", daemon=True).start()
    return server
