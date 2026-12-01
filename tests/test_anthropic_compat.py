"""Anthropic Messages façade: request/response/stream translation."""

import json
import unittest

from src.anthropic_compat import (
    AnthropicCompatError, AnthropicFacade, AnthropicStreamTranslator,
    from_openai_response, response_from_bytes, to_openai_request,
    translate_sse_lines,
)
from src.openai_compat import parse_chat_response


def reply(**overrides):
    message = {"role": "assistant", "content": "Привет"}
    body = {"id": "chat-1", "model": "deepseek-chat",
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7,
                      "total_tokens": 18,
                      "prompt_tokens_details": {"cached_tokens": 3}}}
    message.update(overrides)
    return json.dumps(body).encode("utf-8")


class RequestTranslationTests(unittest.TestCase):
    def payload(self):
        return {
            "model": "deepseek-chat", "max_tokens": 256,
            "system": [{"type": "text", "text": "Ты диспетчер."},
                       {"type": "text", "text": "Отвечай кратко."}],
            "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": "Что на фото?"},
                    {"type": "image", "source": {"type": "base64",
                                                 "media_type": "image/png",
                                                 "data": "aGVsbG8="}}]},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "Проверю заявку."},
                    {"type": "tool_use", "id": "toolu_1", "name": "crm_lookup",
                     "input": {"order_id": "42"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1",
                     "content": [{"type": "text", "text": "Заявка найдена"}]},
                    {"type": "text", "text": "Итог?"}]},
            ],
            "tools": [{"name": "crm_lookup", "description": "CRM",
                       "input_schema": {"type": "object",
                                        "properties": {"order_id": {"type": "string"}},
                                        "required": ["order_id"]}}],
            "tool_choice": {"type": "any"},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": True,
                "schema": {"type": "object",
                           "properties": {"text": {"type": "string"}}}}},
        }

    def test_system_messages_tools_vision_and_schema(self):
        body = to_openai_request(self.payload())
        self.assertEqual(body["model"], "deepseek-chat")
        self.assertEqual(body["max_tokens"], 256)
        self.assertEqual(body["messages"][0],
                         {"role": "system", "content": "Ты диспетчер.\nОтвечай кратко."})
        user = body["messages"][1]
        self.assertEqual(user["role"], "user")
        self.assertEqual(user["content"][0], {"type": "text", "text": "Что на фото?"})
        self.assertTrue(user["content"][1]["image_url"]["url"].startswith(
            "data:image/png;base64,"))
        assistant = body["messages"][2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "crm_lookup")
        self.assertEqual(json.loads(assistant["tool_calls"][0]["function"]["arguments"]),
                         {"order_id": "42"})
        tool = body["messages"][3]
        self.assertEqual(tool, {"role": "tool", "tool_call_id": "toolu_1",
                                "content": "Заявка найдена"})
        self.assertEqual(body["messages"][4]["content"], "Итог?")
        self.assertEqual(body["tools"][0]["function"]["name"], "crm_lookup")
        self.assertEqual(body["tool_choice"], "required")
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(body["response_format"]["json_schema"]["name"], "answer")

    def test_tool_result_error_and_url_image(self):
        body = to_openai_request({
            "model": "m", "max_tokens": 10,
            "messages": [
                {"role": "user", "content": [
                    {"type": "image", "source": {"type": "url",
                                                 "url": "https://example.com/a.png"}}]},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1",
                     "is_error": True, "content": "сбой"}]},
            ]}, allow_remote_images=True)
        self.assertEqual(body["messages"][0]["content"][0]["image_url"]["url"],
                         "https://example.com/a.png")
        self.assertEqual(body["messages"][2]["content"], "[tool error] сбой")

    def test_private_and_loopback_image_hosts_are_rejected(self):
        for url in ("https://127.0.0.1/a.png", "https://10.0.0.5/a.png",
                    "https://192.168.1.2/a.png", "https://169.254.1.1/a.png",
                    "https://[::1]/a.png", "https://localhost/a.png",
                    "http://example.com/a.png",
                    "https://user:pass@example.com/a.png"):
            with self.assertRaises(AnthropicCompatError):
                to_openai_request({
                    "model": "m", "max_tokens": 5,
                    "messages": [{"role": "user", "content": [
                        {"type": "image", "source": {"type": "url", "url": url}}]}]})

    def test_remote_images_are_disabled_by_default(self):
        payload = {"model": "m", "max_tokens": 5,
                   "messages": [{"role": "user", "content": [
                       {"type": "image", "source": {"type": "url",
                                                    "url": "https://example.com/a.png"}}]}]}
        with self.assertRaises(AnthropicCompatError):
            to_openai_request(payload)

    def test_dns_resolver_rejects_private_answers(self):
        payload = {"model": "m", "max_tokens": 5,
                   "messages": [{"role": "user", "content": [
                       {"type": "image", "source": {"type": "url",
                                                    "url": "https://cdn.example/a.png"}}]}]}
        self.assertIn("cdn.example", json.dumps(
            to_openai_request(payload, resolver=lambda host: ["93.184.216.34"],
                              allow_remote_images=True)))
        for answer in (["127.0.0.1"], ["10.1.2.3"], ["::1"],
                       ["169.254.169.254"], []):
            with self.assertRaises(AnthropicCompatError):
                to_openai_request(payload, resolver=lambda host, a=answer: a,
                                  allow_remote_images=True)

    def test_invalid_requests_are_rejected(self):
        cases = [
            {"messages": [{"role": "user", "content": "x"}], "max_tokens": 5},
            {"model": "m", "messages": [], "max_tokens": 5},
            {"model": "m", "messages": [{"role": "system", "content": "x"}],
             "max_tokens": 5},
            {"model": "m", "max_tokens": 5,
             "messages": [{"role": "user", "content": [
                 {"type": "image", "source": {"type": "url",
                                              "url": "http://example.com/a.png"}}]}]},
            {"model": "m", "max_tokens": 5, "messages": [
                {"role": "assistant", "content": [
                    {"type": "tool_result", "tool_use_id": "t", "content": "x"}]}]},
        ]
        for payload in cases:
            with self.assertRaises(AnthropicCompatError):
                to_openai_request(payload)


class ResponseTranslationTests(unittest.TestCase):
    def test_text_reasoning_usage(self):
        parsed = parse_chat_response(
            reply(content="Готово", reasoning_content="думаю"))
        message = from_openai_response(parsed, model="deepseek-chat")
        self.assertEqual(message["type"], "message")
        self.assertEqual(message["role"], "assistant")
        self.assertEqual(message["model"], "deepseek-chat")
        self.assertEqual(message["stop_reason"], "end_turn")
        self.assertEqual(message["content"],
                         [{"type": "thinking", "thinking": "думаю"},
                          {"type": "text", "text": "Готово"}])
        self.assertEqual(message["usage"],
                         {"input_tokens": 11, "output_tokens": 7,
                          "cache_creation_input_tokens": 0,
                          "cache_read_input_tokens": 3})

    def test_tool_use_and_max_tokens(self):
        parsed = parse_chat_response(reply(
            content=None, finish_reason="length",
            tool_calls=[{"id": "call-1", "type": "function",
                         "function": {"name": "crm_lookup",
                                      "arguments": "{\"order_id\":\"7\"}"}}]))
        message = from_openai_response(parsed)
        self.assertEqual(message["stop_reason"], "tool_use")
        tool = [block for block in message["content"]
                if block["type"] == "tool_use"][0]
        self.assertEqual(tool["id"], "call-1")
        self.assertEqual(tool["input"], {"order_id": "7"})

    def test_response_from_bytes(self):
        message = response_from_bytes(reply(content="ok"))
        self.assertEqual(message["content"], [{"type": "text", "text": "ok"}])

    def test_facade_round_trip(self):
        seen = {}

        def complete(request):
            seen.update(request)
            return parse_chat_response(reply(content="ответ"))

        façade = AnthropicFacade(complete)
        message = façade.create({
            "model": "deepseek-chat", "max_tokens": 32,
            "system": "Ты помощник.",
            "messages": [{"role": "user", "content": "Привет"}]})
        self.assertEqual(seen["messages"],
                         [{"role": "system", "content": "Ты помощник."},
                          {"role": "user", "content": "Привет"}])
        self.assertEqual(message["content"][0]["text"], "ответ")
        with self.assertRaises(AnthropicCompatError):
            façade.create({"model": "m", "max_tokens": 5, "stream": True,
                           "messages": [{"role": "user", "content": "x"}]})


class StreamTranslationTests(unittest.TestCase):
    def chunks(self):
        return [
            {"choices": [{"index": 0, "delta": {"reasoning_content": "думаю"}}]},
            {"choices": [{"index": 0, "delta": {"content": "При"}}]},
            {"choices": [{"index": 0, "delta": {"content": "вет"}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "toolu_9",
                 "function": {"name": "crm_lookup", "arguments": "{\"order_id\":"}}]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "\"7\"}"}}]},
                "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 9,
                       "total_tokens": 29}},
        ]

    def test_event_sequence(self):
        translator = AnthropicStreamTranslator(model="deepseek-chat")
        events = []
        for chunk in self.chunks():
            events.extend(translator.feed(chunk))
        kinds = [event["type"] for event in events]
        self.assertEqual(kinds[0], "message_start")
        self.assertEqual(kinds[-2:], ["message_delta", "message_stop"])
        self.assertEqual(kinds.count("content_block_start"), 3)
        self.assertEqual(kinds.count("content_block_stop"), 3)
        starts = [event for event in events if event["type"] == "content_block_start"]
        self.assertEqual([item["content_block"]["type"] for item in starts],
                         ["thinking", "text", "tool_use"])
        self.assertEqual([item["index"] for item in starts], [0, 1, 2])
        text = "".join(event["delta"]["text"] for event in events
                       if event["type"] == "content_block_delta"
                       and event["delta"]["type"] == "text_delta")
        self.assertEqual(text, "Привет")
        partial = "".join(event["delta"]["partial_json"] for event in events
                          if event["type"] == "content_block_delta"
                          and event["delta"]["type"] == "input_json_delta")
        self.assertEqual(json.loads(partial), {"order_id": "7"})
        delta = [event for event in events if event["type"] == "message_delta"][0]
        self.assertEqual(delta["delta"]["stop_reason"], "tool_use")
        self.assertEqual(delta["usage"]["input_tokens"], 20)
        self.assertEqual(delta["usage"]["output_tokens"], 9)

    def test_sse_lines_and_close(self):
        lines = ["", "event: x"]
        lines += ["data: " + json.dumps(chunk) for chunk in self.chunks()[:2]]
        lines.append("data: [DONE]")
        events = translate_sse_lines(lines, model="deepseek-chat")
        self.assertEqual(events[0]["type"], "message_start")
        self.assertEqual(events[-1]["type"], "message_stop")

    def test_missing_tool_name_is_rejected(self):
        translator = AnthropicStreamTranslator()
        with self.assertRaises(AnthropicCompatError):
            translator.feed({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "{}"}}]}}]})


class LocalSimulatorEndToEndTests(unittest.TestCase):
    """The façade over the real local OpenAI HTTP simulator, no network."""

    def setUp(self):
        from tests.test_openai_compat import Simulator
        self.simulator = Simulator([{
            "text": "Заявка принята",
            "usage": {"prompt_tokens": 30, "completion_tokens": 5,
                      "total_tokens": 35}}])
        self.addCleanup(self.simulator.close)

    def test_non_streaming_round_trip(self):
        from src.openai_compat import parse_chat_response
        payload = {"model": "deepseek-chat", "max_tokens": 64,
                   "system": "Ты диспетчер.",
                   "messages": [{"role": "user", "content": "Новая заявка"}]}
        body = to_openai_request(payload)
        status, _headers, raw = self.simulator.exchange(
            "/chat/completions", json.dumps(body).encode(), {}, False, 5)
        self.assertEqual(status, 200)
        message = response_from_bytes(raw, model=payload["model"])
        self.assertEqual(message["content"], [{"type": "text", "text": "Заявка принята"}])
        self.assertEqual(message["usage"]["input_tokens"], 30)
        seen = self.simulator.requests[0]
        self.assertEqual(seen["messages"][0]["role"], "system")
        self.assertEqual(seen["tools"] if "tools" in seen else None, None)
        self.assertEqual(parse_chat_response(raw)["text"], "Заявка принята")

    def test_streaming_round_trip(self):
        self.simulator.responses = [{"events": [
            {"choices": [{"index": 0, "delta": {"content": "Го"}}]},
            {"choices": [{"index": 0, "delta": {"content": "тово"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 4, "completion_tokens": 2,
                       "total_tokens": 6}}]}]
        body = to_openai_request({
            "model": "deepseek-chat", "max_tokens": 32, "stream": True,
            "messages": [{"role": "user", "content": "x"}]})
        status, headers, raw = self.simulator.exchange(
            "/chat/completions", json.dumps(body).encode(), {}, True, 5)
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers["content-type"])
        events = translate_sse_lines(raw.decode("utf-8").splitlines())
        text = "".join(event["delta"]["text"] for event in events
                       if event["type"] == "content_block_delta"
                       and event["delta"]["type"] == "text_delta")
        self.assertEqual(text, "Готово")
        self.assertEqual(events[-1]["type"], "message_stop")


if __name__ == "__main__":
    unittest.main()
