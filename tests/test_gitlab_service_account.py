"""Shared GitLab accounts use one credential and independent project policies."""

import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from menderbug import projects, secrets
from menderbug.gitlab import client, listener
from menderbug.projects import Failure, Policy
from menderbug.review.context import git_auth_env

TOKEN = "synthetic-service-token"
USER = {
    "id": "gid://gitlab/User/51",
    "username": "svc-menderbug",
    "name": "Menderbug",
    "type": "SERVICE_ACCOUNT",
    "state": "active",
}


def response(**changes):
    return {"data": {"currentUser": {**USER, **changes}}}


def project(number=7, service_id=51, features=("review",)):
    policy = Policy(
        f"group/repo-{number}", number, features=features, review_mrs="all",
        gitlab_service_account_id=service_id,
    )
    return client.GitLabProject(policy, number)


def metadata(number=7, level=20):
    return {
        "id": number,
        "path_with_namespace": f"group/repo-{number}",
        "permissions": {"project_access": {"access_level": level}, "group_access": None},
    }


class ServiceAccount(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(projects, "ENV_FILE", self.root / ".env"))
        self.enterContext(patch.object(projects, "HOST", "gitlab.example.org"))
        self.enterContext(patch.object(client, "_BOT_CACHE", {}))
        secrets.run_cli(["init"], root=self.root)
        self.store("gitlab-service", 51, TOKEN)
        self.request = self.enterContext(patch.object(client, "_request", return_value=response()))

    def store(self, provider, number, value, *, replace=False):
        argv = ["token", *(["--replace"] if replace else []), provider, str(number)]
        result = secrets.run_cli(argv, root=self.root, stdin_bytes=value.encode())
        self.assertNotIn(value, result)

    def test_config_accepts_same_account_on_separate_projects_only(self):
        file = self.root / "projects.toml"
        row = '[[projects]]\npath="group/repo-{0}"\nproject_id={0}\ngitlab_service_account_id={1}\n'
        file.write_text(row.format(7, 51) + row.format(8, 51))
        policies = projects.load(file)
        self.assertEqual([(p.key, p.gitlab_service_account_id) for p in policies], [(7, 51), (8, 51)])
        for value in ("true", "0", "-1", '"51"', '51\nprovider="github"'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "gitlab_service_account_id"):
                file.write_text(row.format(7, value))
                projects.load(file)

    def test_one_import_rotation_and_no_fallback_to_project_token(self):
        self.store("gitlab", 7, "legacy-project-token")
        self.assertEqual(project(7, None).token, "legacy-project-token")
        with self.assertRaises(Failure):
            project(7, 52).identity()
        for number in (7, 8):
            self.assertEqual(project(number).bot_account()["id"], 51)
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.request.call_args.args[:2], ("/api/graphql", TOKEN))
        self.store("gitlab-service", 51, "replacement-service-token", replace=True)
        self.request.return_value = response(id="gid://gitlab/User/999")
        for number in (7, 8):
            with self.assertRaisesRegex(Failure, "service_account_mismatch"):
                project(number).bot_account()
        self.assertEqual(self.request.call_args.args[1], "replacement-service-token")
        self.assertEqual(project(7, None).token, "legacy-project-token")

    def test_id_type_and_active_state_are_required(self):
        for invalid in (
            response(type="HUMAN"), response(type="PROJECT_BOT"),
            response(id="gid://gitlab/User/52"), response(state="blocked"),
            response(username=""), {"data": None}, None,
            {**response(), "errors": [{"message": TOKEN}]},
        ):
            self.request.return_value = invalid
            with self.subTest(result=invalid), self.assertRaisesRegex(
                Failure, "^gitlab_service_account_mismatch$"
            ):
                project().identity()

    def test_legacy_mode_still_requires_a_project_specific_bot(self):
        self.store("gitlab", 7, TOKEN)
        project().bot_account()
        self.request.return_value = {"bot": True, "username": "project_8_bot_x", "id": 51}
        with self.assertRaisesRegex(Failure, "bot_identity_required"):
            project(7, None).bot_account()
        self.request.return_value = {"bot": True, "username": "project_7_bot_x", "id": 52}
        self.assertEqual(project(7, None).bot_account()["id"], 52)

    def test_verify_project_and_roles_independently(self):
        with patch.object(client, "gitlab", return_value=metadata()) as api:
            project().verify()
            api.assert_called_once_with("projects/group%2Frepo-7", TOKEN)
            with self.assertRaises(Failure):
                project(8).verify()
            issues = project(features=("issues",))
            with self.assertRaisesRegex(Failure, "service_account_access"):
                issues.verify()
            api.return_value = metadata(level=30)
            issues.verify()
            api.return_value = metadata(level=10)
            with self.assertRaisesRegex(Failure, "service_account_access"):
                project().verify()
            api.return_value["permissions"] = {"group_access": {"access_level": 20}}
            project().verify()

    def test_only_pinned_id_can_trigger_review_or_issue(self):
        p = project(features=("review", "issues"))
        bot = p.identity()
        self.assertTrue(p.is_assigned({"assignees": [{"id": 51}]}))
        for other in ({"id": 99, "name": "Menderbug"}, {"username": USER["username"]}):
            self.assertFalse(p.is_assigned({"assignees": [other]}))
            self.assertFalse(p.is_assigned({"assignees": [other]}, bot=other))
        rows = [{"iid": 1, "assignees": [{"id": 51}]}, {"iid": 2, "assignees": [{"id": 99}]}]
        with patch.object(client, "gitlab", return_value=rows) as api:
            self.assertEqual(p.assigned_issues(bot), rows[:1])
            self.assertIn("projects/7/issues?state=opened&assignee_id=51", api.call_args.args[0])
            self.assertEqual(api.call_args.args[1], TOKEN)

    def test_write_rechecks_identity_even_with_cached_account(self):
        p = project()
        p.bot_account()
        self.request.return_value = response(type="HUMAN")
        with patch.object(client, "gitlab", return_value=metadata()) as api:
            with self.assertRaisesRegex(Failure, "service_account_mismatch"):
                p.react_request(23, expected_sha="a" * 40)
            api.assert_called_once_with("projects/group%2Frepo-7", TOKEN)

    def test_mr_and_issue_writes_use_the_verified_service_account(self):
        p = project(features=("review", "issues"))
        mr = {
            "iid": 23, "state": "opened", "sha": "a" * 40, "draft": False,
            "source_project_id": 7, "target_project_id": 7, "assignees": [{"id": 51}],
        }
        with patch.object(client, "gitlab") as api:
            api.side_effect = [metadata(level=30), mr, {"id": 3, "user": {"id": 51}}]
            self.assertTrue(p.react_request(23, expected_sha=mr["sha"]))
            api.assert_called_with(
                "projects/7/merge_requests/23/award_emoji", TOKEN, {"name": "eyes"}, "POST"
            )
            api.side_effect = [metadata(level=30), {**mr, "assignees": [{"id": 52}]}]
            with self.assertRaisesRegex(Failure, "unassigned_mr"):
                p.react_request(23, expected_sha=mr["sha"])
            api.side_effect = [
                metadata(level=30), {"id": 1}, {"body": "done", "author": {"id": 51}}
            ]
            self.assertEqual(p.post_issue_comment(23, "done", bot_id=51), ("1", ""))
            api.assert_called_with("projects/7/issues/23/notes/1", TOKEN)

    def test_git_and_websocket_use_shared_credential(self):
        p = project()
        header = git_auth_env(p)["GIT_CONFIG_VALUE_1"]
        self.assertEqual(base64.b64decode(header.split()[-1]), b"oauth2:" + TOKEN.encode())
        with patch.object(listener, "connect") as connect, patch.object(listener, "Listener"):
            listener.listen(p, {})
            self.assertEqual(connect.call_args.kwargs["additional_headers"]["Authorization"], "Bearer " + TOKEN)
