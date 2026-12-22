"""Offline recovery and authorization tests for Issue-owned PRs and MRs."""

import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from test_sessions import checkpoint

from menderbug import paths
from menderbug.github.client import GitHubProject
from menderbug.gitlab import client as gitlab
from menderbug.issues import agent, cycle, feedback, worker, workspace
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

    def discuss(self, number, bot_id, body, guard, *, root, finding, with_note_id=False):
        guard()
        new_thread = root is None
        if new_thread:
            root = len(self.threads) + 1
            self.threads[root] = []
        self.threads[root].append(body)
        ident = 1000 + sum(map(len, self.threads.values()))
        if with_note_id:
            return root, ident
        return root if new_thread else ident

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

    def feedback_ready(self, provider="github", **limits):
        self.create(provider, **limits)
        self.inline, self.reviews, self.discussions = [], [], []
        api = self.p.api.side_effect

        def review_api(path, *args):
            if path.startswith("/pulls/16/reviews/"):
                for row in self.reviews:
                    if path == f"/pulls/16/reviews/{row['id']}":
                        return dict(row)
                raise Failure("github_http_404")
            return api(path, *args)

        def pages(endpoint, *, page=1, cache=None, per_page=100):
            path = endpoint.partition("?")[0]
            if path == "/pulls/16/reviews":
                return self.reviews[(page - 1) * 100:]
            if path.startswith("/pulls/16/reviews/") and path.endswith("/comments"):
                review_id = int(path.split("/")[-2])
                return [row for row in self.inline if row.get("pull_request_review_id") == review_id]
            if path == "/16/reviewers":
                return self.reviews
            if path == "/issues/16/comments":
                return self.request_notes
            if path == "/pulls/16/comments":
                return self.inline
            if path == "/16/notes":
                return [*reversed(self.inline), *reversed(self.request_notes)]
            if path == "/16/discussions":
                return self.discussions
            self.assertEqual(path, "/issues/16/events")
            return []

        self.p.api.side_effect = review_api
        self.p.pages.side_effect = pages
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(self.solve.call_count, 1)
        self.assertEqual(self.review.call_count, 1)

    def follow_inline(self, provider):
        # Run the real listener/session boundary with a disposable broker.
        self.enterContext(patch.object(paths, "DATA", worker.DATA))
        self.enterContext(patch.object(Path, "home", return_value=worker.DATA))
        (worker.DATA / ".codex").mkdir()
        (worker.DATA / ".codex" / "auth.json").write_text("{}")
        broker = self.enterContext(patch.object(checks, "BROKER"))
        sessions = []

        def request(raw, files, **kwargs):
            with os.fdopen(files[1], "rb", closefd=False) as stream:
                payload = json.load(stream)
            old = payload["_session"]["checkpoint"]
            if "repair" in payload:
                self.assertEqual(old, sessions[0])
            else:
                self.assertIsNone(old)
            sessions.append(checkpoint(old))
            result = dict(self.solve.return_value, _checkpoint=sessions[-1])
            os.write(files[3], json.dumps(result).encode())
            return raw

        def run(project, repo, head, payload, **kwargs):
            with tempfile.TemporaryFile() as pack:
                return agent.solve(project.id, head, None, pack, payload, before_send=kwargs["before_send"])

        broker.request.side_effect = request
        self.solve.side_effect = run
        self.feedback_ready(provider)
        root = 71 if self.github else "thread71"
        note = {
            "id": 71, self.author: BOT, "body": "空输入会越界", "path": "app.py", "line": 2,
            "updated_at": "2026-05-01T01:02:03Z",
        }
        if not self.github:
            note.update(type="DiffNote", position={"new_path": "app.py", "new_line": 2})
            self.discussions.append({"id": root, "notes": [note]})
        self.inline.append(note)
        self.threads[root] = []

        def reply(number, bot_id, body, guard, *, root, finding, with_note_id=False):
            guard()
            self.threads[root].append(body)
            ident = 71 + len(self.threads[root])
            self.inline.append({"id": ident, self.author: BOT, "body": body, "type": "DiscussionNote"})
            return (root, ident) if with_note_id else ident

        self.p.discuss.side_effect = reply
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(sessions[0]["name"], sessions[1]["name"])
        payload = self.solve.call_args.args[3]
        self.assertEqual(payload["issue_number"], self.solve.call_args_list[0].args[3]["issue_number"])
        self.assertEqual(payload["base_sha"], FIRST)
        item = payload["repair"]["findings"]["F1"]
        self.assertEqual((item["file"], item["line"], item["detail"]), ("app.py", 2, note["body"]))
        self.assertEqual(self.append.call_count, 1)
        self.assertIn("开发回复 F1", self.threads[root][0])
        self.assertIn("新增边界测试", self.threads[root][0])
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.review.return_value = verdict(finding("空输入", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.review.call_args.kwargs["session"], (self.p.id, "review", "16"))
        self.assertEqual(self.review.call_args.kwargs["revision"], SECOND)
        self.assertIn("新增边界测试", self.review.call_args.args[0])
        self.assertIn("独立审查 F1", self.threads[root][1])
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("待人工合并", notes[-1]["body"])
        self.p.pages.reset_mock()
        self.tick(queued=False)
        self.assertEqual(self.solve.call_count, 2)
        self.assertEqual(self.review.call_count, 2)
        calls = [call.args[0] for call in self.p.pages.call_args_list]
        if self.github:
            self.assertIn("/pulls/16/comments?since=2026-05-01T01:02:02Z", calls)
        else:
            self.assertNotIn("/16/discussions", calls)

    def test_github_same_account_inline_after_ready(self):
        self.follow_inline("github")

    def test_gitlab_same_account_inline_after_ready(self):
        self.follow_inline("gitlab")

    def test_github_reply_without_patch_requires_independent_confirmation(self):
        self.feedback_ready()
        self.inline.append({"id": 45, "body": "空数组也会失败吗", "in_reply_to_id": 11})
        self.threads[11] = []
        api = self.p.api.side_effect

        def get(path, *args):
            if path == "/pulls/comments/11":
                return {"id": 11, "body": "校验数组长度", "path": "app.py"}
            return api(path, *args)

        self.p.api.side_effect = get
        self.solve.return_value = solve("F1", decision="dispute")
        self.assertEqual(self.tick(), "review")
        self.assertIn("校验数组长度", str(self.solve.call_args.args[3]["repair"]["findings"]))
        self.assertIn("异议", self.threads[11][0])
        self.append.assert_not_called()
        self.review.return_value = verdict(finding("已检查", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.review.call_args.kwargs["revision"], FIRST)
        self.tick(queued=False)

    def test_gitlab_reply_retries_missing_thread_and_preserves_parent(self):
        self.feedback_ready("gitlab")
        reply = {"id": 50, "body": "空输入仍有问题", "type": "DiscussionNote"}
        self.inline.append(reply)
        self.assertEqual(self.tick(), "sync")
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.assertNotIn("note-50", self.state()["feedback"]["versions"])
        self.discussions.append({"id": "abc", "notes": [{"id": 45, "body": "检查边界"}, reply]})
        self.threads["abc"] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("检查边界", str(self.solve.call_args.args[3]["repair"]["findings"]))
        self.assertIn("开发回复 F1", self.threads["abc"][0])

    def test_read_failure_after_changed_page_cannot_hide_new_feedback(self):
        self.feedback_ready("gitlab")
        self.inline.extend({"id": i, "body": "LGTM", "updated_at": "2026-01-01T02:00:00Z"}
                           for i in range(110, 130))
        self.tick(queued=False)
        pages = self.p.pages.side_effect
        reads = 0

        def reread():
            yield dict(self.inline[-1], body="请检查长度")
            self.fail("must stop as soon as the first row changed")

        def broken(endpoint, **kwargs):
            nonlocal reads
            if endpoint.startswith("/16/notes"):
                reads += 1
                if reads == 2:
                    return reread()
                if reads >= 3:
                    raise TimeoutError
            return pages(endpoint, **kwargs)

        self.p.pages.side_effect = broken
        self.assertEqual(self.tick(), "sync")
        self.assertFalse(self.state()["findings"])
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.p.pages.side_effect = pages
        self.inline[-1]["body"] = "请检查长度"
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "请检查长度")

    def test_gitlab_partial_feedback_revokes_both_notices_before_retry(self):
        self.feedback_ready("gitlab")
        note = {"id": 51, "type": "DiffNote", "body": "负数越界", "updated_at": "2026-05-01T01:02:03Z"}
        self.post(self.request_notes, "缺少空输入检查")
        self.inline.append(note)
        self.assertEqual(self.tick(), "sync")
        self.assertFalse(self.state()["findings"])
        self.assertNotIn("notes", self.state()["feedback"])
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.discussions.append({"id": "abc", "notes": [note]})
        self.threads["abc"] = []
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        self.assertEqual({f["detail"] for f in self.state()["findings"].values()},
                         {"缺少空输入检查", "负数越界"})
        self.assertEqual(len(self.threads["abc"]), 1)

    def test_gitlab_failed_review_sync_can_be_saved_and_retried(self):
        self.feedback_ready("gitlab")
        self.post(self.request_notes, "检查空值")
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        before = self.state()
        self.post(self.request_notes, "缺少长度检查")
        note = {"id": 51, "type": "DiffNote", "body": "负数仍会越界", "updated_at": "2026-05-01T01:02:03Z"}
        self.inline.append(note)
        turn = cycle.Turn(self.p, "15", worker.load_state(self.p)["issues"]["15"])
        with self.assertRaisesRegex(ValueError, "missing discussion"):
            turn.discover()
        turn.save()
        self.assertEqual(self.state(), before)

        self.discussions.append({"id": "abc", "notes": [note]})
        self.threads["abc"] = []
        self.solve.return_value = solve("F2", "F3")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(set(self.solve.call_args.args[3]["repair"]["findings"]), {"F2", "F3"})
        self.assertIn("开发回复 F3", self.threads["abc"][0])

    def test_legacy_baseline_reactions_and_edited_shared_account_comment(self):
        self.feedback_ready()
        worker.update_state(self.p, lambda s: s["issues"]["15"]["cycle"].pop("feedback"))
        self.post(self.request_notes, "历史问题")
        self.tick(queued=False)
        self.reviews.extend([
            {"id": 1, "state": "APPROVED", "body": "LGTM 👍"},
            {"id": 2, "state": "COMMENTED", "body": ""},
            {"id": 3, "state": "PENDING", "body": "草稿问题"},
        ])
        for body in ("通过，谢谢！", "👍", "+1", "Looks good to me!", "已解决"):
            self.post(self.request_notes, body)
        self.inline.append({"id": 21, "internal": True, "body": "内部消息"})
        self.tick(queued=False)
        self.p.token = "synthetic-private-value"
        self.request_notes[1]["body"] = "还缺少失败测试 " + self.p.token
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertNotIn(self.p.token, str(self.state()))
        self.assertIn("还缺少失败测试", str(self.solve.call_args.args[3]))
        self.assertIn("回应 comment-2", self.request_notes[-1]["body"])

    def test_change_requests_and_round_limit_do_not_bypass_pause(self):
        self.feedback_ready("gitlab", issue_repair_rounds=0)
        self.reviews.append({"user": {"id": 9}, "state": "requested_changes"})
        self.assertEqual(self.tick(), "paused")
        self.assertIn("轮次上限", self.issue_notes[-1]["body"])
        self.post(self.request_notes, "继续修复")
        self.tick(queued=False)
        self.assertEqual(self.solve.call_count, 1)

    def test_zero_rounds_allows_authorized_review_of_manual_fix(self):
        self.feedback_ready("gitlab", issue_repair_rounds=0)
        self.post(self.request_notes, "空输入越界")
        source = f"note-{self.request_notes[-1]['id']}"
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.state()["feedback_pending"], ["F1"])
        self.set_head(SECOND)
        self.p.is_trusted_commenter.side_effect = lambda note, bot_id: note["author"]["id"] == 8
        self.post(self.issue_notes, "继续修复", {"id": 9})
        self.assertEqual(self.tick(), "paused")
        self.review.assert_called_once()
        self.request_notes[1]["body"] = "空输入越界，检查空数组"
        self.post(self.issue_notes, "继续修复\n已手动补充检查", {"id": 8})
        self.review.return_value = verdict(finding("边界", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.review.call_args.kwargs["revision"], SECOND)
        for text in ("空输入越界，检查空数组", "已手动补充检查"):
            self.assertIn(text, self.review.call_args.args[0])
        self.assertEqual(list(self.state()["findings"]), ["F1"])
        self.assertIn(f"回应 {source}", self.request_notes[-2]["body"])
        self.assertFalse(self.state().get("feedback_pending"))
        self.assertEqual(self.state()["round"], 0)
        self.solve.assert_called_once()
        self.append.assert_not_called()
        self.tick(queued=False)

    def test_zero_rounds_unresolved_manual_fix_stays_paused(self):
        self.feedback_ready(issue_repair_rounds=0)
        self.inline.append({"id": 71, "body": "空输入越界"})
        self.threads[71] = []
        self.assertEqual(self.tick(), "paused")
        self.p.is_trusted_commenter.return_value = True
        self.post(self.issue_notes, "继续修复", {"id": 8})
        self.review.return_value = verdict(finding("边界", "F1", "unchanged"))
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.review.call_count, 2)
        self.assertIn("待处理", self.threads[71][0])
        self.assertIn("轮次上限", self.issue_notes[-1]["body"])
        self.solve.assert_called_once()
        self.append.assert_not_called()
        self.tick(queued=False)

    def test_github_review_tail_and_empty_change_request(self):
        self.feedback_ready()
        self.reviews.extend({"id": n, "state": "APPROVED"} for n in range(1, 103))
        self.tick(queued=False)
        self.assertEqual(self.state()["feedback"]["review_page"], 2)
        self.reviews.append({"id": 105, "state": "CHANGES_REQUESTED", "body": ""})
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("回应 review-105", self.request_notes[-1]["body"])

    def test_github_rotates_older_reviews_for_body_edits(self):
        self.feedback_ready()
        self.reviews.extend({"id": n, "state": "COMMENTED", "body": ""} for n in range(1, 204))
        self.tick(queued=False)
        self.assertEqual(self.state()["feedback"]["review_page"], 3)
        self.reviews[100]["body"] = "负数也会越界"
        self.tick(queued=False)  # Only the first historical page and the tail.
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.solve.call_args.args[2], FIRST)
        self.assertIn("回应 review-101", self.request_notes[-1]["body"])
        self.assertEqual(self.state()["feedback"]["review_page"], 3)

    def test_github_draft_inline_waits_for_review_submission(self):
        self.feedback_ready()
        self.reviews.append({"id": 24, "state": "PENDING"})
        self.inline.append({
            "id": 75, "body": "检查空输入", "pull_request_review_id": 24,
            "updated_at": "2026-05-01T01:02:03Z",
        })
        self.inline.append({"id": 76, "body": "LGTM", "updated_at": "2026-05-02T01:02:03Z"})
        self.tick(queued=False)
        self.assertEqual(self.state()["feedback"]["inline"], "2026-05-02T01:02:03Z")
        pages = self.p.pages.side_effect

        def incremental(endpoint, **kw):
            if endpoint.startswith("/pulls/16/comments"):
                self.assertIn("?since=2026-05-02T01:02:02Z", endpoint)
                return self.inline[1:]
            return pages(endpoint, **kw)

        self.p.pages.side_effect = incremental
        self.tick(queued=False)
        self.reviews[0]["state"] = "COMMENTED"
        self.threads[75] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("开发回复 F1", self.threads[75][0])

    def test_github_unseen_draft_submitted_before_merge_notice(self):
        self.feedback_ready()
        self.inline.append({"id": 76, "body": "LGTM", "updated_at": "2026-05-02T01:02:03Z"})
        self.tick(queued=False)
        self.set_head(SECOND)
        pages = self.p.pages.side_effect

        def incremental(endpoint, **kw):
            if endpoint.startswith("/pulls/16/comments"):
                self.assertIn("?since=2026-05-02T01:02:02Z", endpoint)
                return self.inline[:1]
            return pages(endpoint, **kw)

        def submit(*args, **kw):
            self.reviews.append({"id": 25, "state": "COMMENTED", "body": "", "user": {"id": 9}})
            self.inline.append({
                "id": 75, "body": "缺少空输入检查", "pull_request_review_id": 25,
                "updated_at": "2026-05-01T01:02:03Z",
            })
            return verdict(decision="approve")

        self.p.pages.side_effect = incremental
        self.review.side_effect = submit
        self.assertEqual(self.tick(), "repair")
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
            self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in notes))
        self.threads[75] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("开发回复 F1", self.threads[75][0])
        self.review.side_effect = None
        self.review.return_value = verdict(finding("空输入", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        reads = [call.args[0] for call in self.p.pages.call_args_list]
        self.assertEqual(reads.count("/pulls/16/reviews/25/comments"), 1)

    def test_gitlab_thread_version_must_match_notes_before_advancing(self):
        self.feedback_ready("gitlab")
        before = self.state()
        note = {"id": 51, "type": "DiffNote", "body": "旧意见", "updated_at": "2026-05-01T01:02:03Z"}
        self.inline.append(note)
        self.discussions.append({"id": "abc", "notes": [dict(note)]})
        self.threads["abc"] = []
        for notes, thread in (("旧意见", "新意见"), ("新意见", "旧意见")):
            note["body"] = notes
            self.discussions[0]["notes"][0]["body"] = thread
            self.assertEqual(self.tick(), "sync")
            self.assertEqual(self.state()["feedback"].get("notes"), before["feedback"].get("notes"))
            self.assertNotIn("note-51", self.state()["feedback"]["versions"])
            self.assertFalse(self.state()["findings"])
            self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        self.discussions[0]["notes"][0]["body"] = "新意见"
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "新意见")
        self.review.return_value = verdict(finding("边界", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_thanks_alone_does_not_wake_but_followup_problem_does(self):
        self.feedback_ready()
        thanks = (
            "LGTM, thanks for the fix!", "LGTM, thanks for the fixes!", "Thank you very much!",
            "Thank you  very much!", "thanks\nfor the fixes", "非常感谢！",
            "LGTM — thanks for the fix!", "LGTM: thanks for the fix!", "🙇‍♂️", "🙇🏽‍♀️",
            "LGTM - thanks for the fix!", "**LGTM**", "*LGTM* – __thanks__!", "- **感谢修复**",
            "* LGTM", "+ LGTM", ":clap:", ":pray:", "LGTM !🎉!", "谢谢！:pray:！",
            "🆒", "🆗 🆒", "LGTM, thanks for the quick fix!", "Thank you for your quick fixes!",
            "LGTM !:heart_with_arrow:!", "LGTM :clap: :arrow_right: :pray:",
        )
        for body in (*thanks, "Thank you for fixing this.", "感谢修复！", "Thanks so much for the updates."):
            self.post(self.request_notes, body)
        self.tick(queued=False)
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        for prefix in thanks:
            self.post(self.request_notes, prefix + " Empty inputs still crash.")
        self.solve.return_value = solve(*(f"F{i}" for i in range(1, len(thanks) + 1)))
        self.assertEqual(self.tick(), "review")
        self.assertEqual(len(self.state()["findings"]), len(thanks))
        for item in self.state()["findings"].values():
            self.assertIn("still crash", item["detail"])

    def test_han_phrases_tolerate_decorations_at_every_boundary(self):
        self.feedback_ready()
        for phrase in ("感谢修复", "非常感谢您的修改", "谢谢你更新", "辛苦了", "没有问题", "已解决"):
            for mark in (" ", "\n", "🙏", " 🙇🏽‍♀️ ", ":pray:", "，", "🎉\n"):
                for i in range(len(phrase) + 1):
                    decorated = phrase[:i] + mark + phrase[i:] + "！"
                    self.assertTrue(feedback.acknowledgement(decorated), decorated)
                    for problem in ("但越界了", " -1 ➜ +1", " `==`", " missing tests"):
                        self.assertFalse(feedback.acknowledgement(decorated + problem))
        for body in ("感谢🙏修复！", "非常**感谢**您的修复", "谢谢:pray:你", "LGTM 👍 谢谢修改"):
            self.post(self.request_notes, body)
        self.tick(queued=False)
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        self.post(self.request_notes, "感谢🙏修复！但负数还会出错")
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("负数还会出错", self.state()["findings"]["F1"]["detail"])

    def test_long_reply_and_original_reach_developer_without_losing_tail(self):
        self.feedback_ready()
        parent = {"id": 71, "body": "logs\n" * 900 + "原问题在空数组"}
        api = self.p.api.side_effect
        self.p.api.side_effect = lambda path, *args: parent if path == "/pulls/comments/71" else api(path, *args)
        self.threads[71] = []
        body = "logs\n" * 1100 + "另请修复越界并验证"
        self.inline.append({"id": 72, "in_reply_to_id": 71, "body": body})
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        detail = self.solve.call_args.args[3]["repair"]["findings"]["F1"]["detail"]
        self.assertIn(body, detail)
        self.assertIn(parent["body"], detail)
        self.assertEqual(len(self.threads[71]), 1)

    def test_feedback_over_budget_pauses_atomically_until_edited_and_resumed(self):
        self.feedback_ready("gitlab")
        old = self.state()["feedback"]["versions"]
        self.post(self.request_notes, "日志" * 7000 + "核对负数")
        long_note = self.request_notes[-1]
        self.post(self.request_notes, "日志" * 7000 + "核对空输入")
        self.assertEqual(self.tick(), "paused")
        self.assertIn("暂缓合并", self.request_notes[-1]["body"])
        self.assertIn("过长", self.issue_notes[-1]["body"])
        self.assertNotIn("日志", self.issue_notes[-1]["body"])
        self.assertFalse(self.state()["findings"])
        self.assertTrue(old.items() <= self.state()["feedback"]["versions"].items())
        self.assertNotIn(f"note-{long_note['id']}", self.state()["feedback"]["versions"])
        self.tick(queued=False)
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        long_note["body"] = "核对负数"
        self.p.is_trusted_commenter.return_value = True
        self.post(self.issue_notes, "继续修复", {"id": 9})
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        details = [v["detail"] for v in self.solve.call_args.args[3]["repair"]["findings"].values()]
        self.assertCountEqual(details, ["核对负数", "日志" * 7000 + "核对空输入"])

    def test_symbol_replacement(self):
        self.feedback_ready()
        self.assertTrue(feedback.acknowledgement("👍！🎉！"))
        suggestions = (
            "* :arrow_right: ?", "+ ➡️ !", "- :arrow_right: ?", "* :arrow_right: ?，谢谢",
            "! :arrow_right: !!", ": ➜ ::", "? ➡️ ??", "👍 !! :arrow_left: !",
            "! :arrow_right: !!，谢谢", "感谢，!! :arrow_left: !", "LGTM, ?:arrow_right:??,thanks",
        )
        for i, op in enumerate(suggestions, 81):
            self.inline.append({"id": i, "body": op, "path": "app.py", "line": 2})
            self.threads[i] = []
        self.solve.return_value = solve(*(f"F{i}" for i in range(1, len(suggestions) + 1)))
        self.assertEqual(self.tick(), "review")
        self.assertCountEqual([f["detail"] for f in self.state()["findings"].values()],
                              [item["body"] for item in self.inline])
        for thread in self.threads.values():
            self.assertEqual(len(thread), 1)

    def queue_feedback(self, provider):
        self.feedback_ready(provider)
        self.post(self.request_notes, "日志" * 6800)
        worker.scan(self.p)
        self.assertEqual(self.state()["feedback_pending"], ["F1"])

    def test_pending_feedback_budget(self):
        self.queue_feedback("github")
        self.post(self.request_notes, "日志" * 6800 + "另一个问题")
        ref = f"comment-{self.request_notes[-1]['id']}"
        self.assertEqual(self.tick(), "paused")
        self.assertNotIn(ref, self.state()["feedback"]["versions"])
        self.assertEqual(self.state()["feedback_pending"], ["F1"])
        self.assertEqual(self.solve.call_count, 1)

    def resume_shortened_feedback(self, provider):
        self.feedback_ready(provider)
        self.post(self.request_notes, "x" * feedback.MAX_FEEDBACK_BYTES)
        original = self.request_notes[-1]
        worker.scan(self.p)
        self.assertEqual(self.state()["feedback_pending"], ["F1"])
        source = self.state()["sources"]["F1"]
        self.post(self.request_notes, "还要检查负数")
        self.assertEqual(self.tick(), "paused")
        self.solve.assert_called_once()
        original["body"] = "检查空输入"
        self.p.is_trusted_commenter.return_value = True
        self.post(self.issue_notes, "继续修复", {"id": 8})
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        items = self.solve.call_args.args[3]["repair"]["findings"]
        self.assertEqual({k: v["detail"] for k, v in items.items()}, {"F1": "检查空输入", "F2": "还要检查负数"})
        self.assertEqual(self.state()["sources"]["F1"], source)
        self.assertEqual(self.state()["feedback"]["versions"][source], feedback.version(original["body"]))
        for ref in self.state()["sources"].values():
            self.assertEqual(sum(f"回应 {ref}" in note["body"] for note in self.request_notes), 1)
        self.review.return_value = verdict(
            finding("空输入", "F1", "fixed"), finding("负数", "F2", "fixed"), decision="approve"
        )
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)

    def test_github_shortened_pending_comment_releases_budget(self):
        self.resume_shortened_feedback("github")

    def test_gitlab_shortened_pending_comment_read_after_new_note_releases_budget(self):
        self.resume_shortened_feedback("gitlab")

    def test_shortened_queued_review_outside_rotating_page_releases_budget(self):
        self.feedback_ready()
        self.reviews.extend({"id": n, "state": "COMMENTED", "body": ""} for n in range(1, 204))
        self.tick(queued=False)
        original = self.reviews[0]
        original["body"] = "x" * feedback.MAX_FEEDBACK_BYTES
        worker.scan(self.p)
        self.assertEqual(self.state()["feedback"]["review_recheck"], 2)
        self.assertEqual(self.state()["sources"], {"F1": "review-1"})
        self.post(self.request_notes, "核对负数")
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.state()["feedback"]["review_recheck"], 2)
        original["body"] = "检查空输入"
        self.p.is_trusted_commenter.return_value = True
        self.post(self.issue_notes, "继续修复", {"id": 8})
        self.p.api.reset_mock()
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        self.p.api.assert_any_call("/pulls/16/reviews/1")
        items = self.solve.call_args.args[3]["repair"]["findings"]
        self.assertEqual({k: v["detail"] for k, v in items.items()}, {"F1": "检查空输入", "F2": "核对负数"})
        self.assertEqual(sum("回应 review-1" in n["body"] for n in self.request_notes), 1)

    def resume_shortened_parent(self, provider):
        self.feedback_ready(provider)
        parent = {"id": 71, "body": "x" * 50000 + "原文末尾"}
        reply = {"id": 72, "body": "核对空数组", "type": "DiscussionNote", "in_reply_to_id": 71}
        root = 71 if self.github else "thread71"
        self.threads[root] = []
        api = self.p.api.side_effect

        def get(path, *args):
            if path == "/pulls/comments/71":
                return parent
            if path == "/pulls/comments/72":
                return reply
            return api(path, *args)

        self.p.api.side_effect = get
        self.discussions.append({"id": root, "notes": [parent, reply]})
        self.inline.append(reply)
        worker.scan(self.p)
        self.assertIn("原文末尾", self.state()["findings"]["F1"]["detail"])
        self.assertFalse(feedback.sync(self.p, 16, self.state()))
        self.inline.clear()  # The reply predates the next incremental page.
        self.post(self.request_notes, "y" * 20000)
        self.assertEqual(self.tick(), "paused")
        self.solve.assert_called_once()
        parent["body"] = "精简后的原讨论"
        self.p.is_trusted_commenter.return_value = True
        self.post(self.issue_notes, "继续修复", {"id": 8})
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        items = self.solve.call_args.args[3]["repair"]["findings"]
        self.assertEqual(items["F1"]["detail"], "核对空数组\n讨论原文：精简后的原讨论")
        self.assertEqual(items["F2"]["detail"], "y" * 20000)
        self.assertEqual(len(self.threads[root]), 1)
        self.assertIn("开发回复 F1", self.threads[root][0])

    def test_github_shortened_parent_releases_queued_reply_budget(self):
        self.resume_shortened_parent("github")

    def test_gitlab_shortened_parent_releases_queued_reply_budget(self):
        self.resume_shortened_parent("gitlab")

    def test_withdrawn_feedback_restores_previous_pass_without_models(self):
        self.queue_feedback("github")
        self.request_notes[-1]["body"] = "LGTM"
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        for field in ("feedback_pending", "findings", "sources"):
            self.assertFalse(self.state().get(field))
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        self.append.assert_not_called()
        for notes in self.issue_notes, self.request_notes:
            self.assertIn("待人工合并", notes[-1]["body"])

    def test_withdrawn_thread_frees_budget_and_keeps_other_ids(self):
        self.feedback_ready("gitlab")
        note = {"id": 71, "body": "x" * 50000, "type": "DiffNote"}
        self.inline.append(note)
        self.discussions.append({"id": "thread71", "notes": [note]})
        other = {"id": 72, "body": "核对空数组", "type": "DiffNote"}
        self.inline.append(other)
        self.discussions.append({"id": "thread72", "notes": [other]})
        self.threads["thread72"] = []
        worker.scan(self.p)
        self.assertEqual(self.state()["threads"], {"F1": "thread71", "F2": "thread72"})
        note["body"] = "谢谢"
        self.post(self.request_notes, "y" * 20000)
        self.solve.return_value = solve("F2", "F3")
        self.assertEqual(self.tick(), "review")
        items = self.solve.call_args.args[3]["repair"]["findings"]
        self.assertEqual(set(items), {"F2", "F3"})
        self.assertEqual(items["F2"]["detail"], "核对空数组")
        self.assertEqual(self.state()["threads"], {"F2": "thread72"})
        self.review.return_value = verdict(finding("新的独立问题"))
        self.assertEqual(self.tick(), "repair")
        self.assertEqual(set(self.state()["findings"]), {"F2", "F3", "F4"})

    def test_withdrawal_during_followup_still_reviews_prior_repair(self):
        self.feedback_ready()
        self.post(self.request_notes, "核对空输入")
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.post(self.request_notes, "核对负数")
        note = self.request_notes[-1]
        self.assertTrue(cycle.Turn(self.p, "15", worker.load_state(self.p)["issues"]["15"]).discover())
        note["body"] = "LGTM"
        self.review.return_value = verdict(finding("空输入", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual((self.solve.call_count, self.review.call_count), (2, 2))
        self.assertEqual(list(self.state()["findings"]), ["F1"])

    def test_legacy_pending_versions_of_one_source_all_count_toward_budget(self):
        self.queue_feedback("github")

        def previous_version(state):
            c = state["issues"]["15"]["cycle"]
            c["findings"]["F2"] = dict(c["findings"]["F1"], id="F2", detail="x" * 20000)
            c["sources"]["F2"] = c["sources"]["F1"]
            c["feedback_pending"].append("F2")

        worker.update_state(self.p, previous_version)
        self.post(self.request_notes, "y" * 5000)
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.state()["feedback_pending"], ["F1", "F2"])
        self.solve.assert_called_once()

    def test_edit_after_development_is_a_new_finding(self):
        self.feedback_ready()
        self.post(self.request_notes, "检查空输入")
        original = self.request_notes[-1]
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        original["body"] = "还要检查负数"
        self.solve.return_value = solve("F2")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(list(self.solve.call_args.args[3]["repair"]["findings"]), ["F2"])
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "检查空输入")
        self.assertEqual(self.state()["findings"]["F2"]["detail"], "还要检查负数")

    def test_resume_pending_feedback(self):
        self.queue_feedback("gitlab")
        self.post(self.request_notes, "x" * 70000)
        oversized = self.request_notes[-1]
        self.assertEqual(self.tick(), "paused")
        self.request_notes.remove(oversized)
        self.post(self.issue_notes, "继续修复", {"id": 9})
        self.p.is_trusted_commenter.return_value = True
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.review.call_count, 1)
        self.assertEqual(list(self.solve.call_args.args[3]["repair"]["findings"]), ["F1"])
        self.assertEqual(sum("开发回复 F1" in n["body"] for n in self.request_notes), 1)

    def test_exhausted_issue_notice_does_not_drop_request_hold(self):
        self.feedback_ready(issue_retry_limit=0)
        self.post(self.request_notes, "x" * 70000)
        self.p.post_issue_comment.reset_mock()
        self.p.post_issue_comment.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "paused")
        self.assertEqual([n[0] for n in self.state()["outbox"]], ["request"])
        self.assertEqual(self.tick(), "paused")
        self.tick(queued=False)
        self.p.post_issue_comment.assert_called_once()
        self.assertEqual(sum("暂缓合并" in n["body"] for n in self.request_notes), 1)
        self.assertFalse(self.state()["outbox"])

    def test_unreadable_issue_does_not_block_request_hold_or_allow_early_resume(self):
        self.feedback_ready("gitlab", issue_retry_limit=0)
        self.post(self.request_notes, "x" * 70000)
        self.p.issue_comments.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.tick(), "paused")
        self.assertIn("暂缓合并", self.request_notes[-1]["body"])
        self.assertEqual([n[0] for n in self.state()["outbox"]], ["issue"])
        self.assertIsNone(self.state()["watermark"])
        self.post(self.issue_notes, "继续修复", {"id": 9})
        self.p.issue_comments.side_effect = None
        with patch("menderbug.issues.cycle.time.time", return_value=self.state()["retry_after"] + 1):
            self.assertEqual(self.tick(), "paused")
        self.assertIn("过长", self.issue_notes[-1]["body"])
        self.assertFalse(self.state()["outbox"])
        self.solve.assert_called_once()

    def test_hold_survives_revision(self):
        self.feedback_ready()
        self.post(self.request_notes, "x" * 70000)
        publish = self.p.post_request_comment.side_effect
        self.p.post_request_comment.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(self.state()["outbox"][0][0], "request")
        self.set_head(SECOND)
        self.p.post_request_comment.side_effect = publish
        self.assertEqual(self.tick(), "paused")
        self.assertIn("暂缓合并", self.request_notes[-1]["body"][:100])
        self.assertFalse(self.state()["outbox"])
        self.tick(queued=False)

    def test_lost_hold_receipt_keeps_original_body_across_revisions(self):
        self.feedback_ready("gitlab")
        self.post(self.request_notes, "x" * 70000)
        publish = self.p.post_request_comment.side_effect

        def lost(*args, **kwargs):
            publish(*args, **kwargs)
            raise TimeoutError()

        self.p.post_request_comment.side_effect = lost
        self.assertEqual(self.tick(), "paused")
        self.p.post_request_comment.side_effect = publish
        self.set_head(SECOND)
        self.assertEqual(self.tick(), "paused")
        self.assertEqual(sum("暂缓合并" in n["body"] for n in self.request_notes), 1)
        self.assertFalse(self.state()["outbox"])

    def test_feedback_budget_includes_full_redacted_utf8_at_exact_limit(self):
        self.feedback_ready()
        prefix = "输入越界\n"
        suffix = "\n[REDACTED]\n请核实末尾"
        size = feedback.MAX_FEEDBACK_BYTES - len((prefix + suffix).encode("utf-8"))
        expected = prefix + "x" * size + suffix
        self.post(self.request_notes, expected.replace("[REDACTED]", "password=example-private-value"))
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        detail = self.solve.call_args.args[3]["repair"]["findings"]["F1"]["detail"]
        self.assertEqual(detail, expected)
        self.assertNotIn("example-private-value", str(self.state()))

    def test_oversized_review_during_development_cannot_fall_through_to_repair(self):
        self.feedback_ready()
        self.set_head(SECOND)
        self.review.return_value = verdict(finding("边界"))
        self.assertEqual(self.tick(), "repair")
        self.reviews.append({"id": 92, "state": "CHANGES_REQUESTED", "body": "x" * 70000})
        self.assertEqual(self.tick(), "paused")
        self.assertIn("review-92", self.issue_notes[-1]["body"])
        self.assertNotIn("review-92", self.state()["feedback"]["versions"])
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 2))

    def test_oversized_note_during_review_cancels_both_merge_notices(self):
        self.feedback_ready()
        self.set_head(SECOND)

        def approve(*args, **kwargs):
            self.inline.append({"id": 81, "body": "问" * 22000})
            return verdict(decision="approve")

        self.review.side_effect = approve
        self.assertEqual(self.tick(), "paused")
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
            self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in notes))
        self.assertNotIn("inline-81", self.state()["feedback"]["versions"])
        self.tick(queued=False)

    def test_formatting_does_not_change_the_meaning_of_feedback(self):
        for text in ("LGTM", "Thanks for the fixes", "辛苦了", "🙇‍♂️", ":clap:", ":pray:", "👍！"):
            for decoration in ("{}", "* {}", "+ {}", "- {}", "1. {}", "**{}**", "__{}__", "- [x] **{}**"):
                with self.subTest(text=text, decoration=decoration):
                    body = decoration.format(text)
                    self.assertTrue(feedback.acknowledgement(body))
                    for extra in ("输入为空时崩溃", "`>` → `>=`", "!= → ==", "check index 0"):
                        self.assertFalse(feedback.acknowledgement(body + "\n" + extra))
        for suggestion in ("+", "-", "*", "++", "!=", "::", ">>", "`ok`", "LGTM\n```suggestion\n>=\n```"):
            self.assertFalse(feedback.acknowledgement(suggestion))

    def test_inline_emphasis_composes_with_line_breaks_and_reactions(self):
        for phrase in ("感谢修复", "谢谢您的修改", "Thank you for the fixes", "Looks good to me"):
            words = phrase.split() if " " in phrase else list(phrase)
            for separator in ("\n", " 🙏\n", " :thumbs_up: ", " 🎉 "):
                for wrapper in ("**{}**", "__{}__", "- **_{}_**", "1. *{}*"):
                    text = wrapper.format(separator.join(words))
                    self.assertTrue(feedback.acknowledgement(text), text)
                    for problem in ("\n但仍然越界", " -1 ➜ +1", " `ok`", " fails on empty arrays"):
                        self.assertFalse(feedback.acknowledgement(text + problem), text + problem)

    def test_reactions_between_words_cannot_turn_operands_into_votes(self):
        self.feedback_ready()
        for words in ("Thanks for the fixes!", "Thank you very much!", "Looks good to me"):
            parts = words.split()
            for mark in ("🙏", "🎉", ":pray:", "🙇🏽‍♀️"):
                for i in range(len(parts) + 1):
                    decorated = " ".join([*parts[:i], mark, *parts[i:]])
                    self.assertTrue(feedback.acknowledgement(decorated), decorated)
                    self.assertFalse(feedback.acknowledgement(decorated + " Missing a test."))
        for body in ("+1", "-1", "👍 +1", "LGTM, +1", "Thanks 🙏 for the fixes!"):
            self.post(self.request_notes, body)
        self.tick(queued=False)
        for separator in ("➜", "→", "->", "➡️", "↦", "🔥", ":arrow_right:"):
            for left, right in (("-1", "+1"), ("+1", "-1"), ("1", "2"), ("0", "+1")):
                self.assertFalse(feedback.acknowledgement(f"{left} {separator} {right}"))
        self.inline.append({"id": 81, "body": "-1 ➜ +1", "path": "app.py", "line": 2})
        self.threads[81] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "-1 ➜ +1")
        self.assertIn("开发回复 F1", self.threads[81][0])

    def test_inline_operator_suggestions_wake_but_emoji_do_not(self):
        self.feedback_ready()
        self.inline.extend([
            {"id": 80, "body": "👍🏽 🎉 ❤️ 🚀"},
            {"id": 81, "body": "✅ 🙏 :+1:"},
        ])
        self.tick(queued=False)
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        suggestions = {82: "`>` → `>=`", 83: "!= → =="}
        for ident, body in suggestions.items():
            self.inline.append({"id": ident, "body": body, "path": "app.py", "line": 2})
            self.threads[ident] = []
        self.solve.return_value = solve("F1", "F2")
        self.assertEqual(self.tick(), "review")
        for key, ident in (("F1", 82), ("F2", 83)):
            self.assertEqual(self.state()["findings"][key]["detail"], suggestions[ident])
            self.assertIn(f"开发回复 {key}", self.threads[ident][0])

    def test_github_known_draft_submitted_during_last_inline_read(self):
        self.feedback_ready()
        self.reviews.append({"id": 34, "state": "PENDING"})
        self.tick(queued=False)
        self.assertEqual(self.state()["feedback"]["pending_reviews"], [34])
        self.set_head(SECOND)
        pages = self.p.pages.side_effect

        def submit(endpoint, **kw):
            latest = self.request_notes[-1]["body"]
            if (endpoint.startswith("/pulls/16/comments") and not self.inline
                    and "待人工合并" in latest and SECOND in latest):
                self.reviews[0]["state"] = "COMMENTED"
                self.inline.append({"id": 81, "body": "漏掉边界", "pull_request_review_id": 34})
            return pages(endpoint, **kw)

        self.p.pages.side_effect = submit
        self.assertEqual(self.tick(), "repair")
        self.assertEqual(self.state()["feedback"]["pending_reviews"], [])
        self.assertEqual(self.state()["threads"], {"F1": 81})
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in self.issue_notes))

    def test_github_inline_edit_during_review_backfill_defers_merge(self):
        self.feedback_ready()
        self.set_head(SECOND)
        pages = self.p.pages.side_effect

        def submit(*args, **kw):
            self.reviews.append({"id": 35, "state": "COMMENTED"})
            self.inline.append({"id": 82, "body": "LGTM", "pull_request_review_id": 35})
            return verdict(decision="approve")

        def edit(endpoint, **kw):
            if endpoint == "/pulls/16/reviews/35/comments":
                self.inline[0] = dict(self.inline[0], body="空输入会崩溃")
            return pages(endpoint, **kw)

        self.review.side_effect = submit
        self.p.pages.side_effect = edit
        self.tick()
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
            self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in notes))
        versions = self.state()["feedback"]["versions"]
        self.assertNotIn("inline-82", versions)
        self.assertNotIn("review-35", versions)
        self.threads[82] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "空输入会崩溃")
        self.assertEqual(len(self.threads[82]), 1)
        self.assertIn("开发回复 F1", self.threads[82][0])

    def test_github_page_edit_before_final_notice_revokes_approval(self):
        self.feedback_ready()
        self.set_head(SECOND)
        pages = self.p.pages.side_effect
        rows = [{"id": n, "body": "LGTM"} for n in range(120, 221)]
        edited = False

        def comments():
            nonlocal edited
            yield from rows[:100]
            edited = True
            rows[0] = {"id": 120, "body": "空输入会崩溃"}
            yield rows[-1]

        def read(endpoint, **kw):
            latest = self.request_notes[-1]["body"]
            if endpoint.startswith("/issues/16/comments") and "待人工合并" in latest and SECOND in latest:
                return comments()
            return pages(endpoint, **kw)

        self.p.pages.side_effect = read
        self.assertEqual(self.tick(), "repair")
        self.assertTrue(edited)
        self.assertEqual(self.state()["findings"]["F1"]["detail"], "空输入会崩溃")
        self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in self.issue_notes))
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])

    def test_github_late_inline_review_checked_before_issue_notice(self):
        self.feedback_ready()
        self.set_head(SECOND)
        pages, api = self.p.pages.side_effect, self.p.api.side_effect

        def late_inline(endpoint, **kw):
            latest = self.request_notes[-1]["body"]
            if (endpoint.startswith("/pulls/16/comments") and not self.inline
                    and "待人工合并" in latest and SECOND in latest):
                self.inline.append({"id": 81, "body": "漏掉边界", "pull_request_review_id": 33})
            return pages(endpoint, **kw)

        def lookup(path, *args):
            if path == "/pulls/16/reviews/33":
                return {"id": 33, "state": "COMMENTED"}
            return api(path, *args)

        self.p.pages.side_effect = late_inline
        self.p.api.side_effect = lookup
        self.assertEqual(self.tick(), "repair")
        self.assertEqual(self.state()["threads"]["F1"], 81)
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in self.issue_notes))

    def test_github_unavailable_review_lookup_revokes_previous_pass_and_recovers(self):
        self.feedback_ready()
        self.inline.append({"id": 87, "body": "边界条件不正确", "pull_request_review_id": 91})
        self.assertEqual(self.tick(), "sync")
        self.assertNotIn("inline-87", self.state()["feedback"]["versions"])
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        self.reviews.append({"id": 91, "state": "COMMENTED"})
        self.threads[87] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["threads"], {"F1": 87})
        self.assertEqual(len(self.threads[87]), 1)

    def test_repeated_page_shift_then_only_reactions_restores_without_model(self):
        self.feedback_ready()
        self.inline.extend({"id": i, "body": "👍"} for i in range(100, 215))
        pages = self.p.pages.side_effect

        def moving(endpoint, **kw):
            if endpoint.startswith("/pulls/16/comments"):
                self.inline.pop(0)
                return self.inline[:]
            return pages(endpoint, **kw)

        self.p.pages.side_effect = moving
        self.assertEqual(self.tick(), "sync")
        self.p.pages.side_effect = pages
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual((self.solve.call_count, self.review.call_count), (1, 1))
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-2]["body"])
            self.assertIn("待人工合并", notes[-1]["body"])

    def test_sync_hold_cannot_restore_approval_for_a_different_revision(self):
        self.feedback_ready()
        self.inline.append({"id": 87, "body": "边界条件", "pull_request_review_id": 91})
        self.assertEqual(self.tick(), "sync")
        self.inline.clear()
        self.set_head(SECOND)
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.review.call_args.kwargs["revision"], SECOND)

    def test_github_unconfirmed_inline_review_holds_both_notices(self):
        self.feedback_ready()
        self.set_head(SECOND)
        api = self.p.api.side_effect

        def unknown(path, *args):
            if path == "/pulls/16/reviews/33":
                return {"id": 33, "state": "UNKNOWN"}
            return api(path, *args)

        def late_review(*args, **kw):
            self.inline.append({"id": 81, "body": "漏掉边界", "pull_request_review_id": 33})
            return verdict(decision="approve")

        self.review.side_effect = late_review
        self.p.api.side_effect = unknown
        self.tick()
        for notes in self.request_notes, self.issue_notes:
            self.assertIn("暂缓合并", notes[-1]["body"])
        self.assertNotIn("inline-81", self.state()["feedback"]["versions"])
        self.reviews.append({"id": 33, "state": "COMMENTED"})
        self.threads[81] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertIn("开发回复 F1", self.threads[81][0])

    def test_github_restart_at_first_thread_receipt_does_not_reply_to_itself(self):
        self.create()
        self.review.return_value = verdict(finding("边界"))
        self.p.discuss.side_effect = GitHubProject.discuss.__get__(self.p)
        notes = []
        api = self.p.api.side_effect

        def comments(path, *args):
            if path == "/pulls/16/comments":
                data, method = args
                self.assertEqual(method, "POST")
                note = dict(data, id=len(notes) + 1, user=BOT)
                if "in_reply_to" in data:
                    note["in_reply_to_id"] = data["in_reply_to"]
                notes.append(note)
                return note
            if path.startswith("/pulls/comments/"):
                return notes[int(path.split("/")[-1]) - 1]
            return api(path, *args)

        self.p.pages.side_effect = lambda path, **kw: notes if path == "/pulls/16/comments" else []
        self.p.api.side_effect = comments
        save = worker._save_issue_record

        def interrupt(project, iid, rec):
            save(project, iid, rec)
            if rec["cycle"]["threads"]:
                raise cycle.Stale

        with patch.object(worker, "_save_issue_record", side_effect=interrupt):
            self.assertEqual(self.tick(), "repair")
        self.assertEqual(self.state()["threads"], {"F1": 1})
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(sum("独立审查 F1" in n["body"] for n in notes), 1)
        self.assertIn("开发回复 F1", notes[-1]["body"])
        self.assertEqual(notes[-1]["in_reply_to_id"], 1)

    def test_lost_reply_survives_head_change_and_shared_account_feedback(self):
        self.feedback_ready()
        self.post(self.request_notes, "边界问题")
        self.solve.return_value = solve("F1")
        post = self.p.post_request_comment.side_effect

        def lost(iid, body, **kwargs):
            result = post(iid, body, **kwargs)
            if "开发回复" in body:
                raise Failure("response_lost")
            return result

        self.p.post_request_comment.side_effect = lost
        self.assertEqual(self.tick(), "review")
        reply = self.request_notes[-1]
        self.assertIn("开发回复 F1", reply["body"])
        self.p.post_request_comment.side_effect = post
        self.set_head(THIRD)
        self.review.return_value = verdict(finding("边界", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.solve.call_count, 2)
        versions = self.state()["feedback"]["versions"]
        self.assertEqual(versions[f"comment-{reply['id']}"], feedback.version(reply["body"]))
        self.assertEqual(sum("开发回复 F1" in n["body"] for n in self.request_notes), 1)
        self.post(self.request_notes, "仍需测试负数")
        self.solve.return_value = solve("F2", decision="dispute")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.state()["findings"]["F2"]["detail"], "仍需测试负数")

    def resume_partial_replies(self, provider, *, pause=False):
        self.feedback_ready(provider, issue_retry_limit=0 if pause else 2)
        self.post(self.request_notes, "检查空输入")
        note = {"id": 71, "body": "检查负数", "type": "DiffNote"}
        self.inline.append(note)
        root = 71 if self.github else "thread71"
        self.threads[root] = []
        self.discussions.append({"id": root, "notes": [note]})
        self.solve.return_value = solve("F1", "F2")
        post = self.p.post_request_comment.side_effect

        def lost(iid, body, **kwargs):
            result = post(iid, body, **kwargs)
            if "开发回复" in body:
                raise Failure("response_lost")
            return result

        self.p.post_request_comment.side_effect = lost
        self.assertEqual(self.tick(), "paused" if pause else "review")
        self.assertIn("开发回复 F1", self.request_notes[-1]["body"])
        self.assertFalse(self.threads[root])
        self.p.post_request_comment.side_effect = post
        self.set_head(THIRD)
        with patch.dict(self.row, draft=True):
            self.tick(queued=False)
            self.assertFalse(self.threads[root])
        if pause:
            self.assertEqual(self.tick(), "paused")
            self.tick(queued=False)
            self.assertFalse(self.threads[root])
            self.p.is_trusted_commenter.return_value = True
            self.post(self.issue_notes, "继续修复", {"id": 9})
        self.review.return_value = verdict(
            finding("空输入", "F1", "fixed"), finding("负数", "F2", "fixed"), decision="approve"
        )
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(sum("开发回复" in n["body"] for n in self.request_notes), 1)
        self.assertEqual(len(self.threads[root]), 2)
        reply, review_note = self.threads[root]
        self.assertIn("开发回复 F2", reply)
        self.assertIn("新增边界测试", reply)
        self.assertIn(SECOND, reply)
        self.assertIn("第 1 轮", reply)
        self.assertNotIn(THIRD, reply)
        self.assertIn(THIRD, review_note)
        self.assertEqual(self.review.call_args.kwargs["revision"], THIRD)
        self.assertEqual(self.append.call_count, 1)
        self.assertEqual(self.solve.call_count, 2)

    def test_github_pending_replies_keep_original_revision(self):
        self.resume_partial_replies("github")

    def test_human_fix_while_reviewer_is_replying_preserves_original_thread_and_sha(self):
        self.feedback_ready()
        self.inline.append({"id": 71, "body": "核对负数"})
        self.threads[71] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.review.return_value = verdict(finding("负数", "F1", "unchanged"))
        self.p.discuss.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "repair")
        self.assertEqual(self.state()["outbox"][0][0], "F1")
        self.set_head(THIRD)
        self.p.discuss.side_effect = self.discuss
        self.review.return_value = verdict(finding("负数", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(len(self.threads[71]), 3)
        self.assertIn(SECOND, self.threads[71][1])
        self.assertIn(THIRD, self.threads[71][2])
        self.assertNotIn("replies", self.state())
        self.assertEqual(self.solve.call_count, 2)

    def test_mixed_review_delivery_retains_acknowledgement_but_not_stale_new_root(self):
        self.feedback_ready()
        self.inline.append({"id": 71, "body": "核对负数"})
        self.threads[71] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.review.return_value = verdict(finding("负数", "F1", "fixed"), finding("新发现"))
        self.p.discuss.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "repair")
        self.assertEqual([n[0] for n in self.state()["outbox"]], ["F1", "F2"])
        self.set_head(THIRD)
        self.p.discuss.side_effect = self.discuss
        self.review.return_value = verdict(finding("新发现", "F2", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(len(self.threads[71]), 2)
        self.assertIn("独立审查 F1 · 已核实解决", self.threads[71][-1])
        self.assertIn(SECOND, self.threads[71][-1])
        other = self.threads[self.state()["threads"]["F2"]]
        self.assertEqual(len(other), 1)
        self.assertIn(THIRD, other[0])
        self.assertNotIn("replies", self.state())

    def test_superseded_pass_keeps_thread_reply_but_discards_old_merge_notice(self):
        self.feedback_ready()
        self.inline.append({"id": 71, "body": "核对负数"})
        self.threads[71] = []
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.review.return_value = verdict(finding("负数", "F1", "fixed"), decision="approve")
        self.p.discuss.side_effect = TimeoutError()
        self.assertEqual(self.tick(), "ready")
        self.assertEqual([n[0] for n in self.state()["outbox"]], ["F1", "request", "issue"])
        self.set_head(THIRD)
        self.p.discuss.side_effect = self.discuss
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(len(self.threads[71]), 2)
        self.assertIn(SECOND, self.threads[71][-1])
        for notes in self.issue_notes, self.request_notes:
            self.assertIn(THIRD, notes[-1]["body"])
            self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"] for n in notes))

    def keep_source_reply(self, provider, *, lost=False, overall=False, pause=False):
        self.feedback_ready(provider)
        if overall:
            self.reviews.append({"id": 82, "state": "COMMENTED", "body": "检查空输入"})
        else:
            self.post(self.request_notes, "检查空输入")
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        ref = self.state()["sources"]["F1"]
        self.assertNotIn("F1", self.state()["threads"])
        self.review.return_value = verdict(
            finding("空输入", "F1", "fixed"), decision="blocked" if pause else "approve"
        )
        publish = self.p.post_request_comment.side_effect

        def fail(iid, body, **kw):
            if lost:
                publish(iid, body, **kw)
            raise TimeoutError()

        self.p.post_request_comment.side_effect = fail
        self.assertEqual(self.tick(), "paused" if pause else "ready")
        self.assertEqual(self.state()["outbox"][0][0], "F1")
        self.p.post_request_comment.side_effect = publish
        self.set_head(THIRD)
        if pause:
            self.assertEqual(self.tick(), "paused")
            self.tick(queued=False)
            self.assertEqual(self.state()["replies"]["head"], SECOND)
            self.p.is_trusted_commenter.return_value = True
            self.post(self.issue_notes, "继续修复", {"id": 9})
        self.review.return_value = verdict(decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        replies = [n["body"] for n in self.request_notes if "独立审查 F1 · 已核实解决" in n["body"]]
        self.assertEqual(len(replies), 1)
        self.assertIn("回应 " + ref, replies[0])
        self.assertIn(SECOND, replies[0])
        self.assertNotIn(THIRD, replies[0])
        self.assertNotIn("replies", self.state())
        self.assertFalse(any(SECOND in n["body"] and "待人工合并" in n["body"]
                             for n in self.request_notes + self.issue_notes))

    def test_github_pending_comment_confirmation_keeps_source(self):
        self.keep_source_reply("github")

    def test_github_overall_review_confirmation_keeps_source(self):
        self.keep_source_reply("github", overall=True)

    def test_gitlab_pending_comment_confirmation_keeps_source(self):
        self.keep_source_reply("gitlab")

    def test_lost_confirmation_is_not_duplicated_after_head_change(self):
        self.keep_source_reply("github", lost=True)

    def test_paused_review_reply_waits_for_resume_after_head_change(self):
        self.keep_source_reply("github", pause=True)

    def test_gitlab_pending_replies_keep_original_revision(self):
        self.resume_partial_replies("gitlab")

    def test_pending_replies_wait_for_manual_resume_after_retry_limit(self):
        self.resume_partial_replies("github", pause=True)

    def test_feedback_before_next_repair_changes_the_stalled_set(self):
        self.feedback_ready(issue_repair_rounds=4)
        self.candidate.side_effect = [
            nullcontext((Mock(), sha, ["app.py"])) for sha in (SECOND, THIRD, "e" * 40)
        ]
        self.post(self.request_notes, "检查边界")
        self.solve.return_value = solve("F1")
        first = finding("边界", "F1", "unchanged")
        self.review.return_value = verdict(first)
        self.assertEqual(self.tick(), "review")
        self.assertEqual(self.tick(), "repair")
        self.assertTrue(self.state()["stalled"])
        self.post(self.request_notes, "还有空输入")
        self.solve.return_value = solve("F1", "F2")
        self.review.return_value = verdict(first, finding("空输入", "F2", "unchanged"))
        for phase in ("review", "repair", "review", "paused"):
            self.assertEqual(self.tick(), phase)
        self.assertEqual(self.state()["round"], 3)
        self.assertIn("连续两次", self.issue_notes[-1]["body"])

    def test_partial_batches_are_not_a_stall_of_the_combined_set(self):
        self.feedback_ready()
        first = finding("边界", "F1", "unchanged")
        second = finding("负数", "F2", "unchanged")
        self.post(self.request_notes, "检查边界")
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")
        self.post(self.request_notes, "还要检查负数")
        self.solve.return_value = solve("F2")
        self.assertEqual(self.tick(), "review")
        self.review.return_value = verdict(first, second)
        self.assertEqual(self.tick(), "repair")
        self.assertFalse(self.state()["stalled"])
        self.assertEqual(self.state()["round"], 2)

    def test_lost_gitlab_thread_post_recovers_root_after_head_change(self):
        self.feedback_ready("gitlab")
        self.set_head(SECOND)
        self.review.return_value = verdict(finding("边界"))

        def lost(number, bot_id, body, guard, **kwargs):
            guard()
            note = {"id": 91, "type": "DiscussionNote", "body": body, "author": BOT}
            self.inline.append(note)
            self.discussions.append({"id": "thread91", "notes": [note]})
            self.threads["thread91"] = [body]
            raise Failure("response_lost")

        self.p.discuss.side_effect = lost
        self.assertEqual(self.tick(), "repair")
        self.assertTrue(self.state()["feedback"]["posting"])
        self.p.discuss.side_effect = self.discuss
        self.set_head(THIRD)
        self.review.return_value = verdict(finding("边界", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.state()["threads"], {"F1": "thread91"})
        self.assertFalse(self.state()["feedback"]["posting"])
        self.assertEqual(len(self.threads["thread91"]), 2)
        self.assertIn("已核实解决", self.threads["thread91"][-1])
        self.assertEqual(self.solve.call_count, 1)
        self.tick(queued=False)

    def test_feedback_during_development_is_a_separate_batch(self):
        self.feedback_ready()
        self.post(self.request_notes, "修复越界")

        def another(*args, **kwargs):
            self.post(self.request_notes, "还要检查负数")
            return solve("F1")

        self.solve.side_effect = another
        self.assertEqual(self.tick(), "review")
        self.solve.side_effect = None
        self.solve.return_value = solve("F2")
        self.assertEqual(self.tick(), "review")
        self.assertEqual(set(self.solve.call_args.args[3]["repair"]["findings"]), {"F2"})
        self.assertEqual(sum("开发回复 F1" in n["body"] for n in self.request_notes), 1)
        self.review.return_value = verdict(
            finding("越界", "F1", "fixed"), finding("负数", "F2", "fixed"), decision="approve"
        )
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(self.append.call_count, 2)
        self.assertEqual(self.review.call_count, 2)

    def test_feedback_during_review_suppresses_pass_and_lost_reply_is_recovered(self):
        self.feedback_ready()
        self.set_head(SECOND)

        def another(*args, **kwargs):
            self.post(self.request_notes, "空输入缺少测试")
            return verdict(decision="approve")

        self.review.side_effect = another
        self.assertEqual(self.tick(), "repair")
        for notes in self.issue_notes, self.request_notes:
            self.assertEqual(sum("待人工合并" in n["body"] for n in notes), 1)
        self.solve.return_value = solve("F1", decision="dispute")

        def lost(iid, body, **kwargs):
            result = self.post(self.request_notes, body)
            if "开发回复" in body:
                raise Failure("response_lost")
            return result

        self.p.post_request_comment.side_effect = lost
        self.assertEqual(self.tick(), "review")
        self.review.side_effect = None
        self.review.return_value = verdict(finding("已覆盖", "F1", "fixed"), decision="approve")
        self.assertEqual(self.tick(), "ready")
        self.tick(queued=False)
        self.assertEqual(sum("开发回复" in n["body"] for n in self.request_notes), 1)
        self.assertEqual(self.solve.call_count, 2)

    def recovered_notice(self, provider):
        self.feedback_ready(provider)
        self.set_head(SECOND)
        post = self.p.post_request_comment.side_effect

        def timeout(iid, body, **kw):
            result = post(iid, body, **kw)
            if "待人工合并" in body:
                raise TimeoutError
            return result

        self.p.post_request_comment.side_effect = timeout
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(self.state()["outbox"][0][0], "request")
        self.p.post_request_comment.side_effect = post
        # The explicit read is stale. Only the later feedback sync can see the POST.
        self.p.request_comments.return_value = self.request_notes[:-1]
        self.assertEqual(self.tick(), "ready")
        self.assertFalse(self.state()["outbox"])
        self.assertFalse(self.state()["feedback"]["posting"])
        self.assertFalse(self.state()["feedback"]["receipts"])
        for notes in self.issue_notes, self.request_notes:
            self.assertEqual(sum(SECOND in n["body"] and "待人工合并" in n["body"] for n in notes), 1)

    def test_github_receipt_from_final_sync_suppresses_second_post(self):
        self.recovered_notice("github")

    def test_gitlab_receipt_from_final_sync_suppresses_second_post(self):
        self.recovered_notice("gitlab")

    def test_feedback_waits_for_both_assignments_and_trusted_source(self):
        self.feedback_ready()
        self.post(self.request_notes, "请补测试")
        for obj, key, value in (
            (self.row, "draft", True), (self.row, "assignees", []), (self.issue, "assignees", []),
            (self.row["head"]["repo"], "id", 99),
        ):
            with patch.dict(obj, {key: value}):
                self.tick(queued=False)
        self.assertEqual(self.solve.call_count, 1)
        self.solve.return_value = solve("F1")
        self.assertEqual(self.tick(), "review")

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

    def test_feedback_after_approval_starts_a_new_stall_streak(self):
        self.feedback_ready(issue_repair_rounds=5)
        self.candidate.side_effect = [
            nullcontext((Mock(), sha, ["app.py"])) for sha in (SECOND, THIRD, "e" * 40, "f" * 40)
        ]
        self.post(self.request_notes, "检查边界")
        self.solve.return_value = solve("F1")
        self.review.side_effect = [
            verdict(finding("边界", "F1", "unchanged")),
            verdict(finding("边界", "F1", "fixed"), decision="approve"),
            verdict(finding("空输入", "F2", "unchanged")),
            verdict(finding("空输入", "F2", "unchanged")),
        ]
        for phase in ("review", "repair", "review", "ready"):
            self.assertEqual(self.tick(), phase)
        self.post(self.request_notes, "空输入仍会失败")
        self.solve.return_value = solve("F2")
        for phase in ("review", "repair", "review", "paused"):
            self.assertEqual(self.tick(), phase)
        self.assertEqual(self.state()["round"], 4)
        self.assertIn("连续两次", self.issue_notes[-1]["body"])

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
    def test_deletion_between_comment_pages_does_not_skip_the_next_row(self):
        for provider, endpoint, size in (
            ("github", "/issues/16/comments", 100),
            ("github", "/pulls/16/comments", 100),
            ("gitlab", "/16/notes", 10),
        ):
            with self.subTest(endpoint=endpoint):
                github = provider == "github"
                p = Mock(policy=Policy("team/repo", 7, provider=provider), _use_read_cache=False)
                cls = GitHubProject if github else gitlab.GitLabProject
                p.pages = cls.pages.__get__(p)
                state = {"feedback": {"notes": "2026-05-01T00:00:00Z"}, "head": FIRST,
                         "findings": {}, "threads": {}}
                minutes = [0] * size + [1, 5] if github else range(size + 2, 0, -1)
                rows = [
                    {"id": n, "body": "LGTM", "updated_at": f"2026-05-01T01:{minute:02d}:00Z"}
                    for n, minute in enumerate(minutes, 1)
                ]
                rows[size]["body"] = "不能跳过"

                def api(path, **kwargs):
                    if not path.startswith(endpoint):
                        return []
                    page = int(path.rsplit("=", 1)[1])
                    if page == 2 and len(rows) == size + 2:
                        rows.pop(0)
                    visible = rows
                    if "?since=" in path:
                        since = path.split("?since=")[1].split("&")[0]
                        visible = [row for row in rows if row["updated_at"] > since]
                    return visible[(page - 1) * size:page * size]

                (p.api if github else p.get).side_effect = api
                self.assertTrue(feedback.sync(p, 16, state))
                self.assertEqual(state["findings"]["F1"]["detail"], "不能跳过")
                self.assertFalse(feedback.sync(p, 16, state))
                self.assertEqual(len(state["findings"]), 1)

    def test_repeated_page_shifts_keep_the_previous_feedback_snapshot(self):
        p = Mock(policy=Policy("team/repo", 7))
        before = {"feedback": {"notes": "2026-05-01T00:00:00Z"}, "head": FIRST,
                  "findings": {}, "threads": {}}
        state = json.loads(json.dumps(before))
        rows = [{"id": n, "body": "检查边界", "updated_at": "2026-05-01T01:00:00Z"} for n in range(1, 14)]

        def pages(endpoint, **kw):
            if not endpoint.startswith("/16/notes"):
                return []
            rows.pop(0)
            return rows[:]

        p.pages.side_effect = pages
        with self.assertRaises(feedback.PageShift):
            feedback.sync(p, 16, state)
        self.assertEqual(state, before)

    def test_github_comment_edit_during_pagination_is_read_before_commit(self):
        for endpoint in ("/issues/16/comments", "/pulls/16/comments"):
            with self.subTest(endpoint=endpoint):
                p = Mock(policy=Policy("team/repo", 7, provider="github"), _use_read_cache=False)
                p.pages = GitHubProject.pages.__get__(p)
                state = {"feedback": {}, "head": FIRST, "findings": {}, "threads": {}}
                rows = [{"id": n, "body": "LGTM", "updated_at": "2026-05-01T01:02:00Z"} for n in range(1, 101)]

                def api(path, **kwargs):
                    if not path.startswith(endpoint):
                        return []
                    if path.endswith("page=2"):
                        rows[0] = dict(rows[0], body="缺少空输入检查", updated_at="2026-05-01T01:02:05Z")
                        return [{"id": 101, "body": "LGTM", "updated_at": "2026-05-01T01:02:10Z"}]
                    if "?since=" in path:
                        since = path.split("?since=")[1].split("&")[0]
                        return [row for row in rows if row["updated_at"] > since]
                    return rows

                p.api.side_effect = api
                with patch("menderbug.github.discussions.datetime", wraps=datetime) as clock:
                    clock.now.return_value = datetime(2026, 5, 1, 1, 2, 3, tzinfo=UTC)
                    self.assertTrue(feedback.sync(p, 16, state))
                self.assertEqual(state["findings"]["F1"]["detail"], "缺少空输入检查")
                self.assertFalse(feedback.sync(p, 16, state))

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
        reply = {"id": "abc", "notes": root["notes"] + [{"id": 72, "author": BOT, "body": "reply"}]}
        guard = Mock()
        with patch.object(gitlab, "gitlab", side_effect=[
            {"id": "abc"}, root, {}, reply, {"id": 9}, {"author": {"id": 99}, "body": "wrong"}
        ]) as api:
            self.assertEqual(gitlab.GitLabProject.discuss(p, 16, 42, "note", guard), "abc")
            self.assertEqual(gitlab.GitLabProject.discuss(p, 16, 42, "reply", guard, root="abc"), "abc")
            self.assertTrue(api.call_args_list[2].args[0].endswith("/discussions/abc/notes"))
            p.pages.return_value = [reply]
            self.assertEqual(
                gitlab.GitLabProject.discuss(p, 16, 42, "reply", guard, root="abc", with_note_id=True),
                ("abc", 72),
            )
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
