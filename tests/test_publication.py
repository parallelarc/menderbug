"""Provider writes are simulated. The outbox, read-back checks and markers are real."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug.github.publisher import GitHubPublisher
from menderbug.gitlab import publisher as gitlab
from menderbug.projects import Failure, Policy
from menderbug.publication import delivery, notes
from menderbug.review import checks

BASE, HEAD = "a" * 40, "b" * 40
ACCOUNT = {"id": 42}


class ReviewSummary(unittest.TestCase):
    def plan(
        self, *outputs, provider="github", status="通过", command="python -m unittest",
        baseline=None,
    ):
        policy = Policy("team/demo", 7, provider=provider, auto_review=True, review_mrs="all")
        project = Mock(id=policy.key, policy=policy)

        def step(output, code=0):
            return {"command": command, "exit": code, "seconds": 0.1, "output": output}

        runs = [step(output, int(status == "失败")) for output in outputs]
        proof = {"sha": HEAD, "status": status, "runs": runs}
        if baseline is not None:
            proof["comparison"] = {"sha": BASE, "status": "通过", "runs": [step(baseline)]}
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / f"{HEAD}.md"
        self.path.write_text(
            f"# {policy.title(1)} · {HEAD[:12]}\n\n"
            f"- 增量 · {policy.platform} 版本 2 · 0 个文件\n"
            f"- 比较 `{BASE}` → `{HEAD}`，{policy.mr_kind} 基准 `{BASE}`\n"
            "- 审查方式 无净变化，未调用模型\n\n"
            + checks.section(proof) + "\n"
        )
        return notes.Plan(project, 1, HEAD, self.path)

    def summary(self, *outputs, **kwargs):
        return self.plan(*outputs, **kwargs).summary().splitlines()

    def test_unittest_success_in_docker_section(self):
        for provider, count, noun in (("github", 5, "tests"), ("gitlab", 1, "test")):
            with self.subTest(provider=provider):
                output = f"------\nRan {count} {noun} in 0.012s\n\nOK"
                summary = self.summary(output, provider=provider)
                self.assertIn(f"Docker 测试通过 · {count} 项通过", summary)

    def test_unittest_skips_in_docker_section(self):
        for provider, skipped, passed in (("github", 2, 3), ("gitlab", 5, 0)):
            with self.subTest(provider=provider, skipped=skipped):
                output = f"Ran 5 tests in 0.012s\n\nOK (skipped={skipped})"
                summary = self.summary(output, provider=provider)
                self.assertIn(f"Docker 测试通过 · {passed} 项通过 · {skipped} 项跳过", summary)

    def test_unittest_ignores_unrelated_ran_logs_but_not_another_result(self):
        output = "Ran 5 tests in 0.012s\n\nOK (skipped=2)"
        summary = self.summary("Ran setup hook\nRan 2 testcases", output)
        self.assertIn("Docker 测试通过 · 3 项通过 · 2 项跳过", summary)
        self.assertIn("Docker 检查通过", self.summary("Ran 1 test in 0.001s", output))

    def test_retry_upgrades_only_exact_pending_unittest_previews(self):
        for provider, result in (("github", "OK"), ("gitlab", "OK (skipped=2)")):
            with self.subTest(provider=provider):
                plan = self.plan(f"Ran 5 tests in 0.012s\n\n{result}", provider=provider)
                pending = self.path.with_suffix(".pending.md")
                current = plan.preview() + "\n"
                old = current.replace(plan.report.tests, "Docker 检查通过")
                self.assertNotEqual(old, current)
                for changed in (old.rstrip(), old + " ", old.replace(plan.marker, "changed")):
                    pending.write_text(changed)
                    with self.assertRaisesRegex(Failure, "pending_note_changed"):
                        delivery.stage_note(plan, pending)
                    self.assertEqual(pending.read_text(), changed)
                pending.write_text(old)
                for _ in range(2):
                    retry = notes.Plan(plan.project, 1, HEAD, self.path)
                    delivery.stage_note(retry, pending)
                    self.assertEqual(pending.read_text(), current)

    def test_retry_rejects_generic_pending_preview_for_pytest(self):
        plan = self.plan("3 passed, 2 skipped in 0.12s", command="pytest")
        pending = self.path.with_suffix(".pending.md")
        changed = plan.preview().replace(plan.report.tests, "Docker 检查通过") + "\n"
        pending.write_text(changed)
        with self.assertRaisesRegex(Failure, "pending_note_changed"):
            delivery.stage_note(plan, pending)
        self.assertEqual(pending.read_text(), changed)

    def test_unittest_unreliable_skips_keep_check_status(self):
        run = "Ran 5 tests in 0.012s\n\n"
        baseline = "Ran 9 tests in 0.012s\n\nOK (skipped=2)"
        for result in (
            "OK (skipped=6)",
            "OK (skipped=-1)",
            "OK (skipped=" + "9" * 5000 + ")",
            "OK (skipped=2",
            "OK (skipped=2, expected failures=1)",
        ):
            with self.subTest(result=result):
                self.assertIn("Docker 检查通过", self.summary(run + result, baseline=baseline))
        output = run + "OK (skipped=2)"
        self.assertIn("Docker 检查失败", self.summary(output, status="失败", baseline=baseline))
        self.assertIn("Docker 检查通过", self.summary(output, run + "OK"))

    def test_unittest_requires_complete_current_success(self):
        run = "Ran 5 tests in 0.012s"
        baseline = "Ran 9 tests in 0.012s\n\nOK"
        for output in (run, "OK", run + "\n\nFAILED", run + "\n\nOK (expected failures=1)"):
            with self.subTest(output=output):
                self.assertIn("Docker 检查通过", self.summary(output, baseline=baseline))
        self.assertIn("Docker 检查失败", self.summary(run + "\n\nOK", status="失败"))
        self.assertIn("Docker 检查通过", self.summary(run + "\n\nOK", baseline))

    def test_pytest_counts_are_preserved(self):
        summary = self.summary("3 passed, 2 skipped in 0.12s", command="pytest")
        self.assertIn("Docker 测试通过 · 3 项通过 · 2 项跳过", summary)


class Publication(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(delivery, "REPORTS", root))
        policy = Policy(
            "team/demo",
            7,
            provider="github",
            github_bot_login="reviewer",
            auto_review=True,
            review_mrs="all",
            publish="all",
        )
        self.project = Mock(id=policy.key, policy=policy)
        self.project.identity.return_value = ACCOUNT
        self.project.pages.return_value = []
        self.project.pull.return_value = {
            "state": "open",
            "number": 1,
            "draft": False,
            "assignees": [ACCOUNT],
            "head": {"sha": HEAD, "repo": {"id": 7}},
            "base": {"sha": BASE, "repo": {"id": 7}},
        }
        self.path = root / policy.key / "mr-1" / f"{HEAD}.md"
        self.report = notes.Report(HEAD, 2, BASE, "增量", 1, "未配置测试", [])
        self.enterContext(patch.object(notes, "reports", return_value=[self.report]))
        self.plan = notes.Plan(self.project, 1, HEAD, self.path)

    def publish(self):
        return delivery.publish(self.project, 1, HEAD, self.path)

    def test_relative_home_component_does_not_block_current_or_historical_notes(self):
        path = "src/home/components.tsx"
        item = notes.Finding("P2", "V1-1", "路径", "新增", path,
                             7, False, f"改动涉及 {path}，请核对。", HEAD, BASE)
        self.report.changes.append(item)
        plan = notes.Plan(self.project, 1, HEAD, self.path)
        self.assertIn(path, item.message())
        self.assertIn(path, plan.summary(fallback=[item]))
        for value in ("/home/alice/file", "/Users/alice/test", "file:///home/alice",
                      "src/home/index;/home/alice", "检查/home/alice/secret", "-I/home/alice", "https://other.invalid/src/home/file"):
            with self.subTest(value=value), self.assertRaisesRegex(Failure, "manual_check"):
                notes.checked(value, "github.com")

    def test_inline_code_paths_survive_note_rendering_without_exempting_absolute_paths(self):
        for path in ("src/home/my_file.py", "my_src/home/sub_dir/my_file.py"):
            detail = f"核对 {path}，包括原评论中的 " + chr(96) + path + chr(96) + "。"
            item = notes.Finding("P2", "V1-1", "路径", "新增", path, 7, False, detail, HEAD, BASE)
            self.report.changes[:] = [item]
            plan = notes.Plan(self.project, 1, HEAD, self.path)
            self.assertIn("my_file.py", plan.summary(fallback=[item]))
        for absolute in ("/home/me/my_file.py", "/Users/me/my_file.py", "src/home/a;/home/me"):
            for render in (notes.plain, notes.prose):
                with self.assertRaisesRegex(Failure, "manual_check"):
                    notes.checked(render(absolute), "github.com")

    def test_user_inline_code_cannot_hide_following_absolute_paths(self):
        from menderbug.issues import messages

        for prefix in ("cat", "show_file"):
            for absolute in ("/home/alice/config", "/Users/alice/my_config"):
                raw = chr(96) + prefix + chr(96) + absolute
                with self.subTest(raw=raw):
                    finding = notes.Finding("P2", "V1-1", "路径", "新增", "app.py",
                                            7, False, raw, HEAD, BASE)
                    with self.assertRaisesRegex(Failure, "manual_check"):
                        finding.message()
                    for check in (messages.safe_outbound_text, messages.check_outbound_field):
                        with self.assertRaisesRegex(Failure, "manual_check"):
                            check(raw, "github.com")
                    for rendered in (notes.plain(raw), notes.prose(raw)):
                        with self.assertRaisesRegex(Failure, "manual_check"):
                            notes.checked(rendered, "github.com")

    def test_pending_note_upgrades_only_exact_legacy_preview(self):
        item = notes.Finding("P2", "V1-1", "Guard", "新增", "parse.py",
                             7, False, "Check src/home/my_file.py", HEAD, BASE)
        self.report.changes.append(item)
        self.report.tests = "Docker 检查通过"
        plan = notes.Plan(self.project, 1, HEAD, self.path)
        pending = self.path.with_suffix(".pending.md")
        pending.parent.mkdir(parents=True)
        legacy = (plan.summary() + "\n\n---\n\n[行内讨论](" + plan.link(item)
                  + ")\n\n**[P2] Guard**\n\nCheck src/home/`my_file.py`\n")
        for changed in (legacy.replace("Guard", "Other"), legacy + " ", legacy + "extra"):
            pending.write_text(changed)
            with self.assertRaisesRegex(Failure, "pending_note_changed"):
                delivery.stage_note(plan, pending)
            self.assertEqual(pending.read_text(), changed)
        pending.write_text(legacy)
        delivery.stage_note(plan, pending)
        self.assertNotEqual(pending.read_text(), legacy)
        self.assertEqual(pending.read_text(), plan.preview() + "\n")
        delivery.stage_note(plan, pending)

        # Both inline formats existed before unittest counts were shown.
        previous = pending.read_text()
        self.report.legacy_tests = self.report.tests
        self.report.tests = "Docker 测试通过 · 5 项通过"
        for body in (legacy, previous):
            pending.write_text(body.replace("Check", "Changed"))
            with self.assertRaisesRegex(Failure, "pending_note_changed"):
                delivery.stage_note(plan, pending)
            pending.write_text(body)
            delivery.stage_note(plan, pending)
            self.assertEqual(pending.read_text(), plan.preview() + "\n")
        self.project.api.assert_not_called()

    def test_readback_failure_retries_without_posting_a_second_summary(self):
        summary = self.plan.summary()
        self.assertNotIn("codex", summary.lower())
        saved = {"id": 8, "user": ACCOUNT, "body": summary}
        self.project.api.side_effect = [saved, dict(saved, body="unexpected")]
        with self.assertRaisesRegex(Failure, "published_note_mismatch"):
            self.publish()
        self.assertTrue(self.path.with_suffix(".pending.md").is_file())
        self.assertFalse(self.path.with_suffix(".sent.md").exists())

        self.project.pages.side_effect = [[saved], []]
        self.project.api.side_effect = [saved]
        self.assertTrue(self.publish().endswith("#issuecomment-8"))
        self.assertTrue(self.path.with_suffix(".sent.md").is_file())
        self.assertFalse(self.path.with_suffix(".pending.md").exists())
        self.project.react_request.assert_called_once_with(
            "1", "rocket", expected_sha=HEAD
        )
        self.publish()
        writes = [c.args for c in self.project.api.call_args_list if len(c.args) > 1]
        self.assertEqual(writes, [("/issues/1/comments", {"body": summary}, "POST")])

    def test_update_only_the_matching_summary_owned_by_this_account(self):
        old = {"id": 8, "user": ACCOUNT, "body": "previous\n" + self.plan.marker}
        self.project.pages.side_effect = [
            [dict(old, id=9, user={"id": 99}), dict(old, id=10, body="unrelated"), old],
            [],
        ]
        self.project.api.side_effect = [{}, dict(old, body=self.plan.summary())]
        self.publish()
        self.assertEqual(
            self.project.api.call_args_list[0].args,
            ("/issues/comments/8", {"body": self.plan.summary()}, "PATCH"),
        )

    def test_draft_stays_pending_and_obsolete_revision_becomes_stale(self):
        pr = self.project.pull.return_value
        pr["assignees"] = []
        self.publish()
        self.assertTrue(self.path.with_suffix(".pending.md").is_file())
        pr["assignees"] = [ACCOUNT]
        pr["draft"] = True
        self.publish()
        self.assertTrue(self.path.with_suffix(".pending.md").is_file())
        pr["draft"] = False
        pr["head"]["sha"] = "c" * 40
        self.publish()
        self.assertTrue(self.path.with_suffix(".stale.md").is_file())
        self.project.api.assert_not_called()

    def test_only_verified_legacy_root_is_migrated_before_posting_fix(self):
        initial = notes.Finding("P2", "V1-1", "Guard", "新增", "parse.py", 7,
                                False, "Check src/home/my_file.py", BASE, BASE)
        prior = notes.Report(BASE, 1, BASE, "首次全量", 1, "未配置测试", [initial])
        fixed = notes.Finding("P2", "V1-1", "Guard", "已修复", "parse.py", 7,
                              False, "Handled.", HEAD, BASE)
        self.report.changes.append(fixed)
        with patch.object(notes, "reports", return_value=[prior, self.report]):
            plan = notes.Plan(self.project, 1, HEAD, self.path)
        old = "**[P2] Guard**\n\nCheck src/home/`my_file.py`\n\n" + plan.thread_marker(fixed)
        note = {"id": 5, "node_id": "root", "user": ACCOUNT, "body": old}
        self.project.pages.side_effect = [[], [note]]
        publisher = GitHubPublisher(plan)
        publisher.thread = Mock(return_value={"id": "thread", "isResolved": True})

        def api(path, data=None, method=None):
            if data:
                self.assertEqual(method, "PATCH")
                note.update(data)
            return note

        self.project.api.side_effect = api
        with patch.dict(note, body=old.replace("Check", "Changed")):
            with self.assertRaisesRegex(Failure, "manual_check"):
                publisher.update(fixed, publisher.threads[fixed.key])
            self.project.api.assert_not_called()
        self.assertTrue(publisher.update(fixed, publisher.threads[fixed.key]))
        self.assertTrue(note["body"].startswith(initial.message()))
        self.assertIn(fixed.detail, note["body"])
        self.assertTrue(publisher.update(fixed, publisher.threads[fixed.key]))
        self.assertEqual(sum(len(c.args) > 1 for c in self.project.api.call_args_list), 1)

    def test_fixed_issue_edits_root_with_evidence_before_resolving(self):
        fixed = notes.Finding(
            "P2",
            "V1-1",
            "Guard",
            "已修复",
            "parse.py",
            2,
            False,
            "Empty input returns.",
            HEAD,
            BASE,
        )
        self.report.changes.append(fixed)
        plan = notes.Plan(self.project, 1, HEAD, self.path)
        note = {
            "id": 5,
            "node_id": "root",
            "user": ACCOUNT,
            "body": "original\n" + plan.thread_marker(fixed),
        }
        self.project.pages.side_effect = [[], [note]]
        publisher = GitHubPublisher(plan)
        publisher.thread = Mock(return_value={"id": "thread", "isResolved": False})

        def api(path, data=None, method=None):
            self.assertEqual(path, "/pulls/comments/5")
            if data:
                self.assertEqual(method, "PATCH")
                note.update(data)
            return note

        self.project.api.side_effect = api
        self.project.graphql.return_value = {
            "resolveReviewThread": {"thread": {"id": "thread", "isResolved": True}}
        }
        self.assertTrue(publisher.update(fixed, publisher.threads[fixed.key]))
        self.assertTrue(note["body"].startswith("original"))
        self.assertIn(HEAD, note["body"])
        self.assertIn(fixed.detail, note["body"])
        calls = [
            name
            for name, _, _ in self.project.method_calls
            if name in ("api", "graphql")
        ]
        self.assertEqual(calls, ["api", "api", "graphql"])
        self.assertIn("resolveReviewThread", self.project.graphql.call_args.args[0])

    def test_publish_lock_does_not_evict_a_concurrent_writer(self):
        with (
            delivery.publication_lock(self.path.parent),
            patch.object(delivery.time, "monotonic", side_effect=[0, 181]),
        ):
            with self.assertRaisesRegex(Failure, "publication_busy"):
                self.publish()
            self.assertTrue((self.path.parent / ".publishing").is_dir())
        self.assertFalse((self.path.parent / ".publishing").exists())


class GitLabWrites(unittest.TestCase):
    def test_merge_lock_before_and_after_write_retries_without_duplicate_notes(self):
        policy = Policy("team/demo", 7, auto_review=True, review_mrs="all", publish="all")
        project = Mock(id=7, policy=policy)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "7" / "mr-1" / f"{HEAD}.md"
        item = notes.Finding("P2", "V2-1", "Guard", "新增", "parse.py", 7,
                             False, "Check input.", HEAD, BASE)
        report = notes.Report(HEAD, 2, BASE, "增量", 1, "未配置测试", [item])
        mr = {
            "iid": 1, "draft": False, "state": "opened", "assignees": [ACCOUNT],
            "sha": HEAD, "source_project_id": 7, "target_project_id": 7,
            "diff_refs": {"head_sha": HEAD, "base_sha": BASE, "start_sha": BASE},
        }
        with (
            patch.object(delivery, "REPORTS", root),
            patch.object(notes, "reports", return_value=[report]),
            patch.object(gitlab, "identity", return_value=(ACCOUNT, "stub")),
            patch.object(gitlab, "gitlab") as api,
        ):
            plan = notes.Plan(project, 1, HEAD, path)
            diff = {"old_path": item.file, "new_path": item.file, "diff": "@@ -6,0 +7 @@\n+check"}
            note = {
                "id": 5, "author": ACCOUNT, "system": False, "type": "DiffNote",
                "body": item.message() + "\n\n" + plan.thread_marker(item),
                "position": gitlab.position(diff, mr["diff_refs"], 7, False),
                "resolvable": True,
            }
            inline = {"id": "thread", "individual_note": False, "notes": [note]}
            saved = {"id": 8, "author": ACCOUNT, "body": plan.summary({item.key: 5}), "system": False}
            summary = {"individual_note": True, "notes": [saved]}
            locked = dict(mr, state="locked")
            api.side_effect = [
                mr, [], [diff], locked,                      # Before any POST.
                mr, [], [diff], mr, inline, inline, locked,  # After the inline discussion.
                mr, [inline], mr, saved, saved, locked,      # After summary read-back.
                mr, [inline, summary], saved, mr,            # Reuse both notes.
            ]
            for _ in range(3):
                delivery.publish(project, 1, HEAD, path)
                self.assertTrue(path.with_suffix(".pending.md").is_file())
                self.assertFalse(path.with_suffix(".stale.md").exists())
                project.react_request.assert_not_called()
            for _ in range(2):
                delivery.publish(project, 1, HEAD, path)
            self.assertTrue(path.with_suffix(".sent.md").is_file())
            self.assertFalse(path.with_suffix(".pending.md").exists())
            writes = [c.args[0].rsplit("/", 1)[-1] for c in api.call_args_list if len(c.args) > 2]
            self.assertEqual(writes, ["discussions", "notes"])
            project.react_request.assert_called_once_with("1", "rocket", expected_sha=HEAD)

    def test_recheck_draft_ownership_and_revision_after_reading_discussions(self):
        policy = Policy(
            "team/demo", 7, auto_review=True, review_mrs="all", publish="all"
        )
        project = Mock(id=7, policy=policy)
        plan = Mock(project=project, iid="1", sha=HEAD)
        mr = {
            "iid": 1,
            "draft": False,
            "state": "opened",
            "assignees": [ACCOUNT],
            "sha": HEAD,
            "source_project_id": 7,
            "target_project_id": 7,
            "diff_refs": {"head_sha": HEAD, "base_sha": BASE, "start_sha": BASE},
        }
        for change, expected in (
            ({"state": "locked"}, "locked_mr"),
            ({"state": "merged"}, "stale_or_closed_mr"),
            ({"draft": True}, "draft_mr"),
            ({"assignees": []}, "unassigned_mr"),
            ({"source_project_id": 8}, "untrusted_source"),
            ({"sha": "c" * 40}, "stale_or_closed_mr"),
        ):
            with (
                self.subTest(change=change),
                patch.object(gitlab, "identity", return_value=(ACCOUNT, "stub")),
                patch.object(
                    gitlab, "gitlab", side_effect=[mr, [], mr | change]
                ) as api,
            ):
                publisher = gitlab.GitLabPublisher(plan)
                with self.assertRaisesRegex(Failure, expected):
                    publisher.write("/notes", {"body": "summary"})
                paths = [c.args[0] for c in api.call_args_list]
                self.assertNotIn(publisher.base + "/notes", paths)
