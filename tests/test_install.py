"""Exercise workspace initialization, stdin secret import/rotation, Compose preflight wiring and examples."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from menderbug import __main__ as cli
from menderbug import projects, secrets
from menderbug.review import checks

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "synthetic-test-value"
TOKEN_ROTATED = "rotated-synthetic-value-99"


class Installation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = self.root / ".env"
        self.config = self.root / "projects.toml"
        self.checks_cfg = self.root / "checks.toml"
        self.run_secret("init")

    def run_secret(self, *args, data="", success=True):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        try:
            output = secrets.run_cli(list(args), root=self.root, stdin_bytes=raw)
        except secrets.SecretError as exc:
            output = str(exc)
            self.assertNotIn(TOKEN, output)
            self.assertNotIn(TOKEN_ROTATED, output)
            if success:
                self.fail(f"Expected success for {args!r}, got error: {output}")
            return output
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(TOKEN_ROTATED, output)
        if not success:
            self.fail(f"Expected failure for {args!r}, got output: {output}")
        return output

    def test_private_init_preserves_credentials_and_projects(self):
        for path in (self.env, self.config, self.checks_cfg):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_bytes(), b"")
            cli.require_private_config_file(path)
        self.assertTrue((self.root / "trusted-deps").is_dir())
        self.assertEqual((self.root / "trusted-deps").stat().st_mode & 0o777, 0o700)
        self.config.write_text("existing")
        self.run_secret("token", "github", "7", data=TOKEN)
        self.run_secret("init")
        with patch.object(projects, "ENV_FILE", self.env):
            self.assertEqual(projects.secret("GITHUB_TOKEN_7"), TOKEN)
            with patch("os.getuid", return_value=0):
                cli.require_private_config_file(self.config)
                secrets.verify_private_file(self.env)
                self.assertEqual(projects.secret("GITHUB_TOKEN_7"), TOKEN)
            with patch("os.geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(SystemExit):
                    cli.require_private_config_file(self.config)
                with self.assertRaises(secrets.SecretError):
                    secrets.verify_private_file(self.env)
                with self.assertRaises(projects.Failure):
                    projects.secret("GITHUB_TOKEN_7")
        self.assertEqual(self.config.read_text(), "existing")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "menderbug.secrets", "init"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("保留 .env", proc.stdout)

    def test_token_webhook_and_feishu_import_and_safe_replace_rotation(self):
        self.run_secret("feishu", "app-id", "gitlab", "12", data="cli_test12345")
        self.run_secret("feishu", "app-secret", "gitlab", "12", data=TOKEN)
        self.run_secret("feishu", "receive-id", "gitlab", "12", data="oc_chat_12")
        self.run_secret("feishu", "app-id", "github", "12", data="cli_gh12345")
        self.run_secret("feishu", "app-secret", "github", "12", data=TOKEN)
        self.run_secret(
            "feishu", "receive-id", "github", "12", data="user+bot@example.com"
        )
        self.run_secret("webhook", "github", "12", data="whsec_0123456789abcdef!@#")
        # Without --replace, duplicate keys are rejected.
        self.run_secret(
            "feishu", "app-id", "gitlab", "12", data="cli_other12345", success=False
        )
        self.run_secret(
            "webhook", "github", "12", data="whsec_other_value_12345", success=False
        )
        # With --replace, only the target key rotates atomically while keeping 0600 and sibling keys.
        self.run_secret("token", "github", "12", data=TOKEN)
        out = self.run_secret("token", "--replace", "github", "12", data=TOKEN_ROTATED)
        self.assertIn("已更新 GITHUB_TOKEN_12", out)
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        with patch.object(projects, "ENV_FILE", self.env):
            self.assertEqual(projects.secret("GITHUB_TOKEN_12"), TOKEN_ROTATED)
            self.assertEqual(
                projects.secret(
                    "GITHUB_WEBHOOK_SECRET_12",
                    pattern=projects.WEBHOOK_SECRET_PATTERN,
                    error="github_webhook_secret_missing_or_invalid",
                ),
                "whsec_0123456789abcdef!@#",
            )
        content = self.env.read_text()
        self.assertIn("FEISHU_APP_ID_12=cli_test12345", content)
        self.assertIn("FEISHU_RECEIVE_ID_12=oc_chat_12", content)
        self.assertIn("FEISHU_APP_ID_GITHUB_12=cli_gh12345", content)
        self.assertIn("FEISHU_RECEIVE_ID_GITHUB_12=user+bot@example.com", content)
        self.assertIn("GITHUB_WEBHOOK_SECRET_12=whsec_0123456789abcdef!@#", content)

        for bad in ("oc_a\nKEY=1", "oc_a b", "oc_a\0b"):
            self.run_secret(
                "feishu", "receive-id", "gitlab", "99", data=bad, success=False
            )
        for bad_wh in ("short", "has space in webhook secret", "line1\nline2_0123456789"):
            self.run_secret("webhook", "github", "99", data=bad_wh, success=False)

    def test_import_rejects_injection_and_duplicate_keys(self):
        for value in (TOKEN + "\nKEY=bad", TOKEN + "\0suffix", "short"):
            self.run_secret("token", "gitlab", "7", data=value, success=False)
            self.assertEqual(self.env.read_bytes(), b"")
        for key in (
            "GITLAB_BOT_TOKEN_7=",
            "export GITLAB_BOT_TOKEN_7: ",
            "\ufeffGITLAB_BOT_TOKEN_7=",
        ):
            with self.subTest(key=key):
                before = key + "existing\n"
                self.env.write_text(before)
                self.run_secret("token", "gitlab", "7", data=TOKEN, success=False)
                self.assertEqual(self.env.read_text(), before)

    def test_import_rejects_exposed_or_linked_files(self):
        target = self.root / "other"
        self.env.rename(target)
        for link in (self.env.symlink_to, self.env.hardlink_to):
            link(target)
            self.run_secret("token", "github", "7", data=TOKEN, success=False)
            with self.assertRaises(SystemExit):
                cli.require_private_config_file(self.env)
            self.env.unlink()
        target.rename(self.env)
        self.env.chmod(0o644)
        self.run_secret("init", success=False)
        self.run_secret("token", "github", "7", data=TOKEN, success=False)
        with self.assertRaises(SystemExit):
            cli.require_private_config_file(self.env)
        self.assertEqual(self.env.read_bytes(), b"")

    def test_compose_enforces_preflight_gate_and_hardened_menderbug_services(self):
        compose_text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        webhook_text = (ROOT / "compose.webhook.yaml").read_text(encoding="utf-8")
        self.assertFalse((ROOT / "bot").exists())
        self.assertIn("preflight:", compose_text)
        self.assertIn('command: ["--check"]', compose_text)
        self.assertIn("menderbug:", compose_text)
        self.assertIn("condition: service_completed_successfully", compose_text)
        self.assertIn("secret:", compose_text)
        self.assertIn("network_mode: none", compose_text)
        self.assertIn("prepare:", compose_text)
        self.assertIn("read_only: true", compose_text)
        self.assertIn("cap_drop: [ALL]", compose_text)
        self.assertIn("no-new-privileges:true", compose_text)
        self.assertIn("MENDERBUG_DATA", compose_text)
        self.assertIn("MENDERBUG_LOGS", compose_text)
        self.assertIn("MENDERBUG_TZ", compose_text)
        self.assertIn("menderbug:", webhook_text)
        self.assertIn('"127.0.0.1:8765:8765"', webhook_text)

    def test_examples_review_same_repository_without_publishing(self):
        for filename, provider in (
            ("projects.toml", "gitlab"),
            ("github.toml", "github"),
        ):
            with (
                self.subTest(provider=provider),
                patch.object(projects, "HOST", "gitlab.example.org"),
            ):
                (policy,) = projects.load(ROOT / "examples" / filename)
                self.assertEqual(policy.provider, provider)
                self.assertTrue(policy.allows(1))
                self.assertFalse(policy.publish)
                self.assertFalse(policy.fork_approvals)
                self.assertEqual(policy.queue_limit, 10)
        with patch.object(checks, "CONFIG", ROOT / "examples" / "checks.toml"):
            loaded_checks = checks.load_config()
            self.assertIn("12345", loaded_checks)

    def test_check_projects_prints_exact_gitlab_bot_username(self):
        policy = projects.Policy(
            path="group/repo",
            project_id=12345,
            features=("review",),
            review_mrs="all",
        )
        fake_project = SimpleNamespace(
            id=12345,
            check=lambda: None,
            bot_account=lambda: {"id": 99, "username": "project_12345_bot_a1b2c3"},
        )
        for sub in ("data", "logs", "reports"):
            (self.root / sub).mkdir(mode=0o700)
        buf = io.StringIO()
        with (
            patch.object(cli.paths, "DATA", self.root / "data"),
            patch.object(cli.paths, "LOG", self.root / "logs" / "events.log"),
            patch.object(cli.paths, "REPORTS", self.root / "reports"),
            patch.object(projects.Policy, "resolve", return_value=fake_project),
            redirect_stdout(buf),
        ):
            cli.check_projects([policy], {})
        self.assertIn("assignee=@project_12345_bot_a1b2c3", buf.getvalue())
