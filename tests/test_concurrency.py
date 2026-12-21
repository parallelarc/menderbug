"""Exercise independent worker limits and per-request serialization offline."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug import __main__ as cli, paths
from menderbug.issues import agent, worker as issues
from menderbug.issues.queue import IssueQueue
from menderbug.projects import Policy
from menderbug.review import checks, worker as reviews
from menderbug.review.admission import ReviewQueue


class Concurrency(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, "DATA", root))
        self.enterContext(patch.object(issues, "DATA", root))
        for module in (issues, reviews):
            self.enterContext(patch.object(module, "REPORTS", root / "reports"))
        self.queue = ReviewQueue()
        self.enterContext(patch.object(reviews, "jobs", self.queue))
        self.enterContext(patch.object(issues, "jobs", IssueQueue()))
        policy = Policy("team/repo", 7, features=("review", "issues"), review_mrs="all")
        self.project = Mock(id=policy.key, policy=policy)

    def submit(self, iid, sha, *, recovery=False):
        path = reviews.report_path(self.project, iid, sha)
        return self.queue.submit(self.project, iid, sha, path, recovery=recovery)

    def test_disk_scratch_cleanup_and_parallel_archives(self):
        self.enterContext(patch.object(paths, "SCRATCH", None))
        paths.prepare_scratch(paths.DATA)
        with tempfile.TemporaryDirectory(dir=paths.SCRATCH, prefix="issue-apply-") as folder:
            archives = [self.enterContext(tempfile.TemporaryFile(dir=paths.SCRATCH)) for _ in range(8)]
            for archive in archives:
                archive.truncate(400 * 1024 * 1024)
            self.assertEqual(Path(folder).parent, paths.DATA / "scratch")
        stale = paths.SCRATCH / "issue-apply-crashed"
        stale.mkdir()
        paths.prepare_scratch(paths.DATA)
        self.assertFalse(stale.exists())
        self.assertEqual(paths.SCRATCH.stat().st_mode & 0o777, 0o700)

    def test_latest_head_waits_for_same_pr_without_blocking_other_prs(self):
        q = self.queue
        a, b, c = ("a" * 40, "b" * 40, "c" * 40)
        self.submit("1", a)
        self.assertEqual(q.get()[1:3], ("1", a))
        self.assertFalse(self.submit("1", a))
        self.submit("1", b)
        self.submit("1", c)
        self.assertFalse(self.submit("1", b, recovery=True))
        self.submit("2", a)
        self.assertEqual(q.get()[1:3], ("2", a))
        self.assertEqual(len(q.running), 2)
        self.submit("2", b)
        q.task_done(self.project, "2")
        self.assertEqual(q.get()[1:3], ("2", b))
        q.task_done(self.project, "1")
        self.assertEqual(q.get()[1:3], ("1", c))
        q.task_done(self.project, "2")
        q.task_done(self.project, "1")
        self.assertFalse(q.waiting or q.running)

    def test_running_heads_rotate_behind_waiters_and_newer_work_can_be_canceled(self):
        q = self.queue
        self.project.policy = Policy("team/repo", 7, queue_limit=1)
        a, b = "a" * 40, "b" * 40
        for iid in ("1", "2"):
            self.submit(iid, a)
            q.get()
        self.submit("1", b)
        candidates = [[iid, a] for iid in ("1", "2", "3")]
        waiting, deferred = q.batch(self.project, candidates, {}, [])
        self.assertEqual(waiting, [["3", a]])
        self.assertEqual(deferred, {"1": a, "2": a})
        self.assertFalse(q.waiting)
        self.submit("2", b)
        q.discard(self.project, "2")
        q.task_done(self.project, "2")
        q.task_done(self.project, "1")
        self.assertFalse(q.waiting)
        # Recreating the queue reads the same persisted rotation.
        waiting, _ = ReviewQueue().batch(self.project, candidates, {}, [])
        self.assertEqual(waiting, [["3", a]])

    def test_channel_capacity_includes_review_only_and_static_checks(self):
        for profiles, dev, review, count in (
            ({}, {7}, set(), 4), ({}, set(), {7}, 4),
            ({7: {}}, set(), set(), 4), ({7: {}}, {7}, set(), 8),
        ):
            pairs = cli.broker_channels(profiles, dev, review)
            for pair in pairs:
                for sock in pair:
                    sock.close()
            self.assertEqual(len(pairs), count)

    def test_four_reviews_and_four_issues_use_eight_channels_at_once(self):
        pairs = cli.broker_channels({7: {}}, {7}, {7})
        self.assertEqual(len(pairs), 8)
        pool = checks.BrokerPool(client for client, _ in pairs)
        broker = threading.Thread(
            target=cli.serve_channels, args=([server for _, server in pairs], {7: {}}),
            daemon=True,
        )
        broker.start()
        reached = threading.Barrier(9, timeout=8)
        release = threading.Event()
        results = {}

        def check_image(pid, digest):
            # Hold every broker channel until both worker pools are saturated.
            reached.wait()
            release.wait(8)
            return {"ready": True, "tag": digest}

        def run(kind, iid):
            digest = f"{kind}{iid}".zfill(64)
            results[digest] = agent.has_test_image(7, digest)

        def one_per_thread(get):
            local = threading.local()

            def once():
                if getattr(local, "done", False):
                    raise SystemExit
                local.done = True
                return get()

            return once

        for iid in ("1", "2", "3", "4", "5"):
            self.submit(iid, "a" * 40)
            issues.jobs.submit(self.project, iid, "new")
        with (
            patch.object(checks, "BROKER", pool),
            patch.object(agent, "check_test_image", side_effect=check_image),
            patch.object(reviews.jobs, "get", one_per_thread(reviews.jobs.get)),
            patch.object(issues.jobs, "get", one_per_thread(issues.jobs.get)),
            patch.object(reviews, "review", lambda p, i, *args: run("a", i)),
            patch.object(issues, "process", lambda p, i, **kw: run("b", i)),
        ):
            threads = reviews.start() + issues.start()
            try:
                reached.wait()
                self.assertEqual(len(reviews.jobs.running), 4)
                self.assertEqual(len(issues.jobs.active), 4)
                self.assertEqual(list(reviews.jobs.waiting), [(7, "5")])
                self.assertEqual(list(issues.jobs.waiting), [(7, "5")])
            finally:
                release.set()
                for thread in threads:
                    thread.join(timeout=5)
                pool.close()
                broker.join(timeout=5)
        self.assertFalse(any(t.is_alive() for t in threads + [broker]))
        self.assertFalse(reviews.jobs.running or issues.jobs.active)
        self.assertEqual(len(results), 8)
        for digest, response in results.items():
            self.assertEqual(response, (True, digest))
