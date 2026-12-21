"""Run the review pipeline with synthetic diffs and deterministic model responses."""

import io
import json
import os
import socket
import subprocess
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from menderbug import __main__ as cli
from menderbug import projects
from menderbug.issues import agent
from menderbug.projects import Failure, Policy
from menderbug.publication import notes
from menderbug.review import checks, codex, context, worker

BASE, FIRST, NEXT = "a" * 40, "b" * 40, "c" * 40
ISSUE = {
    "id": "",
    "status": "new",
    "priority": "P2",
    "title": "Missing guard",
    "file": "parse.py",
    "line": 2,
    "detail": "Empty input raises.",
}


class Inputs(unittest.TestCase):
    def test_snapshot_uses_base_rules_and_the_card_linked_to_changed_code(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = root / "files"
        (files / "cards").mkdir(parents=True)
        (files / "AGENTS.md").symlink_to("rules.md")
        (files / "rules.md").write_text("base rules")
        (files / "cards/guide.md").write_text("[parser](../parse.py)")
        project = Mock(id=7, policy=Policy("team/demo", 7, cards_dir="cards"))
        with patch.object(context, "DATA", root):
            repo = context.Snapshot(project)

        def tree():
            repo.git(f"--work-tree={files}", "add", "-A")
            return repo.git("write-tree").strip()

        base = tree()
        (files / "rules.md").write_text("proposed rules")
        (files / "parse.py").write_text("value = 1")
        head = tree()
        (files / "parse.py").write_text("unsaved")
        changed, full = repo.changes(base, head)
        subset, preview = repo.changes(base, head, preview=24)
        self.assertEqual(subset, changed)
        self.assertEqual(preview, full[:25])
        docs, _ = repo.context(base, head, changed)
        self.assertEqual(docs["base/AGENTS.md"], "base rules")
        self.assertIn("head/cards/guide.md", docs)
        self.assertEqual(docs["head/parse.py"], "value = 1")

    def test_bounded_diff_and_binary_after_preview(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(context, "DATA", root):
            repo = context.Snapshot(Mock(id=7, policy=Policy("team/demo", 7)))
        base = repo.git("write-tree").strip()
        files = root / "files"
        files.mkdir()
        (files / "a.txt").write_text("a\n" * 100000)
        (files / "z.bin").write_bytes(b"\0abc")
        repo.git(f"--work-tree={files}", "add", "-A")
        head = repo.git("write-tree").strip()
        with patch.object(context, "STATIC_DIFF_LIMIT", 512):
            with self.assertRaisesRegex(Failure, "static_diff_too_large"):
                repo.changes(base, head)
        _, preview = repo.changes(base, head, preview=32)
        self.assertEqual(len(preview), 33)
        self.assertNotIn("Binary files", preview)
        self.assertTrue(repo.has_binary(base, head))

    def test_review_redacts_each_field_without_destroying_following_evidence(self):
        from menderbug import runner

        sample = "-----BEGIN PRIVATE KEY-----\n+" + ("A" * 48)
        data = {
            "patch": "+" + sample + "\n+def parse(value):\n+    return value.strip()",
            "context": {"base/test": sample, "head/app": "public evidence"},
            "history": {"V1-1": {"title": "guard input", "evidence": "test"}},
            "discussion": {"body": "recheck input /Users/someone/work " + "ghp_" + "X" * 32},
        }
        with (
            patch.object(codex, "_load_verified_skill", return_value="trusted"),
            patch.object(runner, "run_structured") as model,
            patch.object(context, "pack_commits"),
            patch.object(agent, "review_in_container") as isolated,
        ):
            codex.run_codex(data)
            codex.run_agent_codex(Mock(), "github-7", BASE, BASE, FIRST, None, data)
        for prompt in (model.call_args.args[0], isolated.call_args.args[6]):
            evidence = json.loads(prompt.splitlines()[-1])
            self.assertIn("def parse(value):", evidence["patch"])
            self.assertIn("return value.strip()", evidence["patch"])
            self.assertEqual(evidence["history"], data["history"])
            self.assertEqual(evidence["context"]["head/app"], "public evidence")
            self.assertIn("recheck input", evidence["discussion"]["body"])
            for secret in ("A" * 48, "X" * 32, "/Users/someone", "BEGIN PRIVATE KEY"):
                self.assertNotIn(secret, prompt)

    def test_truncated_indented_pem_in_diff_does_not_leak_or_hide_later_code(self):
        for sign in ("+", "-", " "):
            with self.subTest(sign=sign):
                lines = [
                    "key: |", "    -----BEGIN RSA PRIVATE KEY-----",
                    "    Proc-Type: 4,ENCRYPTED", "    DEK-Info: AES-256-CBC,00112233",
                    "", *["    " + "B" * 64] * 5, "public: still-visible",
                ]
                diff = "\r\n".join(sign + line for line in lines)
                data = {"changed": ["test.yml"], "patch": diff}
                with patch.object(codex, "_load_verified_skill", return_value="trusted"):
                    for build in (codex.review_prompt, codex.agent_review_prompt):
                        prompt = build(data)
                        self.assertIn("public: still-visible", prompt)
                        for private in ("BEGIN RSA", "ENCRYPTED", "00112233", "B" * 32):
                            self.assertNotIn(private, prompt)

    def test_review_compact_json_paths_stay_within_linear_processing_budget(self):
        import time

        path = "src/home/components.tsx"
        # No whitespace separates these tokens. Re-scanning the prefix for
        # each path would visit over 100 million characters on this one line.
        line = json.dumps(["/home/user/private"] * 3200, separators=(",", ":"))
        data = {"changed": [path], "patch": f"+++ b/{path}\n+{line}"}
        with patch.object(codex, "_load_verified_skill", return_value="trusted"):
            start = time.process_time()
            prompt = codex.review_prompt(data)
            cpu = time.process_time() - start
        self.assertNotIn("/home/user", prompt)
        self.assertIn(path, prompt)
        self.assertLess(cpu, 1.0)

    def test_review_keeps_distinct_unchanged_rules_and_imports_after_redaction(self):
        rules = {"base/src/home/AGENTS.md": "parent", "base/src/home/sub/AGENTS.md": "child"}
        imports = {"head/src/home/lib.py": "lib", "head/src/home/impl.py": "implementation"}
        data = {
            "changed": ["src/home/sub/app.py"],
            "base_rules": rules, "context": dict(imports), "limited_context": list(rules),
        }
        for letter in ("A", "B"):
            data["context"]["head/lib/" + "ghp_" + letter * 30] = "file-" + letter
        with patch.object(codex, "_load_verified_skill", return_value="trusted"):
            for build in (codex.review_prompt, codex.agent_review_prompt):
                prompt = build(data)
                clean = json.loads(prompt.splitlines()[-1])
                self.assertEqual(clean["base_rules"], rules)
                self.assertEqual(clean["limited_context"], list(rules))
                self.assertCountEqual(clean["context"].values(), [*imports.values(), "file-A", "file-B"])
                self.assertTrue(imports.items() <= clean["context"].items())
                self.assertNotIn("ghp_", prompt)

    def test_relative_paths_map_back_to_findings_in_both_modes(self):
        path = "src/home/components.tsx"
        data = {
            "changed": [path],
            "patch": "+++ b/" + path + "\n+return False",
            "context": {"head/" + path: "read /home/alice/private"},
            "limited_context": ["base/" + path],
            "discussion": {"body": "read /Users/alice/work"},
        }
        with patch.object(codex, "_load_verified_skill", return_value="trusted"):
            for build in (codex.review_prompt, codex.agent_review_prompt):
                prompt = build(data)
                clean = json.loads(prompt.splitlines()[-1])
                self.assertEqual(clean["changed"], [path])
                self.assertIn("head/" + path, clean["context"])
                self.assertIn(path, clean["patch"])
                self.assertNotIn("alice", prompt)
                result = {"issues": [dict(ISSUE, file=clean["changed"][0])], "limits": ""}
                self.assertIn(path, worker.render(result, {}, [path], 1))

    def test_model_is_read_only_and_receives_no_repository_tokens(self):
        def fake_codex(cmd, *, env, **kwargs):
            self.assertNotIn("GITHUB_TOKEN_7", env)
            self.assertNotIn("GITLAB_BOT_TOKEN_7", env)
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
            self.assertEqual(cmd[cmd.index("shell_tool") - 1], "--disable")
            Path(cmd[cmd.index("-o") + 1]).write_text('{"issues": [], "limits": ""}')

        with (
            patch.dict(os.environ, GITHUB_TOKEN_7="dummy", GITLAB_BOT_TOKEN_7="dummy"),
            patch.object(codex, "review_prompt", return_value="synthetic"),
            patch.object(codex.subprocess, "run", side_effect=fake_codex) as run,
        ):
            codex.run_codex({})
            run.assert_called_once()


class Review(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = Policy(
            "team/demo", 7, auto_review=True, review_mrs="all", provider="github"
        )
        self.project = Mock(policy=policy, id=policy.key)
        self.project.versions.return_value = []
        self.snapshot = self.enterContext(patch.object(worker, "Snapshot"))
        self.snapshot.return_value.changes.return_value = (["parse.py"], "patch")
        self.snapshot.return_value.context.return_value = ({"AGENTS.md": "rules"}, [])
        self.model = self.enterContext(patch.object(worker, "run_codex"))

    def review(self, head, *issues, base=BASE):
        versions = self.project.versions.return_value
        versions.append(
            {"id": len(versions) + 1, "head_commit_sha": head, "base_commit_sha": base}
        )
        self.model.return_value = {"issues": list(issues), "limits": "mock"}
        path = self.root / f"{head}.md"
        worker.review(self.project, "1", head, path)
        return path

    def test_oversize_static_retry_requires_different_comparison_or_mode(self):
        from dataclasses import replace

        self.snapshot.return_value.changes.side_effect = Failure("static_diff_too_large")
        path = self.root / f"{FIRST}.md"
        with self.assertRaisesRegex(Failure, "static_diff_too_large"):
            self.review(FIRST)
        with patch.object(worker, "report_path", return_value=path):
            self.assertFalse(worker.needs_work(self.project, "1", FIRST))
            self.project.policy = replace(self.project.policy, review_mode="agent")
            self.assertTrue(worker.needs_work(self.project, "1", FIRST))
            self.project.policy = replace(self.project.policy, review_mode="static")
            self.project.versions.return_value[0]["base_commit_sha"] = NEXT
            self.assertTrue(worker.needs_work(self.project, "1", FIRST))

    def test_incremental_history_suppresses_duplicates_and_preserves_finding_id(self):
        self.review(FIRST, ISSUE)
        self.snapshot.assert_called_once_with(self.project, BASE, BASE, FIRST)
        fixed = dict(
            ISSUE, status="fixed", id="V1-1", detail="Empty input now returns."
        )
        path = self.review(NEXT, ISSUE, fixed)
        self.snapshot.assert_called_with(self.project, BASE, FIRST, NEXT)
        data = self.model.call_args.args[0]
        self.assertEqual(data["history"]["V1-1"]["title"], ISSUE["title"])
        self.assertEqual(data["context"]["AGENTS.md"], "rules")
        (finding,) = notes.Plan(self.project, 1, NEXT, path).items
        self.assertEqual(
            (finding.key, finding.kind, finding.detail),
            ("V1-1", "已修复", fixed["detail"]),
        )

    def test_changed_merge_base_forces_full_review_and_repeat_is_a_noop(self):
        self.review(FIRST)
        new_base = "d" * 40
        path = self.review(NEXT, base=new_base)
        self.snapshot.assert_called_with(self.project, new_base, new_base, NEXT)
        worker.review(self.project, "1", NEXT, path)
        self.assertEqual(self.model.call_count, 2)

    def test_push_during_checks_stops_model_call(self):
        def push(*args, **_kwargs):
            self.project.require_head.assert_called_once_with("1", FIRST)
            self.project.require_head.side_effect = Failure("superseded_head")
            return {"sha": FIRST, "status": "通过"}

        with (
            patch.object(checks, "verify", side_effect=push),
            self.assertRaisesRegex(Failure, "superseded_head"),
        ):
            self.review(FIRST)
        self.model.assert_not_called()
        self.assertFalse((self.root / f"{FIRST}.md").exists())

    def test_unavailable_environment_reports_static_review_without_leaking_reason(self):
        with (
            patch.object(checks, "image_for", side_effect=Failure("private-path")),
            patch.object(checks, "execute") as execute,
        ):
            proof = checks.run_checks(7, FIRST, None, {"commands": ["check"]}, None)
            execute.assert_not_called()
        with (
            patch.object(checks, "verify", return_value=proof),
            self.assertLogs("menderbug", level="ERROR") as logs,
        ):
            path = self.review(FIRST)
        summary = notes.Plan(self.project, 1, FIRST, path).summary()
        self.assertIn("CHECKS_UNAVAILABLE", logs.output[0])
        self.assertIn("仅静态审查，未执行测试", summary)
        self.assertNotIn("private-path", summary)
        self.assertNotIn("reason", self.model.call_args.args[0]["verification"])

    def test_failed_fork_check_only_compares_the_trusted_base(self):
        self.review(FIRST)
        self.project.policy.fork_approvals["1"] = NEXT
        results = [{"sha": NEXT, "status": "失败"}, {"sha": BASE, "status": "通过"}]
        with patch.object(checks, "verify", side_effect=results) as verify:
            self.review(NEXT)
        self.assertEqual([call.args[2] for call in verify.call_args_list], [NEXT, BASE])
        evidence = self.model.call_args.args[0]["verification"]
        self.assertEqual(evidence["comparison"]["status"], "通过")

    def test_untrusted_lock_does_not_trigger_a_build(self):
        digest = "d" * 64
        directory = self.root / "trusted-deps" / "7" / digest
        directory.mkdir(parents=True)
        (directory / "uv.lock").write_text("changed")
        (directory / "manifest.json").write_text("{}")
        with (
            patch.object(checks, "CONFIG", self.root / "checks.toml"),
            patch.object(checks.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(Failure, "锁摘要不匹配"):
                checks.prepare_image(7, digest, "unused")
            run.assert_not_called()


class AgentReview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_review_mode_validation_in_projects_toml(self):
        cfg = self.root / "projects.toml"
        cfg.write_text(
            '[[projects]]\npath = "team/demo"\nproject_id = 7\n'
            'features = ["review"]\nreview_mode = "agent"\n',
            encoding="utf-8",
        )
        with patch.object(projects, "HOST", "gitlab.example.org"):
            (policy,) = projects.load(cfg)
            self.assertEqual(policy.review_mode, "agent")

            cfg.write_text(
                '[[projects]]\npath = "team/demo"\nproject_id = 7\n'
                'features = ["review"]\nreview_mode = "invalid"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "review_mode must be one of"):
                projects.load(cfg)

            cfg.write_text(
                '[[projects]]\npath = "team/demo"\nproject_id = 7\n'
                'features = ["issues"]\nreview_mode = "agent"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, 'requires "review"'):
                projects.load(cfg)

    def test_pack_commits_bundles_base_start_and_head_for_offline_unpack(self):
        seed = self.root / "seed"
        seed.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.local",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.local",
        }
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, env=git_env, check=True)
        (seed / "AGENTS.md").write_text("strict base rules\n", encoding="utf-8")
        (seed / "calc.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=seed, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=seed, env=git_env, check=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()

        (seed / "calc.py").write_text("def f(x, y):\n    return x + y\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "first", "-q"], cwd=seed, env=git_env, check=True)
        start_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()

        (seed / "caller.py").write_text("from calc import f\nprint(f(1))\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=seed, env=git_env, check=True)
        subprocess.run(["git", "commit", "-m", "second", "-q"], cwd=seed, env=git_env, check=True)
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=seed, text=True).strip()

        project = Mock(id=7, policy=Policy("team/demo", 7))
        with patch.object(context, "DATA", self.root):
            snap = context.Snapshot(project)
        snap.repo = seed

        dest = self.root / "unpacked"
        dest.mkdir()
        with tempfile.TemporaryFile() as pack_file:
            context.pack_commits(snap, (base_sha, start_sha, head_sha), pack_file)
            subprocess.run(["git", "init", "-q"], cwd=dest, check=True)
            subprocess.run(
                ["git", "unpack-objects", "-q"],
                cwd=dest,
                stdin=pack_file,
                check=True,
            )
        base_rules = subprocess.check_output(
            ["git", "show", f"{base_sha}:AGENTS.md"], cwd=dest, text=True
        )
        inc_diff = subprocess.check_output(
            ["git", "diff", "--name-only", start_sha, head_sha], cwd=dest, text=True
        )
        self.assertEqual(base_rules, "strict base rules\n")
        self.assertEqual(inc_diff.strip(), "caller.py")

    def test_broker_agent_review_end_to_end_and_privilege_boundaries(self):
        home = self.root / "home"
        (home / ".codex").mkdir(parents=True)
        live_secret = "tok_live_secret_value_abcdef123456"
        (home / ".codex" / "auth.json").write_text(
            json.dumps({"access_token": live_secret}), encoding="utf-8"
        )

        client_sock, server_sock = socket.socketpair(type=socket.SOCK_SEQPACKET)
        broker_thread = threading.Thread(
            target=cli.serve,
            args=(server_sock, {}),
            kwargs={"review_projects": {"github-7"}},
            daemon=True,
        )
        broker_thread.start()

        seen_tar_names = []
        seen_cmd = []

        def fake_docker_run(cmd, *, stdin=None, **kwargs):
            seen_cmd.extend(cmd)
            self.assertIn("--read-only", cmd)
            self.assertIn("--user=65534:65534", cmd)
            self.assertIn("--cap-drop=ALL", cmd)
            stdin.seek(0)
            with tarfile.open(fileobj=stdin, mode="r:") as tar:
                seen_tar_names.extend(tar.getnames())
            payload = {
                "issues": [
                    {
                        "status": "new",
                        "id": "",
                        "priority": "P1",
                        "title": "Signature change breaks /work/repo/cli.py",
                        "file": "/work/repo/parse.py",
                        "line": 2,
                        "side": "new",
                        "detail": "Found caller in /work/repo/cli.py passing 1 arg。建议为新参数提供默认值。",
                    }
                ],
                "limits": "Verified callers across /work/repo/cli.py.",
            }
            from test_sessions import checkpoint
            out = json.dumps(checkpoint()).encode() + b"\nAGENT_RESULT_BEGIN\n" + json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=b"")

        try:
            with (
                patch.object(checks, "BROKER", checks.BrokerPool([client_sock])),
                patch.object(checks, "ACTIVE_PROFILES", {}),
                patch("menderbug.paths.DATA", self.root),
                patch.object(agent.Path, "home", return_value=home),
                patch.object(agent, "run_self_check", return_value={"ok": True}) as probe,
                patch.object(agent, "agent_image_for", return_value="sha256:fakeimg"),
                patch.object(agent.subprocess, "run", side_effect=fake_docker_run),
            ):
                self.assertIn("project_doc_max_bytes=0", agent.REVIEW_CONTAINER_SCRIPT)
                # Review-only agent setup still enables self_check().
                self.assertTrue(agent.self_check())
                probe.assert_called_once()

                # Review project must NOT be allowed to invoke issue 'solve' RPC.
                with tempfile.TemporaryFile() as dummy_pack:
                    dummy_pack.write(b"pack")
                    with self.assertRaisesRegex(Failure, "unconfigured project"):
                        agent.solve("github-7", FIRST, None, dummy_pack, {"title": "x"})
                    with self.assertRaisesRegex(Failure, "unconfigured project"):
                        agent.review_in_container(
                            "github-999",
                            BASE,
                            BASE,
                            FIRST,
                            None,
                            dummy_pack,
                            "prompt",
                            codex.SCHEMA,
                        )

                policy = Policy(
                    "team/demo",
                    7,
                    features=("review",),
                    review_mrs="all",
                    provider="github",
                    github_bot_login="bot",
                    review_mode="agent",
                )
                project = Mock(policy=policy, id=policy.key)
                project.versions.return_value = [
                    {"id": 1, "head_commit_sha": FIRST, "base_commit_sha": BASE}
                ]
                captured_prompt_data = {}

                def fake_prompt(data):
                    captured_prompt_data.update(data)
                    return "trusted-prompt"

                unavailable_proof = {
                    "sha": FIRST,
                    "status": "环境不可用",
                    "reason": "private",
                    "runs": [
                        {
                            "command": "pytest --token ghp_123456789012345678901234567890123456",
                            "exit": 1,
                            "seconds": 0.2,
                            "output": "boom at /Users/alice/secret",
                        }
                    ],
                }
                with (
                    patch.object(worker, "Snapshot") as snap_cls,
                    patch.object(checks, "evidence", return_value=unavailable_proof),
                    patch.object(codex, "agent_review_prompt", side_effect=fake_prompt),
                    patch.object(
                        context,
                        "pack_commits",
                        side_effect=lambda _r, _c, f: (f.write(b"gitpack"), f.seek(0)),
                    ),
                ):
                    snap_cls.return_value.changes.return_value = (["parse.py"], "diff")
                    snap_cls.return_value.files.return_value = {"AGENTS.md"}
                    snap_cls.return_value.read.return_value = "base-only instructions"
                    report_file = self.root / f"{FIRST}.md"
                    worker.review(project, "1", FIRST, report_file)
                    snap_cls.return_value.context.assert_not_called()

                self.assertEqual(
                    captured_prompt_data["base_rules"]["base/AGENTS.md"],
                    "base-only instructions",
                )
                redacted_run = captured_prompt_data["verification"]["runs"][0]
                self.assertNotIn("ghp_1234567890", redacted_run["command"])
                self.assertNotIn("/Users/alice", redacted_run["output"])
                self.assertEqual(
                    sorted(seen_tar_names),
                    ["auth.json", "checkpoint.json", "prompt.txt", "repo.pack", "schema.json", "session_io.py"],
                )
                self.assertIn(BASE, seen_cmd)
                self.assertIn(FIRST, seen_cmd)
                plan = notes.Plan(project, 1, FIRST, report_file)
                self.assertEqual(len(plan.items), 1)
                self.assertEqual(plan.items[0].file, "parse.py")
                self.assertEqual(plan.report.review_mode, "agent")
                self.assertIn(
                    "预设容器测试未执行（已完成 Agent 探索审查）", plan.summary()
                )
                self.assertNotIn("仅静态审查", plan.summary())
                self.assertNotIn("/work/repo/", report_file.read_text(encoding="utf-8"))
                self.assertIn("mode=agent", report_file.read_text(encoding="utf-8"))
        finally:
            client_sock.close()
            broker_thread.join(timeout=5)
            server_sock.close()

        # Credential guard blocks live auth secrets and token patterns in review output.
        auth_raw = json.dumps({"access_token": live_secret}).encode("utf-8")
        for leaked in (live_secret, "ghp_123456789012345678901234567890123456"):
            with self.assertRaisesRegex(Failure, "sensitive_content_in_review_output"):
                agent.validate_review_result(
                    {"issues": [], "limits": f"leaked {leaked}"},
                    auth_bytes=auth_raw,
                )

    def test_agent_review_falls_back_to_base_image_and_static_mode_for_forks(self):
        # Missing locked uv.lock image falls back to BASE_IMAGE for review, but stays strict for issues.
        digest = "e" * 64
        with (
            patch.object(checks, "image_for", side_effect=Failure("missing")),
            patch.object(agent, "_inspect_image_id", side_effect=lambda tag: f"id:{tag}"),
        ):
            with self.assertRaisesRegex(Failure, "missing_locked_image"):
                agent.agent_image_for(7, digest, fallback_base=False)
            img = agent.agent_image_for(7, digest, fallback_base=True)
            self.assertTrue(img.startswith("id:local/menderbug-agent:"))

        # Approved fork PRs never enter the networked agent container; they stay in static mode.
        policy = Policy(
            "team/demo",
            7,
            features=("review",),
            review_mrs="all",
            provider="github",
            github_bot_login="bot",
            review_mode="agent",
            fork_approvals={"1": FIRST},
        )
        project = Mock(policy=policy, id=policy.key)
        project.versions.return_value = [
            {"id": 1, "head_commit_sha": FIRST, "base_commit_sha": BASE}
        ]
        with (
            patch.object(worker, "Snapshot") as snap_cls,
            patch.object(worker, "run_agent_codex") as agent_model,
            patch.object(
                worker, "run_codex", return_value={"issues": [], "limits": "static"}
            ) as static_model,
            self.assertLogs("menderbug", level="INFO") as logs,
        ):
            snap_cls.return_value.changes.return_value = (["parse.py"], "diff")
            snap_cls.return_value.context.return_value = ({"AGENTS.md": "rules"}, [])
            report_file = self.root / f"fork-{FIRST}.md"
            worker.review(project, "1", FIRST, report_file)
            agent_model.assert_not_called()
            static_model.assert_called_once()
            self.assertTrue(
                any("REVIEW_AGENT_FORK_FALLBACK" in line for line in logs.output)
            )
