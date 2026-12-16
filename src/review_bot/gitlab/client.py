"""GitLab project access and verification of the configured bot identity."""

import http.client
import json
from dataclasses import dataclass
from urllib.parse import quote

from review_bot.paths import DATA
from review_bot.projects import HOST, Failure, Policy, bot_token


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


def identity(project):
    token = bot_token(project.id)
    account = gitlab("user", token)
    if account.get("bot") is not True or not account["username"].startswith(
        f"project_{project.id}_bot_"
    ):
        raise Failure("bot_identity_required")
    return account, token


@dataclass(frozen=True)
class GitLabProject:
    policy: Policy
    id: int

    def verify(self):
        info = gitlab(
            "projects/" + quote(self.policy.path, safe=""), bot_token(self.id)
        )
        if info["id"] != self.id:
            raise Failure("configured project ID does not match path")
        if (
            info["path_with_namespace"] != self.policy.path
            or type(info["id"]) is not int
        ):
            raise Failure("unexpected project identity")
        return self

    @property
    def state_file(self):
        return DATA / f"{self.id}.json"

    def versions(self, iid, head=None):
        return self.pages(f"/{iid}/versions")

    def require_head(self, iid, head):
        self.policy.require_head(iid, head, self.get(f"/{iid}"))

    def check(self):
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
