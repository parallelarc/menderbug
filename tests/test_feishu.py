"""Offline Feishu transport, cache and redaction tests."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import unittest
from unittest.mock import patch
import urllib.error

from menderbug.config import ConfigError, FeishuTarget, ProjectConfig
from menderbug.feishu import FeishuClient
from tests.test_providers import _FakeHttpResponse


class FeishuTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = ProjectConfig(
            provider="github", project_id=42, path="owner/repo", token="example-pat",
            bot_login="owner", trusted_users=frozenset({"owner"}), features=frozenset({"issues"}),
            feishu_notify=True, feishu_app_id="app", feishu_app_secret="example-secret",
            feishu_receive_id="oc_sample", feishu_receive_id_type="chat_id", feishu_host="chat.example.test",
        )
        self.client = FeishuClient(self.config)
        self.auth = _FakeHttpResponse(200, {"code": 0, "tenant_access_token": "example-tenant", "expire": 7200})
        self.success = _FakeHttpResponse(200, {"code": 0})

    def test_cached_token_refresh_and_redacted_text(self) -> None:
        summary = "example-secret example-pat example-tenant " + "长" * 600
        with patch("urllib.request.urlopen", side_effect=[self.auth, self.success, self.success, self.auth, self.success]) as http:
            with patch("menderbug.feishu.time.monotonic", return_value=100):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(lambda _: self.client.check(), range(10)))
                self.assertEqual(http.call_count, 1)
                for _ in range(2):
                    self.assertTrue(self.client.send("待合并", "PR #30", "https://example.test/30", summary))
            self.assertEqual(http.call_count, 3)
            with patch("menderbug.feishu.time.monotonic", return_value=7290):
                self.assertTrue(self.client.send("待合并", "PR #30", "https://example.test/30", summary))
            self.assertEqual(http.call_count, 5)
        auth, message = [call.args[0] for call in http.call_args_list[:2]]
        self.assertEqual(auth.full_url, "https://chat.example.test/open-apis/auth/v3/tenant_access_token/internal")
        self.assertEqual(json.loads(auth.data), {"app_id": "app", "app_secret": "example-secret"})
        self.assertEqual(message.full_url, "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=chat_id")
        self.assertEqual(message.get_header("Authorization"), "Bearer example-tenant")
        data = json.loads(message.data)
        self.assertEqual(data["receive_id"], "oc_sample")
        self.assertEqual(data["msg_type"], "text")
        text = json.loads(data["content"])["text"]
        self.assertIn("owner/repo · PR #30\nhttps://example.test/30", text)
        self.assertNotIn("example-", text)
        self.assertTrue(text.endswith("…"))
        self.assertEqual(len(text.splitlines()[-1]), 500)

    def test_invalid_token_refreshes_once_even_on_http_error(self) -> None:
        renewed = _FakeHttpResponse(200, {"code": 0, "tenant_access_token": "renewed-token"})
        for code in (99991661, 99991663, 99991668):
            failure = urllib.error.HTTPError("https://chat.example.test", 400, "invalid", {},
                                             io.BytesIO(json.dumps({"code": code}).encode()))
            client = FeishuClient(self.config)
            with patch("urllib.request.urlopen", side_effect=[self.auth, failure, renewed, self.success]) as http:
                self.assertTrue(client.send("裁决", "Issue #1", "", "需要确认"))
                self.assertEqual(http.call_count, 4)
                self.assertEqual(http.call_args.args[0].get_header("Authorization"), "Bearer renewed-token")
        invalid = _FakeHttpResponse(200, {"code": 99991661, "msg": "example-tenant"})
        with patch("urllib.request.urlopen", side_effect=[self.auth, invalid, renewed, invalid]) as http:
            with self.assertLogs("menderbug.feishu", "WARNING") as logs:
                self.assertFalse(self.client.send("裁决", "Issue #1", "", "需要确认"))
            self.assertEqual(http.call_count, 4)
            self.assertNotIn("example-tenant", str(logs.output))

    def test_check_and_send_do_not_expose_errors(self) -> None:
        with patch("urllib.request.urlopen", side_effect=TimeoutError("example-secret example-tenant")):
            with self.assertRaises(ConfigError) as caught:
                self.client.check()
            self.assertNotIn("example-", str(caught.exception))
            with self.assertLogs("menderbug.feishu", "WARNING") as logs:
                self.assertFalse(self.client.send("裁决", "Issue #1", "", "待确认"))
            self.assertNotIn("example-", str(logs.output))

    def test_multi_target_send_isolates_failures_and_reuses_token(self) -> None:
        multi_cfg = ProjectConfig(
            provider="github", project_id=42, path="owner/repo", token="example-pat",
            bot_login="owner", trusted_users=frozenset({"owner"}), features=frozenset({"issues"}),
            feishu_notify=True, feishu_app_id="app", feishu_app_secret="example-secret",
            feishu_receive_id="oc_group1", feishu_receive_id_type="chat_id",
            feishu_targets=(
                FeishuTarget("oc_group1", "chat_id"),
                FeishuTarget("oc_not_joined", "chat_id"),
                FeishuTarget("ou_maintainer", "open_id"),
            ),
            feishu_host="chat.example.test",
        )
        client = FeishuClient(multi_cfg)
        not_in_chat = _FakeHttpResponse(200, {"code": 230002, "msg": "bot not in chat"})
        with patch(
            "urllib.request.urlopen",
            side_effect=[self.auth, self.success, not_in_chat, self.success],
        ) as http:
            with self.assertLogs("menderbug.feishu", "WARNING") as logs:
                self.assertTrue(client.send("待合并", "PR #30", "https://example.test/30", "审查通过"))
            self.assertEqual(http.call_count, 4)
            self.assertIn("230002", str(logs.output))

        sent_requests = [call.args[0] for call in http.call_args_list[1:]]
        self.assertEqual(
            [req.full_url for req in sent_requests],
            [
                "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=chat_id",
                "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=chat_id",
                "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=open_id",
            ],
        )
        self.assertEqual(
            [json.loads(req.data)["receive_id"] for req in sent_requests],
            ["oc_group1", "oc_not_joined", "ou_maintainer"],
        )

        # Returns False only when every target fails.
        failing_client = FeishuClient(multi_cfg)
        with patch(
            "urllib.request.urlopen",
            side_effect=[self.auth, not_in_chat, not_in_chat, not_in_chat],
        ):
            with self.assertLogs("menderbug.feishu", "WARNING"):
                self.assertFalse(failing_client.send("待合并", "PR #30", "https://example.test/30", "审查通过"))
