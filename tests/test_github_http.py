"""GitHub transport recovery without live requests or writes."""

import unittest
from unittest.mock import Mock, call, patch

from menderbug.github import client


class GitHubTransport(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch.object(client.http.client, "HTTPSConnection"))
        self.sleep = self.enterContext(patch.object(client.time, "sleep"))
        self.enterContext(patch.object(client, "BACKOFF", {}))
        self.first, self.next = Mock(), Mock()
        self.connect.side_effect = [self.first, self.next]
        for conn in (self.first, self.next):
            response = conn.getresponse.return_value
            response.status = 200
            response.getheader.return_value = None
            response.read.return_value = b'{"id": 23}'

    def test_timeout_reading_github_retries_once_on_a_new_connection(self):
        self.first.getresponse.return_value.read.side_effect = TimeoutError
        self.next.getresponse.return_value.status = 304
        cache = {"/comments": ("etag", [{"id": 12}])}
        self.assertEqual(client.request("stub", "/comments", cache=cache), [{"id": 12}])
        self.sleep.assert_called_once_with(1)
        for conn in (self.first, self.next):
            conn.close.assert_called_once()
            self.assertEqual(conn.request.call_args.kwargs["headers"]["If-None-Match"], "etag")

    def test_read_timeout_is_bounded(self):
        for conn in (self.first, self.next):
            conn.getresponse.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            client.request("stub", "/comments")
        self.sleep.assert_called_once_with(1)
        self.assertEqual(self.connect.call_count, 2)

    def test_batch_reuses_transport_only_and_keeps_writes_separate(self):
        response = self.first.getresponse.return_value
        response.will_close = False
        response.read.side_effect = [b'{"id": 1}', b'{"id": 2}']
        with client.read_batch():
            self.assertEqual(client.request("stub", "/pulls/1"), {"id": 1})
            self.assertEqual(client.request("stub", "/comments", {}), {"id": 23})
            self.assertEqual(client.request("stub", "/pulls/1"), {"id": 2})
            self.first.close.assert_not_called()
        self.first.connect.assert_called_once()
        self.assertEqual(self.first.request.call_count, 2)
        self.assertEqual(self.next.request.call_args.args[0], "POST")
        self.first.close.assert_called_once()
        self.next.close.assert_called_once()

    def test_stale_batch_connection_reopens_only_for_a_read(self):
        self.first.getresponse.return_value.will_close = False
        with client.read_batch():
            client.request("stub", "/comments")
            self.first.getresponse.side_effect = client.http.client.RemoteDisconnected()
            self.assertEqual(client.request("stub", "/pulls/1"), {"id": 23})
        self.assertEqual(self.first.request.call_count, 2)
        self.first.close.assert_called_once()
        self.next.request.assert_called_once()

    def test_batch_never_shares_connections_between_tokens_or_after_exit(self):
        self.first.getresponse.return_value.will_close = False
        self.next.getresponse.return_value.will_close = False
        with self.assertRaises(ValueError), client.read_batch():
            client.request("first", "/user")
            client.request("second", "/user")
            raise ValueError("interrupt delivery")
        self.first.close.assert_called_once()
        self.next.close.assert_called_once()
        self.assertEqual(self.connect.call_count, 2)

    def test_write_connection_timeout_is_safe_before_request(self):
        self.first.connect.side_effect = TimeoutError
        self.assertEqual(client.request("stub", "/comments", {"body": "test"}), {"id": 23})
        self.first.request.assert_not_called()
        self.next.request.assert_called_once()
        self.sleep.assert_called_once_with(1)

    def test_ambiguous_writes_must_not_be_replayed(self):
        for method, data in ((None, {}), ("POST", None), ("PATCH", {}), ("DELETE", None)):
            with self.subTest(method=method):
                self.connect.side_effect = [self.first, self.next]
                self.first.getresponse.side_effect = TimeoutError
                with self.assertRaises(TimeoutError) as raised:
                    client.request("stub", "/comments", data, method)
                self.assertFalse(getattr(raised.exception, "before_send", False))
                self.next.request.assert_not_called()
                self.sleep.assert_not_called()

    def test_recheck_rate_limit_before_retry(self):
        self.first.getresponse.side_effect = TimeoutError
        quota = client.hashlib.sha256(b"stub").digest()
        self.sleep.side_effect = lambda _: client.BACKOFF.update({quota: client.time.time() + 30})
        with self.assertRaises(client.RateLimited):
            client.request("stub", "/comments")
        self.next.request.assert_not_called()

    def test_tls_setup_retries_remain_bounded_and_certificate_errors_fail_closed(self):
        third = Mock()
        self.connect.side_effect = [self.first, self.next, third]
        for conn in (self.first, self.next, third):
            conn.connect.side_effect = client.ssl.SSLEOFError
        with self.assertRaises(client.ssl.SSLEOFError) as raised:
            client.request("stub", "/comments", {})
        self.assertTrue(raised.exception.before_send)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])
        self.connect.side_effect = [self.first]
        self.first.connect.side_effect = client.ssl.SSLCertVerificationError
        with self.assertRaises(client.ssl.SSLCertVerificationError):
            client.request("stub", "/comments")
        self.first.request.assert_not_called()
