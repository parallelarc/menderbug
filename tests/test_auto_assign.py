"""Replay creation, polling, unassignment and recovery with no platform writes."""

import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug import paths, projects
from menderbug.github import client as github
from menderbug.github.assignment import assign_new
from menderbug.gitlab import client as gitlab
from menderbug.projects import Policy
from menderbug.review import worker
from menderbug.review.admission import ReviewQueue

SHA = "a" * 40
ACCOUNT = {"id": 42, "login": "owner"}
OTHER = {"id": 43, "login": "other"}


def pull(number=1, *, head=SHA, source=7, **kwargs):
    return {
        "number": number, "state": "open", "draft": False, "user": ACCOUNT,
        "head": {"sha": head, "ref": "fix", "repo": {"id": source}},
        "base": {"ref": "main", "repo": {"id": 7}},
        "assignees": [OTHER], "created_at": "2030-01-01T00:00:00Z",
        "updated_at": "2030-01-01T00:00:01Z",
        "html_url": f"https://github.com/owner/repo/pull/{number}",
        **kwargs,
    }


class AutoAssign(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "DATA", self.root))
        self.enterContext(patch.object(worker, "REPORTS", self.root / "reports"))
        self.enterContext(patch.object(worker, "jobs", ReviewQueue()))
        self.enterContext(patch.object(github, "secret", return_value="stub"))
        self.enterContext(patch.object(github.time, "time", return_value=1700000000))
        self.rows = []
        self.events = []
        self.project = self.github()
        self.project.scan(worker)

    def github(self, enabled=True, features=("review",)):
        policy = Policy("owner/repo", 7, provider="github", github_bot_login="owner",
                        features=features, review_mrs="all", auto_assign=enabled,
                        fork_approvals={"4": SHA})
        project = github.GitHubProject(policy)
        project.bot_account = Mock(return_value=ACCOUNT)
        project.verify = Mock()
        project.react_request = Mock(return_value=True)
        project.identity = Mock(return_value=ACCOUNT)
        project.api = Mock(return_value={"number": 1, "user": ACCOUNT})
        project.pages = lambda path, *args: self.events if path.endswith("/events") else self.rows
        project.pull = Mock(side_effect=[pull(), pull(assignees=[OTHER, ACCOUNT])])
        return project

    def test_additive_assignment_queues_verified_head_once_and_respects_removal(self):
        p = self.project
        self.rows = [pull()]
        p.scan(worker)
        p.verify.assert_called_once_with(bot_id=42)
        p.api.assert_called_once_with("/issues/1/assignees", {"assignees": ["owner"]}, "POST")
        self.assertIn((p.id, "1"), worker.jobs.waiting)
        p.react_request.assert_called_once_with("1", "eyes", expected_sha=SHA)
        # A restart, manual removal, closing and reopening with a new head cannot reassign.
        p = self.github()
        p.scan(worker)
        self.assertNotIn((p.id, "1"), worker.jobs.waiting)
        self.rows = []
        p.scan(worker)
        self.rows = [pull(head="b" * 40)]
        p.scan(worker)
        p.api.assert_not_called()

    def test_old_foreign_draft_fork_and_disabled_requests_are_skipped(self):
        self.rows = [
            pull(2, user=OTHER),
            pull(3, draft=True), pull(4, source=8), pull(5, state="closed"),
            pull(6, user={"login": "owner"}), pull(7, assignees=[ACCOUNT]),
        ]
        self.project.scan(worker)
        self.project.api.assert_not_called()
        self.rows = [pull(7)]
        self.project.scan(worker)
        self.project.api.assert_not_called()
        self.rows = [pull()]
        disabled = self.github(False)
        disabled.scan(worker)
        disabled.api.assert_not_called()

    def test_baseline_uses_numbers_and_resets_in_issue_only_mode(self):
        self.rows = [pull()]
        with patch("menderbug.issues.worker.scan") as scan:
            disabled = self.github(False, ("issues",))
            disabled.scan(worker)
            scan.assert_called_once_with(disabled)
        p = self.github()
        p.scan(worker)
        p.scan(worker)
        p.api.assert_not_called()
        self.rows.append(pull(2))
        p.pull.side_effect = [pull(2), pull(2, assignees=[ACCOUNT])]
        p.scan(worker)
        p.api.assert_called_once_with("/issues/2/assignees", {"assignees": ["owner"]}, "POST")

    def test_first_scan_race_and_legacy_cutoff(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                worker.jobs = ReviewQueue()
                p = self.github()
                if legacy:
                    p.state_file.write_text('{"open": {}, "auto_assign_since": 1700000000}')
                else:
                    p.state_file.unlink()
                self.rows = [pull(1 + int(legacy))]
                p.pages = lambda path, *args: self.rows if legacy or "state=open" in path else []
                row = self.rows[0]
                p.pull.side_effect = [row, dict(row, assignees=[ACCOUNT])]
                p.scan(worker)
                self.assertIn((p.id, str(row["number"])), worker.jobs.waiting)

    def test_legacy_migrates_once_and_rejects_invalid_cutoffs(self):
        import json
        for legacy in (False, "123", -1, 10**20, float("nan"), 2000000000):
            p = self.github()
            p.state_file.write_text(json.dumps({"open": {}, "auto_assign_since": legacy}))
            self.rows = [pull(1, created_at="2025-01-01T00:00:00Z")]
            p.scan(worker)
            p.api.assert_not_called()
            snapshot = json.loads(p.state_file.read_text())
            self.assertEqual(snapshot["auto_assign_through"], 1)
            self.assertNotIn("auto_assign_since", snapshot)
        self.rows = [pull(2, created_at="2025-01-01T00:00:00Z", draft=True)]
        p.scan(worker)
        self.rows[0]["draft"] = False
        p.pull.side_effect = [pull(2), pull(2, assignees=[ACCOUNT])]
        p.scan(worker)
        p.api.assert_called_once()

    def test_baseline_includes_same_second_across_pages(self):
        p = self.project
        p.state_file.write_text('{"open": {}, "auto_assign_since": 2000000000}')
        same_second = [pull(i, created_at="2025-01-01T00:00:00Z") for i in range(1, 102)]
        def pages(path, *args):
            if "state=open" in path:
                yield same_second[-1]
                return
            yield from same_second[:100]
            yield from same_second[100:]
            yield pull(1, created_at="2023-01-01T00:00:00Z")
            self.fail("must stop after the newest creation group")
        p.pages = pages
        p.scan(worker)
        p.api.assert_not_called()
        self.assertFalse(worker.jobs.waiting)

    def test_retry_only_when_known_not_sent(self):
        p = self.project
        self.rows = [pull()]
        p.pull.side_effect = [pull(), pull(), pull(assignees=[ACCOUNT])]
        def refused(*args):
            with patch.object(github.http.client.HTTPSConnection, "connect", side_effect=ConnectionRefusedError):
                github.request("stub", *args)
        p.api.side_effect = refused
        with self.assertLogs("menderbug.github", "WARNING"):
            p.scan(worker)
        p.api.side_effect = None
        p.scan(worker)
        self.assertEqual(p.api.call_count, 2)

    def test_manual_removal_before_first_poll_is_respected(self):
        self.events = [{"event": "unassigned", "assignee": ACCOUNT}]
        self.rows = [pull()]
        self.project.scan(worker)
        self.project.api.assert_not_called()

    def test_draft_becoming_ready_requires_same_live_head(self):
        p = self.project
        self.rows = [pull(draft=True)]
        p.scan(worker)
        self.rows = [pull()]
        p.pull.side_effect = [pull(head="b" * 40), pull(), pull(assignees=[ACCOUNT])]
        p.scan(worker)
        p.api.assert_not_called()
        p.scan(worker)
        self.assertEqual(p.api.call_count, 1)
        self.assertIn((p.id, "1"), worker.jobs.waiting)

    def test_no_optimistic_review_or_duplicate_write_after_ambiguous_response(self):
        p = self.project
        self.rows = [pull()]
        p.api.side_effect = TimeoutError()
        with self.assertLogs("menderbug.github", "WARNING"):
            p.scan(worker)
        p.scan(worker)
        p.api.assert_called_once()
        p.react_request.assert_not_called()
        self.assertFalse(worker.jobs.waiting)
        self.rows = [pull(assignees=[ACCOUNT])]
        p.scan(worker)
        self.assertIn((p.id, "1"), worker.jobs.waiting)

    def test_issue_delivery_assigns_immediately_and_scanner_does_not_repeat(self):
        p = self.project
        p.pull.side_effect = [pull(), pull(), pull(assignees=[ACCOUNT])]
        result = p.create_pull_request("Fix", "fix", "main", "body", expected_sha=SHA)
        self.assertEqual(result, ("1", pull()["html_url"]))
        self.assertEqual(p.api.call_args_list[-1].args[0], "/issues/1/assignees")
        self.rows = [pull()]
        p.scan(worker)
        self.assertEqual(p.api.call_count, 2)

    def test_delivery_and_polling_can_race_without_duplicate_assignment(self):
        project = self.project
        both_ready = threading.Barrier(2, timeout=3)
        written = threading.Event()

        def live(iid):
            if written.is_set():
                return pull(assignees=[ACCOUNT])
            both_ready.wait()
            return pull()

        project.pull.side_effect = live
        project.api.side_effect = lambda *args: written.set()
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(assign_new, project, pull(), ACCOUNT) for _ in range(2)]
            results = [task.result() for task in tasks]
        project.api.assert_called_once()
        self.assertEqual(sum(project.is_assigned(r, bot=ACCOUNT) for r in results), 1)

    def test_identity_failure_does_not_claim_or_enqueue_the_pr(self):
        p = self.project
        p.verify.side_effect = projects.Failure("bot_identity_changed")
        self.rows = [pull()]
        with self.assertLogs("menderbug.github", "WARNING"):
            p.scan(worker)
        p.api.assert_not_called()
        self.assertFalse(worker.jobs.waiting)
        p.verify.side_effect = None
        p.scan(worker)
        p.api.assert_called_once()

    def test_missing_readback_never_triggers_review(self):
        self.rows = [pull()]
        self.project.pull.side_effect = [pull(), pull()]
        with self.assertLogs("menderbug.github", "WARNING") as logs:
            self.project.scan(worker)
        self.assertIn("assignment_not_verified", logs.output[0])
        self.assertFalse(worker.jobs.waiting)

    def test_gitlab_assigns_only_at_creation_using_verified_identity(self):
        for enabled, managed in ((True, True), (False, True), (True, False), (False, False)):
            policy = Policy("team/repo", 7, features=("review", "issues"),
                            review_mrs="all", auto_assign=enabled)
            project = gitlab.GitLabProject(policy, 7)
            bot = {"id": 99, "username": "project_7_bot_example", "bot": True}
            mr = dict(iid=3, state="opened", draft=False, source_project_id=7,
                      target_project_id=7, source_branch="fix", target_branch="main",
                      sha=SHA, web_url=policy.request_url(3), assignees=[bot])
            if not enabled and not managed:
                mr["assignees"] = []
            with (
                patch.object(gitlab.GitLabProject, "verify"),
                patch.object(gitlab, "identity", return_value=(bot, "stub")),
                patch.object(gitlab, "gitlab", return_value={"iid": 3, "author": bot}) as post,
                patch.object(gitlab.GitLabProject, "get", return_value=mr) as get,
            ):
                project.create_pull_request("Fix", "fix", "main", "body", expected_sha=SHA,
                                            managed=managed)
                if enabled or managed:
                    self.assertEqual(post.call_args.args[2]["assignee_ids"], [99])
                else:
                    self.assertNotIn("assignee_ids", post.call_args.args[2])
                get.assert_called_once_with("/3")
                mr["assignees"] = []
                project.verify_pull_request("3", "fix", SHA, "main")
                post.assert_called_once()

    def test_config_defaults_and_invalid_modes(self):
        path = self.root / "config.toml"
        base = '[[projects]]\npath="owner/repo"\nproject_id=7\nprovider="github"\ngithub_bot_login="owner"\n'
        path.write_text(base + 'features=["review"]\n')
        self.assertFalse(projects.load(path)[0].auto_assign)
        for options in ('auto_assign=true', 'features=["review"]\nauto_assign="false"'):
            path.write_text(base + options)
            with self.assertRaisesRegex(ValueError, "auto_assign"):
                projects.load(path)
