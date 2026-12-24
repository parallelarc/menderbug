"""Offline Feishu transport, cache and redaction tests."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import unittest
from unittest.mock import patch
import urllib.error

from menderbug.config import ConfigError, FeishuTarget, ProjectConfig
from menderbug.feishu import FeishuClient, FeishuMention
from tests.test_providers import _FakeHttpResponse


def _card_markdown(raw_request_data: bytes) -> str:
    card = json.loads(json.loads(raw_request_data)["content"])
    parts = [card["header"]["title"]["content"]]
    for el in card["elements"]:
        if el.get("tag") == "markdown":
            parts.append(el["content"])
        elif el.get("tag") == "note":
            parts.extend(n.get("content", "") for n in el.get("elements", ()))
    return "\n".join(parts)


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
        self.assertEqual(data["msg_type"], "interactive")
        card = json.loads(data["content"])
        self.assertEqual(card["header"]["title"]["content"], "待合并 · PR #30")
        card_dump = json.dumps(card, ensure_ascii=False)
        self.assertIn("owner/repo", card_dump)
        self.assertIn("https://example.test/30", card_dump)
        self.assertNotIn("example-", card_dump)
        md_blocks = [el["content"] for el in card["elements"] if el.get("tag") == "markdown"]
        self.assertTrue(md_blocks[-1].endswith("…"))
        self.assertEqual(len(md_blocks[-1]), 500)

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

    def test_group_mentions_auto_match_homonym_fallback_and_at_injection_defense(self) -> None:
        cfg = ProjectConfig(
            provider="gitlab", project_id=669, path="team/repo", token="example-pat",
            bot_login="bot", trusted_users=frozenset({"zhangsan", "lisi", "wangwu", "parallelarc", "notinchat"}),
            features=frozenset({"review"}),
            feishu_notify=True, feishu_app_id="app", feishu_app_secret="example-secret",
            feishu_receive_id="oc_topic", feishu_receive_id_type="chat_id",
            feishu_targets=(
                FeishuTarget("oc_topic", "chat_id"),
                FeishuTarget("ou_dm_target", "open_id"),
            ),
            feishu_mentions=(("parallelarc", "open_id:ou_explicit"),),
            feishu_host="chat.example.test",
        )
        client = FeishuClient(cfg)
        members_page_1 = _FakeHttpResponse(
            200,
            {
                "code": 0,
                "data": {
                    "items": [
                        {"member_id": "ou_zhang1", "name": "张三", "is_agent": False},
                        {"member_id": "ou_bot", "name": "机器人", "is_agent": True},
                        {"member_id": "ou_dup_1", "name": "重名同学", "is_agent": False},
                    ],
                    "has_more": True,
                    "page_token": "p2",
                },
            },
        )
        members_page_2 = _FakeHttpResponse(
            200,
            {
                "code": 0,
                "data": {
                    "items": [
                        {"member_id": "ou_dup_2", "name": "重名同学", "is_agent": False},
                    ],
                    "has_more": False,
                },
            },
        )
        mentions = (
            FeishuMention(login="parallelarc", name=""),
            FeishuMention(login="zhangsan", name="张三"),
            FeishuMention(login="lisi", name="重名同学"),
            FeishuMention(login="notinchat", name="未入群"),
        )
        malicious_summary = '请检查 <at user_id="all">所有人</at> 与 List<int> 边界'
        with patch(
            "urllib.request.urlopen",
            side_effect=[
                self.auth,
                members_page_1,
                members_page_2,
                self.success,
                self.success,
                self.success,
                self.success,
            ],
        ) as http:
            with patch("menderbug.feishu.time.monotonic", return_value=200.0):
                self.assertTrue(
                    client.send("审查需修改", "MR !215", "https://gitlab.test/215", malicious_summary, mentions=mentions)
                )
                # Second send within TTL uses cached member list (no extra GET /members calls!).
                self.assertTrue(
                    client.send(
                        "审查通过，待人工合并",
                        "MR !215",
                        "https://gitlab.test/215",
                        "LGTM",
                        mentions=(FeishuMention(login="zhangsan", name="张三"),),
                    )
                )
        # 1 auth + 2 paginated member GETs + 2 sends + 2 sends = 7 HTTP requests total.
        self.assertEqual(http.call_count, 7)
        reqs = [call.args[0] for call in http.call_args_list]
        self.assertEqual(reqs[1].get_method(), "GET")
        self.assertIn("/im/v1/chats/oc_topic/members?member_id_type=open_id&page_size=100", reqs[1].full_url)
        self.assertIn("page_token=p2", reqs[2].full_url)

        group_msg = _card_markdown(reqs[3].data)
        dm_msg = _card_markdown(reqs[4].data)

        # Group message resolves explicit open_id, auto-matched unique name, homonym fallback, and missing member fallback.
        self.assertIn('<at id="ou_explicit"></at>', group_msg)
        self.assertIn('<at id="ou_zhang1"></at>', group_msg)
        self.assertIn("@重名同学 (lisi)", group_msg)
        self.assertNotIn("ou_dup_", group_msg)
        self.assertIn("@未入群 (notinchat)", group_msg)
        # Untrusted <at user_id="all"> / <at id="all"> in summary is neutralized, while List<int> remains readable.
        self.assertNotIn('<at user_id="all">', group_msg)
        self.assertNotIn('<at id="all">', group_msg)
        self.assertIn("List<int>", group_msg)

        # Direct 1-on-1 open_id message does NOT contain group <at> tags.
        self.assertNotIn("<at ", dm_msg)

    def test_in_thread_reply_and_deleted_topic_fallback(self) -> None:
        root_ok = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_root_1"}})
        reply_ok = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_reply_1"}})
        deleted_err = _FakeHttpResponse(200, {"code": 230011, "msg": "message withdrawn"})
        new_root_ok = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_root_2"}})

        with patch(
            "urllib.request.urlopen",
            side_effect=[self.auth, root_ok, reply_ok, deleted_err, new_root_ok],
        ) as http:
            ok1, roots1 = self.client.send_with_threads(
                "审查需修改", "MR !10", "https://example.test/10", "### 问题\n1. 修复边界",
                subject="策略优化", commit_sha="1234567890ab",
            )
            self.assertTrue(ok1)
            self.assertEqual(roots1, {"chat_id:oc_sample": "om_root_1"})

            ok2, roots2 = self.client.send_with_threads(
                "审查通过，待人工合并", "MR !10", "https://example.test/10", "已修复",
                commit_sha="abcdef123456", thread_roots=roots1,
            )
            self.assertTrue(ok2)
            self.assertEqual(roots2, {"chat_id:oc_sample": "om_root_1"})

            # If root message was deleted in Feishu, automatically falls back to a new root topic card!
            ok3, roots3 = self.client.send_with_threads(
                "Review 请求人工裁决", "MR !10", "", "需要确认", thread_roots=roots2,
            )
            self.assertTrue(ok3)
            self.assertEqual(roots3, {"chat_id:oc_sample": "om_root_2"})

        reqs = [call.args[0] for call in http.call_args_list]
        self.assertIn("/im/v1/messages?receive_id_type=chat_id", reqs[1].full_url)
        root_card = json.loads(json.loads(reqs[1].data)["content"])
        self.assertEqual(root_card["header"]["template"], "orange")
        self.assertIn("**问题**\n1. 修复边界", _card_markdown(reqs[1].data))

        self.assertIn("/im/v1/messages/om_root_1/reply", reqs[2].full_url)
        reply_body = json.loads(reqs[2].data)
        self.assertTrue(reply_body["reply_in_thread"])
        self.assertEqual(json.loads(reply_body["content"])["header"]["template"], "green")

        # Empty URL omits button action element so Feishu Card schema stays valid.
        fallback_card = json.loads(json.loads(reqs[4].data)["content"])
        self.assertFalse(any(el.get("tag") == "action" for el in fallback_card["elements"]))

        # Verify HTTP 400 Feishu codes: 230020 (rate limit) & 230027 (permission) keep root without extra create,
        # while 230019 (topic does not exist) rebuilds and saves new root.
        def http400(code: int) -> urllib.error.HTTPError:
            return urllib.error.HTTPError(
                "https://chat.example.test",
                400,
                "bad request",
                {},
                io.BytesIO(json.dumps({"code": code, "msg": f"err-{code}"}).encode()),
            )

        for recoverable_code in (230020, 230027):
            with patch("urllib.request.urlopen", side_effect=[http400(recoverable_code), reply_ok]) as rec_http:
                with self.assertLogs("menderbug.feishu", "WARNING"):
                    ok_err, kept_roots = self.client.send_with_threads(
                        "Review 请求人工裁决", "MR !10", "https://example.test/10", "限流或权限波动",
                        thread_roots={"chat_id:oc_sample": "om_root_2"},
                    )
                self.assertFalse(ok_err)
                self.assertEqual(kept_roots, {"chat_id:oc_sample": "om_root_2"})
                self.assertEqual(rec_http.call_count, 1)

                ok_after, after_roots = self.client.send_with_threads(
                    "审查通过，待人工合并", "MR !10", "https://example.test/10", "恢复后继续回复原话题",
                    thread_roots=kept_roots,
                )
                self.assertTrue(ok_after)
                self.assertEqual(after_roots, {"chat_id:oc_sample": "om_root_2"})
                self.assertEqual(rec_http.call_count, 2)
                self.assertIn("/im/v1/messages/om_root_2/reply", rec_http.call_args.args[0].full_url)

        root_3 = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_root_3"}})
        with patch("urllib.request.urlopen", side_effect=[http400(230019), root_3]) as topic_http:
            ok_rebuilt, rebuilt_roots = self.client.send_with_threads(
                "审查通过，待人工合并", "MR !10", "https://example.test/10", "原话题不存在时重建",
                thread_roots={"chat_id:oc_sample": "om_root_2"},
            )
            self.assertTrue(ok_rebuilt)
            self.assertEqual(rebuilt_roots, {"chat_id:oc_sample": "om_root_3"})
            self.assertEqual(topic_http.call_count, 2)
            self.assertIn("/im/v1/messages/om_root_2/reply", topic_http.call_args_list[0].args[0].full_url)
            self.assertIn("/im/v1/messages?receive_id_type=chat_id", topic_http.call_args_list[1].args[0].full_url)

    def test_explicit_name_does_not_fallback_to_git_name_and_incomplete_roster_degrades_safely(self) -> None:
        # 1. Explicit display name mapping "alice" -> "乙", while Git display name is "甲" and group only has another "甲".
        cfg_mapped = ProjectConfig(
            provider="gitlab", project_id=669, path="team/repo", token="example-pat",
            bot_login="bot", trusted_users=frozenset({"alice"}), features=frozenset({"review"}),
            feishu_notify=True, feishu_app_id="app", feishu_app_secret="example-secret",
            feishu_receive_id="oc_topic", feishu_receive_id_type="chat_id",
            feishu_mentions=(("alice", "name:乙"),),
            feishu_host="chat.example.test",
        )
        client_mapped = FeishuClient(cfg_mapped)
        only_jia = _FakeHttpResponse(
            200,
            {
                "code": 0,
                "data": {
                    "items": [{"member_id": "ou_other_jia", "name": "甲", "is_agent": False}],
                    "has_more": False,
                },
            },
        )
        with patch("urllib.request.urlopen", side_effect=[self.auth, only_jia, self.success]) as http:
            with patch("menderbug.feishu.time.monotonic", return_value=300.0):
                self.assertTrue(
                    client_mapped.send(
                        "审查需修改", "MR !1", "https://gitlab.test/1", "请修改",
                        mentions=(FeishuMention(login="alice", name="甲"),),
                    )
                )
        sent_md = _card_markdown(http.call_args_list[-1].args[0].data)
        self.assertNotIn("ou_other_jia", sent_md)
        self.assertNotIn("<at ", sent_md)
        self.assertIn("@甲 (alice)", sent_md)

        # 2. Incomplete pagination (page cap reached with has_more=True) degrades to plain text instead of @-ing page-1 match.
        client_paginated = FeishuClient(self.config)
        endless_pages = [
            _FakeHttpResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "items": ([{"member_id": "ou_page1_zhang", "name": "张三", "is_agent": False}] if i == 0 else []),
                        "has_more": True,
                        "page_token": f"next_{i + 1}",
                    },
                },
            )
            for i in range(10)
        ]
        with patch("urllib.request.urlopen", side_effect=[self.auth, *endless_pages, self.success]) as http2:
            with patch("menderbug.feishu.time.monotonic", return_value=400.0):
                self.assertTrue(
                    client_paginated.send(
                        "审查需修改", "MR !2", "https://gitlab.test/2", "请修改",
                        mentions=(FeishuMention(login="zhangsan", name="张三"),),
                    )
                )
        sent_md2 = _card_markdown(http2.call_args_list[-1].args[0].data)
        self.assertNotIn("ou_page1_zhang", sent_md2)
        self.assertNotIn("<at ", sent_md2)
        self.assertIn("@张三 (zhangsan)", sent_md2)

    def test_transient_reply_failure_preserves_root_topic_and_continues_other_targets(self) -> None:
        multi_cfg = ProjectConfig(
            provider="github", project_id=42, path="owner/repo", token="example-pat",
            bot_login="owner", trusted_users=frozenset({"owner"}), features=frozenset({"review"}),
            feishu_notify=True, feishu_app_id="app", feishu_app_secret="example-secret",
            feishu_receive_id="oc_g1", feishu_receive_id_type="chat_id",
            feishu_targets=(
                FeishuTarget("oc_g1", "chat_id"),
                FeishuTarget("oc_g2", "chat_id"),
            ),
            feishu_host="chat.example.test",
        )
        client = FeishuClient(multi_cfg)
        root_g1 = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_g1_root"}})
        root_g2 = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_g2_root"}})
        reply_ok = _FakeHttpResponse(200, {"code": 0, "data": {"message_id": "om_reply"}})

        with patch(
            "urllib.request.urlopen",
            side_effect=[
                self.auth,
                root_g1,
                root_g2,
                TimeoutError("g1 reply timeout"),
                reply_ok,
                TimeoutError("g1 reply timeout again"),
                TimeoutError("g2 reply timeout"),
                reply_ok,
                reply_ok,
            ],
        ) as http:
            ok1, roots1 = client.send_with_threads("审查需修改", "PR #1", "https://example.test/1", "第一轮")
            self.assertTrue(ok1)
            self.assertEqual(roots1, {"chat_id:oc_g1": "om_g1_root", "chat_id:oc_g2": "om_g2_root"})

            # g1 times out on /reply, g2 succeeds -> must NOT rebuild new root on g1, must keep om_g1_root!
            with self.assertLogs("menderbug.feishu", "WARNING"):
                ok2, roots2 = client.send_with_threads(
                    "Review 请求人工裁决", "PR #1", "https://example.test/1", "第二轮", thread_roots=roots1
                )
            self.assertTrue(ok2)
            self.assertEqual(roots2, {"chat_id:oc_g1": "om_g1_root", "chat_id:oc_g2": "om_g2_root"})

            # Both g1 and g2 time out -> returns False, AND still preserves both original root IDs!
            with self.assertLogs("menderbug.feishu", "WARNING"):
                ok3, roots3 = client.send_with_threads(
                    "Review 请求人工裁决", "PR #1", "https://example.test/1", "重试轮", thread_roots=roots2
                )
            self.assertFalse(ok3)
            self.assertEqual(roots3, {"chat_id:oc_g1": "om_g1_root", "chat_id:oc_g2": "om_g2_root"})

            # Next notification after recovery still replies in-thread on BOTH original root IDs!
            ok4, roots4 = client.send_with_threads(
                "审查通过，待人工合并", "PR #1", "https://example.test/1", "已通过", thread_roots=roots3
            )
            self.assertTrue(ok4)
            self.assertEqual(roots4, {"chat_id:oc_g1": "om_g1_root", "chat_id:oc_g2": "om_g2_root"})

        urls = [call.args[0].full_url for call in http.call_args_list[1:]]
        self.assertEqual(
            urls,
            [
                "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=chat_id",
                "https://chat.example.test/open-apis/im/v1/messages?receive_id_type=chat_id",
                "https://chat.example.test/open-apis/im/v1/messages/om_g1_root/reply",
                "https://chat.example.test/open-apis/im/v1/messages/om_g2_root/reply",
                "https://chat.example.test/open-apis/im/v1/messages/om_g1_root/reply",
                "https://chat.example.test/open-apis/im/v1/messages/om_g2_root/reply",
                "https://chat.example.test/open-apis/im/v1/messages/om_g1_root/reply",
                "https://chat.example.test/open-apis/im/v1/messages/om_g2_root/reply",
            ],
        )
