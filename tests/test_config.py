"""Tests for configuration loading, .env permission checks, and secret redaction."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from menderbug.config import (
    ConfigError,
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
