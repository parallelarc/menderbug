"""Tests for CLI secret management, preflight diagnostics, standalone PR review, and manual pushes."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from typing import Callable
import unittest
from unittest.mock import patch

from menderbug.__main__ import main, run_preflight
from menderbug.codex_rpc import CodexAppClient
from menderbug.config import ProjectConfig, RuntimePaths
from menderbug.coordinator import ProjectCoordinator
from menderbug.providers import Actor, ChangeRequest, Issue
from menderbug.worktrees import run_git
from tests.test_codex_rpc import MOCK_SERVER_CODE
from tests.test_workflow import InMemoryProvider, ScriptedCodex, _init_seed_remote


class CliAndEdgeWorkflowTests(unittest.TestCase):
    def test_secret_init_token_import_and_preflight_check(self) -> None:
        class RepoHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if self.path == "/user":
                    self.wfile.write(json.dumps({"id": 1, "login": "parallelarc"}).encode("utf-8"))
                elif self.path == "/repos/parallelarc/menderbug":
                    self.wfile.write(
                        json.dumps({"id": 42, "full_name": "parallelarc/menderbug", "default_branch": "main"}).encode("utf-8")
                    )

        srv = HTTPServer(("127.0.0.1", 0), RepoHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                with patch.dict("os.environ", {"MENDERBUG_ROOT": str(root)}):
                    self.assertEqual(main(["secret", "init"]), 0)
                    fake_stdin = io.StringIO("ghp_validSecretToken123456\n")
                    fake_stdin.isatty = lambda: False  # type: ignore[attr-defined]
                    with patch("sys.stdin", fake_stdin):
                        self.assertEqual(main(["secret", "token", "github", "42"]), 0)

                (root / "projects.toml").write_text(
                    f"""
[[projects]]
provider = "github"
path = "parallelarc/menderbug"
project_id = 42
github_bot_login = "parallelarc"
trusted_users = ["parallelarc"]
api_base_url = "http://127.0.0.1:{port}"
""",
                    encoding="utf-8",
                )
                mock_codex = CodexAppClient(command=[sys.executable, "-u", "-c", MOCK_SERVER_CODE])
                try:
                    results = run_preflight(root, codex_client=mock_codex)
                    self.assertEqual(len(results), 1)
                    self.assertEqual(results[0]["key"], "github-42")
                    self.assertEqual(results[0]["bot"], "parallelarc")
                finally:
                    mock_codex.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_dirty_worktree_rejected_and_standalone_pr_review_and_at_review_routing(self) -> None:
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
                # 1. Deliver rejects dirty uncommitted working tree, succeeds once committed.
                provider.issues[1] = Issue(
                    iid=1, title="Test dirty check", body="Do work", state="open", url="", author=owner, assignees=(owner,)
                )

                def dev_dirty_then_clean(_t: str, cwd: Path, call_mb: Callable) -> None:
                    (cwd / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
                    bad = call_mb(["deliver", "-m", "should fail"])
                    self.assertNotEqual(bad.returncode, 0)
                    self.assertIn("uncommitted changes", bad.stderr)
                    run_git(["add", "dirty.txt"], cwd=cwd)
                    run_git(["commit", "-m", "feat: add dirty.txt"], cwd=cwd)
                    ok = call_mb(["deliver", "-m", "committed properly"])
                    self.assertEqual(ok.returncode, 0, ok.stderr)

                def review_ok(_t: str, _cwd: Path, call_mb: Callable) -> None:
                    assert call_mb(["review", "--approve", "-m", "LGTM"]).returncode == 0

                codex.handlers.extend([dev_dirty_then_clean, review_ok])
                coord.poll_once(sync=True)
                self.assertEqual(len(codex.turns), 2)

                # 2. Human comments `@review please double-check` -> routes directly to Review instead of Dev!
                provider.add_comment(pr_number=30, author=owner, body="@review please double-check edge cases")

                def review_direct(title: str, _cwd: Path, call_mb: Callable) -> None:
                    self.assertIn("[Review]", title)
                    assert call_mb(["review", "--approve", "-m", "Re-verified!"]).returncode == 0

                codex.handlers.append(review_direct)
                coord.poll_once(sync=True)
                self.assertEqual(len(codex.turns), 3)

                # 3. Standalone PR (not linked to any Issue) assigned to bot gets reviewed cleanly.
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

                def standalone_review(title: str, _cwd: Path, call_mb: Callable) -> None:
                    self.assertIn("#99", title)
                    assert call_mb(["review", "--approve", "-m", "Standalone PR looks clean."]).returncode == 0

                codex.handlers.append(standalone_review)
                coord.poll_once(sync=True)
                self.assertEqual(len(codex.turns), 4)
            finally:
                coord.close()


if __name__ == "__main__":
    unittest.main()
