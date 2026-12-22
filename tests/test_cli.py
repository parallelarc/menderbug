"""Tests for CLI secret management, preflight diagnostics, standalone PR review, and host auto-commit."""

from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
from typing import Callable
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request

from menderbug.__main__ import main, run_preflight
from menderbug.codex_rpc import CodexAppClient
from menderbug.config import ProjectConfig, RuntimePaths
from menderbug.coordinator import ProjectCoordinator
from menderbug.providers import Actor, ChangeRequest, Issue
from menderbug.worktrees import run_git
from tests.test_codex_rpc import MOCK_SERVER_CODE
from tests.test_providers import _FakeHttpResponse
from tests.test_workflow import InMemoryProvider, ScriptedCodex, _init_seed_remote


class CliAndEdgeWorkflowTests(unittest.TestCase):
    def test_secret_init_token_import_and_preflight_check(self) -> None:
        feishu_calls = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0) -> _FakeHttpResponse:
            path = urllib.parse.urlsplit(req.full_url).path
            if req.host == "chat.example.test":
                feishu_calls.append(path)
                return _FakeHttpResponse(200, {"code": 0, "tenant_access_token": "fake-tenant-token"})
            if path == "/user":
                return _FakeHttpResponse(200, {"id": 1, "login": "parallelarc"})
            if path == "/repos/parallelarc/menderbug":
                return _FakeHttpResponse(
                    200, {"id": 42, "full_name": "parallelarc/menderbug", "default_branch": "main"}
                )
            raise AssertionError(f"Unexpected path: {path}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", {"MENDERBUG_ROOT": str(root)}):
                self.assertEqual(main(["secret", "init"]), 0)
                fake_stdin = io.StringIO("ghp_validSecretToken123456\n")
                fake_stdin.isatty = lambda: False  # type: ignore[attr-defined]
                with patch("sys.stdin", fake_stdin):
                    self.assertEqual(main(["secret", "token", "github", "42"]), 0)
                for kind, value in (("app-id", "app"), ("app-secret", "fake-app-secret"),
                                    ("receive-id", "oc_example"), ("host", "chat.example.test")):
                    with patch("sys.stdin", io.StringIO(value)):
                        self.assertEqual(main(["secret", "feishu", kind]), 0)
                with patch("sys.stdin", io.StringIO("updated")):
                    self.assertEqual(main(["secret", "feishu", "app-id"]), 1)
                with patch("sys.stdin", io.StringIO("updated")):
                    self.assertEqual(main(["secret", "feishu", "app-id", "--replace"]), 0)
                with patch("sys.stdin.isatty", return_value=True):
                    self.assertEqual(main(["secret", "feishu", "app-secret", "--replace"]), 2)

            (root / "projects.toml").write_text(
                """
[[projects]]
provider = "github"
path = "parallelarc/menderbug"
project_id = 42
github_bot_login = "parallelarc"
trusted_users = ["parallelarc"]
api_base_url = "http://api.test"
""",
                encoding="utf-8",
            )
            mock_codex = CodexAppClient(command=[sys.executable, "-u", "-c", MOCK_SERVER_CODE])
            try:
                with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch.dict(os.environ, {"NO_PROXY": "old.test"}):
                    results = run_preflight(root, codex_client=mock_codex)
                    self.assertIn("chat.example.test", os.environ["NO_PROXY"].split(","))
                    self.assertIn("old.test", os.environ["NO_PROXY"].split(","))
                self.assertEqual(feishu_calls, ["/open-apis/auth/v3/tenant_access_token/internal"])
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["key"], "github-42")
                self.assertEqual(results[0]["bot"], "parallelarc")
            finally:
                mock_codex.close()

    def test_host_autocommit_and_standalone_pr_review_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = RuntimePaths.resolve(root / "rt")
            paths.ensure_dirs()
            remote = _init_seed_remote(root)
            owner = Actor(id=1, login="parallelarc")
            cfg = ProjectConfig(
                provider="github",
                path="parallelarc/menderbug",
                project_id=42,
                token="ghp_token1234567890",
                bot_login="parallelarc",
                trusted_users=frozenset({"parallelarc"}),
                features=frozenset({"review", "issues"}),
                git_url=str(remote),
            )
            provider = InMemoryProvider(cfg, remote, owner)
            codex = ScriptedCodex()
            coord = ProjectCoordinator(cfg, provider, codex, paths)  # type: ignore[arg-type]
            try:
                # 1. Uncommitted edits require `-c/--commit-message` (allowing sandboxed Dev with read-only .git!).
                provider.issues[1] = Issue(
                    iid=1, title="Test host autocommit", body="Do work", state="open", url="", author=owner, assignees=(owner,)
                )

                def dev_autocommit(_t: str, cwd: Path, call_mb: Callable) -> None:
                    (cwd / "dirty.txt").write_text("sandbox-edit\n", encoding="utf-8")
                    bad = call_mb(["deliver", "-m", "missing commit message"])
                    self.assertNotEqual(bad.returncode, 0)
                    ok = call_mb(["deliver", "-c", "feat: add dirty.txt", "-m", "auto-committed on host"])
                    self.assertEqual(ok.returncode, 0, ok.stderr)

                def review_ok(_t: str, _cwd: Path, call_mb: Callable) -> None:
                    assert call_mb(["review", "--approve", "-m", "LGTM"]).returncode == 0

                codex.handlers.extend([dev_autocommit, review_ok])
                coord.poll_once(sync=True)
                self.assertEqual(len(codex.turns), 2)

                # 2. Human comments `@review please double-check` -> routes directly to Review!
                provider.add_comment(pr_number=30, author=owner, body="@review please double-check edge cases")

                def review_direct(title: str, _cwd: Path, call_mb: Callable) -> None:
                    self.assertIn("[Review]", title)
                    assert call_mb(["review", "--approve", "-m", "Re-verified!"]).returncode == 0

                codex.handlers.append(review_direct)
                coord.poll_once(sync=True)
                self.assertEqual(len(codex.turns), 3)

                # 3. Standalone PR review: failed/unacted turn retries, head move rejected, merge triggers archive!
                main_sha = run_git(["rev-parse", "refs/heads/main"], cwd=remote).strip()
                provider.requests[99] = ChangeRequest(
                    number=99,
                    title="Standalone PR",
                    body="Manual PR",
                    state="open",
                    merged=False,
                    draft=False,
                    head_sha=main_sha,
                    head_ref="main",
                    base_ref="main",
                    same_repo=True,
                    url="",
                    author=owner,
                    assignees=(owner,),
                )

                # Turn A: Review exits without calling mb.py -> must NOT mark last_reviewed_sha!
                def standalone_unacted(_title: str, _cwd: Path, _call_mb: Callable) -> None:
                    return

                codex.handlers.append(standalone_unacted)
                coord.poll_once(sync=True)
                self.assertEqual(coord._get_task("reviews", "99").get("last_reviewed_sha", ""), "")

                # Turn B: Review succeeds -> marks last_reviewed_sha.
                def standalone_review(title: str, _cwd: Path, call_mb: Callable) -> None:
                    self.assertIn("#99", title)
                    assert call_mb(["review", "--approve", "-m", "Standalone PR looks clean."]).returncode == 0

                codex.handlers.append(standalone_review)
                coord.poll_once(sync=True)
                self.assertEqual(coord._get_task("reviews", "99").get("last_reviewed_sha"), main_sha)

                # Merge standalone PR #99 -> poll_once visits tracked review, archives thread & deletes workspace!
                pr99 = provider.requests[99]
                provider.requests[99] = ChangeRequest(**{**pr99.__dict__, "state": "merged", "merged": True})
                coord.poll_once(sync=True)
                self.assertEqual(coord._get_task("reviews", "99").get("status"), "merged")
                self.assertIn(coord._get_task("reviews", "99")["review_thread_id"], codex.archived)
                self.assertFalse((paths.worktrees_dir / "github-42-pr-99-review").exists())
            finally:
                coord.close()


if __name__ == "__main__":
    unittest.main()
