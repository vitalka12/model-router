# Anthropic Messages-совместимый фасад

Модуль: `src/anthropic_compat.py`. Это чистый транслятор запросов и ответов;
он не делает сетевых вызовов, не читает ключи, не запускает approval и не
двигает деньги. Транспорт, провайдер и финансовый слой передаёт вызывающая
сторона.

## Проверенные возможности

| Возможность | Как проверено |
|---|---|
| System prompt (строка или text-блоки) | `tests/test_anthropic_compat.py` |
| Messages: user/assistant, текст | перевод в OpenAI chat |
| Vision: base64 и https URL | content parts `image_url` |
| Tool use (assistant `tool_use`) | OpenAI `tool_calls` |
| Tool results (`tool_result`, `is_error`) | OpenAI `role=tool` |
| Structured output / JSON Schema | расширение `response_format` → OpenAI |
| Tool choice auto/any/tool/none | `auto/required/function/none` |
| Streaming | `AnthropicStreamTranslator`, SSE-события |
| Usage | input/output/cache read/cache write |
| Reasoning | блок `thinking` при наличии `reasoning_content` |
| Локальный HTTP-имитатор | реальный round-trip через `Simulator` |

## Форма запроса

Стандартные поля Anthropic: `model`, `max_tokens`, `system`, `messages`,
`tools`, `tool_choice`, `stream`. Дополнительное расширение —
`response_format`:

```json
{"type": "json_schema",
 "json_schema": {"name": "answer", "strict": true,
                 "schema": {"type": "object"}}}
```

или `{"type": "json_object"}`. Если провайдер не поддерживает JSON Schema,
вызов должен быть отклонён на уровне capability-проверки до отправки.

## Ответ

```json
{"id": "msg_...", "type": "message", "role": "assistant", "model": "...",
 "content": [{"type": "thinking", "thinking": "..."},
             {"type": "text", "text": "..."},
             {"type": "tool_use", "id": "call-1", "name": "crm", "input": {}}],
 "stop_reason": "end_turn|tool_use|max_tokens|refusal",
 "stop_sequence": null,
 "usage": {"input_tokens": 0, "output_tokens": 0,
           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
```

## Streaming

`AnthropicStreamTranslator.feed(openai_chunk_dict)` возвращает список
Anthropic-событий:

`message_start → content_block_start → *_delta → content_block_stop …
→ message_delta → message_stop`.

`translate_sse_lines(lines)` принимает уже прочитанные строки SSE. Сетевой
клиент должен сам ограничить размер потока и тайм-аут.

## Facade

`AnthropicFacade(complete).create(payload)` вызывает `complete` с переведённым
OpenAI-телом и ожидает результат `parse_chat_response`. Он не управляет
ключами и не решает, разрешён ли платный вызов; это обязанность вызывающего
слоя (Finance/approval). Streaming через фасад намеренно не поддерживается:
используйте `translate_sse_lines`, чтобы не буферизовать поток незаметно.

## Не поддерживается и не заявляется

- серверные tools Anthropic (web search, code execution, computer use);
- подписи thinking-блоков и prompt caching signatures;
- Batch API, Files API, citations, MCP connector;
- Anthropic-специфичные beta-заголовки;
- автоматический выбор провайдера и финансовое одобрение.

Эти пункты требуют отдельной проверки и не должны считаться доступными.
