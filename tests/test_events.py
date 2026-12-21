"""Replay platform snapshots against the real scanners and their on-disk queues."""

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug import paths
from menderbug.github import client as github
from menderbug.gitlab import client as gitlab
from menderbug.gitlab import listener
from menderbug.issues import worker as issues
from menderbug.projects import Failure, Policy
from menderbug.review import worker
from menderbug.review.admission import ReviewQueue

A, B, C = ("a" * 40, "b" * 40, "c" * 40)
PROVIDERS = ("github", "gitlab")
GH_BOT = {"id": 42, "login": "reviewer"}
GL_BOT = {"id": 42, "username": "project_7_bot_test", "bot": True}
OTHER_USER = {"id": 999, "login": "someone-else", "username": "someone-else"}


def request(provider, sha, *, number=1, draft=False, source=7, assigned=True):
    if provider == "github":
        assignees = [GH_BOT] if assigned is True else ([OTHER_USER] if assigned == "other" else [])
        return {
            "number": number,
            "draft": draft,
            "assignees": assignees,
            "updated_at": "2026-01-01T00:00:00Z",
            "head": {"sha": sha, "repo": {"id": source}},
            "base": {"repo": {"id": 7}},
        }
    assignees = [GL_BOT] if assigned is True else ([OTHER_USER] if assigned == "other" else [])
    return {
        "id": 100 + number,
        "iid": number,
        "state": "opened",
        "draft": draft,
        "assignees": assignees,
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
        gitlab._BOT_CACHE.clear()
        self.enterContext(
            patch.object(gitlab, "identity", return_value=(GL_BOT, "stub-token"))
        )
        self.enterContext(
            patch.object(gitlab, "bot_token", return_value="stub-token")
        )
        self.gh_react = self.enterContext(
            patch.object(github.GitHubProject, "react_request", return_value=True)
        )
        self.gl_react = self.enterContext(
            patch.object(gitlab.GitLabProject, "react_request", return_value=True)
        )

    def scan(self, provider, rows, **options):
        if provider == "github":
            options.setdefault("github_bot_login", GH_BOT["login"])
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

    def test_broken_version_data_does_not_block_other_requests(self):
        for provider, client in (("github", github.GitHubProject), ("gitlab", gitlab.GitLabProject)):
            with self.subTest(provider=provider), patch.object(worker, "jobs", ReviewQueue()):
                self.scan(provider, [])
                rows = [request(provider, B)]
                self.assertEqual(self.scan(provider, rows), [("1", B)])
                project, iid, sha, path = worker.jobs.get()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.with_suffix(".oversize").write_text(f"{A} {A} 8388608")
                worker.jobs.task_done(project, iid)
                rows.append(request(provider, C, number=2))
                with patch.object(client, "versions") as versions:
                    for invalid in ([{}], [None], ValueError("invalid JSON")):
                        if isinstance(invalid, Exception):
                            versions.side_effect = invalid
                        else:
                            versions.return_value = invalid
                        self.assertEqual(self.scan(provider, rows), [("2", C)])
                    versions.side_effect = None
                    versions.return_value = [{"id": 1, "head_commit_sha": B, "base_commit_sha": C}]
                    self.assertCountEqual(self.scan(provider, rows), [("1", B), ("2", C)])

    def test_closed_oversize_requests_are_retired_before_mode_switch(self):
        for provider, cls in (("github", github.GitHubProject), ("gitlab", gitlab.GitLabProject)):
            with self.subTest(provider=provider), patch.object(worker, "jobs", ReviewQueue()):
                self.scan(provider, [])
                rows = [request(provider, B)]
                self.assertEqual(self.scan(provider, rows), [("1", B)])
                project, iid, sha, path = worker.jobs.get()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.with_suffix(".oversize").write_text(f"{A} {A} 8388608")
                worker.jobs.task_done(project, iid)
                versions = [{"id": 1, "head_commit_sha": B, "base_commit_sha": A}]
                closed = dict(rows[0], state="closed" if provider == "github" else "merged")
                with (
                    patch.object(cls, "versions", return_value=versions),
                    patch.object(cls, "pull", return_value=closed) as detail,
                ):
                    self.assertEqual(self.scan(provider, rows), [])
                    self.assertEqual(self.scan(provider, []), [])
                    self.assertEqual(self.scan(provider, [], review_mode="agent"), [])
                    detail.assert_called_once_with(iid)
                    self.assertEqual(self.scan(provider, rows, review_mode="agent"), [("1", B)])

    def test_gitlab_final_head_supersedes_oversize_checkpoint_and_empty_head_retires(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs=(1, 2, 3))
        project = gitlab.GitLabProject(policy, 7)
        path = worker.report_path(project, "1", B)
        path.parent.mkdir(parents=True)
        path.with_suffix(".oversize").write_text(f"{A} {A} 8388608")
        worker.enqueue(project, "2", B)
        rows = {
            "1": dict(request("gitlab", C), state="merged"),
            "2": dict(request("gitlab", None, number=2, assigned=False), state="closed"),
            "3": request("gitlab", None, number=3),
        }
        with patch.object(gitlab.GitLabProject, "pull", side_effect=rows.__getitem__):
            state = worker.plan(project, dict.fromkeys(rows, B), set(), set(), checkpoint={})
        self.assertEqual(state["pending"], [["1", C]])
        self.assertEqual(state["deferred"], {"3": B})
        self.assertFalse(worker.jobs.handling(project, "2"))

    def test_gitlab_merged_oversize_in_recent_updates_cannot_restart_agent_review(self):
        self.scan("gitlab", [])
        row = request("gitlab", B)
        self.scan("gitlab", [row])
        project, iid, sha, path = worker.jobs.get()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".oversize").write_text(f"{A} {A} 8388608")
        worker.jobs.task_done(project, iid)

        def pages(query):
            return [dict(row, state="merged")] if "state=all" in query else []

        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True,
                        review_mrs="all", review_mode="agent")
        restarted = gitlab.GitLabProject(policy, 7)
        with patch.object(gitlab.GitLabProject, "pages", side_effect=pages):
            session = listener.Listener(Mock(), restarted)
            session.refresh("connect")
            session.reconcile()
            self.assertFalse(worker.jobs.waiting)
        with patch.object(gitlab.GitLabProject, "pull") as detail:
            self.assertEqual(self.scan("gitlab", [], review_mode="agent"), [])
            detail.assert_not_called()

    def test_reopened_unchanged_baseline_does_not_inherit_a_provisional_closed_task(self):
        row = request("gitlab", B)
        self.assertEqual(self.scan("gitlab", [row]), [])
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)

        def pages(query):
            if "state=all" in query:
                return [dict(row, state="closed")]
            if query.startswith("/"):
                return [{"head_commit_sha": B, "created_at": "2000-01-01T00:00:00Z"}]
            return [row]

        with patch.object(gitlab.GitLabProject, "pages", side_effect=pages):
            session = listener.Listener(Mock(), project)
            session.refresh("connect")
            session.reconcile()
            self.assertFalse(worker.jobs.handling(project, "1"))
        self.assertEqual(self.scan("gitlab", [request("gitlab", C)]), [("1", C)])

    def test_gitlab_enqueue_reuses_verified_comparison_after_another_mr_is_limited(self):
        self.scan("gitlab", [])
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        opened = request("gitlab", B)
        archived = dict(request("gitlab", C, number=2), state="merged")
        marker = worker.report_path(project, "1", B).with_suffix(".oversize")
        marker.parent.mkdir(parents=True)
        marker.write_text(f"{C} {C} 8388608")
        calls = []

        def pages(query):
            if query.startswith("/"):
                calls.append(query)
                if query == "/2/versions":
                    raise Failure("gitlab_http_429")
                return [{"id": 1, "head_commit_sha": B, "base_commit_sha": base}]
            return [opened, archived] if "state=all" in query else [opened]

        with patch.object(gitlab.GitLabProject, "pages", side_effect=pages):
            session = listener.Listener(Mock(), project)
            session.refresh("connect")
            for base in (A, C):
                calls.clear()
                session.reconcile()
                self.assertEqual(calls, ["/1/versions", "/2/versions"])
                self.assertEqual(worker.jobs.handling(project, "1"), base == A)
                self.assertFalse(worker.jobs.handling(project, "2"))

    def test_gitlab_worker_rechecks_oversize_range_if_base_reverts_after_planning(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        path = worker.report_path(project, "1", B)
        version = {"id": 1, "head_commit_sha": B, "base_commit_sha": A}
        with (
            patch.object(gitlab.GitLabProject, "versions", return_value=[version]),
            patch.object(worker, "Snapshot") as snapshot,
        ):
            changes = snapshot.return_value.changes
            changes.side_effect = Failure("static_diff_too_large")
            with self.assertRaisesRegex(Failure, "static_diff_too_large"):
                worker.review(project, "1", B, path)
            version["base_commit_sha"] = C
            versions = worker.VersionChecks()
            state = worker.plan(project, {"1": B}, {"1"}, set(), checkpoint={}, versions=versions)
            self.assertEqual(state["pending"], [["1", B]])
            version["base_commit_sha"] = A
            worker.enqueue(project, "1", B, versions=versions)
            self.assertTrue(worker.jobs.handling(project, "1"))
            with self.assertRaisesRegex(Failure, "static_diff_too_large"):
                worker.review(*worker.jobs.get())
            worker.jobs.task_done(project, "1")
            changes.assert_called_once_with(A, B, preview=None)
            version["base_commit_sha"] = C
            with self.assertRaisesRegex(Failure, "static_diff_too_large"):
                worker.review(project, "1", B, path)
            self.assertEqual(changes.call_count, 2)
            changes.assert_called_with(C, B, preview=None)

    def test_gitlab_enqueue_checks_marker_again_without_repeating_version_lookup(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        path = worker.report_path(project, "1", B)
        marker = path.with_suffix(".oversize")
        marker.parent.mkdir(parents=True)
        marker.write_text(f"{C} {C} 8388608")
        current = {"id": 1, "head_commit_sha": B, "base_commit_sha": A}
        versions = worker.VersionChecks()
        with patch.object(gitlab.GitLabProject, "versions", return_value=[current]) as lookup:
            state = worker.plan(project, {"1": B}, {"1"}, set(), checkpoint={}, versions=versions)
            self.assertEqual(state["pending"], [["1", B]])
            marker.write_text(worker.static_key(current, A))
            worker.enqueue(project, "1", B, versions=versions)
            lookup.assert_called_once_with("1", B)
            self.assertFalse(worker.jobs.handling(project, "1"))
            self.gl_react.assert_not_called()

    def test_gitlab_rate_limit_stops_version_lookups_and_resumes_after_restart(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True,
                        review_mrs="all", queue_limit=40)
        project = gitlab.GitLabProject(policy, 7)
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        with patch.object(listener, "datetime", clock):
            self.scan("gitlab", [])
        clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
        rows = {str(n): dict(request("gitlab", C, number=n), state="merged")
                for n in range(1, 31)}
        calls = []

        def pages(query):
            if query.startswith("/"):
                calls.append(query)
                if limited:
                    raise Failure("gitlab_http_429")
                return [{"head_commit_sha": C, "created_at": "2026-01-01T02:00:00Z"}]
            if limited and "state=all" in query:
                return list(rows.values())
            return []

        with (
            patch.object(gitlab.GitLabProject, "pages", side_effect=pages),
            patch.object(gitlab.GitLabProject, "pull", side_effect=rows.__getitem__),
            patch.object(listener, "datetime", clock),
        ):
            for limited in (True, False):
                calls.clear()
                session = listener.Listener(Mock(), project)
                session.refresh("connect")
                session.reconcile()
                self.assertEqual(len(calls), 1 if limited else len(rows))
                self.assertEqual(len(worker.jobs.waiting), 0 if limited else len(rows))

    def test_locked_gitlab_request_pauses_pending_note_recovery_until_reopened(self):
        row = request("gitlab", B)
        locked = dict(row, state="locked")
        self.scan("gitlab", [])
        self.scan("gitlab", [row], publish="all")
        project, iid, sha, path = worker.jobs.get()
        worker.jobs.task_done(project, iid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("report")
        path.with_suffix(".pending.md").write_text("pending")
        with patch.object(gitlab.GitLabProject, "pull", return_value=locked) as detail:
            self.assertEqual(self.scan("gitlab", [], publish="all"), [])
            detail.assert_called_once_with(iid)
        with patch.object(gitlab.GitLabProject, "pages",
                          side_effect=lambda q: [locked] if "state=all" in q else []):
            session = listener.Listener(Mock(), project)
            session.refresh("connect")
            session.reconcile()
            self.assertFalse(worker.jobs.handling(project, iid))
        self.assertEqual(self.scan("gitlab", [row], publish="all"), [(iid, sha)])

    def test_gitlab_locked_until_merge_keeps_original_cutoff_across_restart(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        with patch.object(listener, "datetime", clock):
            self.scan("gitlab", [])
        clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)

        def pages(query):
            if query.startswith("/"):
                self.assertEqual(phase, "merged")
                return [{"head_commit_sha": C, "created_at": "2026-01-01T02:00:00Z"}]
            if "state=all" in query:
                return [dict(request("gitlab", C), state=phase)]
            return []

        with (
            patch.object(gitlab.GitLabProject, "pages", side_effect=pages),
            patch.object(listener, "datetime", clock),
        ):
            for phase in ("locked", "locked", "merged"):
                session = listener.Listener(Mock(), project)
                session.refresh("connect")
                session.reconcile()
                self.assertEqual(worker.jobs.handling(project, "1"), phase == "merged")

    def test_overlapping_gitlab_updates_filter_closed_heads_before_querying_versions(self):
        self.scan("gitlab", [])
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        marker = worker.report_path(project, "1", B).with_suffix(".oversize")
        marker.parent.mkdir(parents=True)
        marker.write_text(f"{A} {A} 8388608")
        archived = dict(request("gitlab", B), state="merged")
        current = request("gitlab", C, number=2)
        calls = []

        def pages(query):
            if query.startswith("/"):
                calls.append(query)
                return [{}]
            return [archived, current] if "state=all" in query else [current]

        with patch.object(gitlab.GitLabProject, "pages", side_effect=pages):
            session = listener.Listener(Mock(), project)
            session.refresh("connect")
            session.reconcile()
            session.reconcile()
        self.assertEqual(calls, [])
        self.assertFalse(worker.jobs.handling(project, "1"))
        self.assertTrue(worker.jobs.handling(project, "2"))

    def test_bad_recent_version_isolated_and_original_cutoff_retained_after_restart(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        recent = dict(request("gitlab", B), state="merged")
        older = dict(request("gitlab", C, number=2), state="closed")
        current = request("gitlab", A, number=3)
        resolved = False
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        with patch.object(listener, "datetime", clock):
            self.scan("gitlab", [])

        def pages(query):
            if query.startswith("/"):
                if not resolved:
                    return [{}]
                return [{"head_commit_sha": B, "created_at": "2026-01-01T00:00:01Z"},
                        {"head_commit_sha": C, "created_at": "2000-01-01T00:00:00Z"}]
            if "state=all" in query and not resolved:
                return [recent, older, current]
            return [current]

        with (
            patch.object(gitlab.GitLabProject, "pages", side_effect=pages),
            patch.object(gitlab.GitLabProject, "pull", side_effect={"1": recent, "2": older}.__getitem__),
            patch.object(listener, "datetime", clock),
        ):
            for resolved in (False, False, True):
                session = listener.Listener(Mock(), project)
                session.refresh("connect")
                session.reconcile()
                self.assertTrue(worker.jobs.handling(project, "3"))
                self.assertFalse(worker.jobs.handling(project, "2"))
                self.assertEqual(worker.jobs.handling(project, "1"), resolved)
                clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)

    def test_gitlab_unreadable_final_marker_defers_only_that_request(self):
        self.scan("gitlab", [])
        self.scan("gitlab", [request("gitlab", B)])
        project, iid, sha, path = worker.jobs.get()
        worker.jobs.task_done(project, iid)
        merged = dict(request("gitlab", C), state="merged")
        opened = request("gitlab", A, number=2)
        marker = path.with_name(C + ".oversize")
        is_file = Path.is_file

        def partially_unreadable(candidate):
            if candidate == marker:
                raise PermissionError
            return is_file(candidate)

        def pages(query):
            return [merged, opened] if "state=all" in query else [opened]

        with (
            patch.object(Path, "is_file", partially_unreadable),
            patch.object(gitlab.GitLabProject, "pages", side_effect=pages),
        ):
            session = listener.Listener(Mock(), project)
            session.refresh("connect")
            session.reconcile()
        self.assertTrue(worker.jobs.handling(project, "2"))
        self.assertFalse(worker.jobs.handling(project, "1"))
        with patch.object(gitlab.GitLabProject, "pull", return_value=merged):
            self.assertCountEqual(self.scan("gitlab", [opened]), [("1", C), ("2", A)])

    def test_unconfirmed_delivery_lookup_failure_only_defers_matching_head(self):
        with (
            patch.object(issues, "DATA", paths.DATA),
            patch.object(issues, "scan") as scan_issues,
            patch.object(github.GitHubProject, "pull", side_effect=Failure("github_http_404")) as pull,
        ):
            self.scan("github", [], auto_issues=True)
            policy = Policy("team/demo", 7, provider="github", auto_issues=True)
            project = Mock(id=policy.key, policy=policy)
            def lost_response(state):
                state["issues"]["15"] = {"origin": {"creating": True, "bot_id": 42},
                                         "commit_sha": B}
            issues.update_state(project, lost_response)
            rows = [request("github", B), request("github", C, number=2)]
            scan_issues.reset_mock()
            self.assertEqual(self.scan("github", rows, auto_issues=True), [("2", C)])
            scan_issues.assert_called_once()
            pull.assert_called_once_with("1")
            issues.update_state(project, lambda state: state["issues"].clear())
            self.assertCountEqual(self.scan("github", rows, auto_issues=True), [("1", B), ("2", C)])

    def test_oversize_request_survives_repeated_scans_and_restart(self):
        self.scan("github", [])
        rows = [request("github", B)]
        self.assertEqual(self.scan("github", rows), [("1", B)])
        project, iid, sha, path = worker.jobs.get()
        versions = [{"id": 1, "head_commit_sha": B, "base_commit_sha": A}]
        with patch.object(github.GitHubProject, "versions", return_value=versions):
            with patch.object(worker, "Snapshot") as repo:
                repo.return_value.changes.side_effect = Failure("static_diff_too_large")
                with self.assertRaisesRegex(Failure, "static_diff_too_large"):
                    worker.review(project, iid, sha, path)
            worker.jobs.task_done(project, iid)
            for _ in range(2):
                self.assertEqual(self.scan("github", rows), [])
            with patch.object(worker, "jobs", ReviewQueue()):
                self.assertEqual(self.scan("github", rows, review_mode="agent"), [("1", B)])

    def test_unassigned_requests_are_ignored_until_assigned_and_immediately_react_eyes(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                react_mock = self.gh_react if provider == "github" else self.gl_react
                react_mock.reset_mock()
                # Existing unassigned PR/MR at startup is recorded as unassigned, not queued or reacted.
                self.assertEqual(
                    self.scan(provider, [request(provider, A, assigned=False)]), []
                )
                # New PR/MR assigned to someone else is also ignored without reacting.
                self.assertEqual(
                    self.scan(
                        provider,
                        [
                            request(provider, A, number=1, assigned=False),
                            request(provider, B, number=2, assigned="other"),
                        ],
                    ),
                    [],
                )
                react_mock.assert_not_called()

                # Explicitly assigning PR/MR #1 to the bot immediately reacts with 'eyes'
                # on the listener thread (before worker dequeue) and queues #1 without needing a push!
                self.assertEqual(
                    self.scan(
                        provider,
                        [
                            request(provider, A, number=1, assigned=True),
                            request(provider, B, number=2, assigned="other"),
                        ],
                    ),
                    [("1", A)],
                )
                react_mock.assert_called_once_with("1", "eyes", expected_sha=A)

                # Subsequent polling while #1 is still queued does NOT spam duplicate reactions.
                react_mock.reset_mock()
                self.assertEqual(
                    self.scan(
                        provider,
                        [request(provider, A, number=1, assigned=True)],
                    ),
                    [("1", A)],
                )
                react_mock.assert_not_called()

                # Pushing a new head B while still assigned acknowledges B once and coalesces to B.
                self.assertEqual(
                    self.scan(
                        provider,
                        [request(provider, B, number=1, assigned=True)],
                    ),
                    [("1", B)],
                )
                react_mock.assert_called_once_with("1", "eyes", expected_sha=B)

                # Unassigning immediately cancels queued work.
                react_mock.reset_mock()
                self.assertEqual(
                    self.scan(
                        provider,
                        [request(provider, B, number=1, assigned=False)],
                    ),
                    [],
                )
                react_mock.assert_not_called()

    def test_gitlab_notes_signal_triggers_instant_assignment_pickup(self):
        policy = Policy("team/demo", 7, provider="gitlab", auto_review=True, review_mrs="all")
        project = gitlab.GitLabProject(policy, 7)
        unassigned_mr = request("gitlab", A, number=3, assigned=False)
        assigned_mr = request("gitlab", A, number=3, assigned=True)
        ws = Mock()
        with patch.object(gitlab.GitLabProject, "pages", return_value=[unassigned_mr]):
            session = listener.Listener(ws, project)
            session.refresh("connect")
            session.reconcile()
        self.assertEqual(worker.jobs.waiting, {})
        self.assertGreater(session.next_sync, 0)

        note_channel = None
        for ident, (kind, target) in session.channels.items():
            if kind == "notes" and target == "3":
                note_channel = ident
                break
        self.assertIsNotNone(note_channel)
        with (
            patch.object(gitlab.GitLabProject, "pages", return_value=[]),
            patch.object(gitlab.GitLabProject, "get", return_value=assigned_mr),
        ):
            session.handle({"identifier": note_channel, "message": {"event": "updated"}})
        self.assertEqual(session.next_sync, 0)
        self.assertNotIn("unassigned", session.state["3"])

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
        project, iid, _, path = worker.jobs.get()
        worker.jobs.task_done(project, iid)
        path.parent.mkdir(parents=True, exist_ok=True)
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
