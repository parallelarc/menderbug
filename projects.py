"""Project policy, credential files and GitLab access."""

import http.client
import json
import logging
import os
import re
import stat
import subprocess
import tomllib
from dataclasses import dataclass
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


ENV_FILE = Path(__file__).resolve().with_name(".env")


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


def glab(*args):
    result = subprocess.run(
        ["glab", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=25,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def api(endpoint, project_id=None):
    if project_id is not None:
        return gitlab("projects/" + endpoint, bot_token(project_id))
    args = ("api", "--hostname", HOST, "--method", "GET", f"projects/{endpoint}")
    for retry in range(2):
        try:
            return json.loads(glab(*args))
        except subprocess.TimeoutExpired:
            logging.getLogger("review").warning(
                "GET_TIMEOUT project=%s retry=%d", endpoint.split("/")[0], retry + 1
            )
    return json.loads(glab(*args))


@dataclass(frozen=True)
class Policy:
    path: str
    listen: bool = True
    auto_review: bool = False
    review_mrs: tuple[int, ...] | str = ()
    publish: bool | tuple[int, ...] | str = False
    cards_dir: str = "docs/cards"
    project_id: int | None = None
    provider: str = "gitlab"
    github_bot_login: str | None = None
    webhook: bool = False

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

    def resolve(self):
        if self.provider == "github":
            from github_provider import GitHubProject

            return GitHubProject(self).verify()
        info = api(quote(self.path, safe=""), self.project_id)
        if self.project_id is not None and info["id"] != self.project_id:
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

    def target(self, iid):
        mr = self.get(f"/{iid}")
        return mr["sha"], is_draft(mr)

    def check(self):
        self.get("?state=opened&per_page=1")
        if self.policy.project_id is not None:
            from publish import identity

            identity(self)

    def get(self, endpoint):
        return api(f"{self.id}/merge_requests{endpoint}", self.policy.project_id)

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
        for field in ("review_mrs", "publish"):
            mrs = row.get(field, [] if field == "review_mrs" else False)
            if mrs == "all" or (
                field == "publish" and (mrs is False or mrs == "queue")
            ):
                continue
            if (
                not isinstance(mrs, list)
                or not all(type(x) is int and x > 0 for x in mrs)
                or len(set(mrs)) != len(mrs)
            ):
                raise ValueError(f'{field} requires unique positive integers or "all"')
            row[field] = tuple(mrs)
        try:
            policy = Policy(**row)
        except TypeError as exc:
            raise ValueError("Missing path or unknown project setting") from exc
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
        if policy.project_id is not None and (
            type(policy.project_id) is not int or policy.project_id < 1
        ):
            raise ValueError(f"{name}: project_id must be a positive integer")
        if policy.provider == "github":
            if policy.project_id is None or name.count("/") != 1:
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
        if policy.project_id is not None:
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
