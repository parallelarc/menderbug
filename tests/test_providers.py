"""Offline HTTP tests for GitHub and GitLab provider adapters and webhook verification."""

from __future__ import annotations

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest
import urllib.request

from menderbug.config import ProjectConfig
from menderbug.providers import GitHubProvider, GitLabProvider, start_github_webhook_server


class _FakeApiServer:
    def __init__(self) -> None:
        self.gh_etag_hits = 0
        self.gh_prs: list[dict] = []
        self.gl_mrs: list[dict] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def _send(self, code: int, body: object, headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(body).encode("utf-8") if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                if headers:
                    for k, v in headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self) -> None:
                # GitHub endpoints
                if self.path == "/gh/user":
                    self._send(200, {"id": 10, "login": "parallelarc"})
                elif self.path == "/gh/repos/parallelarc/demo":
                    self._send(200, {"id": 500, "full_name": "parallelarc/demo", "default_branch": "main"})
                elif self.path.startswith("/gh/repos/parallelarc/demo/issues?"):
                    if self.headers.get("If-None-Match") == '"v1"':
                        outer.gh_etag_hits += 1
                        self._send(304, None)
                        return
                    self._send(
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
                elif self.path == "/gh/repos/parallelarc/demo/pulls/2":
                    self._send(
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
                elif self.path == "/gh/repos/parallelarc/demo/issues/1/comments?per_page=100":
                    next_url = f"http://127.0.0.1:{outer.port}/gh/repos/parallelarc/demo/issues/1/comments?page=2"
                    self._send(
                        200,
                        [{"id": 11, "body": "first", "created_at": "2026-01-01T00:00:00Z", "user": {"id": 10, "login": "parallelarc"}}],
                        headers={"Link": f'<{next_url}>; rel="next"'},
                    )
                elif self.path == "/gh/repos/parallelarc/demo/issues/1/comments?page=2":
                    self._send(
                        200,
                        [{"id": 12, "body": "second", "created_at": "2026-01-01T00:01:00Z", "user": {"id": 99, "login": "stranger"}}],
                    )
                # GitLab endpoints
                elif self.path == "/gl/api/v4/user":
                    self._send(200, {"id": 88, "username": "glbot"})
                elif self.path == "/gl/api/v4/projects/700":
                    self._send(200, {"id": 700, "path_with_namespace": "group/app", "default_branch": "trunk"})
                elif self.path.startswith("/gl/api/v4/projects/700/issues?"):
                    self._send(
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
                elif self.path.startswith("/gl/api/v4/projects/700/merge_requests/9/notes"):
                    self._send(
                        200,
                        [
                            {"id": 1, "body": "assigned to @glbot", "system": True, "author": {"id": 1, "username": "alice"}, "created_at": "t1"},
                            {"id": 2, "body": "inline diff note", "system": False, "type": "DiffNote", "author": {"id": 1, "username": "alice"}, "created_at": "t2"},
                            {"id": 3, "body": "top-level control note", "system": False, "type": None, "author": {"id": 1, "username": "alice"}, "created_at": "t3"},
                        ],
                    )
                else:
                    self._send(404, {"error": self.path})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = _FakeApiServer()

    def tearDown(self) -> None:
        self.api.close()

    def test_github_provider_etag_pagination_and_issue_filtering(self) -> None:
        cfg = ProjectConfig(
            provider="github",
            path="parallelarc/demo",
            project_id=500,
            token="ghp_testToken12345678",
            bot_login="parallelarc",
            trusted_users=frozenset({"parallelarc"}),
            features=frozenset({"review", "issues"}),
            api_base_url=f"http://127.0.0.1:{self.api.port}/gh",
        )
        gh = GitHubProvider(cfg)
        meta = gh.verify_project()
        self.assertEqual(meta["default_branch"], "main")

        issues1 = gh.assigned_issues()
        issues2 = gh.assigned_issues()
        self.assertEqual([i.iid for i in issues1], [1])
        self.assertEqual([i.iid for i in issues2], [1])
        self.assertEqual(self.api.gh_etag_hits, 1)

        prs = gh.assigned_requests()
        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0].number, 2)
        self.assertTrue(prs[0].same_repo)

        comments = gh.list_issue_comments(1)
        self.assertEqual([c.id for c in comments], [11, 12])

    def test_gitlab_provider_filters_confidential_system_and_diff_notes(self) -> None:
        cfg = ProjectConfig(
            provider="gitlab",
            path="group/app",
            project_id=700,
            token="glpat-testToken123456",
            bot_login="glbot",
            trusted_users=frozenset({"alice"}),
            features=frozenset({"review", "issues"}),
            gitlab_service_account_id=88,
            api_base_url=f"http://127.0.0.1:{self.api.port}/gl/api/v4",
        )
        gl = GitLabProvider(cfg)
        meta = gl.verify_project()
        self.assertEqual(meta["default_branch"], "trunk")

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
        srv = start_github_webhook_server([cfg], {cfg.key: wake}, host="127.0.0.1", port=0)
        assert srv is not None
        port = srv.server_address[1]
        try:
            payload = json.dumps({"repository": {"id": 500, "full_name": "parallelarc/demo"}}).encode("utf-8")
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/github",
                data=payload,
                headers={"X-Hub-Signature-256": "sha256=deadbeef", "X-GitHub-Event": "issue_comment"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            self.assertFalse(wake.is_set())

            sig = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
            good_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/github",
                data=payload,
                headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "issue_comment"},
                method="POST",
            )
            with urllib.request.urlopen(good_req, timeout=5) as resp:
                self.assertEqual(resp.status, 202)
            self.assertTrue(wake.is_set())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
