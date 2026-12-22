"""Offline tests for GitHub and GitLab provider adapters and webhook verification.

Uses an in-memory urllib transport so the full suite runs inside network-disabled sandboxes
without binding TCP ports.
"""

from __future__ import annotations

import email.message
import hashlib
import hmac
import io
import json
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from menderbug.config import ProjectConfig
from menderbug.providers import GitHubProvider, GitLabProvider, verify_github_webhook


class _FakeHttpResponse:
    def __init__(self, status: int, body: object, headers: dict[str, str] | None = None):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8") if body is not None else b""
        msg = email.message.Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        self.headers = msg

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return


class ProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gh_etag_hits = 0

    def _branch_providers(self):
        for name, adapter, path in (
            ("github", GitHubProvider, "/repos/owner/demo/git/refs/heads/menderbug/issue-36"),
            ("gitlab", GitLabProvider, "/projects/500/repository/branches/menderbug%2Fissue-36"),
        ):
            provider = adapter(ProjectConfig(
                provider=name, path="owner/demo", project_id=500, token="private-test-value",
                bot_login="bot", trusted_users=frozenset(), features=frozenset({"issues"}),
                api_base_url="http://api.test/v1",
            ))
            provider._default_branch = "menderbug/issue-1"
            yield provider, f"http://api.test/v1{path}"

    def test_delete_branch_restricts_target_and_encodes_ref(self) -> None:
        for provider, url in self._branch_providers():
            with self.subTest(url=url), patch("urllib.request.urlopen", return_value=_FakeHttpResponse(204, None)) as http:
                for branch in ("main", "feature/human", provider.default_branch, "menderbug/issue-",
                               "menderbug/issue-36/../main", "menderbug/issue-36.lock", "menderbug/issue-36\n"):
                    provider.delete_branch(branch)
                http.assert_not_called()
                with self.assertNoLogs("menderbug.providers", "WARNING"):
                    provider.delete_branch("menderbug/issue-36")
                http.assert_called_once()
                request = http.call_args.args[0]
                self.assertEqual((request.get_method(), request.full_url), ("DELETE", url))

    def test_delete_branch_ignores_absent_refs_and_warns_safely_on_failure(self) -> None:
        for provider, url in self._branch_providers():
            for status, message, silent in (
                (404, "Not found", True),
                (422, "Reference does not exist", provider.config.provider == "github"),
                (422, "Protected branch", False),
                (403, "Forbidden", False),
                (0, "Offline", False),
            ):
                detail = f"{message} {provider.config.token}"
                error = (urllib.error.HTTPError(url, status, message, {}, io.BytesIO(detail.encode()))
                         if status else TimeoutError(detail))
                with self.subTest(url=url, message=message), patch("urllib.request.urlopen", side_effect=error) as http:
                    if silent:
                        with self.assertNoLogs("menderbug.providers", "WARNING"):
                            provider.delete_branch("menderbug/issue-36")
                    else:
                        with self.assertLogs("menderbug.providers", "WARNING") as logs:
                            provider.delete_branch("menderbug/issue-36")
                        self.assertNotIn(provider.config.token, " ".join(logs.output))
                    http.assert_called_once()

    def _fake_urlopen(self, req: urllib.request.Request, timeout: float = 20.0) -> _FakeHttpResponse:
        parsed = urllib.parse.urlsplit(req.full_url)
        path_q = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        inm = req.get_header("If-none-match") or req.headers.get("If-None-Match")

        if path_q == "/gh/user":
            return _FakeHttpResponse(200, {"id": 10, "login": "parallelarc"})
        if path_q == "/gh/repos/parallelarc/demo":
            return _FakeHttpResponse(
                200,
                {"id": 500, "full_name": "parallelarc/demo", "default_branch": "main", "owner": {"type": "User", "login": "parallelarc"}},
            )
        if path_q.startswith("/gh/repos/parallelarc/demo/issues?"):
            if inm == '"v1"':
                self.gh_etag_hits += 1
                raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, io.BytesIO(b""))
            return _FakeHttpResponse(
                200,
                [
                    {
                        "number": 1,
                        "title": "Real issue",
                        "body": "Fix bug",
                        "state": "open",
                        "user": {"id": 10, "login": "parallelarc"},
                        "assignees": [{"id": 10, "login": "parallelarc"}],
                    },
                    {
                        "number": 2,
                        "title": "PR disguised as issue",
                        "state": "open",
                        "pull_request": {"url": "..."},
                        "user": {"id": 10, "login": "parallelarc"},
                        "assignees": [{"id": 10, "login": "parallelarc"}],
                    },
                ],
                headers={"ETag": '"v1"'},
            )
        if path_q == "/gh/repos/parallelarc/demo/pulls/2":
            return _FakeHttpResponse(
                200,
                {
                    "number": 2,
                    "title": "PR 2",
                    "body": "Body",
                    "state": "open",
                    "draft": False,
                    "merged": False,
                    "user": {"id": 10, "login": "parallelarc"},
                    "assignees": [{"id": 10, "login": "parallelarc"}],
                    "head": {"sha": "a" * 40, "ref": "feat", "repo": {"id": 500}},
                    "base": {"ref": "main"},
                },
            )
        if path_q == "/gh/repos/parallelarc/demo/issues/1/comments?per_page=100":
            return _FakeHttpResponse(
                200,
                [{"id": 11, "body": "first", "created_at": "2026-01-01T00:00:00Z", "user": {"id": 10, "login": "parallelarc"}}],
                headers={"Link": '<http://api.test/gh/repos/parallelarc/demo/issues/1/comments?page=2>; rel="next"'},
            )
        if path_q == "/gh/repos/parallelarc/demo/issues/1/comments?page=2":
            return _FakeHttpResponse(
                200,
                [{"id": 12, "body": "second", "created_at": "2026-01-01T00:01:00Z", "user": {"id": 99, "login": "stranger"}}],
            )
        if path_q == "/gl/api/v4/user":
            return _FakeHttpResponse(200, {"id": 88, "username": "glbot"})
        if path_q == "/gl/api/v4/projects/700":
            return _FakeHttpResponse(200, {"id": 700, "path_with_namespace": "group/app", "default_branch": "trunk"})
        if path_q == "/gl/api/v4/projects/700/members/all?per_page=100":
            return _FakeHttpResponse(
                200,
                [
                    {"id": 1, "username": "alice", "access_level": 40, "state": "active", "bot": False},
                    {"id": 2, "username": "project_700_bot_abcdef", "access_level": 40, "state": "active", "bot": False},
                    {"id": 3, "username": "guest_user", "access_level": 10, "state": "active", "bot": False},
                ],
            )
        if path_q.startswith("/gl/api/v4/projects/700/issues?"):
            return _FakeHttpResponse(
                200,
                [
                    {
                        "iid": 5,
                        "title": "Normal GL issue",
                        "description": "Desc",
                        "state": "opened",
                        "confidential": False,
                        "author": {"id": 1, "username": "alice"},
                        "assignees": [{"id": 88, "username": "glbot"}],
                    },
                    {
                        "iid": 6,
                        "title": "Secret GL issue",
                        "description": "Hidden",
                        "state": "opened",
                        "confidential": True,
                        "author": {"id": 1, "username": "alice"},
                        "assignees": [{"id": 88, "username": "glbot"}],
                    },
                ],
            )
        if path_q.startswith("/gl/api/v4/projects/700/merge_requests/9/notes"):
            return _FakeHttpResponse(
                200,
                [
                    {"id": 1, "body": "assigned to @glbot", "system": True, "author": {"id": 1, "username": "alice"}, "created_at": "t1"},
                    {"id": 2, "body": "inline diff note", "system": False, "type": "DiffNote", "author": {"id": 1, "username": "alice"}, "created_at": "t2"},
                    {"id": 3, "body": "top-level control note", "system": False, "type": None, "author": {"id": 1, "username": "alice"}, "created_at": "t3"},
                ],
            )
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    def test_github_provider_etag_pagination_and_issue_filtering(self) -> None:
        cfg = ProjectConfig(
            provider="github",
            path="parallelarc/demo",
            project_id=500,
            token="ghp_testToken12345678",
            bot_login="parallelarc",
            trusted_users=frozenset({"parallelarc"}),
            features=frozenset({"review", "issues"}),
            api_base_url="http://api.test/gh",
        )
        gh = GitHubProvider(cfg)
        with patch("urllib.request.urlopen", side_effect=self._fake_urlopen):
            meta = gh.verify_project()
            self.assertEqual(meta["default_branch"], "main")

            issues1 = gh.assigned_issues()
            issues2 = gh.assigned_issues()
            self.assertEqual([i.iid for i in issues1], [1])
            self.assertEqual([i.iid for i in issues2], [1])
            self.assertEqual(self.gh_etag_hits, 1)

            prs = gh.assigned_requests()
            self.assertEqual(len(prs), 1)
            self.assertEqual(prs[0].number, 2)
            self.assertTrue(prs[0].same_repo)

            comments = gh.list_issue_comments(1)
            self.assertEqual([c.id for c in comments], [11, 12])

    def test_gitlab_provider_filters_confidential_system_notes_and_discovers_members(self) -> None:
        cfg = ProjectConfig(
            provider="gitlab",
            path="group/app",
            project_id=700,
            token="glpat-testToken123456",
            bot_login="glbot",
            trusted_users=frozenset(),
            trusted_users_explicit=False,
            features=frozenset({"review", "issues"}),
            gitlab_service_account_id=88,
            api_base_url="http://api.test/gl/api/v4",
        )
        gl = GitLabProvider(cfg)
        with patch("urllib.request.urlopen", side_effect=self._fake_urlopen):
            meta = gl.verify_project()
            self.assertEqual(meta["default_branch"], "trunk")
            self.assertEqual(gl.trusted_logins(), ["alice"])

            issues = gl.assigned_issues()
            self.assertEqual([i.iid for i in issues], [5])

            notes = gl.list_request_comments(9)
            self.assertEqual([n.id for n in notes], [3])
            self.assertEqual(notes[0].body, "top-level control note")

    def test_signed_github_webhook_sets_wake_event(self) -> None:
        secret = "webhook_secret_0123456789abcdef"
        cfg = ProjectConfig(
            provider="github",
            path="parallelarc/demo",
            project_id=500,
            token="ghp_testToken12345678",
            bot_login="parallelarc",
            trusted_users=frozenset({"parallelarc"}),
            features=frozenset({"issues"}),
            webhook_secret=secret,
        )
        wake = threading.Event()
        routes = {500: (cfg, secret.encode("utf-8"), wake)}
        payload = json.dumps({"repository": {"id": 500, "full_name": "parallelarc/demo"}}).encode("utf-8")

        self.assertFalse(verify_github_webhook(routes, "/github", "sha256=deadbeef", payload))
        self.assertFalse(wake.is_set())

        sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        self.assertTrue(verify_github_webhook(routes, "/github", sig, payload))
        self.assertTrue(wake.is_set())

    def test_gitlab_and_github_find_or_create_skips_colliding_fork_requests(self) -> None:
        calls: list[tuple[str, str, object]] = []

        def fake_fork_urlopen(req: urllib.request.Request, timeout: float = 20.0) -> _FakeHttpResponse:
            parsed = urllib.parse.urlsplit(req.full_url)
            path_q = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((req.get_method(), path_q, body))

            if path_q == "/gl/api/v4/user":
                return _FakeHttpResponse(200, {"id": 88, "username": "glbot"})
            if req.get_method() == "GET" and path_q.startswith("/gl/api/v4/projects/700/merge_requests?"):
                # Return a colliding fork MR with source_project_id=9999 != 700!
                return _FakeHttpResponse(
                    200,
                    [
                        {
                            "iid": 404,
                            "title": "External fork MR with colliding branch",
                            "state": "opened",
                            "source_branch": "menderbug/issue-5",
                            "target_branch": "trunk",
                            "source_project_id": 9999,
                            "target_project_id": 700,
                            "sha": "1" * 40,
                            "author": {"id": 500, "username": "outsider"},
                            "assignees": [],
                        }
                    ],
                )
            if req.get_method() == "POST" and path_q == "/gl/api/v4/projects/700/merge_requests":
                return _FakeHttpResponse(
                    201,
                    {
                        "iid": 405,
                        "title": body["title"],
                        "description": body["description"],
                        "state": "opened",
                        "source_branch": body["source_branch"],
                        "target_branch": body["target_branch"],
                        "source_project_id": 700,
                        "target_project_id": 700,
                        "sha": "2" * 40,
                        "author": {"id": 88, "username": "glbot"},
                        "assignees": [{"id": 88, "username": "glbot"}],
                    },
                )
            if path_q == "/gh/user":
                return _FakeHttpResponse(200, {"id": 10, "login": "parallelarc"})
            if req.get_method() == "GET" and path_q.startswith("/gh/repos/parallelarc/demo/pulls?"):
                return _FakeHttpResponse(
                    200,
                    [
                        {
                            "number": 801,
                            "title": "Fork PR",
                            "state": "open",
                            "draft": False,
                            "merged": False,
                            "user": {"id": 99, "login": "forker"},
                            "assignees": [],
                            "head": {"sha": "3" * 40, "ref": "menderbug/issue-1", "repo": {"id": 9999}},
                            "base": {"ref": "main"},
                        }
                    ],
                )
            if req.get_method() == "POST" and path_q == "/gh/repos/parallelarc/demo/pulls":
                return _FakeHttpResponse(
                    201,
                    {
                        "number": 802,
                        "title": body["title"],
                        "body": body["body"],
                        "state": "open",
                        "draft": False,
                        "merged": False,
                        "user": {"id": 10, "login": "parallelarc"},
                        "assignees": [{"id": 10, "login": "parallelarc"}],
                        "head": {"sha": "4" * 40, "ref": body["head"], "repo": {"id": 500}},
                        "base": {"ref": body["base"]},
                    },
                )
            raise AssertionError(f"Unexpected call: {req.get_method()} {path_q}")

        gl_cfg = ProjectConfig(
            provider="gitlab",
            path="group/app",
            project_id=700,
            token="glpat-testToken123456",
            bot_login="glbot",
            trusted_users=frozenset({"alice"}),
            features=frozenset({"issues", "review"}),
            gitlab_service_account_id=88,
            api_base_url="http://api.test/gl/api/v4",
        )
        gh_cfg = ProjectConfig(
            provider="github",
            path="parallelarc/demo",
            project_id=500,
            token="ghp_testToken12345678",
            bot_login="parallelarc",
            trusted_users=frozenset({"parallelarc"}),
            features=frozenset({"issues", "review"}),
            api_base_url="http://api.test/gh",
        )
        with patch("urllib.request.urlopen", side_effect=fake_fork_urlopen):
            mr = GitLabProvider(gl_cfg).find_or_create_request("menderbug/issue-5", "trunk", "fix: #5", "Closes #5")
            self.assertEqual(mr.number, 405)
            self.assertTrue(mr.same_repo)
            self.assertIs(calls[-1][2]["remove_source_branch"], True)
            # Must NEVER PUT assignee changes onto fork MR !404!
            self.assertFalse(any(m == "PUT" for m, _, _ in calls))

            pr = GitHubProvider(gh_cfg).find_or_create_request("menderbug/issue-1", "main", "fix: #1", "Closes #1")
            self.assertEqual(pr.number, 802)
            self.assertTrue(pr.same_repo)


if __name__ == "__main__":
    unittest.main()
