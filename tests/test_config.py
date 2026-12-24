"""Tests for configuration loading, .env permission checks, and secret redaction."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from menderbug.config import (
    ConfigError,
    FeishuTarget,
    RuntimePaths,
    load_projects,
    parse_dotenv,
    redact_secrets,
    write_secret_entry,
)


class ConfigTests(unittest.TestCase):
    def test_write_and_parse_dotenv_enforces_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            write_secret_entry(env_path, "GITHUB_TOKEN_101", "ghp_secretValue1234567890")
            self.assertEqual(os.stat(env_path).st_mode & 0o777, 0o600)
            parsed = parse_dotenv(env_path)
            self.assertEqual(parsed["GITHUB_TOKEN_101"], "ghp_secretValue1234567890")

            with self.assertRaises(ConfigError):
                write_secret_entry(env_path, "GITHUB_TOKEN_101", "ghp_other1234567890")

            write_secret_entry(env_path, "GITHUB_TOKEN_101", "ghp_updated1234567890", replace=True)
            self.assertEqual(parse_dotenv(env_path)["GITHUB_TOKEN_101"], "ghp_updated1234567890")

            os.chmod(env_path, 0o644)
            with self.assertRaises(ConfigError):
                parse_dotenv(env_path, check_permissions=True)

    def test_load_github_and_gitlab_projects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            write_secret_entry(env_path, "GITHUB_TOKEN_42", "github_pat_1234567890abcdef")
            write_secret_entry(env_path, "GITLAB_HOST", "gitlab.internal.example")
            write_secret_entry(env_path, "GITLAB_SERVICE_TOKEN_99", "glpat-serviceToken999")

            projects_toml = root / "projects.toml"
            projects_toml.write_text(
                """
[[projects]]
provider = "github"
path = "parallelarc/menderbug"
project_id = 42
github_bot_login = "parallelarc"
trusted_users = ["parallelarc", "ReviewerTwo"]
features = ["review", "issues"]
max_rounds = 3
test_command = "./tests/run"

[[projects]]
provider = "gitlab"
path = "team/core/service"
project_id = 77
gitlab_service_account_id = 99
trusted_users = ["alice"]
features = ["issues"]
""",
                encoding="utf-8",
            )

            configs, _ = load_projects(projects_toml, env_path)
            self.assertEqual(len(configs), 2)

            gh, gl = configs
            self.assertEqual(gh.key, "github-42")
            self.assertEqual(gh.bot_login, "parallelarc")
            self.assertTrue(gh.is_trusted_login("ParallelArc"))
            self.assertTrue(gh.is_trusted_login("reviewertwo"))
            self.assertFalse(gh.is_trusted_login("stranger"))
            self.assertEqual(gh.max_rounds, 3)
            self.assertEqual(gh.test_command, "./tests/run")

            self.assertEqual(gl.key, "gitlab-77")
            self.assertEqual(gl.gitlab_host, "gitlab.internal.example")
            self.assertEqual(gl.token, "glpat-serviceToken999")
            self.assertTrue(gl.enable_issues)
            self.assertFalse(gl.enable_review)
            self.assertTrue(gl.is_trusted_login("ALICE"))

    def test_feishu_settings_and_project_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects.toml"
            base = '[[projects]]\nprovider="github"\npath="owner/demo"\nproject_id=42\nbot_login="owner"\n'
            projects.write_text(base + 'features=["issues", "feishu"]\n')
            env = {"GITHUB_TOKEN": "example-token"}

            def load(**settings: str):
                return load_projects(projects, extra_env={**env, **settings})[0][0]

            self.assertFalse(load().feishu_notify)
            with self.assertRaisesRegex(ConfigError, "FEISHU_APP_SECRET.*FEISHU_RECEIVE_ID"):
                load(FEISHU_APP_ID="app")
            env.update(FEISHU_APP_ID="app", FEISHU_APP_SECRET="app-example-secret", FEISHU_RECEIVE_ID="ou_example")
            default = load()
            self.assertTrue(default.feishu_notify)
            self.assertEqual(default.feishu_host, "open.feishu.cn")
            self.assertEqual(default.busy_notify_seconds, 120)
            self.assertNotIn(default.feishu_app_secret, repr(default))
            for recipient, kind in (("ou_a", "open_id"), ("oc_b", "chat_id"), ("on_c", "union_id"),
                                    ("me@example.test", "email"), ("staff", "user_id")):
                self.assertEqual(load(FEISHU_RECEIVE_ID_42=recipient).feishu_receive_id_type, kind)
            custom = load(FEISHU_APP_ID_42="other", FEISHU_HOST_42="open.larksuite.com",
                          FEISHU_RECEIVE_ID_TYPE_42="user_id")
            self.assertEqual(custom.feishu_app_id, "other")
            self.assertEqual(custom.feishu_app_secret, default.feishu_app_secret)
            self.assertEqual(custom.feishu_host, "open.larksuite.com")
            self.assertEqual(custom.feishu_receive_id_type, "user_id")
            with self.assertRaisesRegex(ConfigError, "FEISHU_RECEIVE_ID_TYPE"):
                load(FEISHU_RECEIVE_ID_TYPE="unknown")
            for host in ("https://example.test", "example.test/path", "a..b", "foo@bar"):
                with self.assertRaisesRegex(ConfigError, "FEISHU_HOST"):
                    load(FEISHU_HOST=host)
            projects.write_text(base + 'feishu_notify=false\nbusy_notify_seconds=0\n')
            self.assertFalse(load().feishu_notify)
            self.assertEqual(load().busy_notify_seconds, 0)
            for invalid in ('feishu_notify=1', 'busy_notify_seconds=-1', 'busy_notify_seconds=true'):
                projects.write_text(base + invalid)
                with self.assertRaisesRegex(ConfigError, invalid.split("=")[0]):
                    load()

    def test_feishu_multi_targets_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects.toml"
            base = '[[projects]]\nprovider="github"\npath="owner/demo"\nproject_id=42\nbot_login="owner"\n'
            env = {
                "GITHUB_TOKEN": "example-token",
                "FEISHU_APP_ID": "app",
                "FEISHU_APP_SECRET": "app-example-secret",
            }

            def load(**settings: str):
                return load_projects(projects, extra_env={**env, **settings})[0][0]

            # Per-project list in projects.toml supports IDs, links, explicit types, and deduplicates in order.
            projects.write_text(
                base
                + 'feishu_receive_ids = [\n'
                + '  "https://applink.feishu.cn/client/chat/open?openChatId=oc_group1",\n'
                + '  "ou_alice",\n'
                + '  "https://applink.larksuite.com/client/chat/open?openId=ou_bob",\n'
                + '  "dev@example.test",\n'
                + '  "user_id:staff_001",\n'
                + '  "oc_group1",\n'
                + ']\n'
            )
            cfg = load()
            self.assertTrue(cfg.feishu_notify)
            self.assertEqual(
                cfg.feishu_targets,
                (
                    FeishuTarget("oc_group1", "chat_id"),
                    FeishuTarget("ou_alice", "open_id"),
                    FeishuTarget("ou_bob", "open_id"),
                    FeishuTarget("dev@example.test", "email"),
                    FeishuTarget("staff_001", "user_id"),
                ),
            )
            self.assertEqual(cfg.feishu_receive_id, "oc_group1")
            self.assertEqual(cfg.feishu_receive_id_type, "chat_id")

            # Comma-separated targets in .env work when projects.toml does not set feishu_receive_ids.
            projects.write_text(base)
            env_multi = load(
                FEISHU_RECEIVE_ID="oc_g1, https://applink.feishu.cn/client/chat/open?openChatId=oc_g2, ou_u1"
            )
            self.assertEqual(
                env_multi.feishu_targets,
                (
                    FeishuTarget("oc_g1", "chat_id"),
                    FeishuTarget("oc_g2", "chat_id"),
                    FeishuTarget("ou_u1", "open_id"),
                ),
            )

            # Explicitly disabling via feishu_notify=false or empty feishu_receive_ids does not require FEISHU_RECEIVE_ID.
            projects.write_text(base + "feishu_notify = false\n")
            self.assertFalse(load().feishu_notify)
            projects.write_text(base + "feishu_receive_ids = []\n")
            self.assertFalse(load().feishu_notify)

            # Invalid feishu_receive_ids or unsupported Feishu link fails fast with targeted error message.
            for invalid, pattern in (
                ('feishu_receive_ids = "oc_not_a_list"\n', "feishu_receive_ids"),
                ('feishu_receive_ids = [""]\n', "feishu_receive_ids"),
                ('feishu_receive_ids = ["https://applink.feishu.cn/T/invite_only"]\n', "unsupported Feishu link"),
            ):
                projects.write_text(base + invalid)
                with self.assertRaisesRegex(ConfigError, pattern):
                    load()

            # Invalid feishu_mentions (tested WITH valid feishu_receive_ids so feishu_mentions validation runs!).
            with_target = base + 'feishu_receive_ids = ["oc_group1"]\n'
            for invalid_mention in (
                'feishu_mentions = ["not-a-table"]\n',
                'feishu_mentions = { "alice" = "oc_group_is_not_user" }\n',
                'feishu_mentions = { "alice" = "all" }\n',
                'feishu_mentions = { "alice" = "user_id:all" }\n',
                'feishu_mentions = { "alice" = "chat_id:oc_group1" }\n',
                'feishu_mentions = { "alice" = "https://applink.feishu.cn/client/chat/open?openChatId=oc_g1" }\n',
            ):
                projects.write_text(with_target + invalid_mention)
                with self.assertRaisesRegex(ConfigError, "feishu_mentions"):
                    load()

            projects.write_text(
                base
                + 'feishu_receive_ids = ["oc_group1"]\n'
                + '[projects.feishu_mentions]\n'
                + '"Alice" = "ou_alice123"\n'
                + '"bob" = "https://applink.feishu.cn/client/chat/open?openId=ou_bob456"\n'
                + '"charlie" = "查理"\n'
                + '"dave" = "user_id:staff_789"\n'
            )
            mapped_cfg = load()
            self.assertEqual(
                dict(mapped_cfg.feishu_mentions),
                {
                    "alice": "open_id:ou_alice123",
                    "bob": "open_id:ou_bob456",
                    "charlie": "name:查理",
                    "dave": "user_id:staff_789",
                },
            )

    def test_redact_secrets_scrubs_known_and_pattern_tokens(self) -> None:
        raw = "Error with customSecretToken98765 and ghp_ABCDEF1234567890abcdef and glpat-xyz12345678"
        cleaned = redact_secrets(raw, ("customSecretToken98765",))
        self.assertNotIn("customSecretToken98765", cleaned)
        self.assertNotIn("ghp_ABCDEF", cleaned)
        self.assertNotIn("glpat-xyz", cleaned)
        self.assertEqual(cleaned.count("[REDACTED]"), 3)

    def test_runtime_paths_creates_private_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = RuntimePaths.resolve(Path(tmp))
            paths.ensure_dirs()
            for folder in (paths.data_dir, paths.logs_dir, paths.state_dir, paths.repos_dir, paths.worktrees_dir):
                self.assertTrue(folder.is_dir())


if __name__ == "__main__":
    unittest.main()
