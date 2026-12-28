import json

import pytest

from claude_unlimited import openai_translate
from claude_unlimited.openai_models import OpenAIModelTarget
from claude_unlimited.openai_translate import ResponseTranslator, anthropic_request_to_openai

TARGET = OpenAIModelTarget("gpt-5.6-terra", "medium")


# ---- request translation ----

def test_simple_text_request_translates_model_instructions_and_input():
    body = {
        "model": "claude-sonnet-5",
        "system": "You are a helpful assistant.",
        "messages": [{"role": "user", "content": "Hello there"}],
    }
    out = anthropic_request_to_openai(body, TARGET)
    assert out["model"] == "gpt-5.6-terra"
    assert out["instructions"] == "You are a helpful assistant."
    assert out["reasoning"] == {"effort": "medium"}
    assert out["stream"] is True
    assert out["store"] is False
    assert out["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello there"}]}
    ]


def test_system_as_content_block_list_is_joined():
    body = {"system": [{"type": "text", "text": "Part one."}, {"type": "text", "text": "Part two."}],
            "messages": []}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["instructions"] == "Part one.\n\nPart two."


def test_no_system_omits_instructions_key():
    out = anthropic_request_to_openai({"messages": []}, TARGET)
    assert "instructions" not in out


def test_assistant_text_message_uses_output_text_not_input_text():
    body = {"messages": [{"role": "assistant", "content": "Sure, here you go."}]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"] == [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Sure, here you go."}]}
    ]


def test_tool_use_block_becomes_a_function_call_item():
    body = {"messages": [{
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Let me check."},
            {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"command": "ls"}},
        ],
    }]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"] == [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Let me check."}]},
        {"type": "function_call", "call_id": "call_1", "name": "Bash", "arguments": json.dumps({"command": "ls"})},
    ]


def test_tool_result_block_becomes_a_function_call_output_item():
    body = {"messages": [{
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "total 0"}],
    }]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"] == [
        {"type": "function_call_output", "call_id": "call_1", "output": "total 0"},
    ]


def test_tool_result_with_structured_content_blocks_joins_text_parts():
    body = {"messages": [{
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "call_2",
                      "content": [{"type": "text", "text": "line one"}, {"type": "text", "text": "line two"}]}],
    }]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"][0]["output"] == "line one\nline two"


def test_base64_image_block_becomes_a_data_uri_input_image():
    body = {"messages": [{
        "role": "user",
        "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}],
    }]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"][0]["content"][0] == {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}


def test_tools_array_maps_name_description_and_input_schema_to_parameters():
    body = {"messages": [], "tools": [
        {"name": "Bash", "description": "Run a shell command",
         "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}},
    ]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["tools"] == [{
        "type": "function", "name": "Bash", "description": "Run a shell command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        "strict": False,
    }]


def test_no_tools_omits_tools_key():
    out = anthropic_request_to_openai({"messages": []}, TARGET)
    assert "tools" not in out


def test_tool_choice_mapping():
    assert anthropic_request_to_openai({"messages": [], "tool_choice": {"type": "auto"}}, TARGET)["tool_choice"] == "auto"
    assert anthropic_request_to_openai({"messages": [], "tool_choice": {"type": "any"}}, TARGET)["tool_choice"] == "required"
    assert anthropic_request_to_openai({"messages": [], "tool_choice": {"type": "none"}}, TARGET)["tool_choice"] == "none"
    assert anthropic_request_to_openai({"messages": []}, TARGET)["tool_choice"] == "auto"


def test_forcing_one_tool_names_it_as_a_function_not_a_bare_string():
    """A bare tool name is not a shape the Responses API accepts. Sending one
    failed the whole request with `Invalid value: 'Bash'. Supported values are:
    'none', 'auto', and 'required'.` - for every forced tool, not just one."""
    out = anthropic_request_to_openai(
        {"messages": [], "tool_choice": {"type": "tool", "name": "Bash"}}, TARGET)
    assert out["tool_choice"] == {"type": "function", "name": "Bash"}


def test_forcing_web_search_chooses_the_hosted_tool_by_type():
    """A built-in is chosen by its type, never as a function - this is the
    request that first surfaced the bug, on a `how's the weather` prompt."""
    out = anthropic_request_to_openai(
        {"messages": [], "tool_choice": {"type": "tool", "name": "web_search"}}, TARGET)
    assert out["tool_choice"] == {"type": "web_search"}


def test_forcing_a_server_tool_we_cannot_translate_falls_back_to_auto():
    """web_fetch is dropped from `tools`, so forcing it by name would point at
    a tool that is not in the request at all."""
    out = anthropic_request_to_openai(
        {"messages": [], "tool_choice": {"type": "tool", "name": "web_fetch"}}, TARGET)
    assert out["tool_choice"] == "auto"


# ---- Anthropic server-side tools -> OpenAI built-ins ----

@pytest.mark.parametrize("anthropic_type", ["web_search_20250305", "web_search_20260209"])
def test_web_search_becomes_openais_own_built_in(anthropic_type):
    """Anthropic dates these types and bumps the date on revisions, so both the
    basic and the dynamic-filtering spelling must map to the same built-in.
    Translating either into a function tool offered the model a tool that
    nothing on the OpenAI side could execute."""
    out = anthropic_request_to_openai(
        {"messages": [], "tools": [{"type": anthropic_type, "name": "web_search"}]}, TARGET)
    assert out["tools"] == [{"type": "web_search"}]


def test_web_search_carries_over_the_options_both_sides_express():
    out = anthropic_request_to_openai({"messages": [], "tools": [{
        "type": "web_search_20260209",
        "name": "web_search",
        "allowed_domains": ["example.com"],
        "user_location": {"type": "approximate", "country": "RO", "city": "Bucharest"},
    }]}, TARGET)
    assert out["tools"] == [{
        "type": "web_search",
        "filters": {"allowed_domains": ["example.com"]},
        "user_location": {"type": "approximate", "country": "RO", "city": "Bucharest"},
    }]


def test_blocked_domains_is_dropped_rather_than_inverted():
    """OpenAI has no deny-list. Turning one into an allow-list would widen the
    restriction the caller asked for, so it is dropped, not guessed at."""
    out = anthropic_request_to_openai({"messages": [], "tools": [{
        "type": "web_search_20260209", "name": "web_search",
        "blocked_domains": ["blocked.example"],
    }]}, TARGET)
    assert out["tools"] == [{"type": "web_search"}]


def test_a_server_tool_with_no_openai_equivalent_is_dropped():
    """Better no tool than a function tool the model is invited to call and
    nothing can run."""
    out = anthropic_request_to_openai({"messages": [], "tools": [
        {"type": "web_fetch_20260209", "name": "web_fetch"},
        {"name": "Bash", "description": "run a command", "input_schema": {"type": "object"}},
    ]}, TARGET)
    assert [t["type"] for t in out["tools"]] == ["function"]
    assert out["tools"][0]["name"] == "Bash"


@pytest.mark.parametrize("kind, name", [
    ("code_execution_20250825", "code_execution"),
    ("tool_search_tool_regex_20251119", "tool_search_tool_regex"),
    ("advisor_20260301", "advisor"),
])
def test_forcing_a_dropped_server_tool_falls_back_to_auto(kind, name):
    body = {"messages": [], "tools": [{"type": kind, "name": name}, {"name": "Bash", "input_schema": {}}],
            "tool_choice": {"type": "tool", "name": name}}
    out = anthropic_request_to_openai(body, TARGET)
    assert [t["name"] for t in out["tools"]] == ["Bash"]
    assert out["tool_choice"] == "auto"


def test_requiring_a_tool_when_all_were_dropped_falls_back_to_auto():
    out = anthropic_request_to_openai({
        "messages": [], "tools": [{"type": "web_fetch_20260209", "name": "web_fetch"}],
        "tool_choice": {"type": "any"}}, TARGET)
    assert "tools" not in out
    assert out["tool_choice"] == "auto"


def test_a_clients_own_tool_with_a_server_tools_name_can_be_forced():
    out = anthropic_request_to_openai({
        "messages": [], "tools": [{"name": "code_execution", "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "tool", "name": "code_execution"}}, TARGET)
    assert out["tool_choice"] == {"type": "function", "name": "code_execution"}


def test_the_bash_tool_is_given_its_published_schema():
    out = anthropic_request_to_openai({"messages": [], "tools": [{"type": "bash_20250124", "name": "bash"}]}, TARGET)
    tool, = out["tools"]
    assert tool["name"] == "bash" and tool["description"]
    assert set(tool["parameters"]["properties"]) == {"command", "restart"}


@pytest.mark.parametrize("kind, name, commands", [
    ("text_editor_20250124", "str_replace_editor", ["view", "create", "str_replace", "insert", "undo_edit"]),
    ("text_editor_20250429", "str_replace_based_edit_tool", ["view", "create", "str_replace", "insert"]),
    ("text_editor_20250728", "str_replace_based_edit_tool", ["view", "create", "str_replace", "insert"]),
])
def test_the_text_editor_is_given_its_published_schema(kind, name, commands):
    out = anthropic_request_to_openai({
        "messages": [], "tools": [{"type": kind, "name": name, "max_characters": 10000}]}, TARGET)
    tool, = out["tools"]
    assert tool["name"] == name and tool["description"]
    fields = tool["parameters"]["properties"]
    assert set(fields) == {"command", "path", "view_range", "file_text", "old_str", "new_str",
                           "insert_line", "insert_text"}
    assert fields["command"]["enum"] == commands
    assert tool["parameters"]["required"] == ["command", "path"]


def test_a_schema_the_client_sends_is_kept():
    schema = {"type": "object", "properties": {"cmd": {"type": "string"}}}
    out = anthropic_request_to_openai({"messages": [], "tools": [
        {"type": "bash_20250124", "name": "bash", "description": "mine", "input_schema": schema}]}, TARGET)
    assert (out["tools"][0]["description"], out["tools"][0]["parameters"]) == ("mine", schema)


@pytest.mark.parametrize("choice, parallel", [
    (None, True),
    ({"type": "auto"}, True),
    ({"type": "auto", "disable_parallel_tool_use": True}, False),
    ({"type": "any", "disable_parallel_tool_use": True}, False),
])
def test_one_tool_call_at_a_time_is_passed_on(choice, parallel):
    out = anthropic_request_to_openai({"messages": [], "tool_choice": choice}, TARGET)
    assert out["parallel_tool_calls"] is parallel


def test_ordinary_client_tools_are_untouched_by_the_server_tool_path():
    out = anthropic_request_to_openai({"messages": [], "tools": [
        {"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {}}},
    ]}, TARGET)
    assert out["tools"] == [{
        "type": "function", "name": "Bash", "description": "run",
        "parameters": {"type": "object", "properties": {}}, "strict": False,
    }]


def test_unknown_content_block_type_is_skipped_not_fatal():
    body = {"messages": [{"role": "user", "content": [
        {"type": "some_future_block_type", "data": "whatever"},
        {"type": "text", "text": "still here"},
    ]}]}
    out = anthropic_request_to_openai(body, TARGET)
    assert out["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "still here"}]}
    ]


# ---- response translation ----

def _sse_bytes(chunks):
    return b"".join(chunks)


def test_text_only_turn_translates_to_a_full_anthropic_sse_sequence():
    translator = ResponseTranslator()
    events = [
        {"type": "response.created", "response": {"model": "gpt-5.6-terra"}},
        {"type": "response.output_item.added", "item": {"type": "message"}},
        {"type": "response.output_text.delta", "delta": "Hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {"type": "response.output_item.done", "item": {"type": "message"}},
        # The real Responses API shape: cache and reasoning counts are nested,
        # and input_tokens INCLUDES the cached part.
        {"type": "response.completed", "response": {"usage": {
            "input_tokens": 10, "input_tokens_details": {"cached_tokens": 3},
            "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 1}}}},
    ]
    out = b""
    for event in events:
        out += _sse_bytes(translator.feed(event))
    text = out.decode()

    assert "event: message_start" in text
    assert '"type": "text", "text": ""' in text
    assert '"text": "Hel"' in text
    assert '"text": "lo"' in text
    assert "event: content_block_stop" in text
    assert '"stop_reason": "end_turn"' in text
    assert "event: message_stop" in text
    # Anthropic's input_tokens excludes cache reads, so the 10 splits 7 + 3;
    # the total Claude Code adds up for its context is unchanged.
    assert translator.usage.input_tokens == 7
    assert translator.usage.output_tokens == 2
    assert translator.usage.cache_read_input_tokens == 3
    assert translator.usage.reasoning_tokens == 1
    assert '"cache_read_input_tokens": 3' in text and '"reasoning_tokens": 1' in text


def test_the_flat_cached_field_that_does_not_exist_is_not_read():
    # The bug: a flat `cached_input_tokens` was read, so every Codex request
    # was recorded as fully uncached — which made "is caching working?"
    # unanswerable from our own data.
    translator = ResponseTranslator()
    list(translator.feed({"type": "response.completed", "response": {"usage": {
        "input_tokens": 50_000, "cached_input_tokens": 49_000, "output_tokens": 10}}}))
    assert translator.usage.cache_read_input_tokens == 0
    assert translator.usage.input_tokens == 50_000


def test_cached_tokens_never_exceed_the_input_total():
    translator = ResponseTranslator()
    list(translator.feed({"type": "response.completed", "response": {"usage": {
        "input_tokens": 5, "input_tokens_details": {"cached_tokens": 9}, "output_tokens": 1}}}))
    assert (translator.usage.input_tokens, translator.usage.cache_read_input_tokens) == (0, 5)


def test_tool_call_turn_sets_tool_use_stop_reason():
    translator = ResponseTranslator()
    events = [
        {"type": "response.created", "response": {"model": "gpt-5.6-terra"}},
        {"type": "response.output_item.added", "item": {"type": "function_call", "call_id": "call_1", "name": "Bash"}},
        {"type": "response.function_call_arguments.delta", "delta": '{"command"'},
        {"type": "response.function_call_arguments.delta", "delta": ':"ls"}'},
        {"type": "response.output_item.done", "item": {"type": "function_call"}},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 5, "output_tokens": 3}}},
    ]
    out = b""
    for event in events:
        out += _sse_bytes(translator.feed(event))
    text = out.decode()

    assert '"type": "tool_use", "id": "call_1", "name": "Bash"' in text
    assert '"type": "input_json_delta", "partial_json": "{\\"command\\""' in text
    assert '"stop_reason": "tool_use"' in text


def test_tool_call_without_an_id_still_gets_one():
    # An empty id breaks the client's pairing of tool_result to tool_use, and
    # Claude Code renders a tool_use block arriving without one as an error.
    translator = ResponseTranslator()
    events = [
        {"type": "response.created", "response": {"model": "gpt-5.6-terra"}},
        {"type": "response.output_item.added", "item": {"type": "function_call", "name": "Bash"}},
    ]
    out = b""
    for event in events:
        out += _sse_bytes(translator.feed(event))
    block = json.loads(out.decode().split("data: ")[-1].strip())["content_block"]

    assert block["type"] == "tool_use"
    assert block["id"].startswith("toolu_")


def _events(chunks) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in b"".join(chunks).decode().splitlines()
            if line.startswith("data: ")]


def _answer(*events) -> list[dict]:
    """What the client gets when the provider's stream is `events` and ends."""
    translator = ResponseTranslator()
    out = list(translator.feed({"type": "response.created", "response": {}}))
    for event in events:
        if not translator.finished:
            out += translator.feed(event)
    if not translator.finished:
        out += translator.finish()
    return _events(out)


HALF_ANSWER = ({"type": "response.output_item.added", "item": {"type": "message"}},
               {"type": "response.output_text.delta", "delta": "half an ans"})


@pytest.mark.parametrize("last,kind,message", [
    ({"type": "response.failed", "response": {"error": {"code": "server_error", "message": "Try again."}}},
     "api_error", "Try again."),
    ({"type": "response.failed", "response": {"error": {"code": "rate_limit_exceeded", "message": "Slow."}}},
     "rate_limit_error", "Slow."),
    ({"type": "response.failed", "response": {"error": {"code": "context_length_exceeded", "message": "Too big."}}},
     "invalid_request_error", "Too big."),
    ({"type": "response.failed", "response": {}}, "api_error", "The provider reported an error (no reason)."),
    ({"type": "error", "code": "server_is_overloaded", "message": "Busy."}, "overloaded_error", "Busy."),
    ({"type": "error", "error": {"type": "usage_limit_reached", "message": "Used up."}},
     "rate_limit_error", "Used up."),
    ({"type": "response.incomplete", "response": {"incomplete_details": {"reason": "other"}}},
     "api_error", "The provider stopped the answer early (other)."),
    ({"type": "response.in_progress"},   # and then the stream just ends
     "api_error", "The provider's stream ended before the answer was complete."),
])
def test_an_answer_that_failed_ends_in_an_error_event(last, kind, message):
    """It used to end as a finished message with a stop_reason Anthropic does
    not have, or with nothing at all, and the client kept the half answer."""
    events = _answer(*HALF_ANSWER, last)
    assert [e["type"] for e in events[-2:]] == ["content_block_stop", "error"]
    assert events[-1]["error"] == {"type": kind, "message": message}
    assert openai_translate.assemble_message_from_sse(
        [f"data: {json.dumps(e)}\n\n".encode() for e in events]) == {"type": "error", "error": events[-1]["error"]}


@pytest.mark.parametrize("reason,stop_reason", [
    ("max_output_tokens", "max_tokens"), ("content_filter", "refusal")])
def test_an_answer_cut_at_a_limit_says_which(reason, stop_reason):
    events = _answer(*HALF_ANSWER, {"type": "response.incomplete", "response": {
        "incomplete_details": {"reason": reason}, "usage": {"input_tokens": 5, "output_tokens": 7}}})
    assert events[-1]["type"] == "message_stop"
    assert events[-2]["delta"]["stop_reason"] == stop_reason
    assert events[-2]["usage"]["output_tokens"] == 7


def test_a_refusal_is_passed_on_as_the_answer():
    events = _answer({"type": "response.output_item.added", "item": {"type": "message"}},
                     {"type": "response.refusal.delta", "delta": "I can't help with that."},
                     {"type": "response.output_item.done", "item": {"type": "message"}},
                     {"type": "response.completed", "response": {}})
    assert [e["delta"]["text"] for e in events if e["type"] == "content_block_delta"] == ["I can't help with that."]
    assert events[-2]["delta"]["stop_reason"] == "end_turn"


def _call(index: int, name: str) -> dict:
    return {"type": "response.output_item.added", "output_index": index,
            "item": {"type": "function_call", "id": f"fc_{index}", "call_id": f"call_{index}", "name": name}}


def _arguments(index: int, delta: str) -> dict:
    return {"type": "response.function_call_arguments.delta", "output_index": index, "delta": delta}


def _done(index: int, **item) -> dict:
    return {"type": "response.output_item.done", "output_index": index, "item": {"type": "function_call", **item}}


def _message(events: list[dict]) -> dict:
    return openai_translate.assemble_message_from_sse(f"data: {json.dumps(e)}\n\n".encode() for e in events)


def test_parallel_tool_calls_that_arrive_mixed_are_kept_apart():
    """Both calls' arguments went to the call opened last: the first ran with
    {}, the second with two JSON objects run together."""
    events = _answer(
        _call(0, "Read"), _call(1, "Bash"),
        _arguments(0, '{"path":'), _arguments(1, '{"command":'), _arguments(0, ' "a.py"}'),
        _done(0), _arguments(1, ' "ls"}'), _done(1),
        {"type": "response.completed", "response": {}})
    assert [(b["name"], b["input"]) for b in _message(events)["content"]] == [
        ("Read", {"path": "a.py"}), ("Bash", {"command": "ls"})]
    # One block open at a time, which is all an Anthropic stream allows.
    blocks = [(e["type"], e["index"]) for e in events if e["type"] in ("content_block_start", "content_block_stop")]
    assert blocks == [("content_block_start", 0), ("content_block_stop", 0),
                      ("content_block_start", 1), ("content_block_stop", 1)]


def test_the_first_open_tool_call_is_streamed_as_it_arrives():
    translator = ResponseTranslator()
    for event in ({"type": "response.created", "response": {}}, _call(0, "Read"), _call(1, "Bash")):
        list(translator.feed(event))
    assert _events(translator.feed(_arguments(0, '{"path":')))[0]["delta"]["partial_json"] == '{"path":'
    assert _events(translator.feed(_arguments(1, "{}"))) == []


@pytest.mark.parametrize("before", [[_call(0, "Read")], []])
def test_tool_arguments_that_come_only_on_the_finished_item_are_used(before):
    events = _answer(*before, _done(0, call_id="call_0", name="Read", arguments='{"path": "a.py"}'),
                     {"type": "response.completed", "response": {}})
    assert _message(events)["content"] == [
        {"type": "tool_use", "id": "call_0", "name": "Read", "input": {"path": "a.py"}}]


def test_a_failed_answer_leaves_no_reasoning_to_replay():
    translator = ResponseTranslator()
    for event in ({"type": "response.created", "response": {}},
                  {"type": "response.output_item.done", "item": {"type": "reasoning", "encrypted_content": "x"}},
                  {"type": "response.failed", "response": {}}):
        list(translator.feed(event))
    assert translator.reasoning_items == []


def test_unrecognized_event_type_is_silently_ignored():
    translator = ResponseTranslator()
    # A future or unknown event type must never raise: the translator
    # deliberately avoids an exhaustive match.
    assert list(translator.feed({"type": "response.some_future_event"})) == []


def test_message_start_only_fires_once():
    translator = ResponseTranslator()
    first = b"".join(translator.feed({"type": "response.created", "response": {}}))
    second = b"".join(translator.feed({"type": "response.created", "response": {}}))
    assert b"message_start" in first
    assert second == b""


def test_every_answer_has_its_own_message_id():
    def answer():
        translator = ResponseTranslator()
        return [c for t in ("response.created", "response.completed") for c in translator.feed({"type": t})]

    first, second = answer(), answer()
    ids = [openai_translate.assemble_message_from_sse(iter(a))["id"] for a in (first, second)]
    assert ids[0] != ids[1]
    assert ids[0].encode() in first[0]   # a stream:false answer keeps the id of its stream


# ---- a failed stream must not read as a successful empty answer ------------

def _sse(events):
    return [f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode("utf-8") for e in events]


def test_a_stream_that_errors_assembles_into_an_error_body():
    """The non-streaming path used to ignore `error` events and return a 200
    with no content, which the client reports as "produced an empty
    response" — hiding every upstream failure behind a wrong explanation."""
    chunks = _sse([
        {"type": "message_start", "message": {"id": "msg_1", "model": "gpt-test"}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "half"}},
        {"type": "error", "error": {"type": "api_error", "message": "upstream stream failed: timeout"}},
    ])
    body = openai_translate.assemble_message_from_sse(iter(chunks))
    assert body["type"] == "error"
    assert "timeout" in body["error"]["message"]


def test_a_stream_that_never_started_assembles_into_an_error_body():
    body = openai_translate.assemble_message_from_sse(iter([]))
    assert body["type"] == "error" and "no response" in body["error"]["message"]


def test_a_normal_stream_still_assembles_into_a_message():
    chunks = _sse([
        {"type": "message_start", "message": {"id": "msg_1", "model": "gpt-test"}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ])
    body = openai_translate.assemble_message_from_sse(iter(chunks))
    assert body["type"] == "message" and body["content"][0]["text"] == "hello"


def _translate(events):
    t = ResponseTranslator()
    out = b""
    for e in events:
        out += b"".join(t.feed(e))
    return out.decode("utf-8")


def test_a_message_item_with_no_text_produces_no_empty_block():
    """Anthropic rejects an empty text block on the NEXT request ("400
    messages: text content blocks must be non-empty"), and Claude Code keeps
    whatever we send in its history — so one empty block here breaks the
    conversation later, usually on a different account."""
    out = _translate([
        {"type": "response.created", "response": {"id": "r1", "model": "gpt-test"}},
        {"type": "response.output_item.added", "item": {"type": "message"}},
        {"type": "response.output_item.done", "item": {"type": "message"}},
        {"type": "response.output_item.added",
         "item": {"type": "function_call", "call_id": "call_1", "name": "Read"}},
        {"type": "response.function_call_arguments.delta", "delta": '{"path":"a"}'},
        {"type": "response.output_item.done", "item": {"type": "function_call"}},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}},
    ])
    assert '"type": "text"' not in out
    assert '"type": "tool_use"' in out
    # The one block that IS emitted must still be index 0: a skipped index
    # leaves a gap the client has to reconcile.
    assert '"index": 0' in out and '"index": 1' not in out


def test_a_message_item_with_text_still_produces_one_text_block():
    out = _translate([
        {"type": "response.created", "response": {"id": "r1", "model": "gpt-test"}},
        {"type": "response.output_item.added", "item": {"type": "message"}},
        {"type": "response.output_text.delta", "delta": "hello"},
        {"type": "response.output_item.done", "item": {"type": "message"}},
        {"type": "response.completed", "response": {"usage": {"input_tokens": 1, "output_tokens": 1}}},
    ])
    assert out.count('"type": "content_block_start"') == 1
    assert '"text": "hello"' in out


def test_an_assembled_message_never_carries_an_empty_text_block():
    chunks = _sse([
        {"type": "message_start", "message": {"id": "msg_1", "model": "gpt-test"}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"path":"a"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}},
    ])
    body = openai_translate.assemble_message_from_sse(iter(chunks))
    assert [b["type"] for b in body["content"]] == ["tool_use"]
