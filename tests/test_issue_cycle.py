"""Offline recovery and authorization tests for Issue-owned PRs and MRs."""

import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug.github.client import GitHubProject
from menderbug.gitlab import client as gitlab
from menderbug.issues import agent, worker, workspace
from menderbug.projects import Failure, Policy, load
from menderbug.review import acceptance, checks, codex, context, worker as review

BASE, FIRST, SECOND, THIRD = (letter * 40 for letter in "abcd")
BRANCH = "menderbug/issue-15"
BOT = {"id": 42, "login": "bot", "username": "project_7_bot_a"}


def finding(criterion, key="", status="new"):
    return {
        "id": key, "status": status, "file": "app.py", "line": 2, "side": "new",
        "criterion": criterion, "detail": "边界测试提供证据",
    }


def verdict(*items, decision="changes"):
    return {"verdict": decision, "issues": list(items), "summary": "逐项检查验收条件"}


def solve(*ids, decision="implement"):
    return {
        "result": {
            "decision": decision, "summary": "已检查边界", "commit_message": "fix bounds",
            "pr_title": "修复边界", "pr_body": "补充测试",
            "responses": [{"id": key, "evidence": "新增边界测试"} for key in ids],
        },
        "patch": "patch" if decision == "implement" else "",
    }


class IssueCycle(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(worker, "DATA", root))
        self.enterContext(patch.object(worker, "REPORTS", root / "reports"))
        self.enterContext(patch.object(worker, "jobs", worker.IssueQueue(lambda: root)))
        self.enterContext(patch.object(worker, "RETRY_BACKOFF_SECONDS", (0,)))
        self.enterContext(patch.object(codex, "_load_verified_skill", return_value="review"))
        self.enterContext(patch.object(review, "jobs", review.admission.ReviewQueue()))
        self.evidence = self.enterContext(patch.object(acceptance.discussions, "collect", return_value={
            "sources": {"普通评论": [{"ref": "note-3", "body": "补充需求"}]}, "missing": [], "truncated": [],
        }))
        self.review = self.enterContext(patch.object(acceptance.runner, "run_structured"))
        self.solve = self.enterContext(patch.object(worker, "_run_agent", return_value=solve()))
        self.enterContext(patch.object(workspace, "fetch_snapshot"))
        self.repo = repo = self.enterContext(patch.object(context, "Snapshot")).return_value
        repo.changes.return_value = (["app.py"], "+ change")
        repo.context.return_value = ({"app.py": "context"}, [])
        self.candidate = self.enterContext(patch.object(workspace, "candidate_commit"))
        self.candidate.side_effect = [
            nullcontext((Mock(), sha, ["app.py"])) for sha in (FIRST, SECOND, THIRD)
        ]
        self.check = self.enterContext(patch.object(checks, "verify"))
        self.check.side_effect = lambda repo, pid, sha, **kw: {
            "sha": sha, "status": "通过", "runs": [{"exit": 0, "output": "ok"}],
        }
        self.enterContext(patch.object(workspace, "push_branch", side_effect=self.push))
        self.append = self.enterContext(patch.object(workspace, "append_commit", side_effect=self.push))
        self.issue_notes, self.request_notes, self.threads = [], [], {}
        self.head = None

    def push(self, project, git, sha, branch, parent=None):
        self.assertEqual(parent, self.head)
        self.assertEqual(branch, BRANCH)
        self.set_head(sha)

    def set_head(self, sha):
        self.head = sha
        if self.github:
            self.row["head"]["sha"] = sha
        else:
            self.row["sha"] = sha
            self.row["diff_refs"] = {"head_sha": sha, "base_sha": BASE}

    def post(self, notes, body, author=BOT):
        notes.append({"id": len(notes) + 1, self.author: author, "body": body})
        return str(len(notes)), ""

    def discuss(self, number, bot_id, body, guard, *, root, finding):
        guard()
        if root is None:
            root = len(self.threads) + 1
            self.threads[root] = []
        self.threads[root].append(body)
        return root

    def create(self, provider="github", *, lost_creation=False, **limits):
        self.github = provider == "github"
        self.author = "user" if self.github else "author"
        policy = Policy(
            "team/repo", 7, provider=provider, github_bot_login="bot" if self.github else None,
            features=("review", "issues"), review_mrs=limits.pop("review_mrs", "all"), **limits,
        )
        cls = GitHubProject if self.github else gitlab.GitLabProject
        self.p = p = Mock(policy=policy, id=policy.key)
        for method in ("request_source", "conflicted", "assign_request", "review_base"):
            setattr(p, method, getattr(cls, method).__get__(p))
        p.identity.return_value = BOT
        p.is_assigned.side_effect = policy.is_assigned
        p.default_branch.return_value = ("main", BASE)
        p.remote_branch_exists.return_value = False
        p.remote_branch_sha.side_effect = lambda branch: self.head
        p.find_any_pull_request.return_value = p.find_pull_request.return_value = None
        self.issue = {
            "number" if self.github else "iid": 15, "state": policy.open_state,
            "title": "边界需求", "body": "验收 1 和 2", "assignees": [BOT],
        }
        p.issue.return_value = self.issue
        p.assigned_issues.return_value = [self.issue]
        p.issue_comments.return_value = self.issue_notes
        p.request_comments.return_value = self.request_notes
        p.post_issue_comment.side_effect = lambda iid, body, **kw: self.post(self.issue_notes, body)
        p.post_request_comment.side_effect = lambda iid, body, **kw: self.post(self.request_notes, body)
        p.discuss.side_effect = self.discuss
        p.create_pull_request.return_value = ("16", policy.request_url(16))
        self.row = {
            "state": policy.open_state, "draft": False, "assignees": [], self.author: BOT,
        }
        if self.github:
            self.row.update(
                number=16, head={"repo": {"id": 7}, "ref": BRANCH},
                base={"repo": {"id": 7}, "ref": "main", "sha": BASE},
            )
        else:
            self.row.update(
                iid=16, source_project_id=7, target_project_id=7,
                source_branch=BRANCH, target_branch="main",
            )
        p.pages.return_value = []
        if not self.github:
            self.row["assignees"] = [BOT]
        p.pull.return_value = self.row

        def api(path, data=None, method=None):
            if path.startswith("/compare/"):
                return {"merge_base_commit": {"sha": BASE}}
            if self.github:
                self.assertEqual((path, data, method), ("/issues/16/assignees", {"assignees": ["bot"]}, "POST"))
            else:
                self.assertEqual((path, data, method), ("projects/7/merge_requests/16", {"assignee_ids": [42]}, "PUT"))
            self.row["assignees"] = [BOT]

        p.api.side_effect = api
        self.enterContext(patch.object(gitlab, "gitlab", side_effect=lambda path, token, data, method: api(path, data, method)))
        if lost_creation:
            def create_then_disconnect(title, branch, base, body, **kwargs):
                self.row["body"] = body
                p.find_any_pull_request.return_value = ("16", policy.request_url(16), policy.open_state)
                p.verify_pull_request.return_value = ("16", policy.request_url(16))
                raise Failure("response_lost")

            p.create_pull_request.side_effect = create_then_disconnect
            with self.assertRaisesRegex(Failure, "response_lost"):
                self.tick()
            for wrong in ({"body": "Closes #15"}, {self.author: {"id": 99}}):
                with patch.dict(self.row, wrong):
                    with self.assertRaisesRegex(Failure, "unverified_request_creation"):
                        self.tick()
                    self.assertFalse(review.managed_request(p, 16))
            self.assertTrue(review.managed_request(p, 16))
        self.assertEqual(self.tick(), "assign" if self.github and not (policy.auto_assign and policy.allows("16")) else "assigning")
        self.assertTrue(review.managed_request(p, 16))

    def state(self):
        return worker.load_state(self.p)["issues"]["15"]["cycle"]

    def tick(self, *, queued=True):
        # Simulate a fresh listener and queue on each pass. Only JSON and platform state survive.
        worker.jobs = worker.IssueQueue(lambda: worker.DATA)
        worker.scan(self.p)
        self.assertEqual(bool(worker.jobs.waiting), queued)
        if queued:
            p, iid, _ = worker.jobs.get()
            worker.process(p, iid)
            worker.jobs.task_done(p, iid)
            if review.jobs.waiting:
                project, number, head, job = review.jobs.get()
                self.assertIsInstance(job, acceptance.Job)
                self.assertFalse(worker.jobs.active)
                job.run(project, number, head)
                review.jobs.task_done(project, number)
        return self.state()["phase"]

    def test_lost_creation_response_requires_local_intent_and_verified_author(self):
        self.create(lost_creation=True)
        self.p.create_pull_request.assert_called_once()
        self.solve.assert_called_once()
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")

    def test_repeated_findings_pause_without_another_developer_call(self):
        self.create()
        unchanged = verdict(finding("边界", "F1", "unchanged"))
        self.review.side_effect = [verdict(finding("边界")), unchanged, unchanged]
        self.solve.return_value = solve("F1")
        for phase in ("repair", "review", "repair", "review", "paused"):
            self.assertEqual(self.tick(), phase)
        self.tick(queued=False)
        self.assertIn("连续两次", self.issue_notes[-1]["body"])
        self.assertEqual(self.append.call_count, 2)

    def test_base_only_review_preserves_stall_and_legacy_repair_count(self):
        self.create()
        unchanged = verdict(finding("边界", "F1", "unchanged"))
        self.review.side_effect = [verdict(finding("边界")), unchanged, unchanged, unchanged]
        self.solve.return_value = solve("F1")
        for phase in ("repair", "review", "repair"):
            self.assertEqual(self.tick(), phase)
        self.row["base"]["sha"] = "e" * 40
        self.assertEqual(self.tick(), "repair")
        self.assertTrue(self.state()["stalled"])
        self.assertEqual(self.tick(), "review")
        worker.update_state(self.p, lambda state: state["issues"]["15"]["cycle"].pop("after_repair"))
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.append.call_count, 2)

    def test_two_partial_repairs_then_manual_merge(self):
        self.create()
        self.review.side_effect = [
            verdict(finding("边界一"), finding("边界二")),
            # Even an explicit approval cannot silently drop F2.
            verdict(finding("边界一", "F1", "fixed"), decision="approve"),
            verdict(finding("边界二", "F2", "fixed"), decision="approve"),
        ]
        self.solve.side_effect = [solve("F1", "F2"), solve("F2")]
        for phase in ("repair", "review", "repair", "review", "ready"):
            self.assertEqual(self.tick(), phase)
        self.assertEqual(self.tick(queued=False), "ready")
        self.assertEqual(self.append.call_count, 2)
        self.assertEqual(self.p.create_pull_request.call_count, 1)
        self.assertEqual(self.solve.call_args.args[2], SECOND)
        self.assertEqual(set(self.solve.call_args.args[3]["repair"]["findings"]), {"F2"})
        self.assertIn("新增边界测试", self.review.call_args.args[0])
        self.assertIn("验收 1 和 2", self.review.call_args.args[0])
        self.assertIn("+ change", self.review.call_args.args[0])
        self.assertIn("补充需求", self.review.call_args.args[0])
        self.assertEqual(len(self.threads), 2)
        self.assertIn("开发回复 F2", self.threads[2][1])
        self.assertIn("开发回复 F2", self.threads[2][2])
        for notes in (self.request_notes, self.issue_notes):
            self.assertIn("待人工合并", notes[-1]["body"])
            self.assertIn(THIRD, notes[-1]["body"])
            self.assertIn(SECOND[:12], notes[-1]["body"])
        self.p.merge.assert_not_called()
        self.row.update(state="closed", merged=True)
        self.p.assigned_issues.return_value = []
        self.assertEqual(self.tick(queued=False), "merged")

    def test_escaped_path_in_acceptance_thread_does_not_pause_repair(self):
        self.create()
        path = "src/home/my_file.py"
        self.repo.changes.return_value = ([path], "+ change")
        self.review.side_effect = [
            verdict(dict(finding("校验"), file=path)),
            verdict(dict(finding("校验", "F1", "fixed"), file=path), decision="approve"),
        ]
        self.solve.return_value = solve("F1")
        for phase in ("repair", "review", "ready"):
            self.assertEqual(self.tick(), phase)
        self.assertIn(r"src/home/my\_file.py", self.threads[1][0])
        self.assertEqual(self.append.call_count, 1)

    def test_gitlab_first_pass_new_head_and_close(self):
        self.create("gitlab")
        self.assertTrue(self.p.create_pull_request.call_args.kwargs["managed"])
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.tick(queued=False), "ready")
        self.set_head(SECOND)
        self.assertEqual(self.tick(), "ready")
        self.assertIn("已失效", self.request_notes[-2]["body"])
        self.assertIn(SECOND, self.request_notes[-1]["body"])
        self.assertEqual(self.review.call_count, 2)
        self.row["state"] = "closed"
        self.assertEqual(self.tick(), "closed")
        self.assertIn("未合并", self.issue_notes[-1]["body"])
        self.tick(queued=False)

    def test_dispute_only_once_and_authorized_resume(self):
        self.create()
        self.review.side_effect = [
            verdict(finding("边界")), verdict(finding("边界", "F1", "unchanged")),
            verdict(finding("边界", "F1", "fixed"), decision="approve"),
        ]
        self.solve.return_value = solve("F1", decision="dispute")
        for phase in ("repair", "review", "paused"):
            self.assertEqual(self.tick(), phase)
        self.append.assert_not_called()
        self.p.is_trusted_commenter.side_effect = lambda note, bot_id: note["user"]["id"] == 8
        self.post(self.issue_notes, "继续修复", {"id": 9})
        self.post(self.issue_notes, "继续修复")
        self.tick(queued=False)
        self.post(self.issue_notes, "继续修复\n确认边界", {"id": 8})
        self.assertEqual(self.tick(), "ready")
        self.assertIn("确认边界", self.review.call_args.args[0])
        self.assertEqual(self.solve.call_count, 2)

    def test_changed_requirements_stop_work_and_target_invalidates_ready(self):
        self.create()
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.row["base"]["sha"] = THIRD
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.review.call_count, 2)
        self.issue["body"] = "changed"
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.review.call_count, 2)

    def test_late_results_and_live_authorization(self):
        self.create()
        self.review.side_effect = lambda *a, **kw: (self.set_head(SECOND) or verdict(decision="approve"))
        self.assertEqual(self.tick(), "review")
        self.assertFalse(self.request_notes)
        self.review.side_effect = None
        self.review.return_value = verdict(finding("边界"))
        self.assertEqual(self.tick(), "repair")
        for obj, key, invalid in (
            (self.issue, "assignees", []), (self.row, "assignees", []),
            (self.row, "draft", True), (self.row, "user", {"id": 7}),
            (self.row["head"]["repo"], "id", 99), (self.row["head"], "ref", "other"),
        ):
            with self.subTest(key=key), patch.dict(obj, {key: invalid}):
                self.tick(queued=False)
                worker.process(self.p, "15")
                self.append.assert_not_called()
        self.solve.side_effect = lambda *a, **kw: (self.set_head(THIRD) or solve("F1"))
        self.tick()
        self.append.assert_not_called()
        self.assertEqual(self.state()["head"], SECOND)

    def test_failure_on_superseded_head_does_not_pause_new_head(self):
        self.create(issue_retry_limit=0)

        def stale_failure(*args, **kwargs):
            self.set_head(SECOND)
            raise Failure("review_failed")

        self.review.side_effect = stale_failure
        self.assertEqual(self.tick(), "review")
        self.review.side_effect = None
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.state()["head"], SECOND)

    def test_unavailable_checks_and_missing_review_never_pass(self):
        self.create(issue_retry_limit=1)
        self.check.side_effect = None
        self.check.return_value = {"sha": FIRST, "status": "环境不可用"}
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.tick(), "paused")
        self.review.assert_not_called()
        self.tick(queued=False)
        with self.assertRaises(Failure):
            acceptance.reconcile({"issues": []}, [], self.state(), "github.com")

    def test_response_lost_after_push_or_comment(self):
        self.create("gitlab")
        self.review.side_effect = [
            verdict(finding("边界")), verdict(finding("边界", "F1", "fixed"), decision="approve"),
        ]
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "repair")

        def lost(*args):
            self.push(*args)
            raise Failure("push_unconfirmed")

        self.append.side_effect = lost
        self.assertEqual(self.tick(), "pushing")

        def lost_comment(iid, body, **kw):
            self.post(self.request_notes, body)
            raise Failure("response_lost")

        self.p.post_request_comment.side_effect = lost_comment
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(len(self.request_notes), 1)
        self.assertEqual(self.append.call_count, 1)
        self.assertEqual(self.review.call_count, 2)

    def test_stale_development_job_does_not_wait_for_acceptance_lock(self):
        self.create()
        folder = worker.REPORTS / str(self.p.id) / "issue-15"
        with ThreadPoolExecutor(max_workers=1) as executor:
            with worker.issue_lock(folder):
                done = executor.submit(worker.process, self.p, "15")
                done.result(timeout=1)
        self.assertEqual(self.state()["phase"], "assign")
        self.p.api.assert_not_called()
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")

    def test_scanning_during_review_keeps_development_workers_free(self):
        self.create()
        worker.scan(self.p)
        project, iid, _ = worker.jobs.get()
        worker.process(project, iid)
        worker.jobs.task_done(project, iid)
        review.plan(self.p, {"16": FIRST}, {"16"}, set(), checkpoint={})
        self.assertTrue(review.jobs.waiting)
        project, number, head, job = review.jobs.get()
        worker.scan(self.p)
        self.assertFalse(worker.jobs.waiting)
        self.row["draft"] = True
        job.run(project, number, head)
        self.review.assert_not_called()
        review.jobs.task_done(project, number)

    def test_legacy_pushing_records_charge_exactly_one_round(self):
        from menderbug.issues import cycle
        self.create()
        for charged in (0, 1):
            rec = worker.load_state(self.p)["issues"]["15"]
            rec["cycle"].update(phase="pushing", round=charged)
            turn = cycle.Turn(self.p, "15", rec)
            turn.complete_repair({"sha": SECOND, "responses": {}, "role": "developer"})
            self.assertEqual(turn.c["round"], 1)

    def test_edited_issue_before_assignment_still_receives_pause_notice(self):
        self.create()
        self.issue["body"] = "changed"
        self.assertEqual(self.tick(), "assignment_failed")
        self.tick()
        self.assertIn("正文已改变", self.issue_notes[-1]["body"])
        self.review.assert_not_called()

    def test_before_push_crash_preserves_only_round(self):
        self.create(issue_repair_rounds=1)
        self.review.return_value = verdict(finding("边界"))
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "repair")
        self.append.side_effect = InterruptedError()
        self.assertEqual(self.tick(), "pushing")
        self.assertEqual(self.state()["round"], 0)
        self.append.side_effect = self.push
        with patch("menderbug.issues.cycle.time.time", return_value=10**11):
            self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["round"], 1)

    def test_owner_can_resume_shared_github_account(self):
        self.create()
        self.review.side_effect = [verdict(decision="blocked"), verdict(decision="approve")]
        self.assertEqual(self.tick(), "paused")
        self.p.is_trusted_commenter.return_value = False
        self.post(self.issue_notes, "继续修复\n保留原需求")
        self.issue_notes[-1]["author_association"] = "OWNER"
        self.assertEqual(self.tick(), "ready")

    def test_creation_assignment_is_not_repeated_after_removal(self):
        self.create(auto_assign=True)
        self.row["assignees"] = []
        self.assertEqual(self.tick(), "assignment_failed")
        self.p.api.assert_not_called()
        self.review.assert_not_called()

    def test_limited_review_scope_still_assigns_delivered_request(self):
        self.create(auto_assign=True, review_mrs=(99,))
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.row["assignees"], [BOT])

    def test_issue_unassignment_during_event_pagination_stops_pr_assignment(self):
        self.create()

        def events(path):
            self.assertEqual(path, "/issues/16/events")
            yield {"event": "labeled"}
            self.issue["assignees"] = []

        self.p.pages.side_effect = events
        self.tick()
        self.p.api.assert_not_called()
        self.review.assert_not_called()
        self.assertEqual(self.row["assignees"], [])

    def test_removed_assignment_before_first_check_is_not_repeated(self):
        self.create()
        self.p.pages.return_value = [{"event": "unassigned", "assignee": BOT}]
        self.assertEqual(self.tick(), "assignment_failed")
        self.p.api.assert_not_called()
        self.review.assert_not_called()

    def test_creation_and_readback_failures_are_distinct(self):
        for post_failed in (True, False):
            p = Mock()
            failure = ConnectionRefusedError()
            failure.before_send = True
            p.api.side_effect = [failure] if post_failed else [{"user": BOT, "number": 16}]
            p.identity.side_effect = failure
            with self.assertRaises(ConnectionRefusedError):
                GitHubProject.create_pull_request(p, "title", BRANCH, "main", "body")
            self.assertEqual(getattr(failure, "creation_rejected", False), post_failed)

    def test_no_assignment_no_review_no_repeated_assignment(self):
        self.create()
        self.p.api.side_effect = Failure("denied")
        self.assertEqual(self.tick(), "assignment_failed")
        self.assertIn("人工指派", self.issue_notes[-1]["body"])
        self.tick(queued=False)
        self.p.api.assert_called_once()
        self.review.assert_not_called()

    def test_conflict_and_stale_approval_while_draft(self):
        self.create()
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.set_head(SECOND)
        self.row["draft"] = True
        self.assertEqual(self.tick(queued=False), "superseded")
        self.row.update(draft=False, mergeable=False)
        self.assertEqual(self.tick(), "paused")
        self.assertIn("冲突", self.issue_notes[-1]["body"])
        self.review.assert_called_once()

    def test_round_limit(self):
        self.create(issue_repair_rounds=0)
        self.review.return_value = verdict(finding("边界"))
        self.assertEqual(self.tick(), "paused")
        self.assertIn("轮次上限", self.issue_notes[-1]["body"])
        self.tick(queued=False)
        self.append.assert_not_called()

    def test_failed_candidate_and_unassignment_before_push(self):
        self.create()
        self.review.return_value = verdict(finding("边界"))
        self.assertEqual(self.tick(), "repair")
        self.solve.return_value = solve("F1")
        self.check.side_effect = None
        self.check.return_value = {
            "status": "失败", "sha": SECOND, "runs": [{"exit": 1, "output": "failure"}],
        }
        self.assertEqual(self.tick(), "repair")
        self.assertIn("未通过", self.state()["history"][-1]["summary"])

        def unassign(repo, pid, sha, **kw):
            self.row["assignees"] = []
            return {"sha": sha, "status": "通过", "runs": [{"exit": 0}]}

        self.check.side_effect = unassign
        self.tick()
        self.append.assert_not_called()
        self.tick(queued=False)

    def test_forged_marker_and_old_delivery_never_grant_ownership(self):
        self.create()
        self.post(self.issue_notes, "<!-- menderbug-issue:github-7:15:done:other -->", {"id": 55})
        self.assertEqual(worker.load_state(self.p)["issues"]["15"]["branch"], BRANCH)
        worker.state_path(self.p).unlink()
        worker.scan(self.p)
        self.assertFalse(review.managed_request(self.p, 16))
        self.assertFalse(worker.jobs.waiting)


class CycleInterfaces(unittest.TestCase):
    def test_github_discussion_retries_and_replies(self):
        p = Mock(policy=Policy("team/repo", 7, provider="github"))
        guard = Mock()
        root = {"id": 51, "user": BOT, "body": "note", "commit_id": FIRST, "path": "app.py"}
        reply = {"id": 52, "user": BOT, "body": "reply", "in_reply_to_id": 51}
        p.pages.return_value = [dict(root, user={"id": 55})]
        p.api.side_effect = [{"id": 51}, root, {"id": 52}, reply]
        item = {**finding("边界"), "sha": FIRST}
        self.assertEqual(GitHubProject.discuss(p, 16, 42, "note", guard, finding=item), 51)
        p.pages.return_value = [root]
        self.assertEqual(GitHubProject.discuss(p, 16, 42, "note", guard, finding=item), 51)
        self.assertEqual(GitHubProject.discuss(p, 16, 42, "reply", guard, root=51), 52)
        self.assertEqual(guard.call_count, 2)
        self.assertEqual(p.api.call_args_list[2].args[1]["in_reply_to"], 51)

    def test_gitlab_discussion_and_note_readback(self):
        p = Mock(policy=Policy("team/repo", 7), id=7)
        p.pages.return_value = []
        root = {"id": "abc", "notes": [{"author": BOT, "body": "note"}]}
        reply = {"id": "abc", "notes": root["notes"] + [{"author": BOT, "body": "reply"}]}
        guard = Mock()
        with patch.object(gitlab, "gitlab", side_effect=[
            {"id": "abc"}, root, {}, reply, {"id": 9}, {"author": {"id": 99}, "body": "wrong"}
        ]) as api:
            self.assertEqual(gitlab.GitLabProject.discuss(p, 16, 42, "note", guard), "abc")
            self.assertEqual(gitlab.GitLabProject.discuss(p, 16, 42, "reply", guard, root="abc"), "abc")
            self.assertTrue(api.call_args_list[2].args[0].endswith("/discussions/abc/notes"))
            p.pages.return_value = [reply]
            gitlab.GitLabProject.discuss(p, 16, 42, "reply", guard, root="abc")
            self.assertEqual(guard.call_count, 2)
            with self.assertRaises(Failure):
                gitlab.GitLabProject.post_request_comment(p, 16, "summary", bot_id=42)

    def test_config_and_repair_protocol(self):
        cfg = Path(self.enterContext(tempfile.TemporaryDirectory())) / "projects.toml"
        base = ('[[projects]]\nprovider="github"\npath="team/repo"\nproject_id=7\n'
                'github_bot_login="bot"\nfeatures=["issues"]\n')
        for name in ("issue_repair_rounds", "issue_retry_limit"):
            for value in ("true", "-1", "21"):
                cfg.write_text(base + f"{name}={value}")
                with self.assertRaises(ValueError):
                    load(cfg)
            cfg.write_text(base + f"{name}=0")
            self.assertEqual(getattr(load(cfg)[0], name), 0)
        dispute = solve("F1", decision="dispute")["result"]
        with self.assertRaises(Failure):
            agent.validate_agent_result(dispute)
        agent.validate_agent_result(dispute, repair=True)
        with self.assertRaises(Failure):
            agent.validate_agent_result({**dispute, "responses": []}, repair=True)

    def test_append_requires_direct_child_and_unchanged_branch(self):
        repo, p = Mock(), Mock()
        repo.git.return_value = BASE
        with self.assertRaises(Failure):
            workspace.append_commit(p, repo, SECOND, BRANCH, FIRST)
        repo.git.return_value = FIRST
        p.remote_branch_sha.return_value = THIRD
        with self.assertRaises(Failure):
            workspace.append_commit(p, repo, SECOND, BRANCH, FIRST)
        self.assertTrue(all(call.args[0] == "show" for call in repo.git.call_args_list))
        p.remote_branch_sha.side_effect = [FIRST, SECOND]
        with patch.object(workspace, "auth_env", return_value={}), patch.object(workspace, "remote_url"):
            workspace.append_commit(p, repo, SECOND, BRANCH, FIRST)
        args = repo.git.call_args.args
        self.assertEqual(args[0], "push")
        self.assertIn(f"--force-with-lease=refs/heads/{BRANCH}:{FIRST}", args)
        self.assertNotIn("--force", args)
        self.assertEqual(args[-1], f"{SECOND}:refs/heads/{BRANCH}")
