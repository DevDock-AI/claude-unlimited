"""Pure translation between Anthropic Messages API and Google Gemini
`streamGenerateContent?alt=sse` JSON wire format. Zero I/O.
"""

from __future__ import annotations

import json
import uuid
from typing import Callable, Iterator, Optional

from . import codex_state
from .openai_models import OpenAIModelTarget
from .openai_translate import TranslatedUsage

# Documented Gemini 3+ bypass sentinel for functionCall parts whose original
# thoughtSignature is unavailable (e.g., continuing a tool loop after rotating
# from Claude/Codex or after a daemon restart).
# https://ai.google.dev/gemini-api/docs/thought-signatures
_SKIP_THOUGHT_SIGNATURE = "skip_thought_signature_validator"

_STRIP_SCHEMA_KEYS = frozenset({
    "$schema",
    "additionalProperties",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "const",
    "default",
    "title",
    "$defs",
    "definitions",
    "$ref",
    "definitions",
    "propertyNames",
    "patternProperties",
    "$id",
    "$comment",
    "examples",
})


def _extract_system_text(system) -> str:
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = [
            b.get("text", "")
            for b in system
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        return "\n".join(p for p in parts if p)
    return ""


def _lookup_ref(root, ref: str):
    """The definition a local JSON-pointer ref names, or None. Only the two
    spellings that appear in real tool schemas are understood."""
    for prefix in ("#/$defs/", "#/definitions/"):
        if ref.startswith(prefix):
            name = ref[len(prefix):]
            for key in ("$defs", "definitions"):
                table = root.get(key)
                if isinstance(table, dict) and isinstance(table.get(name), dict):
                    return table[name]
    return None


def _resolve_refs(schema, root, depth: int = 0, seen: frozenset = frozenset(), *, top: bool = True):
    """Replace every local `$ref` with the definition it names, so the schema
    that reaches Gemini has no references left. `$defs`/`definitions` are
    dropped as they are consumed, and only at the schema's top level: a
    property that happens to be called `definitions` is a property, not a
    table of definitions.

    `depth` counts the `$ref` hops taken, not the nesting of the schema. It
    used to count every nested dict, so an ordinary four-level object lost its
    `properties` while keeping `required`, and anything past the limit came
    back as None. A schema with no references at all is now untouched.

    A reference that cannot be resolved yields None, and the caller leaves that
    subschema out rather than sending a pointer that goes nowhere. A cycle is
    inlined as the target's type alone: it cannot be expanded, but an enclosing
    array still gets a valid `items` instead of being left as `type: array`
    with nothing in it."""
    if not isinstance(schema, dict) or depth > 8:
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str):
        target = _lookup_ref(root, ref)
        if target is None:
            return None
        if ref in seen:
            kind = target.get("type")
            return {"type": kind} if isinstance(kind, str) and kind != "array" else {}
        return _resolve_refs(target, root, depth + 1, seen | {ref}, top=False)
    out: dict = {}
    for key, value in schema.items():
        if top and key in ("$defs", "definitions"):
            continue
        if isinstance(value, dict):
            resolved = _resolve_refs(value, root, depth, seen, top=False)
            if resolved is not None:
                out[key] = resolved
        elif isinstance(value, list):
            items = []
            for item in value:
                if isinstance(item, dict):
                    resolved = _resolve_refs(item, root, depth, seen, top=False)
                    if resolved is not None:
                        items.append(resolved)
                else:
                    items.append(item)
            out[key] = items
        else:
            out[key] = value
    # Gemini requires `items` on an array. If it did not survive (an
    # unresolvable or cyclic reference), drop the subschema rather than send
    # an array that names no element type.
    if out.get("type") == "array" and "items" not in out:
        return None
    return out


def _sanitize_schema(schema) -> Optional[dict]:
    """Recursively strip JSON Schema keywords Gemini rejects and normalize
    nullable union types (`type: ["string", "null"]`)."""
    if not isinstance(schema, dict):
        return None
    schema = _resolve_refs(schema, schema)
    if not isinstance(schema, dict):
        return None

    out: dict = {}
    for key, value in schema.items():
        if key in _STRIP_SCHEMA_KEYS:
            continue
        if key == "type":
            if isinstance(value, list):
                non_null = [t for t in value if isinstance(t, str) and t != "null"]
                if "null" in value:
                    out["nullable"] = True
                if non_null:
                    out["type"] = non_null[0]
            elif isinstance(value, str):
                out["type"] = value
        elif key == "properties" and isinstance(value, dict):
            cleaned_props = {}
            for prop_name, prop_schema in value.items():
                cleaned = _sanitize_schema(prop_schema)
                if cleaned is not None:
                    cleaned_props[prop_name] = cleaned
            if cleaned_props:
                out["properties"] = cleaned_props
        elif key == "items":
            if isinstance(value, dict):
                cleaned_items = _sanitize_schema(value)
                if cleaned_items is not None:
                    out["items"] = cleaned_items
            elif isinstance(value, list) and value:
                cleaned_items = _sanitize_schema(value[0])
                if cleaned_items is not None:
                    out["items"] = cleaned_items
        elif key in ("anyOf", "oneOf") and isinstance(value, list):
            branches = [b for b in value if isinstance(b, dict)]
            null_branches = [b for b in branches if b.get("type") == "null"]
            non_null_branches = [b for b in branches if b.get("type") != "null"]
            if null_branches and len(non_null_branches) == 1:
                merged = _sanitize_schema(non_null_branches[0])
                if merged is not None:
                    out.update(merged)
                    out["nullable"] = True
            else:
                cleaned_list = [c for c in (_sanitize_schema(b) for b in branches) if c is not None]
                if cleaned_list:
                    out[key] = cleaned_list
        elif key == "allOf" and isinstance(value, list):
            cleaned_list = [c for c in (_sanitize_schema(b) for b in value if isinstance(b, dict)) if c is not None]
            if cleaned_list:
                out[key] = cleaned_list
        elif key == "required" and isinstance(value, list):
            out["required"] = [r for r in value if isinstance(r, str)]
        else:
            out[key] = value

    if "required" in out and "properties" in out:
        valid_req = [r for r in out["required"] if r in out["properties"]]
        if valid_req:
            out["required"] = valid_req
        else:
            del out["required"]

    return out


def _tool_result_content(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                chunks.append(str(item.get("text", "")))
            elif isinstance(item, str):
                chunks.append(item)
            else:
                chunks.append(json.dumps(item))
        return "\n".join(chunks)
    if content is None:
        return ""
    return json.dumps(content)


def _assistant_anchors(blocks: list) -> list[str]:
    anchors: list[str] = []
    texts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_use" and block.get("id"):
            anchors.append(codex_state.anchor_for_call(str(block["id"])))
        elif btype == "text" and isinstance(block.get("text"), str) and block["text"]:
            texts.append(block["text"])
    joined = "".join(texts)
    if joined:
        anchors.append(codex_state.anchor_for_text(joined))
    return anchors


def _signature_maps(items: list[dict]) -> tuple[dict[str, str], Optional[str]]:
    by_call: dict[str, str] = {}
    fallback: Optional[str] = None
    for item in items:
        if not isinstance(item, dict):
            continue
        sig = item.get("encrypted_content")
        if not isinstance(sig, str) or not sig:
            continue
        call_id = item.get("call_id")
        if isinstance(call_id, str) and call_id:
            by_call[call_id] = sig
        elif fallback is None:
            fallback = sig
    return by_call, fallback


def anthropic_request_to_gemini(
    body: dict,
    target: OpenAIModelTarget,
    *,
    reasoning_lookup: Optional[Callable[[list[str]], list[dict]]] = None,
    prompt_cache_key: Optional[str] = None,
) -> dict:
    """Translate an Anthropic Messages request dict into a Gemini
    generateContent request body."""
    payload: dict = {}

    system_text = _extract_system_text(body.get("system"))
    if system_text:
        payload["systemInstruction"] = {"parts": [{"text": system_text}]}

    messages = body.get("messages") or []
    tool_id_to_name: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tid = block.get("id")
                    tname = block.get("name")
                    if tid and tname:
                        tool_id_to_name[str(tid)] = str(tname)

    contents: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = "model" if msg.get("role") == "assistant" else "user"
        raw_content = msg.get("content")
        parts: list[dict] = []

        if isinstance(raw_content, str):
            if raw_content:
                parts.append({"text": raw_content})
        elif isinstance(raw_content, list):
            sig_by_call: dict[str, str] = {}
            fallback_sig: Optional[str] = None
            if role == "model" and reasoning_lookup is not None:
                anchors = _assistant_anchors(raw_content)
                if anchors:
                    sig_by_call, fallback_sig = _signature_maps(reasoning_lookup(anchors) or [])
            used_fallback = False
            seen_tool_use = False

            for block in raw_content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = block.get("text", "")
                    if text:
                        parts.append({"text": text})
                elif btype == "image":
                    source = block.get("source") or {}
                    if source.get("type") == "base64" and source.get("data"):
                        parts.append({
                            "inlineData": {
                                "mimeType": source.get("media_type", "image/png"),
                                "data": source["data"],
                            }
                        })
                elif btype == "tool_use":
                    call_id = str(block.get("id") or "")
                    args = block.get("input")
                    part: dict = {
                        "functionCall": {
                            "name": str(block.get("name") or ""),
                            "args": args if isinstance(args, dict) else {},
                        }
                    }
                    sig = sig_by_call.get(call_id)
                    if not sig and fallback_sig and not used_fallback:
                        sig = fallback_sig
                        used_fallback = True
                    if not sig and not seen_tool_use:
                        sig = _SKIP_THOUGHT_SIGNATURE
                    seen_tool_use = True
                    if sig:
                        part["thoughtSignature"] = sig
                    parts.append(part)
                elif btype == "tool_result":
                    tool_use_id = str(block.get("tool_use_id") or "")
                    name = tool_id_to_name.get(tool_use_id) or str(block.get("name") or "tool")
                    result_text = _tool_result_content(block)
                    wrapped = {"error": result_text} if block.get("is_error") else {"result": result_text}
                    parts.append({
                        "functionResponse": {
                            "name": name,
                            "response": wrapped,
                        }
                    })

        if not parts:
            continue
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    if not contents:
        contents.append({"role": "user", "parts": [{"text": ""}]})
    payload["contents"] = contents

    tools = body.get("tools") or []
    declarations: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        decl: dict = {"name": tool["name"]}
        if tool.get("description"):
            decl["description"] = tool["description"]
        params = _sanitize_schema(tool.get("input_schema"))
        if params:
            decl["parameters"] = params
        declarations.append(decl)
    if declarations:
        payload["tools"] = [{"functionDeclarations": declarations}]

    tool_choice = body.get("tool_choice")
    if isinstance(tool_choice, dict):
        tc_type = tool_choice.get("type")
        fc_config: Optional[dict] = None
        if tc_type == "auto":
            fc_config = {"mode": "AUTO"}
        elif tc_type == "any":
            fc_config = {"mode": "ANY"}
        elif tc_type == "none":
            fc_config = {"mode": "NONE"}
        elif tc_type == "tool" and tool_choice.get("name"):
            fc_config = {"mode": "ANY", "allowedFunctionNames": [tool_choice["name"]]}
        if fc_config is not None and (declarations or tc_type == "none"):
            payload["toolConfig"] = {"functionCallingConfig": fc_config}

    gen_config: dict = {}
    if body.get("max_tokens") is not None:
        gen_config["maxOutputTokens"] = int(body["max_tokens"])
    if body.get("temperature") is not None:
        gen_config["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        gen_config["topP"] = body["top_p"]
    stop_sequences = body.get("stop_sequences")
    if isinstance(stop_sequences, list) and stop_sequences:
        gen_config["stopSequences"] = [str(s) for s in stop_sequences]

    effort = (target.reasoning_effort or "").lower()
    if effort == "none":
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}
    elif effort in ("low", "medium", "high"):
        gen_config["thinkingConfig"] = {
            "thinkingLevel": effort.upper(),
            "includeThoughts": True,
        }

    if gen_config:
        payload["generationConfig"] = gen_config

    return payload


_REFUSAL_FINISH_REASONS = frozenset({
    "SAFETY",
    "RECITATION",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "SPII",
    "IMAGE_SAFETY",
})


class GeminiResponseTranslator:
    """Consumes Gemini `streamGenerateContent?alt=sse` JSON event dicts and
    yields Anthropic Messages SSE bytes."""

    def __init__(self, model: str = "") -> None:
        self.message_id = f"msg_gem_{uuid.uuid4().hex[:24]}"
        self.model = model
        self._started = False
        self.finished = False
        self._block_index = -1
        self._open_block_type: Optional[str] = None
        self._saw_tool_use = False
        self._saw_finish_reason = False
        self.text = ""
        self.call_ids: list[str] = []
        self.reasoning_items: list[dict] = []
        self.usage = TranslatedUsage()

    def anchors(self) -> list[str]:
        out = [codex_state.anchor_for_call(c) for c in self.call_ids]
        if self.text:
            out.append(codex_state.anchor_for_text(self.text))
        return out

    def drain_reasoning(self) -> tuple[list[str], list[dict]]:
        return self.anchors(), list(self.reasoning_items)

    def _sse(self, event_name: str, data: dict) -> bytes:
        return f"event: {event_name}\ndata: {json.dumps(data)}\n\n".encode("utf-8")

    def _ensure_started(self) -> Iterator[bytes]:
        if self._started:
            return
        self._started = True
        yield self._sse("message_start", {
            "type": "message_start",
            "message": {
                "id": self.message_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": self.model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })

    def _close_open_block(self) -> Iterator[bytes]:
        if self._open_block_type is not None:
            yield self._sse("content_block_stop", {
                "type": "content_block_stop",
                "index": self._block_index,
            })
            self._open_block_type = None

    def _update_usage(self, meta: Optional[dict]) -> None:
        if not isinstance(meta, dict):
            return
        prompt_raw = int(meta.get("promptTokenCount") or 0)
        cached_raw = int(meta.get("cachedContentTokenCount") or 0)
        candidates_raw = int(meta.get("candidatesTokenCount") or 0)
        thoughts_raw = int(meta.get("thoughtsTokenCount") or 0)
        cached = min(cached_raw, prompt_raw)
        self.usage = TranslatedUsage(
            input_tokens=prompt_raw - cached,
            output_tokens=candidates_raw + thoughts_raw,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=0,
            reasoning_tokens=thoughts_raw,
        )

    def _map_finish_reason(self, reason: Optional[str]) -> str:
        if reason == "MAX_TOKENS":
            return "max_tokens"
        if reason in _REFUSAL_FINISH_REASONS:
            return "refusal"
        return "tool_use" if self._saw_tool_use else "end_turn"

    def _emit_terminal(self, finish_reason: Optional[str]) -> Iterator[bytes]:
        if self.finished:
            return
        self.finished = True
        yield from self._ensure_started()
        yield from self._close_open_block()
        stop_reason = self._map_finish_reason(finish_reason)
        yield self._sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
                "cache_read_input_tokens": self.usage.cache_read_input_tokens,
                "cache_creation_input_tokens": self.usage.cache_creation_input_tokens,
                "reasoning_tokens": self.usage.reasoning_tokens,
            },
        })
        yield self._sse("message_stop", {"type": "message_stop"})

    def feed(self, event: dict) -> Iterator[bytes]:
        if self.finished or not isinstance(event, dict):
            return

        # A prompt Gemini refused outright arrives as promptFeedback with no
        # candidate at all. Reporting that as a clean end_turn would hand the
        # caller an empty successful reply.
        feedback = event.get("promptFeedback")
        if isinstance(feedback, dict):
            blocked = feedback.get("blockReason")
            if isinstance(blocked, str) and blocked:
                self.finished = True
                yield from self.abort(
                    f"Gemini blocked this prompt ({blocked}). Nothing was generated.")
                return

        if event.get("modelVersion"):
            self.model = str(event["modelVersion"])
        self._update_usage(event.get("usageMetadata"))

        candidates = event.get("candidates") or []
        if not candidates or not isinstance(candidates[0], dict):
            return
        candidate = candidates[0]
        content = candidate.get("content") or {}
        parts = content.get("parts") or []

        for part in parts:
            if not isinstance(part, dict):
                continue
            sig = part.get("thoughtSignature") or part.get("thought_signature")
            is_thought = part.get("thought") is True

            if is_thought:
                text = part.get("text")
                if text:
                    yield from self._ensure_started()
                    if self._open_block_type != "thinking":
                        yield from self._close_open_block()
                        self._block_index += 1
                        self._open_block_type = "thinking"
                        yield self._sse("content_block_start", {
                            "type": "content_block_start",
                            "index": self._block_index,
                            "content_block": {"type": "thinking", "thinking": ""},
                        })
                    yield self._sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": self._block_index,
                        "delta": {"type": "thinking_delta", "thinking": text},
                    })
                if isinstance(sig, str) and sig:
                    self.reasoning_items.append({
                        "type": "gemini_thought_signature",
                        "encrypted_content": sig,
                    })
                    if self._open_block_type == "thinking":
                        yield self._sse("content_block_delta", {
                            "type": "content_block_delta",
                            "index": self._block_index,
                            "delta": {"type": "signature_delta", "signature": sig},
                        })
            elif "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                yield from self._ensure_started()
                yield from self._close_open_block()
                self._block_index += 1
                call_id = str(fc.get("id") or f"toolu_gem_{uuid.uuid4().hex[:24]}")
                name = str(fc.get("name") or "")
                args = fc.get("args")
                self.call_ids.append(call_id)
                self._saw_tool_use = True
                if isinstance(sig, str) and sig:
                    self.reasoning_items.append({
                        "type": "gemini_thought_signature",
                        "call_id": call_id,
                        "encrypted_content": sig,
                    })
                yield self._sse("content_block_start", {
                    "type": "content_block_start",
                    "index": self._block_index,
                    "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}},
                })
                yield self._sse("content_block_delta", {
                    "type": "content_block_delta",
                    "index": self._block_index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(args if isinstance(args, dict) else {}),
                    },
                })
                yield self._sse("content_block_stop", {
                    "type": "content_block_stop",
                    "index": self._block_index,
                })
            elif "text" in part:
                text = part.get("text")
                if text:
                    yield from self._ensure_started()
                    if self._open_block_type != "text":
                        yield from self._close_open_block()
                        self._block_index += 1
                        self._open_block_type = "text"
                        yield self._sse("content_block_start", {
                            "type": "content_block_start",
                            "index": self._block_index,
                            "content_block": {"type": "text", "text": ""},
                        })
                    self.text += text
                    yield self._sse("content_block_delta", {
                        "type": "content_block_delta",
                        "index": self._block_index,
                        "delta": {"type": "text_delta", "text": text},
                    })
                if isinstance(sig, str) and sig:
                    self.reasoning_items.append({
                        "type": "gemini_thought_signature",
                        "encrypted_content": sig,
                    })

        finish_reason = candidate.get("finishReason")
        if finish_reason:
            self._saw_finish_reason = True
            yield from self._emit_terminal(str(finish_reason))

    def finish(self) -> Iterator[bytes]:
        """Called when the byte stream ended without a terminal event.

        A reply that stops mid-generation is not a success: without a
        finishReason there is no way to know whether Gemini finished the
        answer or the connection dropped, so this reports an error the client
        can see instead of a clean end_turn over a partial reply."""
        if self.finished:
            return
        if not self._saw_finish_reason:
            self.finished = True
            yield from self.abort(
                "The Gemini stream ended without a finishReason; the reply is incomplete.")
            return
        yield from self._emit_terminal(None)

    def abort(self, message: str) -> Iterator[bytes]:
        yield from self._close_open_block()
        yield self._sse("error", {
            "type": "error",
            "error": {"type": "api_error", "message": message},
        })
