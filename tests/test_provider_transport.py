import json
import unittest
from http.client import HTTPResponse
from io import BytesIO
from unittest.mock import Mock, patch

from src.model_adapters import build_text_request, parse_text_reply
from src.provider_adapters import AdapterConfigurationError
from src.provider_transport import exchange_fixture, exchange_pinned, plan_destination


class ProviderTransportTests(unittest.TestCase):
    def test_four_text_protocol_shapes(self):
        cases = (
            ("openai_compatible", "/v1", "/chat/completions", {"choices": [{"message": {"content": "answer"}}]}),
            ("anthropic_messages", "/v1", "/messages", {"content": [{"type": "text", "text": "answer"}]}),
            ("google_gemini", "/v1beta", "/models/fixture:generateContent",
             {"candidates": [{"content": {"parts": [{"text": "answer"}]}}]}),
            ("ollama", "/api", "/chat", {"done": True, "message": {"content": "answer"}}),
        )
        for protocol, base, suffix, reply in cases:
            with self.subTest(protocol=protocol):
                request = build_text_request(protocol, "https://example.com" + base, "fixture", "prompt", 32)
                self.assertEqual(request["path"], base + suffix)
                self.assertIn(b"prompt", request["body"])
                self.assertEqual(parse_text_reply(protocol, json.dumps(reply).encode()),
                                 {"text": "answer", "trust": "untrusted"})

    def test_mixed_dns_answers_fail_closed(self):
        for address in ("127.0.0.1", "10.0.0.1", "::ffff:8.8.8.8", "64:ff9b::808:808", "ff0e::1"):
            with self.subTest(address=address), self.assertRaises(AdapterConfigurationError):
                plan_destination("openai_compatible", "https://example.com", lambda *_: ["8.8.8.8", address])

    def test_peer_check_precedes_payload_and_redirect_is_refused(self):
        resolver = Mock(return_value=["8.8.8.8"])
        destination = plan_destination("openai_compatible", "https://example.com/v1", resolver)
        socket_fixture = Mock(peer_address="1.1.1.1")
        connect = Mock(return_value=socket_fixture)
        with self.assertRaises(AdapterConfigurationError):
            exchange_fixture(destination, {}, connect)
        socket_fixture.exchange.assert_not_called()
        socket_fixture.peer_address = "8.8.8.8"
        socket_fixture.exchange.return_value = (302, b"redirect")
        with self.assertRaises(AdapterConfigurationError):
            exchange_fixture(destination, {}, connect)
        socket_fixture.exchange.assert_called_once()
        resolver.assert_called_once_with("example.com", 443)
        connect.assert_called_with("8.8.8.8", 443, "example.com")

    def test_local_ollama_uses_fixed_loopback_without_resolver(self):
        resolver = Mock()
        destination = plan_destination("ollama", "http://localhost:11434/api", resolver, allow_local=True)
        self.assertEqual(destination.addresses, ("127.0.0.1", "::1"))
        resolver.assert_not_called()
        with self.assertRaises(AdapterConfigurationError):
            plan_destination("openai_compatible", "http://localhost:11434", resolver, allow_local=True)

    def test_invalid_path_and_nontext_provider_reply(self):
        with self.assertRaises(AdapterConfigurationError):
            build_text_request("openai_compatible", "https://example.com/a/../b", "fixture", "prompt", 8)
        with self.assertRaises(AdapterConfigurationError):
            parse_text_reply("ollama", b'{"message":{"content":"answer"},"done":false}')


    def test_pinned_transport_preserves_tls_hostname_without_dns_redial(self):
        request = build_text_request("openai_compatible", "https://example.com/v1", "fixture", "prompt", 8)
        sock = Mock()
        sock.getpeername.return_value = ("8.8.8.8", 443)
        tls = Mock()
        tls.wrap_socket.return_value = sock
        response = Mock(status=200, length=0)
        response.read.return_value = b"{}"
        resolver = Mock(return_value=["8.8.8.8"])
        with patch("src.provider_transport.socket.socket", return_value=sock), patch(
            "src.provider_transport.ssl.create_default_context", return_value=tls
        ), patch("src.provider_transport.HTTPConnection.getresponse", return_value=response):
            result = exchange_pinned("openai_compatible", "https://example.com/v1", request, resolver)
        self.assertEqual(result, b"{}")
        sock.connect.assert_called_once_with(("8.8.8.8", 443))
        tls.wrap_socket.assert_called_once_with(sock, server_hostname="example.com", do_handshake_on_connect=False)
        resolver.assert_called_once_with("example.com", 443)


    def test_duplicate_reply_fields_are_rejected(self):
        ambiguous = b'{"done":false,"done":true,"message":{"content":"fixture"}}'
        with self.assertRaises(AdapterConfigurationError):
            parse_text_reply("ollama", ambiguous)

    def test_invalid_unicode_request_uses_adapter_error(self):
        with self.assertRaises(AdapterConfigurationError):
            build_text_request("openai_compatible", "https://example.com/v1", "fixture", "\ud800", 8)

    def test_invalid_unicode_and_excessive_reply_depth_use_adapter_error(self):
        for reply in (
            br'{"done":true,"message":{"content":"\ud800"}}',
            b"[" * 10000 + b"]" * 10000,
        ):
            with self.subTest(size=len(reply)), self.assertRaises(AdapterConfigurationError):
                parse_text_reply("ollama", reply)

    def test_responses_text_fixture(self):
        request = build_text_request(
            "openai_responses", "https://example.com/v1", "fixture", "prompt", 16,
        )
        self.assertEqual(request["path"], "/v1/responses")
        self.assertEqual(json.loads(request["body"]), {
            "model": "fixture", "input": "prompt", "max_output_tokens": 16,
            "stream": False, "store": False,
        })
        response = {"status": "completed", "output": [
            {"type": "reasoning"},
            {"type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": "answer"}]},
        ]}
        self.assertEqual(parse_text_reply("openai_responses", json.dumps(response).encode()),
                         {"text": "answer", "trust": "untrusted"})
        response["status"] = "incomplete"
        with self.assertRaises(AdapterConfigurationError):
            parse_text_reply("openai_responses", json.dumps(response).encode())

    def test_pinned_transport_rejects_truncated_content_length(self):
        endpoint = "https://example.com/v1"
        request = build_text_request("openai_compatible", endpoint, "fixture", "prompt", 8)
        sock = Mock()
        sock.getpeername.return_value = ("8.8.8.8", 443)
        sock.makefile.return_value = BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{}"
        )
        response = HTTPResponse(sock)
        response.begin()
        with patch("src.provider_transport.socket.socket", return_value=sock), patch(
            "src.provider_transport.ssl.create_default_context"
        ) as tls, patch("src.provider_transport.HTTPConnection.getresponse", return_value=response):
            tls.return_value.wrap_socket.return_value = sock
            with self.assertRaisesRegex(AdapterConfigurationError, "Incomplete"):
                exchange_pinned("openai_compatible", endpoint, request, lambda *_: ["8.8.8.8"])
        sock.sendall.assert_called()
        sock.connect.assert_called_once()

    def test_responses_usage_is_disjoint_and_requires_complete_evidence(self):
        from src.model_adapters import responses_usage

        response = {"status": "completed", "usage": {
            "input_tokens": 10, "output_tokens": 8, "total_tokens": 18,
            "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
            "output_tokens_details": {"reasoning_tokens": 4},
        }}
        self.assertEqual(responses_usage(json.dumps(response).encode()), {
            "tokens:input": 5, "tokens:output": 4, "tokens:cache_read": 3,
            "tokens:cache_write": 2, "tokens:reasoning": 4,
        })
        for bad in (
            {**response, "status": "incomplete"},
            {**response, "usage": None},
            {**response, "usage": {**response["usage"], "total_tokens": 19}},
        ):
            with self.subTest(response=bad), self.assertRaises(AdapterConfigurationError):
                responses_usage(json.dumps(bad).encode())

    def test_pinned_deadline_refuses_late_dns_before_connect(self):
        from threading import Event

        request = build_text_request("openai_compatible", "https://example.com", "fixture", "prompt", 8)
        unblock, entered = Event(), Event()
        def resolve(*_):
            entered.set()
            unblock.wait(2)
            return ["8.8.8.8"]
        with patch("src.provider_transport.socket.socket") as connect:
            try:
                with self.assertRaises(TimeoutError):
                    exchange_pinned("openai_compatible", "https://example.com", request, resolve, timeout=0.1)
                self.assertTrue(entered.is_set())
            finally:
                unblock.set()
            connect.assert_not_called()

    def test_responses_stream_accepts_only_complete_measured_event(self):
        from src.provider_transport import _read_responses_stream

        response = {"status": "completed", "output": [{"type": "message", "status": "completed",
                    "role": "assistant", "content": [{"type": "output_text", "text": "fixture"}]}],
                    "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7,
                              "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 1}}}
        event = b"data: " + json.dumps({"type": "response.completed", "response": response}).encode()
        self.assertEqual(json.loads(_read_responses_stream(BytesIO(event + b"\n\n"), lambda: 1)), response)
        framed = event + b"\n\n"
        for bad in (event, event + b"\n", framed * 2, b":" + b"x" * 65536 + b"\n" + framed,
                    b"data: \xff\n\n", b"data: {}\n\n"):
            with self.subTest(bad=bad), self.assertRaises(AdapterConfigurationError):
                _read_responses_stream(BytesIO(bad), lambda: 1)

    def test_retry_after_supports_delta_and_http_date(self):
        from datetime import datetime, timezone
        from src.provider_transport import retry_after_seconds

        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("Mon, 30 Nov 2026 00:00:45 GMT", now=now), 45)
        self.assertEqual(retry_after_seconds("7200"), 3600)
        self.assertEqual(retry_after_seconds("10"), 10)
        for value in ("-1", "bad", None):
            self.assertIsNone(retry_after_seconds(value))

    def test_provider_http_status_is_reported_without_retry(self):
        from src.provider_transport import ProviderHTTPError

        request = build_text_request("openai_compatible", "https://example.com", "fixture", "prompt", 8)
        for status in (400, 401, 403, 429, 500, 501, 502, 503, 504):
            with self.subTest(status=status), patch("src.provider_transport.HTTPConnection.request") as send, patch(
                "src.provider_transport.HTTPConnection.getresponse", return_value=Mock(
                    status=status, getheader=Mock(return_value="12"),
                ),
            ):
                with self.assertRaises(ProviderHTTPError) as failure:
                    exchange_pinned("openai_compatible", "https://example.com", request,
                                    lambda *_: ["8.8.8.8"])
                self.assertEqual(failure.exception.status, status)
                self.assertEqual(failure.exception.retry_after, 12 if status in {429, 503} else None)
                send.assert_called_once()

    def test_blocking_headers_are_interrupted_after_send(self):
        from threading import Event
        from src.provider_transport import ExchangeInterrupted

        request = build_text_request("openai_compatible", "https://example.com", "fixture", "prompt", 8)
        sock = Mock()
        sock.getpeername.return_value = ("8.8.8.8", 443)
        unblock, entered = Event(), Event()
        def headers(*_):
            entered.set()
            unblock.wait(2)
            raise OSError("synthetic socket shutdown")
        with patch("src.provider_transport.socket.socket", return_value=sock), patch(
            "src.provider_transport.ssl.create_default_context",
        ) as tls, patch("src.provider_transport.HTTPConnection.getresponse", side_effect=headers):
            tls.return_value.wrap_socket.return_value = sock
            try:
                with self.assertRaises(ExchangeInterrupted) as failure:
                    exchange_pinned("openai_compatible", "https://example.com", request,
                                    lambda *_: ["8.8.8.8"], timeout=0.2)
                self.assertTrue(entered.is_set())
                self.assertTrue(failure.exception.may_have_sent)
                sock.shutdown.assert_called_once()
            finally:
                unblock.set()

    def test_stream_request_is_opt_in_for_responses(self):
        request = build_text_request("openai_responses", "https://example.com", "fixture", "prompt", 16, stream=True)
        self.assertIs(json.loads(request["body"])["stream"], True)
        with self.assertRaises(AdapterConfigurationError):
            build_text_request("openai_compatible", "https://example.com", "fixture", "prompt", 16, stream=True)

    def test_responses_stream_through_pinned_transport(self):
        payload = {"status": "completed",
                   "output": [{"type": "message", "status": "completed", "role": "assistant",
                               "content": [{"type": "output_text", "text": "fixture"}]}],
                   "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                             "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                             "output_tokens_details": {"reasoning_tokens": 0}}}
        wire = b"data: " + json.dumps({"type": "response.completed", "response": payload}).encode() + b"\n\n"
        response = Mock(status=200, length=None)
        response.getheader.return_value = "text/event-stream; charset=utf-8"
        response.readline.side_effect = BytesIO(wire).readline
        endpoint = "https://example.com/v1"
        request = build_text_request("openai_responses", endpoint, "fixture", "prompt", 16, stream=True)
        with patch("src.provider_transport.HTTPConnection.request") as send, patch(
            "src.provider_transport.HTTPConnection.getresponse", return_value=response,
        ):
            reply = exchange_pinned("openai_responses", endpoint, request, lambda *_: ["8.8.8.8"], stream=True)
        self.assertEqual(json.loads(reply), payload)
        send.assert_called_once()
