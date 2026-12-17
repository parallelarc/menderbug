"""Replay platform snapshots against the real scanners and their on-disk queues."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from review_bot import paths
from review_bot.github import client as github
from review_bot.gitlab import client as gitlab
from review_bot.gitlab import listener
from review_bot.projects import Failure, Policy
from review_bot.review import worker
from review_bot.review.admission import ReviewQueue

A, B, C = ("a" * 40, "b" * 40, "c" * 40)
PROVIDERS = ("github", "gitlab")


def request(provider, sha, *, number=1, draft=False, source=7):
    if provider == "github":
        return {
            "number": number,
            "draft": draft,
            "updated_at": "2026-01-01T00:00:00Z",
            "head": {"sha": sha, "repo": {"id": source}},
            "base": {"repo": {"id": 7}},
        }
    return {
        "id": 100 + number,
        "iid": number,
        "state": "opened",
        "draft": draft,
        "sha": sha,
        "source_project_id": source,
        "target_project_id": 7,
    }


class Events(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module in (paths, gitlab, listener):
            self.enterContext(patch.object(module, "DATA", root))
        self.enterContext(patch.object(worker, "REPORTS", root / "reports"))
        self.enterContext(patch.object(worker, "jobs", ReviewQueue()))

    def scan(self, provider, rows, **options):
        policy = Policy(
            "team/demo",
            7,
            provider=provider,
            auto_review=True,
            review_mrs="all",
            **options,
        )
        if provider == "github":
            with patch.object(github, "secret", return_value=""):
                project = github.GitHubProject(policy)
            with patch.object(project, "pages", return_value=rows):
                project.scan(worker)
        else:
            project = gitlab.GitLabProject(policy, 7)
            with patch.object(gitlab.GitLabProject, "pages", return_value=rows):
                session = listener.Listener(Mock(), project)
                session.refresh("connect")
                session.reconcile()
        return [
            (iid, sha)
            for p, iid, sha, _ in worker.jobs.waiting.values()
            if p.id == project.id
        ]

    def test_existing_requests_are_baselined_and_new_heads_coalesce(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.assertEqual(self.scan(provider, [request(provider, A)]), [])
                for sha in (B, C, C):
                    self.assertEqual(
                        self.scan(provider, [request(provider, sha)]), [("1", sha)]
                    )

    def test_draft_cancels_queued_work_and_ready_needs_no_extra_commit(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.scan(provider, [])
                self.assertEqual(
                    self.scan(provider, [request(provider, A)]), [("1", A)]
                )
                for sha in (A, B):
                    self.assertEqual(
                        self.scan(provider, [request(provider, sha, draft=True)]), []
                    )
                self.assertEqual(
                    self.scan(provider, [request(provider, B)]), [("1", B)]
                )

    def test_fork_approval_only_applies_to_one_request_and_revision(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.scan(provider, [])
                rows = [request(provider, A, number=i, source=9) for i in (1, 2)]
                self.assertEqual(self.scan(provider, rows), [])
                approval = {"1": A}
                self.assertEqual(
                    self.scan(provider, rows, fork_approvals=approval), [("1", A)]
                )
                for sha, source in ((B, 9), (A, None)):
                    row = request(provider, sha, source=source)
                    self.assertEqual(
                        self.scan(provider, [row], fork_approvals=approval), []
                    )

    def test_missing_draft_status_stops_review(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                row = request(provider, A)
                del row["draft"]
                with self.assertRaisesRegex(Failure, "missing_draft_status"):
                    self.scan(provider, [row])
                self.assertFalse(worker.jobs.waiting)

    def test_restart_rotates_deferred_work_without_losing_an_unfinished_request(self):
        self.scan("github", [])
        rows = [request("github", A, number=i) for i in (1, 2)]
        self.assertEqual(self.scan("github", rows, queue_limit=1), [("1", A)])
        worker.jobs.get()
        worker.jobs = ReviewQueue()
        self.assertEqual(self.scan("github", rows, queue_limit=1), [("2", A)])
        _, _, _, path = worker.jobs.get()
        worker.jobs.task_done()
        path.parent.mkdir(parents=True)
        path.write_text("completed")
        self.assertEqual(self.scan("github", rows, queue_limit=1), [("1", A)])

    def test_queue_limit_is_per_project_and_stale_recovery_cannot_displace_a_push(self):
        for provider in PROVIDERS:
            self.scan(provider, [])
            self.scan(provider, [request(provider, B)], queue_limit=1)
        self.assertEqual(len(worker.jobs.waiting), 2)
        project, iid, _, _ = worker.jobs.get()
        worker.enqueue(project, iid, C)
        worker.enqueue(project, "2", A)
        self.assertNotIn((project.id, "2"), worker.jobs.waiting)
        worker.jobs.submit(
            project, iid, A, worker.report_path(project, iid, A), recovery=True
        )
        self.assertEqual(worker.jobs.waiting[(project.id, iid)][2], C)
