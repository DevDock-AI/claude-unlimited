"""Tests for claude_unlimited.gemini_translate (request & SSE response)."""

from __future__ import annotations

import json

from claude_unlimited import codex_state, gemini_translate
from claude_unlimited.openai_models import OpenAIModelTarget
from claude_unlimited.openai_translate import assemble_message_from_sse


def _parse_sse(chunks: list[bytes]) -> list[tuple[str, dict]]:
    raw = b"".join(chunks).decode("utf-8")
    events = []
    for frame in raw.strip().split("\n\n"):
        if not frame.strip():
            continue
        ev_name, data_obj = "", {}
        for line in frame.splitlines():
            if line.startswith("event: "):
                ev_name = line[len("event: "):]
            elif line.startswith("data: "):
                data_obj = json.loads(line[len("data: "):])
        events.append((ev_name, data_obj))
    return events


def test_request_system_messages_images_and_generation_config():
    body = {
        "model": "claude-opus-5-5",
        "system": [{"type": "text", "text": "Be concise."}],
        "max_tokens": 1024,
        "temperature": 0.3,
        "top_p": 0.9,
        "stop_sequences": ["END"],
        "messages": [
            {"role": "user", "content": "Hello"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Look at this"},
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw=="},
                    },
                ],
            },
            {"role": "assistant", "content": "Got it."},
        ],
    }
    out = gemini_translate.anthropic_request_to_gemini(body, OpenAIModelTarget("gemini-4-neon", "high"))
    assert out["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    # Consecutive user messages merged into one entry
    assert len(out["contents"]) == 2
    assert out["contents"][0]["role"] == "user"
    assert len(out["contents"][0]["parts"]) == 3
    assert out["contents"][0]["parts"][2] == {"inlineData": {"mimeType": "image/png", "data": "iVBORw=="}}
    assert out["contents"][1] == {"role": "model", "parts": [{"text": "Got it."}]}
    assert out["generationConfig"] == {
        "maxOutputTokens": 1024,
        "temperature": 0.3,
        "topP": 0.9,
        "stopSequences": ["END"],
        "thinkingConfig": {"thinkingLevel": "HIGH", "includeThoughts": True},
    }


def test_request_effort_none_sets_thinking_budget_zero():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    out = gemini_translate.anthropic_request_to_gemini(body, OpenAIModelTarget("gemini-3.8-flash", "none"))
    assert out["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_request_sanitizes_tool_schemas_and_maps_tool_choice():
    body = {
        "messages": [{"role": "user", "content": "run"}],
        "tools": [
            {
                "name": "read_file",
                "description": "Read a file",
                "input_schema": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "title": "ReadFile",
                    "type": "object",
                    "additionalProperties": False,
                    "$defs": {"X": {"type": "string"}},
                    "properties": {
                        "path": {"type": "string", "default": "a.txt", "examples": ["b.txt"]},
                        "encoding": {"type": ["string", "null"]},
                        "limit": {"type": "integer", "exclusiveMinimum": 0},
                    },
                    "required": ["path", "missing_field"],
                },
            }
        ],
        "tool_choice": {"type": "tool", "name": "read_file"},
    }
    out = gemini_translate.anthropic_request_to_gemini(body, OpenAIModelTarget("gemini-4-neon", "medium"))
    decl = out["tools"][0]["functionDeclarations"][0]
    params = decl["parameters"]
    for forbidden in ("$schema", "title", "additionalProperties", "$defs"):
        assert forbidden not in params
    assert params["properties"]["path"] == {"type": "string"}
    assert params["properties"]["encoding"] == {"type": "string", "nullable": True}
    assert params["properties"]["limit"] == {"type": "integer"}
    assert params["required"] == ["path"]
    assert out["toolConfig"] == {
        "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["read_file"]}
    }


def test_request_gives_anthropics_client_tools_their_schema():
    out = gemini_translate.anthropic_request_to_gemini({"tools": [
        {"type": "bash_20250124", "name": "bash"},
        {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
    ]}, OpenAIModelTarget("model", "none"))
    bash, editor = out["tools"][0]["functionDeclarations"]
    assert bash["description"] and "command" in bash["parameters"]["properties"]
    assert editor["description"] and "insert_text" in editor["parameters"]["properties"]


def test_request_leaves_server_tools_out_and_does_not_force_them():
    web_search = {"type": "web_search_20250305", "name": "web_search"}
    body = {"tools": [web_search, {"name": "read_file"}], "tool_choice": {"type": "tool", "name": "web_search"}}
    out = gemini_translate.anthropic_request_to_gemini(body, OpenAIModelTarget("model", "none"))
    assert out["tools"] == [{"functionDeclarations": [{"name": "read_file"}]}]
    assert out["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}

    out = gemini_translate.anthropic_request_to_gemini({**body, "tools": [web_search]},
                                                       OpenAIModelTarget("model", "none"))
    assert "tools" not in out and "toolConfig" not in out


def test_request_replays_thought_signature_and_maps_tool_result():
    body = {
        "messages": [
            {"role": "user", "content": "check"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_gem_123", "name": "bash", "input": {"cmd": "ls"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_gem_123", "content": "file.py"},
                ],
            },
        ]
    }
    def lookup(anchors):
        assert codex_state.anchor_for_call("toolu_gem_123") in anchors
        return [{"type": "gemini_thought_signature", "call_id": "toolu_gem_123", "encrypted_content": "sig-abc"}]

    out = gemini_translate.anthropic_request_to_gemini(
        body, OpenAIModelTarget("gemini-4-neon", "high"), reasoning_lookup=lookup
    )
    model_part = out["contents"][1]["parts"][0]
    assert model_part["functionCall"] == {"name": "bash", "args": {"cmd": "ls"}}
    assert model_part["thoughtSignature"] == "sig-abc"

    user_resp = out["contents"][2]["parts"][0]
    assert user_resp == {"functionResponse": {"name": "bash", "response": {"result": "file.py"}}}


def test_response_translator_thinking_text_tool_use_and_usage():
    tr = gemini_translate.GeminiResponseTranslator()
    chunks = []
    chunks.extend(tr.feed({
        "modelVersion": "gemini-4-neon",
        "candidates": [{
            "content": {
                "role": "model",
                "parts": [
                    {"thought": True, "text": "Let me think..."},
                    {"text": "Checking now."},
                    {
                        "functionCall": {"name": "bash", "args": {"cmd": "pwd"}},
                        "thoughtSignature": "sig-xyz",
                    },
                ],
            },
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 200,
            "cachedContentTokenCount": 50,
            "candidatesTokenCount": 30,
            "thoughtsTokenCount": 40,
        },
    }))
    assert tr.finished is True
    events = _parse_sse(chunks)
    names = [e[0] for e in events]
    assert names[0] == "message_start"
    assert names[-2] == "message_delta"
    assert names[-1] == "message_stop"

    msg = assemble_message_from_sse(iter(chunks))
    assert msg["model"] == "gemini-4-neon"
    assert msg["stop_reason"] == "tool_use"
    assert msg["usage"]["input_tokens"] == 150
    assert msg["usage"]["cache_read_input_tokens"] == 50
    assert msg["usage"]["output_tokens"] == 70
    assert [b["type"] for b in msg["content"]] == ["text", "tool_use"]
    assert msg["content"][0] == {"type": "text", "text": "Checking now."}
    assert msg["content"][1]["name"] == "bash"
    assert msg["content"][1]["input"] == {"cmd": "pwd"}
    assert msg["content"][1]["id"].startswith("toolu_gem_")

    anchors, items = tr.drain_reasoning()
    assert codex_state.anchor_for_call(msg["content"][1]["id"]) in anchors
    assert items == [{
        "type": "gemini_thought_signature",
        "call_id": msg["content"][1]["id"],
        "encrypted_content": "sig-xyz",
    }]


def test_thoughts_never_reach_the_client_but_their_signature_is_kept_and_the_stream_stays_alive():
    # Anthropic refuses a thinking block it did not sign, so one in the history
    # would break the session when it rotates to a Claude account.
    tr = gemini_translate.GeminiResponseTranslator()
    raw = b"".join(tr.feed({"candidates": [{"content": {"parts": [
        {"thought": True, "text": "secret plan", "thoughtSignature": "sig-t"}]}}]})).decode()
    assert "event: ping" in raw and "message_start" in raw
    raw += b"".join(tr.feed({"candidates": [{"content": {"parts": [{"text": "done"}]},
                                             "finishReason": "STOP"}]})).decode()
    assert "secret plan" not in raw and "thinking" not in raw and "sig-t" not in raw
    assert tr.drain_reasoning()[1] == [{"type": "gemini_thought_signature", "encrypted_content": "sig-t"}]


def test_a_stream_that_ends_without_a_finish_reason_is_an_error_not_a_success():
    # No finishReason means there is no way to tell a finished reply from a
    # dropped connection, so this must not read as a clean end_turn.
    tr = gemini_translate.GeminiResponseTranslator()
    chunks = list(tr.feed({
        "candidates": [{"content": {"role": "model", "parts": [{"text": "partial"}]}}],
    }))
    assert tr.finished is False
    chunks.extend(tr.finish())
    assert tr.finished is True
    raw = b"".join(chunks).decode("utf-8")
    assert "event: error" in raw and "finishReason" in raw
    assert "message_stop" not in raw


def test_a_blocked_prompt_is_an_error_not_an_empty_reply():
    tr = gemini_translate.GeminiResponseTranslator()
    chunks = list(tr.feed({"promptFeedback": {"blockReason": "SAFETY"}}))
    raw = b"".join(chunks).decode("utf-8")
    assert tr.finished is True
    assert "event: error" in raw and "SAFETY" in raw
    assert "message_stop" not in raw


def test_a_finish_reason_still_closes_the_stream_cleanly():
    tr = gemini_translate.GeminiResponseTranslator()
    chunks = list(tr.feed({
        "candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]},
                        "finishReason": "STOP"}],
    }))
    assert tr.finished is True
    assert list(tr.finish()) == []          # nothing left to close
    msg = assemble_message_from_sse(iter(chunks))
    assert msg["stop_reason"] == "end_turn"


def test_response_translator_maps_max_tokens_and_safety():
    for reason, expected in (("MAX_TOKENS", "max_tokens"), ("SAFETY", "refusal"), ("RECITATION", "refusal")):
        tr = gemini_translate.GeminiResponseTranslator()
        chunks = list(tr.feed({
            "candidates": [{"content": {"role": "model", "parts": [{"text": "x"}]}, "finishReason": reason}],
        }))
        msg = assemble_message_from_sse(iter(chunks))
        assert msg["stop_reason"] == expected


def test_a_schema_with_defs_and_refs_is_inlined_before_the_defs_are_dropped():
    # Regression: $defs was stripped while $ref stayed, so the schema Gemini
    # received pointed at definitions that were no longer there.
    schema = {
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/Node"}},
        "$defs": {"Node": {"type": "object",
                           "properties": {"id": {"type": "string"},
                                          "child": {"$ref": "#/$defs/Node"}}}},
    }
    out = gemini_translate._sanitize_schema(schema)
    assert "$ref" not in json.dumps(out)
    assert "$defs" not in json.dumps(out)
    assert out["properties"]["node"]["properties"]["id"] == {"type": "string"}
    # A self-reference cannot be inlined, so it becomes the target's type
    # alone: the loop stops without leaving a pointer at a definition that no
    # longer ships.
    assert out["properties"]["node"]["properties"]["child"] == {"type": "object"}


def test_a_deeply_nested_schema_with_no_refs_comes_back_unchanged():
    # Regression: depth counted every nested dict, including the `properties`
    # maps, so a schema a few levels deep lost `properties` and kept
    # `required`. Depth now counts `$ref` hops only.
    def nested(levels):
        node = {"type": "string"}
        for level in range(levels):
            node = {
                "type": "object",
                "properties": {f"level{level}": node, "definitions": {"type": "string"}},
                "required": [f"level{level}"],
            }
        return node

    schema = nested(6)
    assert gemini_translate._sanitize_schema(schema) == schema


def test_a_property_named_definitions_or_defs_is_not_mistaken_for_a_table():
    # $defs/definitions are dropped as they are consumed, but only at the
    # schema's top level: a property that happens to carry one of those names
    # is a property.
    schema = {"type": "object",
              "properties": {"definitions": {"type": "string"}, "$defs": {"type": "integer"}}}
    out = gemini_translate._sanitize_schema(schema)
    assert set(out["properties"]) == {"definitions", "$defs"}


def test_a_recursive_ref_never_leaves_an_array_without_items():
    # Gemini requires `items` on an array. A cycle used to resolve to None and
    # take `items` with it, leaving `type: array` and nothing else.
    schema = {
        "type": "object",
        "properties": {"tree": {"$ref": "#/$defs/Node"}},
        "$defs": {"Node": {"type": "object",
                           "properties": {"name": {"type": "string"},
                                          "children": {"type": "array",
                                                       "items": {"$ref": "#/$defs/Node"}}}}},
    }
    out = gemini_translate._sanitize_schema(schema)
    children = out["properties"]["tree"]["properties"]["children"]
    assert children["type"] == "array"
    assert "items" in children


def test_an_unresolvable_ref_is_dropped_rather_than_left_dangling():
    out = gemini_translate._sanitize_schema({
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"$ref": "#/$defs/Missing"}},
    })
    assert "$ref" not in json.dumps(out)
    assert set(out["properties"]) == {"a"}


def test_missing_thought_signature_falls_back_to_skip_validator_on_first_call_only():
    # Continuing a tool loop after rotating from Claude/Codex or after a daemon
    # restart leaves no stored Gemini thoughtSignature in memory.
    body = {
        "messages": [
            {"role": "user", "content": "check both"},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_claude_1", "name": "bash", "input": {"cmd": "ls"}},
                    {"type": "tool_use", "id": "toolu_claude_2", "name": "bash", "input": {"cmd": "pwd"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_claude_1", "content": "a.py"},
                    {"type": "tool_result", "tool_use_id": "toolu_claude_2", "content": "/tmp"},
                ],
            },
        ]
    }
    out = gemini_translate.anthropic_request_to_gemini(
        body, OpenAIModelTarget("gemini-4-neon", "high"), reasoning_lookup=lambda _anchors: []
    )
    model_parts = out["contents"][1]["parts"]
    assert model_parts[0]["thoughtSignature"] == "skip_thought_signature_validator"
    assert "thoughtSignature" not in model_parts[1]
