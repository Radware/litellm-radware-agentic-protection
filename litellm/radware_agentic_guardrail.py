"""Radware Agentic AI Protection guardrail for the LiteLLM gateway.

Out-of-path: LiteLLM keeps calling the model itself; this guardrail asks Radware
  - before the model call: the user's newest prompt (AI Guardrails), and
  - after it: every tool call the model asks for, before the caller can run it
    (Agentic / Behavioral Protection).

Because it sits on the gateway, it sees every caller of the gateway: chat applications,
coding agents and automations that call the model directly, scheduled or webhook.

Installed and managed by install.sh, which keeps your LiteLLM config.yaml untouched: it adds a
small wrapper config that includes yours and adds this guardrail.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import ssl
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

import httpx
from fastapi import HTTPException
from litellm._logging import verbose_proxy_logger
from litellm.integrations.custom_guardrail import CustomGuardrail
from litellm.integrations.custom_logger import CustomLogger

if TYPE_CHECKING:
    from litellm.types.utils import GenericGuardrailAPIInputs

try:
    from litellm.integrations.custom_guardrail import get_session_id_from_request_data
except ImportError:  # older LiteLLM versions
    def get_session_id_from_request_data(request_data: dict) -> Optional[str]:
        metadata = request_data.get("metadata") or {}
        value = request_data.get("litellm_session_id") or metadata.get("session_id")
        return str(value) if value else None

__version__ = "0.5.2"

DEFAULT_API_BASE = "https://api-agentic-eu.radwarecloud.com"
DIGESTER_PATH = "/llmp/digester/agentic-api"
# Where the portal's User Name comes from, first match wins. "header:<name>" reads a request
# header; anything else is a dotted path into the request data.
DEFAULT_USER_FIELDS = (
    "user",
    "metadata.user_id",  # the Anthropic shape has no `user` field
    "metadata.user_api_key_end_user_id",
    "metadata.user_api_key_user_email",
    "metadata.user_api_key_user_id",
    "metadata.user_api_key_alias",
)
# One Radware conversation per agent session: opencode sends x-opencode-session-id.
DEFAULT_SESSION_HEADERS = ("x-radware-agentic-session-id", "x-opencode-session-id", "x-session-id")

_SECRET_PATTERNS = (
    re.compile(r"sk-rdwr-[A-Za-z0-9_\-]+"),
    re.compile(r"sk-proj-[A-Za-z0-9_\-]+"),
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)(bearer)\s+[A-Za-z0-9._\-]+"),
)


SETTINGS_NAME = "radware-agentic-settings.json"
DIAGNOSTICS_MAX_BYTES = 5 * 1024 * 1024
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# HOST-MOVE-1: after the main deployment refused the key and the fallback took it, checks go straight to
# the fallback for this long, then the main deployment is asked first again. When Radware moves the
# account (and its keys) to the main deployment, the guardrail follows within this time with no change.
PRIMARY_RECHECK_SECONDS = 60.0
# WITHHOLD-1: history checks one process sends to Radware at the same time (the rest wait their turn).
HISTORY_CHECKS_AT_ONCE = 8


class InspectionError(Exception):
    """Radware could not be reached or gave no usable verdict. Never an allow."""


# ---------------------------------------------------------------- pure helpers


def load_settings() -> dict:
    """Settings the installer writes. A file, because older LiteLLM versions do not pass custom
    guardrail parameters from config.yaml to the class."""
    here = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else ""
    for path in (os.environ.get("RADWARE_SETTINGS_FILE", ""), os.path.join(here, SETTINGS_NAME), "/etc/radware-agentic/settings.json"):
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {}


def resolve_setting(value: Any) -> Any:
    """LiteLLM passes custom params as written; support its `os.environ/NAME` convention."""
    if isinstance(value, str) and value.startswith("os.environ/"):
        return os.environ.get(value.split("/", 1)[1], "")
    return value


def redact(text: Any) -> str:
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(lambda m: f"{m.group(1)} <redacted>" if m.re.groups else "<redacted>", out)
    return out


def resolve_url(api_base: str) -> str:
    base = (api_base or DEFAULT_API_BASE).strip().rstrip("/")
    return base if base.endswith(DIGESTER_PATH) else base + DIGESTER_PATH


def parse_verdict(payload: Any) -> tuple[bool, str, str]:
    """(blocked, event_id, explanation). A missing or non-boolean IsBlocked is a failure."""
    if not isinstance(payload, dict):
        raise InspectionError("response was not a JSON object")
    blocked = payload.get("IsBlocked", payload.get("isBlocked"))
    if not isinstance(blocked, bool):
        raise InspectionError("response carried no boolean IsBlocked")
    event_id = payload.get("EventId", payload.get("eventId")) or ""
    explanation = payload.get("Explanation", payload.get("explanation")) or ""
    return blocked, str(event_id), str(explanation)


def message_text(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else message
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
        return "\n".join(t for t in parts if t)
    return ""


def _responses_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return ""


def responses_input_to_messages(items: Any) -> list:
    """Responses API `input` as Chat Completions-style messages.

    Items are role messages (content as a string or input_text/output_text parts),
    function_call (the model asked for a tool) and function_call_output (the tool's result).
    """
    if isinstance(items, str):
        return [{"role": "user", "content": items}]
    messages: list = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "function_call":
            messages.append({"role": "assistant", "content": None, "tool_calls": [{
                "id": item.get("call_id") or item.get("id"), "type": "function",
                "function": {"name": item.get("name", ""), "arguments": item.get("arguments", "")}}]})
        elif kind == "function_call_output":
            output = item.get("output")
            messages.append({"role": "tool", "tool_call_id": item.get("call_id"),
                             "content": output if isinstance(output, str) else _responses_text(output) or json.dumps(output)})
        elif item.get("role"):
            role = "system" if item["role"] == "developer" else item["role"]
            messages.append({"role": role, "content": _responses_text(item.get("content"))})
    return messages


def anthropic_blocks_to_messages(messages: Any) -> list:
    """Anthropic Messages content blocks as Chat Completions-style messages: tool_use in an assistant
    turn, tool_result in a user turn, so such a turn is a tool result and not a new prompt.
    Messages without those blocks stay as they are."""
    converted: list = []
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list) or not any(isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result") for b in content):
            converted.append(message)
            continue
        texts: list = []
        calls: list = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls.append({"id": block.get("id"), "type": "function", "function": {
                    "name": block.get("name", ""), "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)}})
            elif block.get("type") == "tool_result":
                converted.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": _responses_text(block.get("content"))})
            elif isinstance(block.get("text"), str):
                texts.append(block["text"])
        text = "\n".join(t for t in texts if t)
        if calls:
            converted.append({"role": message.get("role", "assistant"), "content": text or None, "tool_calls": calls})
        elif text:
            converted.append({"role": message.get("role", "user"), "content": text})
    return converted


def google_contents_to_messages(contents: Any) -> list:
    """Google generateContent `contents` as Chat Completions-style messages.

    Parts are text, functionCall (the model asked for a tool) and functionResponse (the tool's result,
    in a user turn, so such a turn is not a new prompt). The API also takes snake_case names, a bare
    string, or one Content instead of a list.
    """
    messages: list = []
    for item in [contents] if isinstance(contents, (str, dict)) else contents if isinstance(contents, list) else []:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        role = "assistant" if item.get("role") == "model" else item.get("role") or "user"
        texts: list = []
        calls: list = []
        for part in item.get("parts") or []:
            if isinstance(part, str):
                texts.append(part)
                continue
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            call = part.get("functionCall") or part.get("function_call")
            result = part.get("functionResponse") or part.get("function_response")
            if isinstance(call, dict):
                calls.append({"id": call.get("id"), "type": "function", "function": {
                    "name": call.get("name", ""), "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False)}})
            if isinstance(result, dict):
                messages.append({"role": "tool", "name": result.get("name", ""), "content": json.dumps(result.get("response"), ensure_ascii=False)})
        text = "\n".join(t for t in texts if t)
        if calls:
            messages.append({"role": role, "content": text or None, "tool_calls": calls})
        elif text:
            messages.append({"role": role, "content": text})
    return messages


def request_messages(request_data: dict, inputs: Any) -> list:
    """The conversation of a request, in whichever API shape it arrived."""
    if request_data.get("messages"):
        return anthropic_blocks_to_messages(request_data["messages"])
    if request_data.get("input") is not None:
        return responses_input_to_messages(request_data["input"])
    if request_data.get("contents") is not None:
        return google_contents_to_messages(request_data["contents"])
    prompt = request_data.get("prompt")  # /v1/completions and image prompts
    if isinstance(prompt, list):
        prompt = "\n".join(p for p in prompt if isinstance(p, str))
    if isinstance(prompt, str) and prompt.strip():
        return [{"role": "user", "content": prompt}]
    return (inputs or {}).get("structured_messages") or []


def request_tools(request_data: dict, inputs: Any) -> list:
    config = request_data.get("config")
    nested = config.get("tools") if isinstance(config, dict) else None  # the google-genai SDK's own request shape
    return request_data.get("tools") or nested or (inputs or {}).get("tools") or []


def _request_path(request_data: dict) -> str:
    return str((request_data.get("proxy_server_request") or {}).get("url") or "").split("?")[0]


def _api_shape(request_data: dict) -> str:
    for key, shape in (("contents", "google"), ("input", "responses"), ("messages", "chat")):
        if request_data.get(key) is not None:
            return shape
    return "other"


def last_role(messages: list) -> str:
    return str(messages[-1].get("role", "")) if messages and isinstance(messages[-1], dict) else ""


def latest_user_prompt(messages: list) -> str:
    for message in reversed(messages or []):
        if isinstance(message, dict) and message.get("role") == "user":
            text = message_text(message).strip()
            if text:
                return text
    return ""


def normalize_tool_output(text: str) -> str:
    """Drop a "Read file ..." header and "N: " line numbers (opencode's read tool).

    Measured 2026-10-28: with that layout in UserContext, Behavioral blocked an indirect
    prompt injection 1 time in 8; without it, 4 of 4.
    """
    out = re.sub(r"^Read file [^\n]*\n", "", text)
    lines = out.split("\n")
    content = [line for line in lines if line.strip()]
    numbered = [line for line in content if re.match(r"^\d+: ?", line)]
    if content and len(numbered) / len(content) >= 0.6:
        out = "\n".join(re.sub(r"^\d+: ?", "", line) for line in lines)
    return out


def context_from_messages(messages: list, limit: int, skip_last: bool = False, without_prompt: str = "") -> str:
    """Conversation for Behavioral context (user, assistant, tool calls, tool results), newest kept.

    `without_prompt`: leave out the latest user message when it is this text, which the check already carries as
    UserPrompt. Measured 2026-11-18: the portal showed that message twice per tool check, as User Prompt and inside
    "Tool Output" (the portal's name for UserContext); on a session's first tool call it was the whole context.
    """
    joined = conversation_text(messages, skip_last, without_prompt)
    return joined[-limit:] if len(joined) > limit else joined


def conversation_text(messages: list, skip_last: bool = False, without_prompt: str = "") -> str:
    """The whole conversation as context_from_messages writes it, before the size limit."""
    lines: list[str] = []
    names: dict[str, str] = {}  # tool_call_id -> tool name; tool results carry only the id
    items = (messages or [])[:-1] if skip_last else (messages or [])
    skip = None
    if without_prompt:
        for message in reversed(items):
            if isinstance(message, dict) and message.get("role") == "user" and message_text(message).strip():
                if message_text(message).strip() == without_prompt.strip():
                    skip = message
                break
    for message in items:
        if not isinstance(message, dict) or message is skip:
            continue
        role = message.get("role", "message")
        if role == "system":
            continue
        text = message_text(message)
        if role == "tool":
            name = message.get("name") or names.get(str(message.get("tool_call_id")), "") or "result"
            lines.append(f"tool {name} returned: {normalize_tool_output(text)}")
            continue
        if text:
            lines.append(f"{role}: {text}")
        for call in message.get("tool_calls") or []:
            name, args = tool_call_parts(call)
            call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
            if call_id:
                names[str(call_id)] = name
            lines.append(f"{role} called {name}: {json.dumps(args, ensure_ascii=False)}")
    return "\n".join(lines)


def _rank(values: list, share: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))] if ordered else 0


class CheckStats:
    """STATS-1: every few minutes, one log line per stage with the sizes and wait times of the checks, numbers only.
    Measured 2026-11-18: 310 of a customer's 366 tool checks were at the 30,000-character context limit, and nothing
    showed how long their conversations really were, or how long the checks that never reach the portal (timeouts,
    errors) had waited. The line holds no text of any request."""

    def __init__(self, minutes: float) -> None:
        self.window = max(0.0, float(minutes)) * 60
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._rows: dict = {}

    def note(self, stage: str, sizes: dict, ms: int, failed: bool, limit: int) -> list:
        """Adds one check; returns the summary lines when the window has passed, else []."""
        if not self.window:
            return []
        with self._lock:
            self._rows.setdefault(stage, []).append((int(sizes.get("conversationChars", 0)), int(sizes.get("promptChars", 0)),
                                                     int(ms), bool(failed)))
            elapsed = time.monotonic() - self._started
            if elapsed < self.window:
                return []
            rows, self._rows, self._started = self._rows, {}, time.monotonic()
        lines = []
        for name in sorted(rows):
            items = rows[name]
            conversation = [row[0] for row in items]
            prompt = [row[1] for row in items]
            waits = [row[2] for row in items]
            lines.append(
                f"Radware guardrail stats, last {max(1, round(elapsed / 60))} min, {name} checks: {len(items)}, "
                f"failed {sum(1 for row in items if row[3])}; "
                f"wait s median {_rank(waits, 0.5) / 1000:.1f} p90 {_rank(waits, 0.9) / 1000:.1f} max {max(waits) / 1000:.1f}; "
                f"conversation chars median {_rank(conversation, 0.5)} p90 {_rank(conversation, 0.9)} max {max(conversation)}, "
                f"{sum(1 for size in conversation if size > limit)} over the {limit} limit; "
                f"prompt chars median {_rank(prompt, 0.5)} max {max(prompt)}")
        return lines


def tool_call_parts(call: Any) -> tuple[str, dict]:
    """Name and arguments of a tool call: Chat Completions shape ({"function": {...}}), Responses
    shape ({"type": "function_call", "name", "arguments"}), dict or LiteLLM object."""
    function = call.get("function") if isinstance(call, dict) else getattr(call, "function", None)
    if function is None and isinstance(call, dict) and call.get("name"):
        function = call
    if function is None:
        return "", {}
    name = function.get("name") if isinstance(function, dict) else getattr(function, "name", "")
    raw = function.get("arguments") if isinstance(function, dict) else getattr(function, "arguments", "")
    try:
        args = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
    except ValueError:
        args = {"input": raw}
    if not isinstance(args, dict):
        args = {"input": args}
    return str(name or ""), args


def tool_schema(tools: Any, name: str) -> dict:
    """The called tool's schema from the request. A ToolName missing from ToolsInput is always
    blocked by Radware, so a minimal declaration is sent when the request has none."""
    declared: list = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        # Google nests its declarations: {"functionDeclarations": [{"name", "parameters"}]}
        declared.extend(tool.get("functionDeclarations") or tool.get("function_declarations") or [tool])
    for tool in declared:
        function = tool.get("function") if isinstance(tool, dict) else None
        if function is None and isinstance(tool, dict) and tool.get("name"):
            function = tool  # Responses API and Anthropic tools are flat: {"name", "parameters" or "input_schema"}
        if isinstance(function, dict) and function.get("name") == name:
            return {"type": "function", "function": {
                "name": name,
                "description": str(function.get("description") or "")[:1000],
                "parameters": function.get("parameters") or function.get("input_schema") or function.get("parametersJsonSchema")
                or {"type": "object", "properties": {}},
            }}
    return {"type": "function", "function": {"name": name, "description": "", "parameters": {"type": "object", "properties": {}}}}


def _headers(request_data: dict) -> dict:
    raw = (request_data.get("proxy_server_request") or {}).get("headers") or {}
    return {str(k).lower(): v for k, v in raw.items()} if isinstance(raw, dict) else {}


def lookup(request_data: dict, field: str) -> str:
    if field.startswith("header:"):
        value = _headers(request_data).get(field.split(":", 1)[1].strip().lower())
        return str(value).strip() if value else ""
    # Some routes keep LiteLLM's own metadata under litellm_metadata.
    alternative = "litellm_" + field if field.startswith("metadata.") else None
    for path in filter(None, (field, alternative)):
        value: Any = request_data
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def resolve_identity(request_data: dict, fields: list[str], fallback: str) -> tuple[str, str]:
    for field in fields:
        value = lookup(request_data, field)
        if value:
            return value, field
    return fallback, "fallback"


def resolve_session(request_data: dict, header_names: list[str], run: str = "") -> str:
    """A session header first, then LiteLLM's own session id, then the agent run (run_session), then the call."""
    headers = _headers(request_data)
    for name in header_names:
        if headers.get(name.lower()):
            return str(headers[name.lower()])
    return (get_session_id_from_request_data(request_data) or run or str(request_data.get("litellm_call_id") or "")
            or uuid.uuid4().hex)


def _call_anchor(call: Any) -> str:
    """What identifies one tool call of a run: its id, or, in a format that has none (Google), its name and arguments."""
    for key in ("id", "call_id", "tool_call_id"):
        value = call.get(key) if isinstance(call, dict) else getattr(call, key, None)
        if value:
            return str(value)
    name, args = tool_call_parts(call)
    return f"{name}:{json.dumps(args, sort_keys=True)}" if name else ""


def run_session(messages: list, response_calls: Any, user: str) -> str:
    """RUN-1 (0.5.0): one Radware conversation per agent run when the client sends no session.

    Radware's Behavioral Protection judges a tool call together with the steps it already checked in the same
    ConversationID (2026-11-19: 10 of 10 blocked step by step, 0 of 10 when the whole history came in one check of a new
    conversation; 2026-11-30 through a gateway: 4 of 4 with a session, 0 of 2 without). Without a session every model
    call was a conversation of its own, so a multi-step attack was never seen as one. A run is known by its user, its
    first user message and its first tool call, which every later step of the run carries again: on the run's first
    step that call is in the model's answer being checked. Tool call ids are unique, so two runs never share one."""
    first_user = ""
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") == "user":
            first_user = message_text(message).strip()
            if first_user:
                break
    if not first_user:
        return ""
    anchor = ""
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant" and message.get("tool_calls"):
            anchor = _call_anchor(message["tool_calls"][0])
        elif message.get("role") == "tool" and message.get("tool_call_id"):
            anchor = str(message["tool_call_id"])
        if anchor:
            break
    if not anchor:
        calls = list(response_calls or [])
        anchor = _call_anchor(calls[0]) if calls else ""
    if not anchor:
        return ""
    digest = hashlib.sha256("\n".join((user or "", first_user, anchor)).encode("utf-8", "replace")).hexdigest()[:24]
    return f"run-{digest}"


def with_key_identity(data: dict, key: Any) -> dict:
    """The request with its key's owner added, for routes that carry no LiteLLM metadata (pass-through)."""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    known = {"user_api_key_end_user_id": getattr(key, "end_user_id", None), "user_api_key_user_email": getattr(key, "user_email", None),
             "user_api_key_user_id": getattr(key, "user_id", None), "user_api_key_alias": getattr(key, "key_alias", None)}
    return {**data, "metadata": {**{k: v for k, v in known.items() if v}, **metadata}}


def block_message(stage: str, event_id: str) -> str:
    what = "request" if stage == "prompt" else "tool call"
    return f"Blocked by Radware Agentic AI Protection: this {what} was stopped. Event ID: {event_id or 'not returned'}"


# ---------------------------------------------------------------- WITHHOLD-1 (0.5.1): blocked content in the history
#
# Measured 2026-12-02 on a customer gateway with Credential & API Keys on Block and Report: an agent read a script that
# held a database password. The request that carried the file to the model was not checked (only a new user prompt was),
# and every later check sent the conversation, file included, as UserContext, so Radware blocked every later prompt and
# tool call of the session: a user wrote "hi" and was blocked, in 4 sessions. Each block was right about its request, since
# the client sends the whole history to the model again on every call, but stopping the request could never end: the
# client keeps the tool result in its history and the user cannot remove it.
#
# So each piece of a conversation (a tool result, the text of a message) is checked once, when it first reaches the
# gateway, and a piece Radware blocks is withheld: in that request and in every later one, the model gets a short notice
# in its place, and later checks carry the notice too. The model never receives the blocked content, the portal records
# the block where the content entered, and the session goes on.

WITHHELD_PREFIX = "[Radware Agentic AI Protection withheld this "


def withheld_notice(kind: str, event_id: str) -> str:
    what = "tool result" if kind == "tool" else "message"
    reference = f" (Event ID {event_id})" if event_id else ""
    return f"{WITHHELD_PREFIX}{what}: the security policy blocked its content{reference}. The content was not sent to the model.]"


def _set_text_parts(parts: list, notice: str) -> list:
    """Every text part of a content list becomes the notice; images and other parts stay, and so do the positions, which
    LiteLLM's own write-back of guardrail texts relies on. Returns (old, new) for each changed text."""
    changed = []
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"] != notice:
            changed.append((part["text"], notice))
            part["text"] = notice
    return changed


def _set_field(holder: dict, field: str, notice: str) -> list:
    value = holder.get(field)
    if isinstance(value, list):
        return _set_text_parts(value, notice)
    holder[field] = notice
    return [(value, notice)] if isinstance(value, str) and value != notice else []


class Piece:
    """One piece of a conversation as it sits in the raw request: a tool result, or the text of a user or assistant
    message. `put` writes a notice in its place in the request itself, in that request's API format."""

    __slots__ = ("kind", "name", "text", "put", "last", "withheld")

    def __init__(self, kind: str, name: str, text: str, put: Any, last: bool = False) -> None:
        self.kind, self.name, self.text, self.put, self.last, self.withheld = kind, name, text, put, last, False

    def line(self) -> str:
        """The layout conversation_text gives it, so a check carries what later checks would carry."""
        if self.kind == "tool":
            return f"tool {self.name or 'result'} returned: {normalize_tool_output(self.text)}"
        return f"{self.kind}: {self.text}"


def _message_pieces(messages: list) -> list:
    """Chat Completions and Anthropic Messages: tool messages, tool_result blocks and the text of user and assistant
    messages."""
    pieces: list = []
    names: dict = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        last = index == len(messages) - 1
        role = message.get("role")
        content = message.get("content")
        for call in message.get("tool_calls") or []:
            call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
            if call_id:
                names[str(call_id)] = tool_call_parts(call)[0]
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                    names[str(block["id"])] = str(block.get("name") or "")
        if role in ("tool", "function"):
            name = message.get("name") or names.get(str(message.get("tool_call_id")), "")
            pieces.append(Piece("tool", str(name or ""), message_text(message), lambda n, m=message: _set_field(m, "content", n), last))
            continue
        if role not in ("user", "assistant"):
            continue
        if isinstance(content, str):
            if content:
                pieces.append(Piece(role, "", content, lambda n, m=message: _set_field(m, "content", n), last))
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                pieces.append(Piece("tool", names.get(str(block.get("tool_use_id")), ""), _responses_text(block.get("content")),
                                    lambda n, b=block: _set_field(b, "content", n), last))
        text = message_text(message)
        if text:
            pieces.append(Piece(role, "", text, lambda n, c=content: _set_text_parts(c, n), last))
    return pieces


def _responses_pieces(items: Any) -> list:
    """Responses API input: function_call_output items and the text of user and assistant message items. A string
    input is the prompt itself."""
    pieces: list = []
    names: dict = {}
    if not isinstance(items, list):
        return pieces
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        last = index == len(items) - 1
        kind = item.get("type")
        if kind in ("function_call", "custom_tool_call"):
            names[str(item.get("call_id") or item.get("id"))] = str(item.get("name") or "")
            continue
        if kind in ("function_call_output", "custom_tool_call_output"):
            output = item.get("output")
            text = output if isinstance(output, str) else (_responses_text(output) or json.dumps(output, ensure_ascii=False))
            pieces.append(Piece("tool", names.get(str(item.get("call_id")), ""), text, lambda n, i=item: _set_field(i, "output", n), last))
            continue
        role = item.get("role")
        if role in ("user", "assistant"):
            text = _responses_text(item.get("content"))
            if text:
                pieces.append(Piece(role, "", text, lambda n, i=item: _set_field(i, "content", n), last))
    return pieces


def _google_pieces(contents: Any) -> list:
    """Google generateContent: functionResponse parts and the text parts of user and model turns."""
    pieces: list = []
    items = [contents] if isinstance(contents, dict) else contents if isinstance(contents, list) else []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("parts"), list):
            continue
        last = index == len(items) - 1
        role = "assistant" if item.get("role") == "model" else (item.get("role") or "user")
        for part in item["parts"]:
            result = (part.get("functionResponse") or part.get("function_response")) if isinstance(part, dict) else None
            if isinstance(result, dict):
                def put(notice: str, r: dict = result) -> list:
                    old = json.dumps(r.get("response"), ensure_ascii=False)
                    r["response"] = {"result": notice}
                    return [(old, notice)]
                pieces.append(Piece("tool", str(result.get("name") or ""), json.dumps(result.get("response"), ensure_ascii=False), put, last))
        text = "\n".join(p["text"] for p in item["parts"] if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"])
        if text and role in ("user", "assistant"):
            pieces.append(Piece(role, "", text, lambda n, ps=item["parts"]: _set_text_parts(ps, n), last))
    return pieces


def conversation_pieces(request_data: dict) -> list:
    """The pieces of a request's conversation, in whichever API shape it arrived (as request_messages reads it)."""
    if request_data.get("messages"):
        return _message_pieces(request_data["messages"])
    if request_data.get("input") is not None:
        return _responses_pieces(request_data["input"])
    if request_data.get("contents") is not None:
        return _google_pieces(request_data["contents"])
    return []


def history_pieces(request_data: dict) -> list:
    """The pieces of a request's conversation without the new prompt itself (the newest user message of a request that
    ends with one): the prompt stage checks that, and a prompt sent again is checked again, never withheld unseen.
    Measured 2026-12-02: without this, a blocked prompt the same user sent again was swapped for the notice before its
    check, and the user got an answer instead of the block."""
    pieces = [p for p in conversation_pieces(request_data) if p.text.strip()]
    if last_role(request_messages(request_data, {})) == "user":
        pieces = [p for p in pieces if not (p.kind == "user" and p.last)]
    return pieces


def pack_pieces(pieces: list, limit: int) -> list:
    """Pieces in batches of at most `limit` characters of context; a longer piece is a batch of its own."""
    batches: list = []
    current: list = []
    size = 0
    for piece in pieces:
        length = len(piece.line()) + 1
        if current and size + length > limit:
            batches.append(current)
            current, size = [], 0
        current.append(piece)
        size += length
    if current:
        batches.append(current)
    return batches


def history_check_prompt(batch: list) -> str:
    """The UserPrompt of a history check: what the portal shows as its User Prompt. Plain words, so it never fires a
    guardrail on its own; the content travels in UserContext, where the portal shows it as Tool Output."""
    names = sorted({p.name or "result" for p in batch if p.kind == "tool"})
    if names and all(p.kind == "tool" for p in batch):
        return ("Tool results returned to the agent: " + ", ".join(names))[:200]
    return "Conversation content returned to the agent"


RESPONSES_WEBSOCKET_PATHS = ("/v1/responses", "/responses")


def disable_responses_websocket() -> int:
    """Remove LiteLLM's Responses API WebSocket routes; returns how many were removed.

    Measured on LiteLLM 1.106.5 (2026-10-29): over the WebSocket mode a guardrail block before
    the model call does not stop the call, and no after-call hook runs, so tool calls are never
    checked. opencode's OpenAI provider uses that mode whenever the gateway offers it, and falls
    back to HTTP when it does not. Without the route every client uses HTTP, where both checks work.
    """
    from starlette.routing import WebSocketRoute
    import litellm.proxy.response_api_endpoints.endpoints as responses_endpoints

    return _remove_routes(lambda r: isinstance(r, WebSocketRoute) and getattr(r, "path", "") in RESPONSES_WEBSOCKET_PATHS, responses_endpoints.router)


def google_routes_run_hooks() -> bool:
    """Measured 2026-11-02: LiteLLM 1.79 to 1.83 serve the Google routes straight from the router, so no
    guardrail or callback ever sees those calls. 1.74, and 1.90 and later, go through the normal processing."""
    import litellm.proxy.google_endpoints.endpoints as google_endpoints
    return "base_process_llm_request" in inspect.getsource(google_endpoints.google_generate_content)


def close_google_routes() -> int:
    """Remove the Google routes where nothing can inspect them; returns how many were removed.
    A refused call is visible to its caller; a call that passes unchecked is not."""
    import litellm.proxy.google_endpoints.endpoints as google_endpoints

    return _remove_routes(lambda r: str(getattr(r, "path", "")).endswith((":generateContent", ":streamGenerateContent")), google_endpoints.router)


def _remove_routes(unwanted: Any, *routers: Any) -> int:
    from litellm.proxy.proxy_server import app

    removed = 0
    seen: set[int] = set()

    def prune(router: Any) -> None:
        # Newer FastAPI keeps included routers nested (_IncludedRouter) instead of copying their
        # routes, so walk every router reachable from the app.
        nonlocal removed
        if router is None or id(router) in seen:
            return
        seen.add(id(router))
        routes = getattr(router, "routes", None)
        if isinstance(routes, list):
            kept = [r for r in routes if not unwanted(r)]
            removed += len(routes) - len(kept)
            routes[:] = kept
            for route in kept:
                prune(getattr(route, "router", None))
                prune(getattr(route, "app", None))

    for router in routers:
        prune(router)
    prune(app.router)
    return removed


def build_http_client(proxy_url: str = "", ca_file: str = "") -> httpx.AsyncClient:
    """The client for Radware calls. HTTPS_PROXY, NO_PROXY and SSL_CERT_FILE still apply when set."""
    options: dict[str, Any] = {}
    if ca_file:
        context = ssl.create_default_context()  # added to the normal roots, so a path without TLS inspection keeps working
        context.load_verify_locations(cafile=ca_file)
        options["verify"] = context
    if proxy_url:
        try:
            return httpx.AsyncClient(proxy=proxy_url, **options)
        except TypeError:  # httpx older than 0.26
            return httpx.AsyncClient(proxies=proxy_url, **options)
    return httpx.AsyncClient(**options)


def _shared_verdict_dir() -> Optional[str]:
    """A private directory for verdict files, or None when the filesystem does not allow one."""
    path = os.path.join(tempfile.gettempdir(), f"radware-agentic-verdicts-{os.getuid()}")
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        return path if os.access(path, os.W_OK) else None
    except OSError:
        return None


class ContentVerdicts:
    """WITHHOLD-1: Radware's verdict on each piece of a conversation, by the sha256 of its scope and text (nothing else is
    kept). The scope is the session, else the user: each session's exposure reaches the portal once.

    A blocked piece is withheld from every later request that carries it, for `blocked_ttl`. An allowed piece is not checked
    again for `allowed_ttl`; the shorter time lets a policy change reach the history soon. A piece this process does not
    know (after a restart, on another worker or replica, or after the time) is checked again when a request carries it,
    which is always safe."""

    def __init__(self, allowed_ttl: float = 3600, blocked_ttl: float = 24 * 3600, max_entries: int = 50000) -> None:
        self.allowed_ttl, self.blocked_ttl, self.max_entries = allowed_ttl, blocked_ttl, max_entries
        self.items: OrderedDict[str, tuple[float, bool, str]] = OrderedDict()
        self.inflight: dict[tuple[int, str], asyncio.Future] = {}

    @staticmethod
    def key(scope: str, text: str) -> str:
        return hashlib.sha256((scope + "\x00" + text).encode("utf-8", "replace")).hexdigest()

    def get(self, scope: str, text: str) -> Optional[tuple[bool, str]]:
        key = self.key(scope, text)
        item = self.items.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self.items.pop(key, None)
            return None
        return item[1], item[2]

    def put(self, scope: str, text: str, blocked: bool, event_id: str = "") -> None:
        key = self.key(scope, text)
        current = self.items.get(key)
        if current and current[1] and not blocked and current[0] > time.monotonic():
            return  # an allow never replaces a block that is still in force (a vouch from a check that carried the notice)
        self.items[key] = (time.monotonic() + (self.blocked_ttl if blocked else self.allowed_ttl), blocked, event_id)
        self.items.move_to_end(key)
        while len(self.items) > self.max_entries:
            self.items.popitem(last=False)


class PromptVerdicts:
    """Remembers prompt-stage verdicts per (session, prompt) and shares in-flight checks.

    Why: Radware evaluates an identical UserPrompt only once per ConversationID. A repeat,
    whether concurrent or later, returns IsBlocked false with no Event ID (measured
    2026-10-28 and 2026-11-01; whitespace does not change it, different text is evaluated).
    opencode sends every prompt twice (title request plus main request), and a user can resend
    a blocked prompt. Without this, one copy reaches the model.

    Verdicts are shared between the worker processes of one container through small files that
    hold only hashes and the verdict. That covers one container for an hour; the repeat rule is wider
    (measured 2026-11-05: still "allowed" after 3 minutes, for another UserIdentifier, with a UserContext,
    and with another agent's key). So by default each prompt check also gets a ConversationID of its own
    (prompt_conversation_scope: call), and a prompt that comes again after a restart, an upgrade, on
    another replica or after the hour is evaluated again. "session" keeps prompt checks in the caller's
    session, protected by this cache only.
    """

    def __init__(self, ttl_seconds: float = 3600, max_entries: int = 10000, shared_dir: Optional[str] = None,
                 lock_timeout: float = 45.0) -> None:
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self.items: OrderedDict[str, tuple[float, bool, str]] = OrderedDict()
        self.inflight: dict[str, asyncio.Future] = {}
        self.failed: OrderedDict[str, float] = OrderedDict()
        self.shared_dir = shared_dir
        self.lock_timeout = lock_timeout
        self._writes = 0

    @staticmethod
    def key(session: str, prompt: str) -> str:
        # "2": verdicts of 0.5.0 and before were judged with history that may now be withheld (WITHHOLD-1); a prompt
        # blocked only by its history must not stay blocked from those files after an upgrade.
        return "2\x00" + session + "\x00" + hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Optional[tuple[bool, str]]:
        item = self.items.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self.items.pop(key, None)
            return None
        return item[1], item[2]

    def put(self, key: str, blocked: bool, event_id: str) -> None:
        self.items[key] = (time.monotonic() + self.ttl, blocked, event_id)
        self.items.move_to_end(key)
        while len(self.items) > self.max_entries:
            self.items.popitem(last=False)

    def replace(self, key: str, blocked: bool, event_id: str) -> None:
        """The final verdict of a prompt whose first verdict came from history that was then withheld (WITHHOLD-1)."""
        self.put(key, blocked, event_id)
        if self.shared_dir:
            try:
                self._write_shared(self._paths(key)[0], (blocked, event_id))
            except OSError:
                pass

    def note_failure(self, key: str) -> None:
        """A check that failed may still have been evaluated, and Radware would then allow this prompt when it
        comes again in that conversation (measured 2026-11-03: 4 of 4 after a lost answer). So the next check of
        this prompt gets a conversation of its own."""
        self.failed[key] = time.monotonic() + self.ttl
        self.failed.move_to_end(key)
        while len(self.failed) > self.max_entries:
            self.failed.popitem(last=False)
        if self.shared_dir:
            try:
                with open(self._paths(key)[0] + ".failed", "w", encoding="utf-8"):
                    pass
            except OSError:
                pass

    def failed_before(self, key: str) -> bool:
        if self.failed.get(key, 0) > time.monotonic():
            return True
        if not self.shared_dir:
            return False
        try:
            return time.time() - os.stat(self._paths(key)[0] + ".failed").st_mtime < self.ttl
        except OSError:
            return False

    async def resolve(self, key: str, check) -> tuple[tuple[bool, str], str]:
        """(verdict, source) where source is "cache", "shared" or "radware". Errors are not cached."""
        cached = self.get(key)
        if cached is not None:
            return cached, "cache"
        pending = self.inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending), "shared"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.inflight[key] = future
        try:
            verdict, source = await self._resolve_across_workers(key, check)
        except BaseException as error:
            future.set_exception(error)
            future.exception()  # mark retrieved when nobody else is waiting
            raise
        finally:
            self.inflight.pop(key, None)
        self.put(key, *verdict)
        future.set_result(verdict)
        return verdict, source

    def _paths(self, key: str) -> tuple[str, str]:
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]
        return os.path.join(self.shared_dir or "", name + ".verdict"), os.path.join(self.shared_dir or "", name + ".lock")

    def _read_shared(self, path: str) -> Optional[tuple[bool, str]]:
        try:
            with open(path, encoding="utf-8") as handle:
                item = json.load(handle)
            return (bool(item["blocked"]), str(item["eventId"])) if item["exp"] > time.time() else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _write_shared(self, path: str, verdict: tuple[bool, str]) -> None:
        temporary = f"{path}.{os.getpid()}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"exp": time.time() + self.ttl, "blocked": verdict[0], "eventId": verdict[1]}, handle)
        os.replace(temporary, path)
        self._writes += 1
        if self._writes % 200 == 0:
            self._sweep()

    def _sweep(self) -> None:
        cutoff = time.time() - self.ttl - 60
        for entry in os.scandir(self.shared_dir or "."):
            try:
                if entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
            except OSError:
                pass

    async def _resolve_across_workers(self, key: str, check) -> tuple[tuple[bool, str], str]:
        """One Radware call per (session, prompt) across this container's worker processes.
        Any file problem falls back to calling Radware directly, which is always safe."""
        if not self.shared_dir:
            return await check(), "radware"
        verdict_path, lock_path = self._paths(key)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            found = self._read_shared(verdict_path)
            if found is not None:
                return found, "shared"
            try:
                os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                try:
                    if time.time() - os.stat(lock_path).st_mtime > self.lock_timeout:
                        os.unlink(lock_path)  # left behind by a crashed worker
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    return await check(), "radware"
                await asyncio.sleep(0.05)
                continue
            except OSError:
                return await check(), "radware"
            try:
                verdict = await check()
                try:
                    self._write_shared(verdict_path, verdict)
                except OSError:
                    pass
                return verdict, "radware"
            finally:
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass


def _value(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _google_calls(response: Any) -> list:
    calls: list = []
    for candidate in _value(response, "candidates") or []:
        for part in _value(_value(candidate, "content"), "parts") or []:
            call = _value(part, "functionCall") or _value(part, "function_call")
            if call is not None:
                calls.append({"name": _value(call, "name"), "arguments": _value(call, "args") or {}})
    return calls


def tool_calls_in_response(response: Any) -> list:
    """Tool calls in a finished response: Chat Completions, Responses API, Anthropic Messages or Google."""
    calls: list = []
    for choice in _value(response, "choices") or []:
        calls.extend(_value(_value(choice, "message"), "tool_calls") or [])
    for item in _value(response, "output") or []:
        if _value(item, "type") == "function_call":
            calls.append({"name": _value(item, "name"), "arguments": _value(item, "arguments")})
    content = _value(response, "content")
    for block in content if isinstance(content, list) else []:
        if _value(block, "type") == "tool_use":
            calls.append({"name": _value(block, "name"), "arguments": _value(block, "input") or {}})
    return calls + _google_calls(response)


def _sse_events(raw: str) -> list:
    """The JSON events of a raw stream: server-sent frames, or the JSON array Google sends without ?alt=sse."""
    stripped = raw.strip()
    if stripped.startswith("["):
        try:
            events = json.loads(stripped)
            return events if isinstance(events, list) else []
        except ValueError:
            pass
    events = []
    for line in raw.splitlines():
        text = line[5:].strip() if line.startswith("data:") else ""
        if text.startswith("{"):
            try:
                events.append(json.loads(text))
            except ValueError:
                continue
    return events


def tool_calls_in_stream(chunks: list) -> list:
    """Tool calls assembled from a held stream. The Chat Completions and Responses routes yield objects;
    the Anthropic and Google routes can yield raw frames, split anywhere, so those are joined first."""
    raw = "".join(c.decode("utf-8", "replace") if isinstance(c, (bytes, bytearray)) else c for c in chunks if isinstance(c, (bytes, bytearray, str)))
    events = [c for c in chunks if not isinstance(c, (bytes, bytearray, str))] + _sse_events(raw)
    assembled: dict = {}
    calls: list = []
    for chunk in events:
        for choice in _value(chunk, "choices") or []:
            for delta in _value(_value(choice, "delta"), "tool_calls") or []:
                index = _value(delta, "index") or 0
                entry = assembled.setdefault(index, {"name": "", "arguments": ""})
                function = _value(delta, "function")
                entry["name"] = _value(function, "name") or entry["name"]
                entry["arguments"] += _value(function, "arguments") or ""
        kind = _value(chunk, "type")
        if kind == "response.output_item.done" and _value(_value(chunk, "item"), "type") == "function_call":
            item = _value(chunk, "item")
            calls.append({"name": _value(item, "name"), "arguments": _value(item, "arguments")})
        # Anthropic: the block opens with the tool's name, the arguments follow as JSON fragments.
        if kind == "content_block_start" and _value(_value(chunk, "content_block"), "type") == "tool_use":
            block = _value(chunk, "content_block")
            assembled.setdefault(f"a{_value(chunk, 'index') or 0}", {"name": _value(block, "name") or "", "arguments": ""})
        if kind == "content_block_delta" and _value(_value(chunk, "delta"), "type") == "input_json_delta":
            entry = assembled.setdefault(f"a{_value(chunk, 'index') or 0}", {"name": "", "arguments": ""})
            entry["arguments"] += _value(_value(chunk, "delta"), "partial_json") or ""
        calls.extend(_google_calls(chunk))
    return calls + list(assembled.values())


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def blocked_stream(chunks: list, message: str) -> Optional[list]:
    """A held stream replaced by a normal answer that carries the notice, in the stream's own format.
    Raising here instead reaches the client as a 500 without the notice, which clients retry."""
    if not chunks:
        return None
    first = chunks[0]
    if isinstance(first, (bytes, bytearray, str)):  # Anthropic Messages, raw frames
        frames = _anthropic_notice_frames(message)
        return [frame if isinstance(first, str) else frame.encode() for frame in frames]
    for chunk in chunks:  # Chat Completions: LiteLLM's own chunk object keeps each version's format
        for choice in _value(chunk, "choices") or []:
            delta = _value(choice, "delta")
            _set(delta, "role", "assistant")
            _set(delta, "content", message)
            _set(delta, "tool_calls", None)
            _set(choice, "finish_reason", "stop")
            _set(chunk, "choices", [choice])
            return [chunk]
    for chunk in chunks:  # Responses API events
        created = _value(chunk, "response")
        if _value(chunk, "type") == "response.created" and created is not None:
            return _responses_notice_events(_value(created, "id"), _value(created, "model"), _value(created, "created_at"), message)
    return None


def _anthropic_notice_frames(message: str) -> list:
    def frame(kind: str, **data: Any) -> str:
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"
    return [
        frame("message_start", message={"id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "content": [], "model": "",
                                        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}),
        frame("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        frame("content_block_delta", index=0, delta={"type": "text_delta", "text": message}),
        frame("content_block_stop", index=0),
        frame("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage={"output_tokens": 0}),
        frame("message_stop"),
    ]


class _NoticeEvent(dict):
    """A Responses API event in a replaced stream. Measured: on 1.79 to 1.98 the stream writes a chunk with str(),
    so a plain dict goes out as Python's repr(), and on 1.83 a later layer calls chunk.get(), so text fails."""

    __getattr__ = dict.get

    def __str__(self) -> str:
        return json.dumps(self)


def _responses_notice_events(response_id: Any, model: Any, created_at: Any, message: str) -> list:
    item_id = f"msg_{uuid.uuid4().hex}"
    part = {"type": "output_text", "text": message, "annotations": []}
    item = {"type": "message", "id": item_id, "status": "completed", "role": "assistant", "content": [part]}
    base = {"id": response_id, "object": "response", "model": model, "created_at": created_at}
    where = {"item_id": item_id, "output_index": 0, "content_index": 0}
    return [_NoticeEvent(event) for event in (
        {"type": "response.created", "response": {**base, "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
        {"type": "response.content_part.added", **where, "part": {**part, "text": ""}},
        {"type": "response.output_text.delta", **where, "delta": message},
        {"type": "response.output_text.done", **where, "text": message},
        {"type": "response.content_part.done", **where, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {**base, "status": "completed", "output": [item]}},
    )]


def _unified_interface_available() -> bool:
    """apply_guardrail changed over LiteLLM's history. It is only usable here once it takes `inputs`
    and those inputs carry the model's tool calls (measured: 1.79 no, 1.80 no tool calls, 1.83 yes).
    Anything older runs on the classic hooks, which every version has."""
    method = getattr(CustomGuardrail, "apply_guardrail", None)
    if not method or "inputs" not in inspect.signature(method).parameters:
        return False
    try:
        from litellm.types.utils import GenericGuardrailAPIInputs
    except ImportError:
        return False
    return "tool_calls" in getattr(GenericGuardrailAPIInputs, "__annotations__", {})


def _litellm_version() -> tuple:
    try:
        from importlib import metadata
        return tuple(int(part) for part in metadata.version("litellm").split(".")[:3])
    except Exception:
        return ()


UNIFIED_INTERFACE = _unified_interface_available()
# Calls that carry no conversation for the guardrails: high-volume, and nothing answers them. Everything
# else is read, or reported as unknown.
NOT_A_CONVERSATION = frozenset({"embedding", "embeddings", "aembedding", "moderation", "amoderation", "rerank", "arerank"})
NOT_A_CONVERSATION_PATHS = ("/embeddings", "/moderations", "/rerank")
# What LiteLLM's unified interface renders properly when a request is blocked.
UNIFIED_CALL_TYPES = frozenset({"completion", "acompletion", "text_completion", "atext_completion", "responses", "aresponses", "anthropic_messages"})
# LiteLLM's own fields in the request data: left out when a request of an unknown shape is reported.
INTERNAL_REQUEST_KEYS = frozenset({"metadata", "litellm_metadata", "proxy_server_request", "litellm_call_id", "litellm_logging_obj",
                                   "secret_fields", "user_api_key", "guardrail_to_apply"})


def _unified_call_types_here() -> frozenset:
    """The calls apply_guardrail really runs on in this version: it needs a translation for the route."""
    try:
        from litellm.llms import load_guardrail_translation_mappings
        return UNIFIED_CALL_TYPES & {getattr(c, "value", str(c)) for c in load_guardrail_translation_mappings()}
    except Exception:
        return UNIFIED_CALL_TYPES

# Measured: on 1.83 and 1.90 a passthrough block on a streamed request reaches the client as a bare
# 500 (AttributeError in LiteLLM after the block); 1.98 and later are fine.
_version = _litellm_version()
STREAMED_PASSTHROUGH_WORKS = not _version or _version >= (1, 98, 0)
# Measured with the OpenAI client: below 1.106 a Responses reply has no output item type, so the client reads an empty answer.
RESPONSES_PASSTHROUGH_WORKS = not _version or _version >= (1, 106, 0)
# Measured with a tool call blocked in a stream: on 1.83 and 1.90 the frames reach the client anyway, on 1.98
# it is a 500, on 1.106 a held stream with the notice. Below that the module holds the stream itself.
UNIFIED_HOLDS_STREAMS = bool(_version) and _version >= (1, 106, 0)


# ---------------------------------------------------------------- the guardrail


class RadwareAgenticGuardrail(CustomGuardrail):
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_key_file: Optional[str] = None,
        api_base: Optional[str] = None,
        api_base_fallback: Optional[str] = None,
        api_base_file: Optional[str] = None,
        fail_mode: Optional[str] = None,
        on_block: Optional[str] = None,
        radware_timeout: Optional[float] = None,
        user_fields: Optional[list] = None,
        user_fallback: Optional[str] = None,
        session_headers: Optional[list] = None,
        send_context: Optional[bool] = None,
        context_chars: Optional[int] = None,
        diagnostics_file: Optional[str] = None,
        diagnostics_payload: Optional[bool] = None,
        allow_responses_websocket: Optional[bool] = None,
        allow_uninspected_routes: Optional[bool] = None,
        proxy_url: Optional[str] = None,
        ca_file: Optional[str] = None,
        max_retries: Optional[int] = None,
        prompt_conversation_scope: Optional[str] = None,
        stats_minutes: Optional[float] = None,
        group_runs: Optional[bool] = None,
        **kwargs: Any,
    ) -> None:
        settings = load_settings()

        def pick(value: Any, name: str, env: str = "", default: Any = None) -> Any:
            # A parameter in config.yaml, then the settings file, then the environment, then the default.
            if value not in (None, ""):
                return resolve_setting(value)
            if settings.get(name) not in (None, ""):
                return settings[name]
            if env and os.environ.get(env):
                return os.environ[env]
            return default

        def truthy(value: Any) -> bool:
            return str(value).lower() in ("1", "true", "yes", "on")

        self.radware_api_key = pick(api_key, "api_key", "RADWARE_API_KEY", "")
        self.radware_api_key_file = pick(api_key_file, "api_key_file", "RADWARE_API_KEY_FILE", "")
        self.radware_url = resolve_url(pick(api_base, "api_base", "RADWARE_ENDPOINT", DEFAULT_API_BASE))
        # HOST-MOVE-1: the deployment that still holds an account Radware has not moved yet (measured
        # 2026-11-10: a new key of a customer account got 200 on the old deployment and 401 "radware key
        # not found" on the default one). Asked only when the main deployment answers 401.
        fallback = pick(api_base_fallback, "api_base_fallback", "RADWARE_ENDPOINT_FALLBACK", "")
        self._fallback_setting = resolve_url(fallback) if fallback else ""
        self.fallback_url = self._fallback_setting if self._fallback_setting != self.radware_url else ""
        self._primary_refused_until = 0.0
        self._on_fallback = False
        # ENDPOINT-1: the operator picks the deployment with `set-key.sh --endpoint`, which writes one line to
        # this file. It is read again whenever it changes, so a switch, or a switch back, needs no restart. Measured
        # 2026-11-12: while Radware moved a customer account, the new deployment held stale settings and answered in
        # 20-32 s, while the old one answered in 1-5 s; that choice stays in the operator's hands.
        self._configured_url = self.radware_url
        self.endpoint_file = pick(api_base_file, "api_base_file", "RADWARE_ENDPOINT_FILE", "")
        self._endpoint_seen: Any = None
        self._endpoint_warned = ""
        self._refresh_endpoint(announce=False)
        self.fail_open = str(pick(fail_mode, "fail_mode", "RADWARE_FAIL_MODE", "close")).lower() == "open"
        self.block_as_error = str(pick(on_block, "on_block", "RADWARE_ON_BLOCK", "message")).lower() == "error"
        self.radware_timeout = float(pick(radware_timeout, "radware_timeout", "RADWARE_TIMEOUT", 20.0))
        self.user_fields = list(pick(user_fields, "user_fields", "", None) or DEFAULT_USER_FIELDS)
        self.user_fallback = pick(user_fallback, "user_fallback", "", "litellm-gateway")
        self.session_headers = list(pick(session_headers, "session_headers", "", None) or DEFAULT_SESSION_HEADERS)
        self.send_context = truthy(pick(send_context, "send_context", "", True))
        self.context_chars = int(pick(context_chars, "context_chars", "", 30000))
        self.diagnostics_file = pick(diagnostics_file, "diagnostics_file", "RADWARE_DIAGNOSTICS_FILE", "")
        # Full Radware request (key removed) in diagnostics: prompts and tool data, so off by default.
        self.diagnostics_payload = truthy(pick(diagnostics_payload, "diagnostics_payload", "", False))
        # Used only for calls to Radware, so a corporate proxy or CA never touches the model traffic.
        self.proxy_url = pick(proxy_url, "proxy_url", "RADWARE_PROXY_URL", "")
        self.ca_file = pick(ca_file, "ca_file", "RADWARE_CA_FILE", "")
        self.max_retries = max(0, int(pick(max_retries, "max_retries", "", 2)))
        self.call_scoped_prompts = str(pick(prompt_conversation_scope, "prompt_conversation_scope", "", "call")).lower() != "session"
        # RUN-1: the steps of an agent run that sends no session share one Radware conversation (run_session).
        self.group_runs = truthy(pick(group_runs, "group_runs", "", True))
        # STATS-1: a summary line per stage in the gateway's log every this many minutes (0 = off).
        self.stats = CheckStats(float(pick(stats_minutes, "stats_minutes", "RADWARE_STATS_MINUTES", 10)))
        allow_responses_websocket = pick(allow_responses_websocket, "allow_responses_websocket", "", False)
        self._clients: dict[int, httpx.AsyncClient] = {}
        self.prompt_verdicts = PromptVerdicts(shared_dir=_shared_verdict_dir(), lock_timeout=self.radware_timeout * 2 + 5)
        # WITHHOLD-1: verdicts on pieces of conversations, and at most this many history checks at once per process.
        self.content_verdicts = ContentVerdicts()
        self._history_slots: dict[int, asyncio.Semaphore] = {}
        try:
            super().__init__(**kwargs)
        except TypeError:  # older LiteLLM rejects parameters it does not know
            super().__init__(guardrail_name=kwargs.get("guardrail_name"), event_hook=kwargs.get("event_hook"),
                             default_on=kwargs.get("default_on", False))
        self.other_routes = False
        if UNIFIED_INTERFACE:
            try:
                self.other_routes = _register_other_routes(self)
            except Exception as error:  # the installer's proof fails on a route that passes unchecked
                verbose_proxy_logger.warning("Radware guardrail: could not cover the other routes: %s", error)
        websocket_routes: Any = "left in place"
        if not truthy(allow_responses_websocket):
            try:
                websocket_routes = disable_responses_websocket()
                verbose_proxy_logger.info("Radware guardrail: Responses WebSocket mode disabled (%s routes)", websocket_routes)
            except Exception as error:  # never stop the gateway from starting over this
                websocket_routes = f"error: {redact(str(error))[:200]}"
                verbose_proxy_logger.warning("Radware guardrail: could not disable Responses WebSocket mode: %s", error)
        closed_routes: Any = 0
        try:
            if not truthy(pick(allow_uninspected_routes, "allow_uninspected_routes", "", False)) and not google_routes_run_hooks():
                closed_routes = close_google_routes()
                verbose_proxy_logger.warning("Radware guardrail: this LiteLLM version runs no hooks on the Google routes, so they were closed (%s)", closed_routes)
        except Exception as error:  # a version without those routes, or with another layout
            closed_routes = f"not checked: {type(error).__name__}"
        self._log({"stage": "setup", "version": __version__, "pid": os.getpid(), "endpoint": self.radware_url,
                   "fallbackEndpoint": self.fallback_url, "endpointFile": self.endpoint_file,
                   "keySource": "file" if self.radware_api_key_file else ("value" if self.radware_api_key else "none"),
                   "keyPresent": bool(self._api_key()), "failMode": "open" if self.fail_open else "close",
                   "proxy": bool(self.proxy_url), "caFile": bool(self.ca_file), "websocketRoutesRemoved": websocket_routes, "closedGoogleRoutes": closed_routes,
                   "sharedVerdicts": bool(self.prompt_verdicts.shared_dir), "callScopedPrompts": self.call_scoped_prompts,
                   "interface": "unified" if UNIFIED_INTERFACE else "classic", "otherRoutes": self.other_routes})
        if not self._api_key():
            verbose_proxy_logger.warning("Radware guardrail: no API key found; every request will follow the fail mode")
        # Hold streamed responses until the post-call check passes, so a malicious tool call in
        # a stream is stopped before the client sees it.
        self.streaming_buffer_until_moderated = True

    def should_run_guardrail(self, data: Any, event_type: Any) -> bool:
        # Measured: on LiteLLM 1.83 a request carrying disable_global_guardrails switches a default_on
        # guardrail off, whoever sends it. A caller must not be able to turn the protection off.
        return str(getattr(event_type, "value", event_type)) in ("pre_call", "post_call")

    # -- plumbing

    def _api_key(self) -> str:
        # The key file is read on every call: replacing it rotates the key with no restart.
        if self.radware_api_key_file:
            try:
                with open(self.radware_api_key_file, encoding="utf-8") as handle:
                    key = handle.read().strip()
                if key:
                    return key
            except OSError:
                pass
        return self.radware_api_key

    def _log(self, record: dict) -> None:
        if not self.diagnostics_file:
            return
        try:
            try:
                if os.path.getsize(self.diagnostics_file) > DIAGNOSTICS_MAX_BYTES:
                    os.replace(self.diagnostics_file, self.diagnostics_file + ".1")
            except OSError:
                pass
            with open(self.diagnostics_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}) + "\n")
        except OSError:
            pass

    def _client(self) -> httpx.AsyncClient:
        # One client per event loop: an httpx client cannot be shared across loops.
        loop_id = id(asyncio.get_running_loop())
        client = self._clients.get(loop_id)
        if client is None:
            client = build_http_client(self.proxy_url, self.ca_file)
            self._clients[loop_id] = client
        return client

    def _refresh_endpoint(self, announce: bool = True) -> None:
        """ENDPOINT-1: follow the endpoint file. A missing file means the configured endpoint; a file without an
        https:// address keeps the endpoint in use and is reported once."""
        if not self.endpoint_file:
            return
        try:
            info = os.stat(self.endpoint_file)
            seen: Any = (info.st_mtime_ns, info.st_size, info.st_ino)
        except OSError:
            seen = None
        if seen == self._endpoint_seen:
            return
        self._endpoint_seen = seen
        url = self._configured_url
        if seen is not None:
            try:
                with open(self.endpoint_file, encoding="utf-8") as handle:
                    value = handle.read().strip()
            except OSError:
                value = ""
            if not value:
                pass  # an empty file sets nothing: the configured endpoint
            elif value.startswith("https://") and not any(ch.isspace() for ch in value):
                url = resolve_url(value)
                self._endpoint_warned = ""
            else:
                if self._endpoint_warned != value:
                    self._endpoint_warned = value
                    verbose_proxy_logger.warning("Radware guardrail: %s does not hold an https:// address; checks still go to %s",
                                                 self.endpoint_file, self.radware_url.split(DIGESTER_PATH)[0])
                return
        if url == self.radware_url:
            return
        self.radware_url = url
        self.fallback_url = self._fallback_setting if self._fallback_setting != url else ""
        self._primary_refused_until = 0.0
        self._on_fallback = False
        if announce:
            verbose_proxy_logger.warning("Radware guardrail: checks now go to %s (%s)", url.split(DIGESTER_PATH)[0],
                                         self.endpoint_file if seen is not None else "endpoint file removed")
            self._log({"stage": "endpoint", "using": url, "reason": "endpoint file" if seen is not None else "endpoint file removed"})

    async def _post(self, body: dict, key: str) -> Any:
        """HOST-MOVE-1: the main deployment first; the fallback only for a key the main one refuses (401).
        Any other answer of the main deployment is final, so a moved account never reaches the fallback,
        which answers a moved account's checks with "not blocked" without evaluating them (measured 2026-10-28).
        KEY-HEADER-1 (0.5.2): the key goes only in the Authorization header, never in the body. Radware counts a
        body ApiKey as its old API and asks every integration to move off it (2026-12)."""
        self._refresh_endpoint()
        client = self._client()
        headers = {"Authorization": f"Bearer {key}"}
        if self.fallback_url and time.monotonic() < self._primary_refused_until:
            # Within the window the fallback is asked first. It never extends the window, so the main
            # deployment is asked again at least every PRIMARY_RECHECK_SECONDS under any traffic.
            response = await client.post(self.fallback_url, json=body, headers=headers, timeout=self.radware_timeout)
            if response.status_code != 401:
                return response
            self._primary_refused_until = 0.0  # the fallback refuses it too now: ask the main deployment
        response = await client.post(self.radware_url, json=body, headers=headers, timeout=self.radware_timeout)
        if response.status_code != 401 or not self.fallback_url:
            if self._on_fallback:
                self._on_fallback = False
                self._log({"stage": "endpoint", "using": self.radware_url, "status": response.status_code})
            return response
        response = await client.post(self.fallback_url, json=body, headers=headers, timeout=self.radware_timeout)
        if 200 <= response.status_code < 300:
            self._primary_refused_until = time.monotonic() + PRIMARY_RECHECK_SECONDS
            if not self._on_fallback:
                self._on_fallback = True
                self._log({"stage": "endpoint", "using": self.fallback_url, "reason": "the main deployment refused the key (401)"})
        return response

    async def _inspect(self, body: dict, key: str = "") -> tuple[bool, str, str]:
        """One verdict, retrying what can recover: connection errors, 429 and 5xx (the service
        answers a passing 500 now and then). 401 and other client errors are final. A retried prompt gets its own
        conversation: the failed attempt may have been evaluated, see PromptVerdicts.note_failure.
        A timeout is final too (0.5.0): a retry after it would make the user wait radware_timeout again for
        every attempt (measured 2026-11-12 with a Radware that never answers: 20 s per attempt, one check after
        another), while the fail mode decides the request either way."""
        last = "no attempt was made"
        key = key or self._api_key()
        conversation = body.get("ConversationID")
        for attempt in range(self.max_retries + 1):
            if attempt:
                await asyncio.sleep(0.4 * (2 ** (attempt - 1)))
                if not body.get("ToolName"):
                    body = {**body, "ConversationID": f"{conversation}~retry{attempt}"}
            try:
                response = await self._post(body, key)
            except httpx.TimeoutException:
                last = f"no answer within {self.radware_timeout:g} seconds"
                break
            except httpx.HTTPError as error:
                last = f"could not reach Radware ({type(error).__name__}: {redact(str(error))[:160]})"
                continue
            # The body is not read on errors: it can echo the request, which holds the key.
            if response.status_code in RETRY_STATUSES:
                last = f"Radware returned HTTP {response.status_code}"
                continue
            if response.status_code < 200 or response.status_code >= 300:
                raise InspectionError(f"Radware returned HTTP {response.status_code}")
            try:
                return parse_verdict(response.json())
            except ValueError:
                raise InspectionError("Radware returned a non-JSON body") from None
        raise InspectionError(last)

    def _stop(self, stage: str, message: str, request_data: dict, event_id: str, plain_error: bool = False) -> None:
        # A plain HTTP 400 where LiteLLM cannot render a reply a client can read. Measured 2026-11-02 with the
        # real client libraries: a 500 on the Google routes, which clients retry; an empty answer on the Responses
        # API below 1.106; on a streamed /v1/messages prompt one frame the Anthropic client cannot assemble.
        passthrough = getattr(self, "raise_passthrough_exception", None)
        if (self.block_as_error or plain_error or passthrough is None or _api_shape(request_data) == "google"
                or (request_data.get("stream") and not STREAMED_PASSTHROUGH_WORKS)
                or (_api_shape(request_data) == "responses" and not RESPONSES_PASSTHROUGH_WORKS)
                or (stage in ("prompt", "history") and request_data.get("stream") and _request_path(request_data).endswith("/messages"))):
            raise HTTPException(status_code=400, detail={"error": message, "radware_event_id": event_id, "stage": stage})
        # A normal 200 response that carries the message: no model call for a blocked prompt,
        # and the model's response (with its tool calls) replaced for a blocked tool call.
        passthrough(violation_message=message, request_data=request_data,
                    detection_info={"radware_event_id": event_id, "stage": stage})

    def _note_stats(self, stage: str, sizes: Optional[dict], ms: int, failed: bool) -> None:
        try:
            for line in self.stats.note(stage, sizes or {}, ms, failed, self.context_chars):
                verbose_proxy_logger.warning("%s", line)
                self._log({"stage": "stats", "line": line})
        except Exception:  # never let a log line change a verdict
            pass

    async def _verdict(self, stage: str, fields: dict, request_data: dict, plain_error: bool = False,
                       sizes: Optional[dict] = None, run: str = "", conversation: str = "",
                       use_cache: bool = True) -> Optional[tuple[bool, str]]:
        """One check: (blocked, event_id), or None when Radware gave no verdict and the fail mode is open. With the fail
        mode close a failure stops the request here. `conversation` gives the check a ConversationID of its own."""
        user, user_source = resolve_identity(request_data, self.user_fields, self.user_fallback)
        session = resolve_session(request_data, self.session_headers, run)
        meta = {"stage": stage, "user": user, "userSource": user_source, "session": session,
                "model": request_data.get("model"), "tool": fields.get("ToolName"), **(sizes or {})}
        started = time.monotonic()
        cache_key = PromptVerdicts.key(session, str(fields.get("UserPrompt", "")))
        cached = stage == "prompt" and use_cache and not conversation

        async def check() -> tuple[bool, str]:
            key = self._api_key()
            if not key:
                raise InspectionError("no Radware API key configured")
            target = conversation or session
            if cached and (self.call_scoped_prompts or self.prompt_verdicts.failed_before(cache_key)):
                target = f"{session}~{uuid.uuid4().hex[:8]}"
            body = {**fields, "UserIdentifier": user, "ConversationID": target,
                    "ModelToUse": request_data.get("model") or ""}  # the key travels in the header (KEY-HEADER-1)
            try:
                blocked, event_id, _ = await self._inspect(body)
            except BaseException as error:  # a caller's disconnect too: the request may have gone out
                if cached:
                    self.prompt_verdicts.note_failure(cache_key)
                if isinstance(error, Exception) and not isinstance(error, InspectionError):  # a bug here must follow the fail mode, not surface as a 500
                    raise InspectionError(f"unexpected {type(error).__name__}: {redact(str(error))[:200]}") from None
                raise
            return blocked, event_id

        try:
            if cached:
                (blocked, event_id), meta["verdictSource"] = await self.prompt_verdicts.resolve(cache_key, check)
            else:
                blocked, event_id = await check()
        except InspectionError as error:
            reason = redact(str(error))
            ms = int((time.monotonic() - started) * 1000)
            self._log({**meta, "error": reason, "failMode": "open" if self.fail_open else "close", "ms": ms})
            self._note_stats(stage, sizes, ms, True)
            if self.fail_open:
                verbose_proxy_logger.warning("Radware %s inspection failed (%s); fail mode open, allowed", stage, reason)
                return None
            what = "conversation content" if stage == "history" else stage
            self._stop(stage, f"Radware Agentic AI Protection could not inspect this {what} ({reason}); "
                              "fail mode is close, so it was stopped.", request_data, "", plain_error)
            return None
        record = {**meta, "blocked": blocked, "eventId": event_id, "ms": int((time.monotonic() - started) * 1000)}
        if meta.get("verdictSource", "radware") == "radware":  # a prompt verdict reused from another call waited for nothing
            self._note_stats(stage, sizes, record["ms"], False)
        if self.diagnostics_payload:
            record["request"] = {k: (redact(v) if isinstance(v, str) else v) for k, v in fields.items()}
            record["lastMessages"] = [
                {"role": m.get("role"), "text": redact(message_text(m))[:300]}
                for m in (request_data.get("messages") or [])[-3:] if isinstance(m, dict)
            ]
        self._log(record)
        if blocked:
            verbose_proxy_logger.info("Radware guardrail: blocked %s for %s, Event ID %s", stage, user, event_id)
        return blocked, event_id

    async def _enforce(self, stage: str, fields: dict, request_data: dict, plain_error: bool = False,
                       sizes: Optional[dict] = None, run: str = "") -> None:
        verdict = await self._verdict(stage, fields, request_data, plain_error, sizes, run)
        if verdict and verdict[0]:
            self._stop(stage, block_message(stage, verdict[1]), request_data, verdict[1], plain_error)

    # -- WITHHOLD-1: blocked content in the history (see withheld_notice)

    def _context_of(self, messages: list, skip_last: bool = False, without_prompt: str = "") -> tuple[str, str]:
        """(whole conversation text, the newest context_chars of it), as checks carry it."""
        full = conversation_text(messages, skip_last, without_prompt)
        return full, (full[-self.context_chars:] if len(full) > self.context_chars else full)

    def _scope(self, request_data: dict) -> str:
        """Where content verdicts are kept: the session (a session header or LiteLLM's session), else the user. A session's
        first sight of a blocked piece is checked, so the portal records it for that session's user. Not the agent run of
        RUN-1: a run has no id until its first tool call, so its prompt and its steps would be kept apart."""
        headers = _headers(request_data)
        for name in self.session_headers:
            if headers.get(name.lower()):
                return "s:" + str(headers[name.lower()])
        session = get_session_id_from_request_data(request_data)
        if session:
            return "s:" + str(session)
        return "u:" + resolve_identity(request_data, self.user_fields, self.user_fallback)[0]

    def _withhold_known(self, pieces: list, scope: str) -> list:
        """Writes the notice in place of each piece with a blocked verdict in force. Returns the (old, new) texts."""
        changed: list = []
        for piece in pieces:
            if piece.withheld:
                continue
            verdict = self.content_verdicts.get(scope, piece.text)
            if not verdict or not verdict[0]:
                continue
            notice = withheld_notice(piece.kind, verdict[1])
            changed.extend(piece.put(notice) or [])
            piece.withheld = True
            for text in (notice, json.dumps({"result": notice}, ensure_ascii=False)):  # our own notice needs no check
                self.content_verdicts.put(scope, text, False)
        return changed

    def reapply_withheld(self, request_data: dict) -> list:
        """The notices again, from verdicts already known, with no Radware call: for a hook that may run after LiteLLM
        wrote its own copy of the texts back into the request."""
        if not self.send_context:
            return []
        return self._withhold_known(history_pieces(request_data), self._scope(request_data))

    async def _protect_history(self, request_data: dict, inputs: Any, prompt_request: bool, run: str,
                               plain_error: bool, scope: str) -> list:
        """Withholds what is known to be blocked, then checks the pieces this process has not seen. On a new prompt, the
        model's own replies that the prompt check carries in its context are left to that check (see _check_prompt): in a
        running session they are the only new pieces, so a prompt costs no extra check. Tool results and earlier prompts
        this process does not know (after an upgrade or a restart) are checked first, so a prompt check never carries a
        piece that is still to be found blocked (measured 2026-12-02: otherwise the portal shows the user's "hi" blocked
        once before the session recovers)."""
        pieces = history_pieces(request_data)  # without the new prompt, which the prompt stage checks
        changed = self._withhold_known(pieces, scope)
        unknown = [p for p in pieces if not p.withheld and self.content_verdicts.get(scope, p.text) is None]
        if prompt_request and any(p.kind == "assistant" for p in unknown):
            window = self._context_of(request_messages(request_data, inputs), skip_last=True)[1]
            unknown = [p for p in unknown if p.kind != "assistant" or p.line() not in window]
        if unknown:
            started = time.monotonic()
            await self._check_pieces(unknown, request_data, run, plain_error, scope)
            changed += self._withhold_known(pieces, scope)
            self._log({"stage": "history", "pieces": len(pieces), "checked": len(unknown),
                       "withheld": sum(1 for p in pieces if p.withheld), "ms": int((time.monotonic() - started) * 1000)})
        elif changed:
            self._log({"stage": "history", "pieces": len(pieces), "checked": 0, "withheld": sum(1 for p in pieces if p.withheld)})
        return changed

    async def _check_pieces(self, pieces: list, request_data: dict, run: str, plain_error: bool, scope: str) -> None:
        """Checks pieces in as few calls as the context limit allows and records each verdict. Two requests that carry
        the same new piece at once share one check."""
        loop = asyncio.get_running_loop()
        mine: list = []
        waiting: list = []
        seen: set = set()
        for piece in pieces:
            key = ContentVerdicts.key(scope, piece.text)
            if key in seen:
                continue
            seen.add(key)
            pending = self.content_verdicts.inflight.get((id(loop), key))
            if pending is not None:
                waiting.append(pending)
                continue
            future = loop.create_future()
            self.content_verdicts.inflight[(id(loop), key)] = future
            mine.append((piece, key, future))
        try:
            await asyncio.gather(*(self._judge(batch, request_data, run, plain_error, scope)
                                   for batch in pack_pieces([item[0] for item in mine], self.context_chars)))
        finally:
            for _, key, future in mine:
                self.content_verdicts.inflight.pop((id(loop), key), None)
                if not future.done():
                    future.set_result(None)
        if waiting:
            await asyncio.gather(*(asyncio.shield(future) for future in waiting))
            # The other request's check may have failed or been stopped: what is still unknown is checked here.
            leftover = [p for p in pieces if self.content_verdicts.get(scope, p.text) is None
                        and ContentVerdicts.key(scope, p.text) not in {item[1] for item in mine}]
            for batch in pack_pieces(leftover, self.context_chars):
                await self._judge(batch, request_data, run, plain_error, scope)

    async def _judge(self, batch: list, request_data: dict, run: str, plain_error: bool, scope: str) -> None:
        """Checks one batch; a blocked batch of several pieces is split until the blocked pieces are known. Pieces that are
        blocked only together are all withheld. A piece longer than the limit goes in overlapping parts."""
        text = "\n".join(p.line() for p in batch)
        limit = max(2000, self.context_chars)
        step = limit - 500
        parts = [text[i:i + limit] for i in range(0, max(1, len(text) - 500), step)] if len(text) > limit else [text]
        verdicts = await asyncio.gather(*(self._ask_history(part, batch, request_data, run, plain_error) for part in parts))
        blocked = [v for v in verdicts if v and v[0]]
        if not blocked:
            if all(v is not None for v in verdicts):
                for piece in batch:
                    self.content_verdicts.put(scope, piece.text, False)
            return
        event_id = blocked[0][1]
        if len(batch) == 1:
            self.content_verdicts.put(scope, batch[0].text, True, event_id)
            return
        middle = len(batch) // 2
        await asyncio.gather(self._judge(batch[:middle], request_data, run, plain_error, scope),
                             self._judge(batch[middle:], request_data, run, plain_error, scope))
        known = [self.content_verdicts.get(scope, p.text) for p in batch]
        if all(v is not None and not v[0] for v in known):
            for piece in batch:
                self.content_verdicts.put(scope, piece.text, True, event_id)

    async def _ask_history(self, context: str, batch: list, request_data: dict, run: str,
                           plain_error: bool) -> Optional[tuple[bool, str]]:
        """A history check: plain words as UserPrompt, the pieces as UserContext, in a conversation of its own so it never
        mixes with the session's steps that Behavioral Protection reads."""
        slots = self._history_slots.get(id(asyncio.get_running_loop()))
        if slots is None:
            slots = self._history_slots.setdefault(id(asyncio.get_running_loop()), asyncio.Semaphore(HISTORY_CHECKS_AT_ONCE))
        prompt = history_check_prompt(batch)
        session = resolve_session(request_data, self.session_headers, run)
        sizes = {"conversationChars": len(context), "contextChars": len(context), "promptChars": len(prompt), "pieces": len(batch)}
        async with slots:
            return await self._verdict("history", {"UserPrompt": prompt, "UserContext": context}, request_data, plain_error,
                                       sizes, run, conversation=f"{session}~h{uuid.uuid4().hex[:8]}")

    async def _check_prompt(self, messages: list, request_data: dict, inputs: Any, run: str, plain_error: bool,
                            scope: str) -> list:
        """The prompt stage. WITHHOLD-1: when the check is blocked and carried history, the prompt is asked about alone; if
        Radware allows it alone, the block came from the history, so the pieces it carried are checked, the blocked ones
        withheld, and the prompt checked again with the notice in their place."""
        prompt = latest_user_prompt(messages)
        if not prompt:
            return []
        changed: list = []
        session = resolve_session(request_data, self.session_headers, run)
        attempt = 1
        while True:
            fields: dict = {"UserPrompt": prompt}
            full, context = self._context_of(messages, skip_last=True)
            if self.send_context and context:
                fields["UserContext"] = context
            sizes = {"conversationChars": len(full), "contextChars": len(fields.get("UserContext", "")),
                     "promptChars": len(prompt)}
            verdict = await self._verdict("prompt", fields, request_data, plain_error, sizes, run, use_cache=attempt == 1)
            if verdict is None:  # no verdict, fail mode open
                return changed
            blocked, event_id = verdict
            if not (blocked and attempt == 1 and fields.get("UserContext")):
                break
            alone = await self._verdict("prompt", {"UserPrompt": prompt}, request_data, plain_error,
                                        {"conversationChars": 0, "contextChars": 0, "promptChars": len(prompt)}, run,
                                        conversation=f"{session}~p{uuid.uuid4().hex[:8]}")
            if alone is None or alone[0]:
                break  # the prompt itself, or no answer: the block stands
            pieces = history_pieces(request_data)
            suspects = [p for p in pieces if p.line() in context]
            if suspects:
                await self._check_pieces(suspects, request_data, run, plain_error, scope)
            found = self._withhold_known(pieces, scope)
            self._log({"stage": "history-blocked-prompt", "suspects": len(suspects), "withheld": len(found), "eventId": event_id})
            if not found:
                break  # nothing in the history is blocked alone: the block stands
            changed += found
            messages = request_messages(request_data, inputs)
            attempt = 2
        if attempt == 2:
            self.prompt_verdicts.replace(PromptVerdicts.key(session, prompt), blocked, event_id)
        if blocked:
            # The client keeps a blocked prompt in its history: later requests withhold it.
            self.content_verdicts.put(scope, prompt, True, event_id)
            self._stop("prompt", block_message("prompt", event_id), request_data, event_id, plain_error)
            return changed
        self.content_verdicts.put(scope, prompt, False)
        if fields.get("UserContext"):  # what this check carried and Radware allowed needs no check of its own
            for piece in conversation_pieces(request_data):
                if piece.text.strip() and self.content_verdicts.get(scope, piece.text) is None and piece.line() in context:
                    self.content_verdicts.put(scope, piece.text, False)
        return changed

    # -- LiteLLM entry points. The core; which methods expose it depends on the LiteLLM version.

    async def _inspect_call(self, inputs: dict, request_data: dict, input_type: str, call_type: Any = None, plain_error: bool = False) -> list:
        """Returns the (old, new) texts of what was withheld, for LiteLLM's own write-back (see _apply_unified)."""
        messages = request_messages(request_data, inputs)
        api = _api_shape(request_data)
        run = ""
        if self.group_runs:
            run = run_session(messages, inputs.get("tool_calls") if input_type != "request" else None,
                              resolve_identity(request_data, self.user_fields, self.user_fallback)[0])
        if self.diagnostics_payload:
            self._log({"stage": "hook", "inputType": input_type, "api": api,
                       "stream": request_data.get("stream"), "toolCalls": len(inputs.get("tool_calls") or [])})

        if input_type == "request":
            if not messages:
                # Not a conversation this module can read: said out loud, by its field names only.
                self._log({"stage": "unknown-format", "callType": call_type, "api": api,
                           "keys": sorted(k for k in request_data if k not in INTERNAL_REQUEST_KEYS)[:20]})
                return []
            prompt_request = last_role(messages) == "user"
            scope = self._scope(request_data)
            changed: list = []
            if self.send_context:
                # WITHHOLD-1: each piece of the conversation is checked once, when it first reaches the gateway; a blocked
                # piece is withheld from the model and from later checks, in this request and in every later one.
                changed = await self._protect_history(request_data, inputs, prompt_request, run, plain_error, scope)
                if changed:
                    messages = request_messages(request_data, inputs)
            # Only a new user prompt is a prompt-stage event. Agent steps that carry tool results are judged through
            # their history check above and the tool calls they lead to.
            if not prompt_request:
                self._log({"stage": "prompt-skipped", "lastRole": last_role(messages),
                           "roles": [m.get("role") for m in messages[-4:] if isinstance(m, dict)],
                           "api": api})
                return changed
            changed += await self._check_prompt(messages, request_data, inputs, run, plain_error, scope)
            return changed

        # Response: each tool call the model asks for, before the caller runs it. The context carries the notice in place
        # of withheld content, whatever request object LiteLLM hands this hook.
        if self.reapply_withheld(request_data):
            messages = request_messages(request_data, inputs)
        tools = request_tools(request_data, inputs)
        prompt = latest_user_prompt(messages)
        # The latest user message travels as UserPrompt; the context carries the rest.
        full, context = self._context_of(messages, without_prompt=prompt)
        for call in inputs.get("tool_calls") or []:
            name, args = tool_call_parts(call)
            if not name:
                continue
            fields = {
                # Behavioral evaluates nothing without UserPrompt.
                "UserPrompt": prompt or f"Agent requested tool {name}",
                "ToolName": name,
                "ArgsInput": args,
                "ToolsInput": [tool_schema(tools, name)],
            }
            if self.send_context and context:
                fields["UserContext"] = context
            sizes = {"conversationChars": len(full), "contextChars": len(fields.get("UserContext", "")),
                     "promptChars": len(fields["UserPrompt"])}
            await self._enforce("tool", fields, request_data, plain_error, sizes, run)
        return []

    async def _apply_unified(self, inputs: Any, request_data: dict, input_type: str, logging_obj: Any = None) -> Any:
        # The rest of the routes go through OtherRoutes, which sees them whole.
        logging_obj = logging_obj or request_data.get("litellm_logging_obj")
        if self.other_routes and (_api_shape(request_data) == "google" or getattr(logging_obj, "call_type", "") == "pass_through_endpoint"):
            return inputs
        if self.other_routes and input_type == "response" and request_data.get("stream") and not UNIFIED_HOLDS_STREAMS:
            return inputs
        path = _request_path(request_data)
        if path.endswith(NOT_A_CONVERSATION_PATHS):
            self._log({"stage": "not-inspected", "callType": path.rsplit("/", 1)[-1]})
            return inputs
        changed = await self._inspect_call(inputs, request_data, input_type)
        # WITHHOLD-1: LiteLLM writes the texts it handed this method back into the request after it returns, so the
        # withheld texts are swapped there too; otherwise its write-back would put the blocked content back.
        texts = inputs.get("texts") if isinstance(inputs, dict) else None
        if changed and isinstance(texts, list):
            swap = {old: new for old, new in changed if isinstance(old, str)}
            for index, text in enumerate(texts):
                if isinstance(text, str) and text in swap:
                    texts[index] = swap[text]
        return inputs

    # Classic hooks: the raw request and the raw response, on any route of any LiteLLM version.

    async def _classic_pre_call(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> Any:
        call = str(getattr(call_type, "value", call_type))
        if call in NOT_A_CONVERSATION:
            self._log({"stage": "not-inspected", "callType": call})
            return data
        await self._inspect_call({}, with_key_identity(data, user_api_key_dict), "request", call_type=call, plain_error=call not in UNIFIED_CALL_TYPES)
        return data

    async def _classic_post_call(self, data: dict, user_api_key_dict: Any, response: Any) -> Any:
        await self._inspect_call({"tool_calls": tool_calls_in_response(response)}, with_key_identity(data, user_api_key_dict), "response")
        return response

    async def _classic_stream(self, user_api_key_dict: Any, response: Any, request_data: dict) -> Any:
        # Nothing reaches the client until the tool calls in the stream have been checked.
        chunks = [chunk async for chunk in response]
        try:
            await self._inspect_call({"tool_calls": tool_calls_in_stream(chunks)}, with_key_identity(request_data, user_api_key_dict), "response", plain_error=True)
        except HTTPException as stop:
            detail = stop.detail if isinstance(stop.detail, dict) else {}
            replacement = None if self.block_as_error or _api_shape(request_data) == "google" else blocked_stream(chunks, str(detail.get("error")))
            if replacement is None:
                raise
            chunks = replacement
        for chunk in chunks:
            yield chunk


class OtherRoutes(CustomLogger):
    """The routes apply_guardrail does not cover, on LiteLLM versions that use it.

    apply_guardrail only runs where LiteLLM has a translation for the route, with what that translation
    passes on. Measured 2026-11-02: the Google routes have none before 1.106; on 1.106 a tool-only response
    never reaches it, and the Interactions API and pass-through routes get no response stage at all. A plain
    callback sees the raw request and response on every route, so everything else goes through here.
    """

    def __init__(self, guardrail: RadwareAgenticGuardrail) -> None:
        super().__init__()
        self.guardrail = guardrail
        self.unified_call_types = _unified_call_types_here()

    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> Any:
        if str(getattr(call_type, "value", call_type)) not in self.unified_call_types or _api_shape(data) == "google":
            await self.guardrail._classic_pre_call(user_api_key_dict, cache, data, call_type)
        elif not request_messages(data, {}):  # apply_guardrail is not even called when there is no text to pass on
            self.guardrail._log({"stage": "unknown-format", "callType": str(call_type), "api": _api_shape(data),
                                 "keys": sorted(k for k in data if k not in INTERNAL_REQUEST_KEYS)[:20]})
        else:
            # WITHHOLD-1: whether this hook runs before or after the guardrail's own, the request leaves with the notice in
            # place of content already known to be blocked.
            self.guardrail.reapply_withheld(data)
        return data

    async def async_post_call_success_hook(self, data: dict, user_api_key_dict: Any, response: Any) -> Any:
        if _api_shape(data) == "google":
            await self.guardrail._classic_post_call(data, user_api_key_dict, response)
        return response

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict: Any, response: Any, request_data: dict) -> Any:
        if _api_shape(request_data) == "google" or not UNIFIED_HOLDS_STREAMS:
            response = self.guardrail._classic_stream(user_api_key_dict, response, request_data)
        async for chunk in response:
            yield chunk


def _register_other_routes(guardrail: RadwareAgenticGuardrail) -> bool:
    import litellm
    callback = OtherRoutes(guardrail)
    manager = getattr(litellm, "logging_callback_manager", None)
    if manager is not None and hasattr(manager, "add_litellm_callback"):
        manager.add_litellm_callback(callback)
    if callback not in litellm.callbacks:
        litellm.callbacks.append(callback)
    return True


if UNIFIED_INTERFACE:
    RadwareAgenticGuardrail.apply_guardrail = RadwareAgenticGuardrail._apply_unified
else:
    RadwareAgenticGuardrail.async_pre_call_hook = RadwareAgenticGuardrail._classic_pre_call
    RadwareAgenticGuardrail.async_post_call_success_hook = RadwareAgenticGuardrail._classic_post_call
    RadwareAgenticGuardrail.async_post_call_streaming_iterator_hook = RadwareAgenticGuardrail._classic_stream
