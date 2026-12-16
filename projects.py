"""Project policy, credential files and GitLab access."""

import http.client
import json
import logging
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

HOST = os.environ.get("GITLAB_HOST", "").lower()
if HOST and not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", HOST):
    raise ValueError("GITLAB_HOST must be a hostname without a scheme, port or path")
CONFIG = Path(__file__).with_name("projects.toml")
DATA = Path.home() / "Library/Application Support/gitlab-review-bot"


class Failure(Exception):
    """Only non-sensitive messages may be logged."""


def is_draft(row):
    value = row.get("draft", row.get("work_in_progress"))
    if type(value) is not bool:
        raise Failure("missing_draft_status")
    return value


ENV_FILE = Path.home() / ".env"


def bot_token(project_id):
    return secret(f"GITLAB_BOT_TOKEN_{project_id}")


def secret(key, *, optional=False):
    try:
        fd = os.open(ENV_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if optional and isinstance(exc, FileNotFoundError):
            return ""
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
    if optional and not values:
        return ""
    if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]{16,512}", values[0]):
        raise Failure("bot_token_missing_or_invalid")
    return values[0]


def gitlab(endpoint, token, payload=None, method=None):
    # Never follow redirects with project credentials.
    conn = http.client.HTTPSConnection(HOST, timeout=30)
    try:
        conn.request(
            method or ("GET" if payload is None else "POST"),
            "/api/v4/" + endpoint,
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


@dataclass(frozen=True)
class Policy:
    path: str
    project_id: int
    listen: bool = True
    auto_review: bool = False
    review_mrs: tuple[int, ...] | str = ()
    publish: bool | tuple[int, ...] | str = False
    cards_dir: str = "docs/cards"
    provider: str = "gitlab"
    github_bot_login: str | None = None
    webhook: bool = False
    fork_approvals: dict[str, str] = field(default_factory=dict)
    queue_limit: int = 10

    @property
    def key(self):
        return (
            f"github-{self.project_id}"
            if self.provider == "github"
            else self.project_id
        )

    @property
    def label(self):
        return f"{self.provider}:{self.path}"

    @property
    def platform(self):
        return "GitHub" if self.provider == "github" else "GitLab"

    @property
    def host(self):
        return "github.com" if self.provider == "github" else HOST

    def title(self, iid):
        prefix = "#" if self.provider == "github" else "!"
        return f"{self.path} {prefix}{iid}"

    def allows(self, iid):
        return (
            self.listen
            and self.auto_review
            and (self.review_mrs == "all" or int(iid) in self.review_mrs)
        )

    def publishes(self, iid):
        return (
            self.allows(iid)
            and self.publish != "queue"
            and bool(self.publish)
            and (self.publish == "all" or int(iid) in self.publish)
        )

    def trusted(self, iid, head, row):
        # Only platform-assigned repository IDs establish origin. Neither a
        # familiar author nor an approval for a different revision is enough.
        try:
            if self.provider == "github":
                number = row["number"]
                actual = row["head"]["sha"]
                source = row["head"]["repo"]["id"]
                target = row["base"]["repo"]["id"]
            else:
                number, actual = row["iid"], row["sha"]
                source, target = row["source_project_id"], row["target_project_id"]
        except (TypeError, KeyError):
            return False
        return (
            type(number) is int
            and number > 0
            and str(number) == str(iid)
            and type(target) is int
            and target == self.project_id
            and type(source) is int
            and source > 0
            and isinstance(head, str)
            and re.fullmatch("[a-f0-9]{40}", head) is not None
            and actual == head
            and (source == target or self.fork_approvals.get(str(iid)) == head)
        )

    def require_head(self, iid, head, row):
        if is_draft(row):
            raise Failure("draft_mr")
        current = row["head"]["sha"] if self.provider == "github" else row["sha"]
        if current != head:
            raise Failure("superseded_head")
        if not self.allows(iid) or not self.trusted(iid, head, row):
            raise Failure("untrusted_source")

    def resolve(self):
        if self.provider == "github":
            from github_provider import GitHubProject

            return GitHubProject(self).verify()
        info = gitlab(
            "projects/" + quote(self.path, safe=""), bot_token(self.project_id)
        )
        if info["id"] != self.project_id:
            raise Failure("configured project ID does not match path")
        if info["path_with_namespace"] != self.path or type(info["id"]) is not int:
            raise Failure("unexpected project identity")
        return Project(self, info["id"])


@dataclass(frozen=True)
class Project:
    policy: Policy
    id: int

    @property
    def state_file(self):
        return DATA / f"{self.id}.json"

    def versions(self, iid, head=None):
        return self.pages(f"/{iid}/versions")

    def require_head(self, iid, head):
        self.policy.require_head(iid, head, self.get(f"/{iid}"))

    def check(self):
        from publish import identity

        self.get("?state=opened&per_page=1")
        identity(self)

    def get(self, endpoint):
        return gitlab(
            f"projects/{self.id}/merge_requests{endpoint}", bot_token(self.id)
        )

    def pages(self, endpoint):
        sep = "&" if "?" in endpoint else "?"
        page = 1
        while True:
            rows = self.get(f"{endpoint}{sep}per_page=100&page={page}")
            if not isinstance(rows, list):
                raise Failure("unexpected GitLab response")
            yield from rows
            if len(rows) < 100:
                return
            page += 1


def load(path=CONFIG):
    with path.open("rb") as f:
        data = tomllib.load(f)
    if set(data) != {"projects"} or not isinstance(data["projects"], list):
        raise ValueError("Expected [[projects]] entries")
    seen = set()
    ids = set()
    enabled = []
    for row in data["projects"]:
        if not isinstance(row, dict):
            raise TypeError("Expected a project table")
        if "daily_limit" in row:
            row.pop("daily_limit")
            logging.getLogger("review").warning(
                "daily_limit is ignored. Daily review quotas were removed. "
                "Remove daily_limit from projects.toml."
            )
        for option in ("review_mrs", "publish"):
            mrs = row.get(option, [] if option == "review_mrs" else False)
            if mrs == "all" or (
                option == "publish" and (mrs is False or mrs == "queue")
            ):
                continue
            if (
                not isinstance(mrs, list)
                or not all(type(x) is int and x > 0 for x in mrs)
                or len(set(mrs)) != len(mrs)
            ):
                raise ValueError(f'{option} requires unique positive integers or "all"')
            row[option] = tuple(mrs)
        try:
            policy = Policy(**row)
        except TypeError as exc:
            raise ValueError(
                "Missing path or project_id, or unknown project setting"
            ) from exc
        name = policy.path
        if (
            not isinstance(name, str)
            or not re.fullmatch(
                r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*/)+[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name
            )
            or name.endswith(".git")
        ):
            raise ValueError("Expected namespace/project path")
        if (
            policy.provider not in ("gitlab", "github")
            or type(policy.webhook) is not bool
        ):
            raise ValueError("Expected provider gitlab or github and a boolean webhook")
        if policy.label.casefold() in seen:
            raise ValueError(f"Duplicate project {name}")
        seen.add(policy.label.casefold())
        if type(policy.project_id) is not int or policy.project_id < 1:
            raise ValueError(f"{name}: project_id must be a positive integer")
        if type(policy.queue_limit) is not int or policy.queue_limit <= 0:
            raise ValueError(f"{name}: queue_limit must be a positive integer")
        if not isinstance(policy.fork_approvals, dict) or not all(
            re.fullmatch("[1-9][0-9]*", iid)
            and isinstance(head, str)
            and re.fullmatch("[a-f0-9]{40}", head)
            for iid, head in policy.fork_approvals.items()
        ):
            raise ValueError(
                f"{name}: fork_approvals must map request numbers to full lowercase commit SHAs"
            )
        if policy.provider == "github":
            if name.count("/") != 1:
                raise ValueError("GitHub needs owner/repository and numeric project_id")
            login = policy.github_bot_login
            if login is not None and (
                not isinstance(login, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login)
            ):
                raise ValueError("invalid github_bot_login")
            if policy.publish and policy.publish != "queue" and not login:
                raise ValueError(
                    "Set github_bot_login before enabling GitHub publishing"
                )
        elif policy.webhook or policy.github_bot_login is not None:
            raise ValueError("webhook and github_bot_login are GitHub-only settings")
        elif policy.listen and not HOST:
            raise ValueError("Set GITLAB_HOST to your GitLab hostname")
        if policy.key in ids:
            raise ValueError(f"Duplicate project ID {policy.key}")
        ids.add(policy.key)
        directory = policy.cards_dir
        if (
            not isinstance(directory, str)
            or not directory.strip()
            or "\\" in directory
            or "\x00" in directory
            or any(
                part in ("", ".", "..")
                for part in directory.removesuffix("/").split("/")
            )
        ):
            raise ValueError(
                f"{name}: cards_dir must be a repository-relative directory"
            )
        if any(type(x) is not bool for x in (policy.listen, policy.auto_review)):
            raise ValueError(f"{name}: switches must be booleans")
        if policy.publish and (
            not policy.auto_review
            or (
                policy.publish != "queue"
                and policy.review_mrs != "all"
                and (
                    policy.publish == "all"
                    or not set(policy.publish).issubset(policy.review_mrs)
                )
            )
        ):
            raise ValueError(f"{name}: publication must be within the review scope")
        if policy.auto_review and not policy.review_mrs:
            raise ValueError(f"{name}: specify review_mrs before enabling review")
        if policy.listen:
            enabled.append(policy)
    if not enabled:
        raise ValueError("Enable at least one project")
    return enabled
