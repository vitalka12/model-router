import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.openai_compat import (
    ModelCapabilityError, OpenAIChatClient, ProviderAPIError, ProviderReplyError,
    ProviderUsageError, build_chat_request, parse_chat_response, parse_chat_stream,
)


class Simulator:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.headers = []
        simulator = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "OpenAI-Simulator/1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                data = json.loads(body)
                simulator.requests.append(data)
                simulator.headers.append({k.lower(): v for k, v in self.headers.items()})
                reply = simulator.responses.pop(0) if simulator.responses else {
                    "text": "default", "usage": {"prompt_tokens": 5,
                                                 "completion_tokens": 2, "total_tokens": 7}}
                status = reply.pop("_status", 200)
                delay = reply.pop("_sleep", 0)
                if delay:
                    time.sleep(delay)
                if status != 200:
                    payload = json.dumps({"_status_removed": True,
                                          "error": {"message": reply.get("error", "denied")}})
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", str(reply.get("retry_after", "")))
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload.encode())
                    return
                if data.get("stream"):
                    events = reply.get("events")
                    if events is None:
                        events = []
                        if reply.get("tool_calls"):
                            for index, call in enumerate(reply["tool_calls"]):
                                events.append({"choices": [{"index": 0, "delta": {
                                    "tool_calls": [{"index": index,
                                                    "id": call["id"],
                                                    "function": {
                                                        "name": call["name"],
                                                        "arguments": json.dumps(call["arguments"])}}]}}]})
                        else:
                            events.append({"choices": [{"index": 0, "delta": {
                                "content": reply.get("text", "")}}]})
                        events.append({"choices": [{"index": 0,
                                                    "delta": {},
                                                    "finish_reason": "stop"}],
                                       "usage": reply.get("usage")})
                    payload = "".join("data: " + json.dumps(event) + "\n\n"
                                      for event in events) + "data: [DONE]\n\n"
                    data_bytes = payload.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(data_bytes)))
                    self.end_headers()
                    self.wfile.write(data_bytes)
                    return
                message = {"role": "assistant", "content": reply.get("text")}
                if reply.get("tool_calls"):
                    message["tool_calls"] = [
                        {"id": call["id"], "type": "function",
                         "function": {"name": call["name"],
                                      "arguments": json.dumps(call["arguments"])}}
                        for call in reply["tool_calls"]]
                payload = json.dumps({"choices": [{"index": 0, "message": message,
                                                   "finish_reason": "stop"}],
                                      "usage": reply.get("usage"),
                                      "model": data.get("model")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def exchange(self, path, body, headers, stream, timeout):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            reply = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, reply
        except TimeoutError:
            raise
        finally:
            connection.close()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class OpenAIChatTests(unittest.TestCase):
    def setUp(self):
        self.simulators = []

    def tearDown(self):
        for simulator in self.simulators:
            simulator.close()

    def simulate(self, responses):
        simulator = Simulator(responses)
        self.simulators.append(simulator)
        return simulator

    def client(self, simulator, capabilities=("tools", "streaming")):
        return OpenAIChatClient("deepseek-chat", "https://api.deepseek.com", "sk-test",
                                simulator.exchange, capabilities=capabilities,
                                max_tokens=128)

    def test_01_tool_call_request_and_reply(self):
        simulator = self.simulate([{"text": "",
                                    "tool_calls": [{"id": "call-1", "name": "crm",
                                                    "arguments": {"q": "clients"}}],
                                    "usage": {"prompt_tokens": 20,
                                              "completion_tokens": 5,
                                              "prompt_cache_hit_tokens": 8,
                                              "total_tokens": 25}}])
        client = self.client(simulator)
        tools = [{"type": "function", "function": {
            "name": "crm", "description": "search", "parameters": {"type": "object"}}}]
        result = client.complete([{"role": "user", "content": "find"}], tools=tools,
                                 stream=False)
        request = simulator.requests[0]
        self.assertEqual(request["tools"][0]["function"]["name"], "crm")
        self.assertEqual(result["tool_calls"][0]["name"], "crm")
        self.assertEqual(result["usage"]["cache_read"], 8)
        self.assertEqual(result["tokens"]["input"], 12)
        self.assertEqual(simulator.headers[0]["authorization"], "Bearer sk-test")

    def test_02_streaming_tool_calls_and_usage(self):
        events = [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "id": "call-7",
                "function": {"name": "assign_task", "arguments": "{\"agent_id\":"}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": "\"worker\"}"}}]}}]},
            {"choices": [{"index": 0, "delta": {},
                          "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 30, "completion_tokens": 10,
                       "total_tokens": 40,
                       "completion_tokens_details": {"reasoning_tokens": 4}}},
        ]
        simulator = self.simulate([{"events": events}])
        result = self.client(simulator).complete(
            [{"role": "user", "content": "delegate"}], stream=True,
            tools=[{"type": "function", "function": {"name": "assign_task",
                                                     "parameters": {"type": "object"}}}])
        self.assertEqual(result["tool_calls"][0]["name"], "assign_task")
        self.assertEqual(result["tool_calls"][0]["arguments"]["agent_id"], "worker")
        self.assertEqual(result["tokens"]["reasoning"], 4)
        self.assertEqual(result["tokens"]["output"], 6)
        self.assertEqual(simulator.requests[0]["stream_options"], {"include_usage": True})

    def test_03_capability_and_errors(self):
        simulator = self.simulate([{"_status": 401, "error": "bad key"},
                                   {"_status": 429, "error": "rate", "retry_after": 7}])
        client = self.client(simulator, capabilities=())
        with self.assertRaises(ModelCapabilityError):
            client.complete([{"role": "user", "content": "x"}], stream=True)
        with self.assertRaises(ProviderAPIError) as first:
            client.complete([{"role": "user", "content": "x"}], stream=False)
        self.assertEqual(first.exception.status, 401)
        with self.assertRaises(ProviderAPIError) as second:
            client.complete([{"role": "user", "content": "x"}], stream=False)
        self.assertEqual(second.exception.retry_after, 7)

    def test_04_usage_is_required(self):
        body = json.dumps({"choices": [{"message": {"content": "ok"},
                                        "finish_reason": "stop"}]}).encode()
        with self.assertRaises(ProviderUsageError):
            parse_chat_response(body)
        stream = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        with self.assertRaises(ProviderReplyError):
            parse_chat_stream(stream)

    def test_05_malformed_tool_arguments(self):
        body = json.dumps({"choices": [{"message": {
            "content": None,
            "tool_calls": [{"id": "x", "type": "function",
                            "function": {"name": "crm", "arguments": "{bad"}}]},
            "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2}}).encode()
        with self.assertRaises(ProviderReplyError):
            parse_chat_response(body)

    def test_08_vision_and_structured_request(self):
        simulator = self.simulate([{"text": "{\"ok\": true}",
                                    "usage": {"prompt_tokens": 10,
                                              "completion_tokens": 3,
                                              "total_tokens": 13}}])
        client = self.client(simulator, capabilities=("tools", "vision", "json"))
        result = client.complete(
            [{"role": "user", "content": [
                {"type": "text", "text": "check photo"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64,AAAA"}},
            ]}],
            stream=False,
            response_format={"type": "json_schema", "json_schema": {
                "name": "Check", "schema": {"type": "object"}}},
        )
        request = simulator.requests[0]
        self.assertEqual(request["messages"][0]["content"][1]["type"], "image_url")
        self.assertEqual(request["response_format"]["type"], "json_schema")
        self.assertEqual(result["text"], "{\"ok\": true}")

    def test_09_content_and_format_rejections(self):
        with self.assertRaises(Exception):
            build_chat_request("m", [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}]}])
        with self.assertRaises(Exception):
            build_chat_request("m", [{"role": "user", "content": "x"}],
                               response_format={"type": "json_schema",
                                                "json_schema": {}})

    def test_07_timeout_is_reported(self):
        simulator = self.simulate([{"_sleep": 0.3, "text": "late",
                                    "usage": {"prompt_tokens": 1,
                                              "completion_tokens": 1,
                                              "total_tokens": 2}}])
        client = OpenAIChatClient("deepseek-chat", "https://api.deepseek.com",
                                  "sk-test", simulator.exchange,
                                  capabilities=("tools",), timeout=0.05)
        with self.assertRaises(Exception) as error:
            client.complete([{"role": "user", "content": "slow"}], stream=False)
        self.assertEqual(type(error.exception).__name__, "ProviderTimeout")

    def test_06_request_rejects_unknown_tool(self):
        with self.assertRaises(Exception):
            build_chat_request("m", [{"role": "user", "content": "x"}],
                               tools=[{"type": "other"}])


if __name__ == "__main__":
    unittest.main()
