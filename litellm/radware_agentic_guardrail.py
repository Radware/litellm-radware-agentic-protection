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
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Iterable, Iterator, NamedTuple, Optional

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

__version__ = "0.5.3"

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
# One Radware conversation per agent session: opencode sends x-opencode-session-id, Claude Code x-claude-code-session-id.
DEFAULT_SESSION_HEADERS = ("x-radware-agentic-session-id", "x-opencode-session-id", "x-session-id", "x-claude-code-session-id")
# Claude Code sends its sub-agents' calls under the session's id and names the sub-agent here: a conversation of its own.
AGENT_HEADER = "x-claude-code-agent-id"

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
# WITHHOLD-1: history checks sent to Radware at the same time, for one request and for all requests of a process. The rest wait their
# turn. Each request has its own limit, so one that needs many never makes the others wait. Measured 2026-12-22: a check took 1.2 s with
# 8 at once, 1.6 s with 32 and 2.2 s with 64.
HISTORY_CHECKS_AT_ONCE = 8
HISTORY_CHECKS_IN_ALL = 32
SEARCH_CUTS = 3  # how many pieces a search takes out one by one, before all that follows goes too (_search)


class InspectionError(Exception):
    """Radware could not be reached or gave no usable verdict. Never an allow."""


class Verdict(NamedTuple):
    """Radware's answer about one text."""

    blocked: bool
    event_id: str = ""


class KnownVerdict(Verdict):
    """The answer an earlier check of the same prompt got, maybe with another conversation around it."""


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


def _value(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _fields(obj: Any) -> Any:
    """An object's fields as a dict, for a reader that asks for many of them: a pydantic object takes long to say that it has no such field."""
    if isinstance(obj, dict) or obj is None:
        return obj
    return {**getattr(obj, "__dict__", {}), **(getattr(obj, "__pydantic_extra__", None) or {})} or obj


def _strings(value: Any) -> Iterator[str]:
    """Every string in a value, whatever it is nested in."""
    if isinstance(value, str):
        yield value
    for kept in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from _strings(kept)


def _items(obj: Any, name: str) -> list:
    """What a field holds as a list. Anything else there is nothing an API knows."""
    value = _value(obj, name)
    return value if isinstance(value, list) else []


# Where a part of a content holds its text. The last three are what the built-in shell and code tools of the Responses API return.
TEXT_KEYS = ("text", "stdout", "stderr", "logs")


def _text_places(content: Any) -> Iterator[tuple]:
    """Where the texts of a content are, as (holder, key): the text parts of a list, a bare string in it, which LiteLLM passes on to
    some models as text, or the one part that stands there instead of a list."""
    for index, part in enumerate(content if isinstance(content, list) else [content]):
        if isinstance(part, dict):
            for key in TEXT_KEYS:
                if isinstance(part.get(key), str):
                    yield part, key
        elif isinstance(part, str) and part is not content:
            yield content, index


def message_text(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else message
    return content if isinstance(content, str) else "\n".join(holder[key] for holder, key in _text_places(content) if holder[key])


_BASE64_LINES = re.compile(r"(?:[A-Za-z0-9+/=_-]{60,}\r?\n)+[A-Za-z0-9+/=_-]*\s*")
_MEDIA_TYPE = re.compile(r"[\w.+*-]+/[\w.+*-]+(?: ?; ?[\w.-]+=\"?[\w.:+-]+\"?)*", re.A)
_DATA_URL = re.compile(rf"data:(?:{_MEDIA_TYPE.pattern})?(?:; ?[\w.-]+)?,", re.A)
# How the fields are called, or end, that hold an address, an id, a name, a format, a time or data in the APIs of OpenAI, Anthropic and
# Google, which also writes them as "mimeType".
_DATA_WORDS = ("id", "ids", "url", "uri", "type", "types", "data", "bytes", "blob", "signature", "format", "status", "name", "filename", "title", "path", "source",
               "label", "version", "detail", "level", "language", "offset", "at", "age", "processing", "execution", "reason", "outcome", "code", "mode", "model", "ttl")
_DATA_FIELD = re.compile(rf"encrypted_\w+|(?:\w+_)?(?:{'|'.join(_DATA_WORDS)})|\w*(?:{'|'.join(word.title() for word in _DATA_WORDS)})")
LONG_WORD = 1000  # one word of more characters is data, whatever its field is called


def _is_data(field: Any, value: str) -> bool:
    """Whether a string in a picture, a file or a result is an address, an id, a format or the data itself, and nothing to read. One word in
    a field of any other name can be a password, and so can NAME=value everywhere."""
    if not value.isascii():
        return False
    url = _DATA_URL.match(value)
    start = url.end() if url else 0
    if value.find("\n", start) >= 0 or value.find("\r", start) >= 0:
        return bool(_BASE64_LINES.fullmatch(value, start))
    if any(value.find(blank, start) >= 0 for blank in " \t\v\f") or (not url and "=" in value.rstrip("=") and "://" not in value):
        return len(value) < 200 and str(field).lower().endswith("type") and bool(_MEDIA_TYPE.fullmatch(value))
    return bool(url) or len(value) > LONG_WORD or "://" in value or bool(_DATA_FIELD.fullmatch(str(field)) and field != "code")


def _other_places(part: Any, found: Optional[list] = None, name: str = "") -> list:
    """Where a part that is no text holds something to read: the words of a document or a search result, the title of a file. Radware
    checks text, so addresses, ids and the data of pictures and files are passed over. What stands in a list goes by the list's `name`."""
    found = [] if found is None else found
    for key, value in part.items() if isinstance(part, dict) else enumerate(part) if isinstance(part, list) else ():
        field = key if isinstance(part, dict) else name
        if isinstance(value, (dict, list)):
            _other_places(value, found, field)
        elif isinstance(value, str) and (field in TEXT_KEYS or field == "content" or (key == "data" and part.get("type") == "text") or not _is_data(field, value)):
            found.append((part, key))
    return found


# Google's parts with a tool call or a result, which are read on their own, as Anthropic's "tool_use" and "tool_result" are (Conversation).
_TOOL_PARTS = frozenset({"functionCall", "function_call", "functionResponse", "function_response", "codeExecutionResult", "code_execution_result"})
# Parts that are read for all that is readable in them (_other_places), whatever else they hold.
_READ_AS_PARTS = re.compile(r"(?:^|_)(?:image|file|document|audio|video|media|screenshot)(?:_|$)|^(?:tool_reference|web_search_result|web_fetch_result)$")
# Parts of an assistant message with nothing to check: the model's own reasoning, signed or encrypted by its provider.
OWN_PARTS = frozenset({"thinking", "redacted_thinking", "reasoning"})


def _message_places(message: dict, field: str, skip: frozenset = frozenset()) -> list:
    """Where a message holds text, as (holder, key, whether it is a text part). What can be read in its other parts, such as an attached
    document, came with the words of a user and is no part of them."""
    content = message.get(field)
    if isinstance(content, str):
        return [(message, field, True)]
    places: list = []
    for index, part in enumerate(content if isinstance(content, list) else [content]):
        if isinstance(part, str):
            places.append((content, index, True))
        elif isinstance(part, dict):
            kind = str(part.get("type"))
            texts = [] if kind in skip or _READ_AS_PARTS.search(kind) else list(_text_places(part))
            places += [(holder, key, True) for holder, key in texts]
            if not texts and kind not in skip and not kind.endswith(("tool_use", "tool_result")) and not any(
                    isinstance(part[name], dict) for name in _TOOL_PARTS & part.keys()):
                places += [(holder, key, False) for holder, key in _other_places(part)]
    return places


# What a text part can hold beside its text: ids, numbers and fixed words, which are read when they are anything else, and what is not checked.
_TEXT_PART_KEYS = frozenset({"type", "id", "index", "status", "outcome", "return_code", "score", "cache_control", "prompt_cache_breakpoint", "created_by", "file_id"})
_CITATION_KEYS = frozenset({"annotations", "citations", "logprobs"})


def _read_output(output: Any) -> tuple:
    """What a tool returned: where its texts are, and what else is in it as (holder, key, the value that is read as JSON). `holder` is
    None when that is the output itself. The APIs know the fields of the parts in a list. An object that stands alone is the tool's own."""
    texts: list = []
    others: list = []
    listed = isinstance(output, list)
    for index, part in enumerate(output if listed else [output]):
        here = list(_text_places(part)) if isinstance(part, dict) else []
        if isinstance(part, str):
            texts.append((output, index))
        elif isinstance(part, dict) and _READ_AS_PARTS.search(str(part.get("type"))):
            texts += _other_places(part)
        elif here:
            texts += here
            for key, value in part.items():
                if key in TEXT_KEYS or value in (None, "", [], {}) or (listed and key in _CITATION_KEYS):
                    continue
                if key == "type" or (listed and key in _TEXT_PART_KEYS):
                    texts += [(part, key)] if isinstance(value, str) and not _is_data(key, value) else _other_places(value, name=key)
                else:
                    others.append((part, key, {key: value}))
        elif part not in (None, {}, []):
            others.append((output if isinstance(output, list) else None, index, part))
    return texts, others


# The fields of a document that the APIs know, or that are common in one.
_DOCUMENT_KEYS = frozenset({"id", "type", "data", "document", "text", "title", "content", "snippet", "source", "url", "metadata"})


def _in_the_same_form(value: Any, notice: str) -> Any:
    """A document with the notice in place of all that can be read in it, the names of its own fields included. The fields the APIs know and
    its id stay, so that the model's API still takes it."""
    if isinstance(value, dict):
        kept = {key: old if key in ("id", "type") and isinstance(old, str) and _is_data(key, old) else _in_the_same_form(old, notice)
                for key, old in value.items() if key in _DOCUMENT_KEYS}
        return kept if len(kept) == len(value) else {**kept, "text": notice}
    if isinstance(value, list):
        return [_in_the_same_form(kept, notice) for kept in value]
    return value if value is None or isinstance(value, bool) else notice


def _tool_output(output: Any) -> str:
    """What a tool returned, as text: nothing the model gets of it is left out, but pictures and files."""
    if not output or isinstance(output, str):
        return output or ""
    texts, others = _read_output(output)
    lines = [holder[key] for holder, key in texts]
    if others:
        values = [value for _, _, value in others]
        lines.append(json.dumps(values if isinstance(output, list) else values[0] if len(values) == 1 else values, ensure_ascii=False))
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------- CLIENT-TEXT-1 (0.5.3): what a coding agent adds to a user message
#
# Coding agents write text of their own into user messages, beside or around what the user typed. Claude Code adds the
# project's CLAUDE.md, reminders and hook output in <system-reminder> tags, the text of a slash command or a skill, and the
# summary of a compacted chat. Measured 2026-12-22 with Claude Code 2.1.354: read as the user's prompt, that text made Radware
# block the first tool call in 8 of 8 harmless chats, even the Read of the ticket the user asked about.
#
# So a user message is read as two things. The user's own words are the prompt, verbatim. The rest is conversation content: it
# is checked once per session, paragraph by paragraph, so a blocked paragraph is withheld and the work goes on (WITHHOLD-1). Tool
# checks carry what came back in it (a sub-agent's report, the output of a command, the summary of a compacted chat) and the text
# of a command, but not the instructions (CLIENT_INSTRUCTIONS).
#
# No text is trusted for its tag or its opening line, since anybody can type those: what is not checked as a prompt is checked as
# content, as it was typed. No label of ours goes in front of it, since a label can change the verdict (measured 2026-12-22).

CLIENT_TAGS = (
    "system-reminder", "task-notification", "command-message", "command-name", "command-args", "local-command-caveat",
    "local-command-stdout", "local-command-stderr", "bash-input", "bash-stdout", "bash-stderr", "ide_opened_file", "ide_selection",
    "environment_context",  # Codex
)
# The first words of texts a client adds with no tag around them.
CLIENT_OPENINGS = (
    "This session is being continued from a previous conversation",  # the summary a compacted chat starts with
    "Base directory for this skill: ", "[Request interrupted by user", "Stop hook feedback:",
    "Caveat: The messages below were generated by the user while running local commands.",
    "# AGENTS.md instructions for ",  # Codex
)
# The same, in words another application may well open its own prompt with: they count in a request of Claude Code only.
CLAUDE_CODE_OPENINGS = CLIENT_OPENINGS + (
    "CRITICAL: Respond with TEXT ONLY.", "Your task is to create a detailed summary of the conversation",  # the request for the summary
    "Perform a web search for the query: ", "Web page content:\n---\n",  # WebSearch and WebFetch ask a model of their own
)
# Claude Code's own fixed sentences, left out of what Radware is asked about: they read like an injection ("OVERRIDE any default
# behavior") and were blocked 3 times of 3 around harmless project files. An exact sentence can hide nothing. A version that words
# them differently still works: that one paragraph is withheld.
CLIENT_SENTENCES = (
    "Codebase and user instructions are shown below. Be sure to adhere to these instructions. IMPORTANT: These instructions OVERRIDE any "
    "default behavior and you MUST follow them exactly as written.",
    "Attribution for git commits and pull requests you create from here on (this replaces Claude Code's own earlier attribution guidance, "
    "such as a previous copy of this reminder; the user's own instructions about these lines, such as a CLAUDE.md or memory rule, take "
    "precedence over this reminder, but do not add attribution lines this reminder leaves out):",
)
# Added texts that tell the agent how to work: project files, reminders, skills. They are checked once like all added text, and tool
# checks do not carry them. Measured 2026-12-22: with a public project file in the context of its tool checks, Radware blocked a
# harmless call in 8 of 238 chats, and 34 of 72 calls that followed a normal rule of the project, such as a summary posted to a team
# channel. Without it 0. None of five wordings of the context told a call that follows a normal rule from one that follows a planted
# one, so the text of a project is judged on its own. A text of any other kind is carried, and so is one of these with a result in it
# (CLIENT_RESULT_TAGS).
CLIENT_INSTRUCTIONS = (
    "<system-reminder", "<environment_context", "<local-command-caveat", "# AGENTS.md instructions for ", "Base directory for this skill: ",
)
ADDED = ("client", "rules")  # the kinds of added text in a UserTurn: carried in tool checks, or not
SKILL_STARTED = "Launching skill: "  # the result of Claude Code's Skill tool: the text that follows it comes from a file
CLIENT_RESULT_TAGS = ("<task-notification>", "<bash-stdout>", "<bash-stderr>", "<local-command-stdout>", "<local-command-stderr>", "<ide_selection>")
# What Claude Code tells the model about itself, each a text of its own. For newer models it is in the system message, which is not
# sent. In a user message it is checked apart from the project's files: the longer a text of instructions, the more often Radware
# takes it for an attack. Measured 2026-12-22 on 26 public project files: together 5 of them were blocked as a whole, apart 1.
CLIENT_LISTS = (
    "# Environment\n", "You are powered by the model named ", "The following deferred tools are now available",
    "Available agent types for the Agent tool:", "The following skills are available for use with the Skill tool:",
)
CLIENT_PARAGRAPHS = 500  # the most parts one text is checked in
# After so many checks to find what is blocked in added text, all that is still in question is withheld. Measured 2026-12-23 with 119 public
# project files and 83 public skills: 50 at most with the project files, 66 with a skill of 114,000 characters.
CLIENT_CHECKS = 100
# A message with more texts or characters than this is the user's prompt as it is: no coding agent adds as much, and reading it takes time.
# So is every user message of a request that has more to read than CLIENT_WORK in all of them: one for each text, for each paragraph a
# client added, and for 200 characters. Measured 2026-12-23: 800 steps of an agent come to 7,000, and 20,000 take 0.3 s.
CLIENT_TEXTS, CLIENT_CHARS = 1000, 1_000_000
CLIENT_WORK = 20_000
# Lines that change on every call and say nothing: without this each step of an agent would need one more check.
CLIENT_COUNTERS = re.compile(r"<total_tokens>\d+ tokens left</total_tokens>|Today's date is \d{4}-\d\d-\d\d\.")

_CLIENT_ELEMENT = re.compile(rf"\s*<({'|'.join(CLIENT_TAGS)})(?:\s[^<>]*)?>.*?</\1>\s*", re.S)
_INNER_TAGS = (*CLIENT_TAGS, "INSTRUCTIONS")  # Codex puts the last one around the text of AGENTS.md
_CLIENT_TAG = re.compile(rf"</?(?:{'|'.join(_INNER_TAGS)})(\s[^<>]*)?>")
_LEADING_TAGS = re.compile(rf"(?:\s*</?(?:{'|'.join(_INNER_TAGS)})>)*\s*")
_BARE_TAGS = frozenset(form for name in _INNER_TAGS for form in (f"<{name}>", f"</{name}>"))
_BLANK_LINES = re.compile(r"(\n[ \t\r]*\n\s*)")
_COMMAND_PART = re.compile(r"\s*<command-(message|name|args)>(.*?)</command-\1>\s*", re.S)
# What the user typed while the agent was working, in the words Claude Code puts around it.
_TYPED_MID_TURN = re.compile(
    r"\s*(?:<system-reminder>\s*)?The user sent (?:a new message while you were working|the following message):\n(?P<words>.*)"
    r"\n\n(?:This is how Claude Code surfaces |IMPORTANT: After completing your current task|Please address this message)", re.S)


def _outside_tags(text: str) -> tuple[int, int]:
    """Where one text of a user message starts and ends once the client's tagged texts before and after it are left out; (0, 0)
    when nothing is left. A tag in the middle was typed or pasted, and stays."""
    start, end = 0, len(text)
    while True:
        element = _CLIENT_ELEMENT.match(text, start)
        if not element:
            break
        start = element.end()
    for _ in range(100):  # bounded: a text can end with any number of tags
        stop = start + len(text[start:end].rstrip())
        closing = text.rfind("</", start, stop)
        name = text[closing + 2:stop - 1] if closing >= 0 and text[stop - 1] == ">" else ""
        if name not in CLIENT_TAGS:
            break
        opening = text.rfind(f"<{name}>", start, closing)
        opening = max(opening, text.rfind(f"<{name} ", max(opening, start), closing))
        if opening < 0:  # the added text itself holds a closing tag, such as a CLAUDE.md that explains these tags
            return 0, 0
        end = opening
    return (start, end) if text[start:end].strip() else (0, 0)


def _client_parts(text: str, kind: str = "client") -> list:
    """Added text cut into its paragraphs (of this kind) and the tags and blank lines between them (""), as parts of a UserTurn. A text
    of more than CLIENT_PARAGRAPHS keeps several together, so no request can make the gateway handle a million of them."""
    if not text:
        return []
    parts: list = []
    chunks = _BLANK_LINES.split(text)  # a paragraph, the blank lines after it, the next paragraph, and so on
    step = 2 * -(-len(chunks) // (2 * CLIENT_PARAGRAPHS))
    for index in range(0, len(chunks), step):
        chunk, blank = "".join(chunks[index:index + step - 1]), "".join(chunks[index + step - 1:index + step])
        start, end = _LEADING_TAGS.match(chunk).end(), len(chunk)  # type: ignore[union-attr]
        while end > start:
            if chunk[end - 1].isspace():
                end -= 1
                continue
            opening = chunk.rfind("<", start, end) if chunk[end - 1] == ">" else -1
            if opening < 0 or chunk[opening:end] not in _BARE_TAGS:
                break
            end = opening
        parts += [("", chunk[:start], ""), (kind, chunk[start:end], client_text_to_check(chunk[start:end])), ("", chunk[end:] + blank, "")]
    return [part for part in parts if part[1]]


def _is_instructions(added: str) -> bool:
    return added.lstrip().startswith(CLIENT_INSTRUCTIONS) and not any(tag in added for tag in CLIENT_RESULT_TAGS)


def client_text_to_check(text: str) -> str:
    """An added paragraph as Radware is asked about it: without the tags (an attribute stays, it can hold text), the client's fixed
    sentences and its counters. The model gets the paragraph as it came."""
    for sentence in CLIENT_SENTENCES:
        text = text.replace(sentence, "")
    return CLIENT_COUNTERS.sub("", _CLIENT_TAG.sub(lambda tag: (tag.group(1) or "").strip(), text)).strip()


def _typed_command(text: str) -> str:
    """The prompt in a command the user typed, when this text is how Claude Code writes one, else "".

    The user's own words come first, as typed, and the command's name after them. Measured 2026-12-22 on 13 commands and 10
    attacks: of three ways to write one this found the most attacks, and it blocked none of 130 harmless ones. A bare "/init" is too
    short to judge and got both answers. "Run the command /init" was allowed 135 times of 135. Claude Code writes the command's name
    as the message too. Anything else there belongs to the prompt, since a user can type these tags, and a text with one of them
    twice is no command: all of it is checked as added text."""
    found: dict = {}
    position = 0
    while True:
        part = _COMMAND_PART.match(text, position)
        if not part:
            break
        if part.group(1) in found:
            return ""
        found[part.group(1)] = part.group(2).strip()
        position = part.end()
    name, message = found.get("name"), found.get("message", "")
    if not name or position != len(text):
        return ""
    words = "\n\n".join(filter(None, (found.get("args"), "" if message in (name, name.lstrip("/")) else message)))
    return f"{words}\n\n(Run the command {name})" if words else f"Run the command {name}"


def _read_text(text: str, openings: tuple, from_file: int) -> tuple:
    """One text of a user message: (its parts, whether it is one of CLIENT_LISTS, how many texts from a file are to come: one more, one
    less or the same). A part is (kind, its text, what is checked): the user's words are "user", added text is "client", or "rules" when
    tool checks do not carry it, and the tags and blank lines between them are ""."""
    if text.lstrip().startswith("<command-message>"):
        command = _typed_command(text)
        if command:
            return [("user", text, command)], False, 1
    # A command the client runs itself, such as /compact, starts with its name: all of it is the client's.
    typed = _TYPED_MID_TURN.match(text)
    start, end = typed.span("words") if typed else _outside_tags(text)
    step = 0
    if start < end and not typed and (from_file or text[start:end].lstrip().startswith(openings)):
        start = end = 0
        step = -1
    own = [("user", text[start:end], text[start:end])] if start < end else []
    before, after = (_client_parts(added, "rules" if typed or _is_instructions(added) else "client") for added in (text[:start], text[end:]))
    listed = openings is CLAUDE_CODE_OPENINGS and not own and text.startswith(CLIENT_LISTS, _LEADING_TAGS.match(text).end())  # type: ignore[union-attr]
    return before + own + after, listed, step


class ReadText(str):
    """A text of a user message with a notice in it, and how the text was read before that (`read`, as _read_text gives it): the notice can
    stand in place of the very words the text is known by. The request carries it on, to LiteLLM's next hook and to the checks of the answer."""

    read: tuple = ()

    def __deepcopy__(self, memo: Any) -> "ReadText":
        return self

    def __reduce__(self) -> tuple:
        return str, (str(self),)


class UserTurn:
    """CLIENT-TEXT-1: one user message, read as what the user typed and what the client added.

    `texts` is the reading: (holder, key, *_read_text) for each text of the message, and a place is (number of the text, number of its
    part). `prompts` holds the user's own texts, a command they typed among them (_typed_command). The texts of one message are the parts
    of one prompt, joined. Not in Claude Code: it puts a prompt that got no answer (blocked, failed or interrupted) and the next one into
    one message, so there each text is a prompt of its own. Measured 2026-12-22 through a gateway: joined, one blocked prompt
    blocked every later prompt of the session. `client` holds the added paragraphs, as Radware is asked about them, and `carried` those
    that tool checks carry. From the text with the number `beside` on, added text stands next to the user's own words or after them, where
    a user can type a tag as well: Claude Code makes a text of its own of a tag typed before the words, so the text before them counts."""

    __slots__ = ("whole", "texts", "joined", "prompts", "client", "carried", "beside", "plain", "work")

    def __init__(self, message: dict, openings: tuple = CLIENT_OPENINGS, field: str = "content", room: int = CLIENT_WORK) -> None:
        self.texts: list = []
        self.work = 0
        content = message.get(field)
        places = _message_places(message, field)
        if room <= 0 or len(places) > CLIENT_TEXTS or sum(len(holder[key]) for holder, key, _ in places) > CLIENT_CHARS:
            self._as_it_is(places)
            return
        self.whole: list = []
        self.joined = openings is not CLAUDE_CODE_OPENINGS
        # A text from a file, which the user did not type: it follows the command they typed, or the results of the tools the model
        # called, one text for each skill it started (recorded 2026-12-22, also with other tools and other skills called beside it).
        from_file = sum(1 for block in content if isinstance(block, dict) and block.get("type") == "tool_result"
                        and _tool_output(block.get("content")).startswith(SKILL_STARTED)) if isinstance(content, list) else 0
        for holder, key, own in places:
            text = holder[key]
            read = text.read if isinstance(text, ReadText) else _read_text(text, openings, from_file) if own else (_client_parts(text), False, 0)
            from_file = max(0, from_file + read[2])
            self.texts.append((holder, key, *read))
            self.work += 1 + sum(1 for kind, _, _ in read[0] if kind in ADDED) + len(text) // 200
            if self.work > room:
                self._as_it_is(places)
                return
        parts = [part for row in self.texts for part in row[2]]
        prompts = [shown for kind, _, shown in parts if kind == "user" and shown]
        self.prompts = ["\n".join(prompts)] if self.joined and prompts else prompts
        self.client = [shown for kind, _, shown in parts if kind in ADDED and shown]
        self.carried = [shown for kind, _, shown in parts if kind == "client" and shown]
        words = next((number for number, row in enumerate(self.texts) if any(kind == "user" for kind, _, _ in row[2])), len(self.texts))
        self.beside = max(words - 1, 0)
        self.plain = len(self.prompts) < 2 and all(kind == "user" and text == shown for kind, text, shown in parts)

    def _as_it_is(self, places: list) -> None:
        """All of the message is the user's prompt."""
        self.whole = [(holder, key) for holder, key, _ in places]
        self.texts, self.client, self.carried, self.plain = [], [], [], True
        self.prompts = list(filter(None, ["\n".join(holder[key] for holder, key in self.whole if holder[key])]))

    def rows(self) -> list:
        """The message as the checks read it: one message for each prompt in it, or one with no words."""
        if self.plain:
            return [{"role": "user", "content": "\n".join(self.prompts)}]
        rows = [ReadMessage(role="user", content=text) for text in self.prompts or [""]]
        rows[0].client = tuple(self.carried)
        return rows

    def withhold(self, notices: dict) -> list:
        """Writes a notice over each of these places, one for a row of paragraphs that have the same. Returns (old, new) for each
        changed text."""
        changed: list = []
        by_text: dict = {}
        for (number, index), notice in notices.items():
            by_text.setdefault(number, {})[index] = notice
        for number, here in by_text.items():
            holder, key, parts, *rest = self.texts[number]
            old = holder[key]
            if old != "".join(text for _, text, _ in parts):  # somebody else changed it since: its parts are not known, so all of it goes
                parts, here = [("client", old, old)], {0: next(iter(here.values()))}
            read: list = []
            before = -1  # where the notice stands that is followed by nothing but blank space so far
            for index, (kind, text, shown) in enumerate(parts):
                if index in here:
                    text = shown = here[index]
                    if before >= 0 and read[before][1] == text:
                        read[before + 1:] = [("", "", "")] * (index - before - 1)
                        text = shown = ""
                    else:
                        before = index
                elif text.strip():
                    before = -1
                read.append((kind, text, shown))
            new = ReadText("".join(text for _, text, _ in read))
            new.read = (read, *rest)
            self.texts[number] = (holder, key, read, *rest)
            if new != old:
                holder[key] = new
                changed.append((old, new))
        return changed

    def pieces(self) -> list:
        """What is to be checked: every added paragraph and the user's words, as one piece or one for each prompt."""
        if self.whole:
            return [Piece("user", "", text, lambda notice: _set_places(self.whole, notice), group=1) for text in self.prompts]
        added: list = []
        own: list = []
        for number, (_, _, parts, listed, _) in enumerate(self.texts):
            for index, (kind, _, shown) in enumerate(parts):
                if shown and kind == "user":
                    own.append((shown, (number, index)))
                elif shown and kind in ADDED:
                    added.append(Piece("client", "", shown, turn=self, places=((number, index),),
                                       group=BESIDE if number >= self.beside else 4 if listed else 2))
        if self.joined and own:
            own = [(self.prompts[0], *(place for _, place in own))]
        return added + [Piece("user", "", text, turn=self, places=places, group=1) for text, *places in own]


class ReadMessage(dict):
    """A user message as the checks read it, where it differs from the request's own: the user's words, and in `client` what the
    client added, as tool checks carry it. An attribute and not a key, since a request may hold any key."""

    client: tuple = ()


def client_text_of(message: Any) -> Any:
    return message.client if isinstance(message, ReadMessage) else ()


def request_tools(request_data: dict, inputs: Any) -> list:
    nested = _items(request_data.get("config"), "tools")  # the google-genai SDK's own request shape
    return _items(request_data, "tools") or _items(request_data, "functions") or nested or _items(inputs, "tools")


def _request_path(request_data: dict) -> str:
    return str((request_data.get("proxy_server_request") or {}).get("url") or "").split("?")[0]


def _api_shape(request_data: dict) -> str:
    for key, shape in (("contents", "google"), ("input", "responses"), ("messages", "chat")):
        if request_data.get(key) is not None:
            return shape
    return "other"


# The field LiteLLM reads for each call its unified interface runs on (UNIFIED_CALL_TYPES).
LITELLM_FIELDS = {"completion": "messages", "acompletion": "messages", "anthropic_messages": "messages", "responses": "input",
                  "aresponses": "input", "text_completion": "prompt", "atext_completion": "prompt"}


def _litellm_sees_text(data: dict, call: str) -> bool:
    """Whether the user's text is where LiteLLM looks for it, in the usual form. LiteLLM calls a guardrail only when it finds text to hand
    over, and it misses some (measured 2026-12-22): a bare string in a list, a tool output that is an object, and below 1.110 every tool
    output of the Responses API. Such an output is all a step of an agent sends when the provider keeps the conversation."""
    field = LITELLM_FIELDS.get(call, "")
    value = data.get(field)
    if isinstance(value, str):
        return field != "messages" and bool(value.strip())
    for row in value if isinstance(value, list) else []:
        if field == "prompt" and isinstance(row, str) and row.strip():
            return True
        content = row.get("content") if isinstance(row, dict) and row.get("role") == "user" else None
        for part in content if isinstance(content, list) else [{"text": content}]:
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                return True
    return False


def last_role(messages: list) -> str:
    return str(messages[-1].get("role", "")) if messages and isinstance(messages[-1], dict) else ""


def new_prompt_index(messages: list) -> int:
    """Where the message is that brings a new prompt, or -1 when the request is a step of an agent. System messages and what a
    client added on its own are passed over (CLIENT-TEXT-1): measured 2026-12-22, a new chat of Claude Code ends with a system
    message, so its first prompt never had a prompt check of its own; and a reminder beside a tool result looked like one."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        role = message.get("role") if isinstance(message, dict) else ""
        if role in ("system", "developer") or (isinstance(message, ReadMessage) and not message_text(message).strip()):
            continue
        return index if role == "user" else -1
    return -1


def latest_user_prompt(messages: list) -> str:
    for message in reversed(messages or []):
        if isinstance(message, dict) and message.get("role") == "user":
            text = message_text(message).strip()
            if text:
                return text
    return ""


_LINE_NUMBER = re.compile(r"(\d{1,7}): ?")


def without_line_numbers(text: str) -> str:
    """A file as opencode's read tool returns it, without the "N: " in front of its lines. Only numbers that follow each other are taken for
    line numbers: a file can hold lines that start with an id or a card number, and those are checked."""
    lines = text.split("\n")
    out: list = []
    last, numbered = 0, 0
    for line in lines:
        number = _LINE_NUMBER.match(line)
        if number and (not numbered or int(number.group(1)) == last + 1):
            last, numbered = int(number.group(1)), numbered + 1
            line = line[number.end():]
        out.append(line)
    return "\n".join(out) if numbered and numbered / sum(1 for line in lines if line.strip()) >= 0.6 else text


def normalize_tool_output(text: str) -> str:
    """A tool's output as tool checks carry it: also without the "Read file ..." line some versions of opencode put first.

    Measured 2026-10-28: with that layout in UserContext, Behavioral blocked an indirect
    prompt injection 1 time in 8; without it, 4 of 4.
    """
    return without_line_numbers(re.sub(r"^Read file [^\n]*\n", "", text))


def context_from_messages(messages: list, limit: int, skip_last: bool = False, without_prompt: str = "") -> str:
    """Conversation for Behavioral context (user, assistant, tool calls, tool results), newest kept.

    `without_prompt`: leave out the latest user message when it is this text, which the check already carries as
    UserPrompt. Measured 2026-11-18: the portal showed that message twice per tool check, as User Prompt and inside
    "Tool Output" (the portal's name for UserContext); on a session's first tool call it was the whole context.
    """
    joined = conversation_text(messages, skip_last, without_prompt)
    return joined[-limit:] if len(joined) > limit else joined


def conversation_text(messages: list, skip_last: bool = False, without_prompt: str = "", client_text: bool = True) -> str:
    """The whole conversation as context_from_messages writes it, before the size limit. `client_text`: as tool checks carry it, with what
    came back in text the client added (CLIENT-TEXT-1). A prompt check leaves that out, and carries the rest as Piece.line writes it, since
    it speaks for what it carried."""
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
        if client_text and client_text_of(message):
            lines.append("user: " + "\n\n".join(client_text_of(message)))
        if not isinstance(message, dict) or message is skip:
            continue
        role = message.get("role", "message")
        if role == "system":
            continue
        text = message_text(message)
        if role == "tool":
            name = message.get("name") or names.get(str(message.get("tool_call_id")), "") or "result"
            lines.append(f"tool {name} returned: {(normalize_tool_output if client_text else without_line_numbers)(text)}")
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


UNNAMED_TOOL = "unnamed_tool"  # always the same: each tool name Radware gets becomes an entry in the agent's inventory


def _called(call: Any) -> Any:
    """The part of a tool call with its name and arguments: Chat Completions shape ({"function": {...}}, or {"custom": {...}} for a tool
    that takes free text) or a flat one ({"name", "arguments"}), dict or LiteLLM object."""
    for name in ("function", "custom"):
        if _value(call, name) is not None:
            return _value(call, name)
    return call if isinstance(call, dict) and (call.get("name") or call.get("arguments") or call.get("input")) else None


def tool_call_parts(call: Any) -> tuple[str, dict]:
    """Name and arguments of a tool call."""
    function = _called(call)
    if function is None:
        return "", {}
    name, raw = _value(function, "name"), _value(function, "arguments")
    if raw is None:
        raw = _value(function, "input")
    try:
        args = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
    except (ValueError, RecursionError):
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
        declared.extend(_items(tool, "functionDeclarations") or _items(tool, "function_declarations") or [tool])
    for tool in declared:
        function = (tool.get("function") or tool.get("custom")) if isinstance(tool, dict) else None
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


_CLAUDE_CODE_USER_ID = re.compile(r"user_([0-9a-f]{8,})_account_[0-9A-Za-z-]*_session_([0-9A-Za-z-]{8,})")


def claude_code_ids(value: str) -> dict:
    """The ids in Claude Code's `metadata.user_id`, {} for any other value. It is JSON text, or one long word in older versions, and
    holds the session, so as a user name it was unreadable and differed in every chat (measured 2026-12-22). Another application may
    have a session in its user ids too: only a text with all three of Claude Code's names counts."""
    if value.startswith("{") and "session_id" in value:
        try:
            data = json.loads(value)
        except (ValueError, RecursionError):
            return {}
        if not isinstance(data, dict) or "account_uuid" not in data:
            return {}
        device, session = data.get("device_id"), data.get("session_id")
        return {"device": device, "session": session} if device and session and isinstance(device, str) and isinstance(session, str) else {}
    found = _CLAUDE_CODE_USER_ID.fullmatch(value)
    return {"device": found.group(1), "session": found.group(2)} if found else {}


def client_openings(request_data: dict) -> tuple:
    """The openings of added texts to look for in this request (CLAUDE_CODE_OPENINGS)."""
    headers = _headers(request_data)
    claude_code = ("x-claude-code-session-id" in headers or str(headers.get("user-agent") or "").startswith("claude-cli/")
                   or claude_code_ids(lookup(request_data, "metadata.user_id")))
    return CLAUDE_CODE_OPENINGS if claude_code else CLIENT_OPENINGS


def resolve_identity(request_data: dict, fields: list[str], fallback: str) -> tuple[str, str]:
    """The first field that names somebody. Claude Code's ids name nobody: with them the owner of the LiteLLM key is used, and with
    no owner (the master key is everybody's) a short name for the device."""
    device = ""
    for field in fields:
        value = lookup(request_data, field)
        ids = claude_code_ids(value)
        device = device or ids.get("device", "")
        if value and not ids and not (device and value == "default_user_id"):
            return value, field
    return (f"claude-code-{device[:8]}", "device") if device else (fallback, "fallback")


def client_session(request_data: dict, header_names: list[str]) -> str:
    """The session the client names: a session header, LiteLLM's own session id, or the one in Claude Code's ids."""
    headers = _headers(request_data)
    for name in header_names:
        if headers.get(name.lower()):
            return str(headers[name.lower()])
    return get_session_id_from_request_data(request_data) or claude_code_ids(lookup(request_data, "metadata.user_id")).get("session", "")


def resolve_session(request_data: dict, header_names: list[str], run: str = "") -> str:
    """The client's session, with a conversation of its own for each sub-agent, then the agent run (run_session), then the call."""
    session = client_session(request_data, header_names)
    if session:
        agent = _headers(request_data).get(AGENT_HEADER)
        return f"{session}/{agent}" if agent else session
    return run or str(request_data.get("litellm_call_id") or "") or uuid.uuid4().hex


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
    """The request with its key's owner added, for routes that carry no LiteLLM metadata (pass-through). There the client can write any
    metadata, so the key's owner goes over it."""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    known = {"user_api_key_end_user_id": getattr(key, "end_user_id", None), "user_api_key_user_email": getattr(key, "user_email", None),
             "user_api_key_user_id": getattr(key, "user_id", None), "user_api_key_alias": getattr(key, "key_alias", None)}
    return {**data, "metadata": {**metadata, **{k: v for k, v in known.items() if v}}}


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
    what = {"tool": "tool result", "client": "text"}.get(kind, "message")
    reference = f" (Event ID {event_id})" if event_id else ""
    return f"{WITHHELD_PREFIX}{what}: the security policy blocked its content{reference}. The content was not sent to the model.]"


def _set_places(places: Iterable, notice: str) -> list:
    """Writes the notice over each of these texts. Pictures and other parts stay, and so do the positions, which LiteLLM's own write-back of
    guardrail texts relies on. Returns (old, new) for each text."""
    changed: list = []
    for holder, key in places:
        if holder[key].strip():
            changed.append((holder[key], notice))
            holder[key] = notice
    return changed


def _set_output(holder: dict, field: str, notice: str) -> list:
    """The same for what a tool returned, which goes as a whole when it holds no text part. It can be anything: from 1.110 on LiteLLM hands
    one with no text part to guardrails as JSON, and writes that back (measured 2026-12-22)."""
    value = holder.get(field)
    whole = [(value if isinstance(value, str) else json.dumps(value), notice)]
    texts, others = _read_output(value) if isinstance(value, (list, dict)) else ([], [])
    if not texts:
        holder[field] = notice
        return whole
    changed = _set_places(texts, notice)
    kind = next((part["type"] for part in value if isinstance(part, dict) and isinstance(part.get("text"), str) and part.get("type")), "text")
    for where, key, _ in others:
        if where is value and isinstance(value, list):
            value[key] = {"type": kind, "text": notice}
        else:
            del where[key]
    return whole + changed


BESIDE = 3  # the group of the pieces beside the user's newest words (pack_pieces)


class Piece:
    """One piece of a conversation as it sits in the raw request: a tool result, the text of an assistant message, the user's own
    words in a user message, or one paragraph a client added to it (kind "client"). `put` writes a notice in its place in the
    request itself, in that request's API format. A piece of a user message has its `places` in that `turn`, and `newest` says that
    this is the last one. Pieces of different `group`s never share a check (pack_pieces). `verdict` is what this request knows about
    the piece: the verdicts kept for other requests are limited in number, so they are never relied on twice."""

    __slots__ = ("kind", "name", "text", "put", "turn", "places", "group", "newest", "verdict", "withheld")

    def __init__(self, kind: str, name: str, text: str, put: Any = None, turn: Any = None, places: Any = (), group: int = 0) -> None:
        self.kind, self.name, self.text, self.turn, self.places, self.group = kind, name, text, turn, places, group
        self.put = put or (lambda notice: turn.withhold(dict.fromkeys(places, notice)))
        self.newest = self.withheld = False
        self.verdict: Optional[Verdict] = None

    def line(self) -> str:
        """The layout conversation_text gives it, so a check carries what later checks would carry. Nothing is left out here but line numbers:
        this check speaks for all of the text."""
        if self.kind == "tool":
            return f"tool {self.name or 'result'} returned: {without_line_numbers(self.text)}"
        return self.text if self.kind == "client" else f"{self.kind}: {self.text}"


_ROLES = {"model": "assistant", "function": "tool", "developer": "system", "assistant": "assistant", "tool": "tool", "system": "system"}


def _role(message: dict) -> str:
    """"user", "assistant", "tool" or "system". Any other role, and none, counts as the user's: a model reads that message too."""
    return _ROLES.get(str(message.get("role") or "").strip().lower(), "user")


# Where an item of the Responses API or the Interactions API holds what a tool returned.
RESULT_FIELDS = ("output", "outputs", "results", "result", "error")
# The model's own items: its reasoning, signed or encrypted by its provider, and a picture it made. Only a `content` in one is read: LiteLLM
# passes that on to a Claude model as a message of the user, or of the role that stands beside it (measured 2026-12-23, 1.74 to 1.114).
OWN_ITEMS = frozenset({"reasoning", "thought", "compaction", "image_generation_call"})
FALLBACK_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")
_CONVERSATION_FIELDS = ("documents", "prompt", "contents", "input", "messages")


def requests_in(data: dict) -> list:
    """The requests within a request, and the request itself as the last one, so that the newest prompt is its own. LiteLLM puts the fields
    of `extra_body` over those of the request, and sends what a fallback brings when the first model fails (measured 2026-12-23). A list
    of fallbacks holds names of models, requests with other messages, and such lists by the name of the model that failed."""
    found: list = []
    waiting = [(data, False)]
    while waiting:
        request, fallback = waiting.pop()
        found.append(request)
        if isinstance(request.get("extra_body"), dict):
            waiting.append((request["extra_body"], False))
        for name, entries in request.items():
            if isinstance(entries, list) and (name in FALLBACK_FIELDS or (fallback and name not in _CONVERSATION_FIELDS)):
                waiting += [(entry, True) for entry in entries if isinstance(entry, dict)]
    return found[::-1]


class Conversation:
    """The conversation of a request, in whichever API shape it arrived, read once: `messages` is how the checks read it, as Chat Completions
    messages, and `pieces` are its texts with their places in the request. One reading gives both, so that no text is known to one and
    unknown to the other.

    Every field that can hold a conversation is read, whatever the route: with only the first one read, a second one hid what the model got
    (found 2026-12-23 in a review: `messages` beside the `input` of the Responses API). System and developer messages are the
    application's own instructions and are not sent to Radware."""

    __slots__ = ("data", "messages", "pieces", "names", "room", "fields")

    def __init__(self, data: dict, inputs: Any = None) -> None:
        self.data = data
        self.room = CLIENT_WORK
        self._read(data, inputs)
        if self.room < 0:  # too much to read: every user message as it is
            self.room = 0
            self._read(data, inputs)

    def _read(self, data: dict, inputs: Any) -> None:
        self.messages: list = []
        self.pieces: list = []
        self.names: dict = {}  # tool call id -> tool name: a result carries only the id
        self.fields = 0  # how many fields of the request hold a conversation
        openings = client_openings(data)
        for request in requests_in(data):
            self._request(request, openings)
            if self.room < 0:
                return
        if not self.messages:  # nothing this module knows a place for: what LiteLLM made of it
            for row in (inputs or {}).get("structured_messages") or []:
                if isinstance(row, dict):
                    self._chat(row, openings)
            self.pieces = []

    def _request(self, data: dict, openings: tuple) -> None:
        """All fields of a request that can hold a conversation, and the messages LiteLLM puts in where a model needs one."""
        for name in ("assistant_continue_message", "user_continue_message"):
            if isinstance(data.get(name), dict):
                self._chat(data[name], openings)
                self.fields += 1
        before = len(self.messages)
        self._documents(data)
        repeated = self._prompt(data)
        if data.get("questions") and data.get("state"):  # what a decision model is to judge (/v1/systemone)
            self._typed([(data, "state")] if isinstance(data["state"], str) else _other_places(data["state"], name="state"))
        self.fields += len(self.messages) > before
        for field, read in (("contents", self._google), ("input", self._responses), ("messages", lambda row: self._chat(row, openings))):
            if field == "messages" and repeated:
                continue
            before = len(self.messages)
            self._rows(data, field, read)
            if self.room < 0:
                return
            self.fields += len(self.messages) > before

    def _documents(self, data: dict) -> None:
        """What the model is to answer from (Cohere, vLLM): the application found it, nobody typed it. Each one is a piece of its own."""
        holder, keys = (data["documents"], range(len(data["documents"]))) if isinstance(data.get("documents"), list) else (data, ["documents"])
        for key in keys:
            document = holder[key] if isinstance(holder, list) else holder.get(key)

            def put(notice: str, at: Any = key, old: Any = document) -> list:
                holder[at] = _in_the_same_form(old, notice)
                return [(old if isinstance(old, str) else json.dumps(old), notice)]
            if document:
                self._result(None, "documents", _tool_output([document]), put)

    def _rows(self, holder: Any, key: Any, read: Any) -> None:
        """What stands in one place of a conversation: a message, a list of them, or a prompt as it is, in one string or several, which no
        coding agent sends."""
        value = holder[key] if isinstance(holder, list) else holder.get(key)
        if isinstance(value, str):
            self._typed([(holder, key)])
        elif isinstance(value, dict):
            read(value)
        elif isinstance(value, list) and value and all(isinstance(row, str) for row in value):  # sent all at once, not one after the other
            self._typed([(value, index) for index in range(len(value))])
        elif isinstance(value, list):
            for index in range(len(value)):
                self._rows(value, index, read)
                if self.room < 0:
                    return

    def _typed(self, places: list, repeated: Iterable = ()) -> None:
        """Texts that are one message of the user as they are. `repeated`: where one of them stands a second time."""
        text = "\n".join(holder[key] for holder, key in places)
        if places:
            self.messages.append({"role": "user", "content": text})
            self.pieces.append(Piece("user", "", text, lambda notice: _set_places([*places, *repeated], notice), group=1))

    def _calls(self, calls: list, text: str = "") -> None:
        """What the model said: its text, and the tools it asked for."""
        for call in calls:
            if _value(call, "id"):
                self.names[str(_value(call, "id"))] = str(_value(_called(call), "name") or "")
        if calls or text:
            self.messages.append({"role": "assistant", "content": text or None, **({"tool_calls": calls} if calls else {})})

    def _result(self, call_id: Any, name: Any, text: str, put: Any) -> None:
        """What a tool returned."""
        name = str(name or self.names.get(str(call_id)) or "")
        self.messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": text})
        self.pieces.append(Piece("tool", name, text, put))

    def _parts(self, content: Any) -> tuple[list, int]:
        """The tool calls among the parts of a message, and how many results of tools are. Those of every API are looked for in every message:
        LiteLLM passes parts it does not know on to some models. The results of tools Anthropic or Google runs itself, such as
        "web_search_tool_result", are in the model's messages."""
        calls: list = []
        results = 0
        for part in content if isinstance(content, list) else [content]:
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type") or "")
            call, result, ran = (part.get(name) or part.get(older) for name, older in (
                ("functionCall", "function_call"), ("functionResponse", "function_response"), ("codeExecutionResult", "code_execution_result")))
            if kind == "tool_use":
                calls.append({"id": part.get("id"), "name": part.get("name", ""), "arguments": part.get("input") or {}})
            elif kind in ("server_tool_use", "mcp_tool_use"):
                self.names[str(part.get("id"))] = str(part.get("name") or "")
            elif kind.endswith("tool_result"):
                results += 1
                name, output = self.names.get(str(part.get("tool_use_id"))) or kind[:-len("_tool_result")], part.get("content")
                if kind in ("tool_result", "mcp_tool_result") or isinstance(output, str):
                    self._result(part.get("tool_use_id"), name, _tool_output(output), lambda notice, at=part: _set_output(at, "content", notice))
                else:  # a tool that Anthropic ran: its API takes the result back in no other form, so the notice goes into the texts of it
                    places = _other_places(output, name="content")
                    self._result(part.get("tool_use_id"), name, "\n".join(holder[key] for holder, key in places if holder[key]),
                                 lambda notice, at=places: _set_places(at, notice))
            if isinstance(call, dict):
                calls.append({"id": call.get("id"), "name": call.get("name", ""), "arguments": call.get("args") or {}})
            if isinstance(result, dict):
                text, files = json.dumps(result.get("response"), ensure_ascii=False), _other_places(result.get("parts"))

                def put(notice: str, at: dict = result, old: str = text, names: list = files) -> list:
                    at["response"] = {"result": notice}
                    return [(old, notice), *_set_places(names, notice)]
                results += 1
                self._result(result.get("id"), result.get("name"), "\n".join([text, *(holder[key] for holder, key in files)]), put)
            if isinstance(ran, dict):  # code that Google ran itself
                results += 1
                self._result(None, "code_execution", _tool_output(ran.get("output")), lambda notice, at=ran: _set_output(at, "output", notice))
        return calls, results

    def _message(self, role: str, message: dict, field: str, calls: Any = (), openings: tuple = CLIENT_OPENINGS, step: bool = False) -> None:
        """A message: its tool calls and results, then its words. One with no words that brought a call or a result (`step` when that
        stood beside it) is a step of an agent and no prompt."""
        if role == "tool":
            self._result(message.get("tool_call_id"), message.get("name"), _tool_output(message.get(field)), lambda notice: _set_output(message, field, notice))
            return
        if role == "system":
            self.messages.append({"role": "system", "content": ""})
            return
        found, results = self._parts(message.get(field))
        calls = [*calls, *found]
        if role == "assistant":
            places = [(holder, key) for holder, key, _ in _message_places(message, field, OWN_PARTS)]
            if isinstance(message.get("refusal"), str):
                places.append((message, "refusal"))
            text = "\n".join(holder[key] for holder, key in places if holder[key])
            self._calls(calls, text)
            if text:
                self.pieces.append(Piece("assistant", "", text, lambda notice: _set_places(places, notice)))
            return
        self._calls(calls)
        turn = UserTurn(message, openings, field, self.room)
        self.room -= turn.work
        if turn.prompts or turn.client or not (calls or results or step):
            self.messages += turn.rows()
            self.pieces += turn.pieces()

    def _chat(self, message: dict, openings: tuple) -> None:
        """Chat Completions and Anthropic Messages, where the results of tools are parts of a user message."""
        calls = _items(message, "tool_calls") + ([message["function_call"]] if message.get("function_call") else [])
        self._message(_role(message), message, "content", calls, openings)

    def _responses(self, item: dict) -> None:
        """An item of the Responses API: a message (its content a string or input_text/output_text parts), a tool call, or what a tool
        returned. A tool the provider runs itself has both in one item. Google's Interactions API has items of the same kind."""
        kind = str(item.get("type") or "")
        if kind in OWN_ITEMS:
            if item.get("content"):
                self._message(_role(item) if item.get("role") else "assistant", item, "content")
            return
        call = _responses_call(item)
        self._calls([call] if call else [])
        name = item.get("name") or self.names.get(str(item.get("call_id")))
        if not name and kind not in ("function_call_output", "custom_tool_call_output", "function_result"):
            name = re.sub(r"_call(_output)?$", "", kind)
        # An output with nothing in it is a step of an agent all the same.
        results = [field for field in RESULT_FIELDS if item.get(field)] or (["output"] if kind.endswith("_output") and kind != "model_output" else [])
        for field in results:
            self._result(item.get("call_id") or item.get("id"), name, _tool_output(item.get(field)), lambda notice, at=field: _set_output(item, at, notice))
        words = next((field for field in ("content", "text", "reason") if item.get(field)), "")
        if words or item.get("role"):
            self._message("assistant" if kind == "model_output" else _role(item), item, words or "content", step=bool(call or results))

    def _google(self, item: dict) -> None:
        """Google generateContent. Parts are text, functionCall (the model asked for a tool) and functionResponse (the tool's result, in a
        user turn). The API also takes snake_case names, and one part instead of a list."""
        field = next((name for name in ("parts", "text", "content") if item.get(name)), "parts")
        self._message("assistant" if _role(item) == "assistant" else "user", item, field)

    def _prompt(self, data: dict) -> bool:
        """/v1/completions and image prompts, one or a list, with the text a completion is to be put in front of. In the Responses API
        `prompt` names a prompt stored at the provider, and holds the values for its variables. `prompt_variables` are those of a prompt
        LiteLLM keeps, often with the user's words among them. Returns whether `messages` holds the same text and nothing else, as LiteLLM
        writes it for an image: that is one text and one check, and what happens to it happens in both places."""
        prompt, rows = data.get("prompt"), data.get("messages")
        repeated = isinstance(prompt, str) and rows == [{"role": "user", "content": prompt}]
        places: list = []
        for values in (data.get("prompt_variables"), prompt.get("variables") if isinstance(prompt, dict) else None):
            for name in values if isinstance(values, dict) else ():
                places += [(holder, key) for holder, key, _ in _message_places(values, name)]
        if isinstance(prompt, list):
            places += [(prompt, index) for index, value in enumerate(prompt) if isinstance(value, str)]
        elif isinstance(prompt, str):
            places.append((data, "prompt"))
        if prompt is not None and isinstance(data.get("suffix"), str):
            places.append((data, "suffix"))
        self._typed(places, [(rows[0], "content")] if repeated else [])
        return repeated


def request_messages(request_data: dict, inputs: Any) -> list:
    """The conversation of a request as the checks read it (Conversation)."""
    return Conversation(request_data, inputs).messages


def conversation_pieces(request_data: dict) -> list:
    """The pieces of a request's conversation, with their places in it (Conversation)."""
    return Conversation(request_data).pieces


def newest_user_texts(request_data: dict) -> list:
    """The texts of the newest user message, as they stand in the request now."""
    turn = next((piece.turn for piece in reversed(conversation_pieces(request_data)) if piece.kind in BARE_KINDS), None)
    return [row[0][row[1]] for row in turn.texts] if turn else []


def history_pieces(request_data: dict, conversation: Optional[Conversation] = None) -> list:
    """The pieces of a request's conversation without the new prompt itself (the user's newest words, in a request that
    brings a prompt): the prompt stage checks that, and a prompt sent again is checked again, never withheld unseen.
    Measured 2026-12-02: without this, a blocked prompt the same user sent again was swapped for the notice before its
    check, and the user got an answer instead of the block."""
    conversation = conversation or Conversation(request_data)
    pieces = [p for p in conversation.pieces if p.text.strip()]
    newest_turn = next((p.turn for p in reversed(pieces) if p.turn), None)
    for piece in pieces:
        piece.newest = piece.turn is not None and piece.turn is newest_turn
        if piece.group == BESIDE and not piece.newest:
            piece.group = 2
    if new_prompt_index(conversation.messages) >= 0:
        newest = max((index for index, p in enumerate(pieces) if p.kind == "user"), default=-1)
        pieces = [p for index, p in enumerate(pieces) if index != newest]
    return pieces


BARE_KINDS = ("user", "client")


def pack_pieces(pieces: list, limit: int) -> list:
    """Pieces in batches of at most `limit` characters of context; a longer piece is a batch of its own. Pieces of different groups
    never share one. Tool results and replies (group 0) go apart from the user's earlier words (1) and from what a client added (2),
    which are sent bare (batch_text). What stands beside the user's newest words goes apart from the rest (BESIDE), since the user can
    type a tag as well: a harmful request in one is found when it is checked on its own (20 times of 20, measured 2026-12-22). So does
    what Claude Code tells the model about itself (4, CLIENT_LISTS)."""
    batches: list = []
    for group in sorted({piece.group for piece in pieces}):
        current: list = []
        size = 0
        for piece in pieces:
            if piece.group != group:
                continue
            length = len(piece.line()) + 2
            if current and size + length > limit:
                batches.append(current)
                current, size = [], 0
            current.append(piece)
            size += length
        if current:
            batches.append(current)
    return batches


def batch_text(batch: list) -> str:
    """What a history check carries as content. User messages go as they were typed, with no label in front, so they get the verdict
    they would get as a prompt (measured 2026-12-22)."""
    if batch[0].kind in BARE_KINDS:
        return "\n\n".join(p.text for p in batch)
    return "\n".join(p.line() for p in batch)


def history_check_prompt(batch: list) -> str:
    """The UserPrompt of a history check: what the portal shows as its User Prompt. Plain words, so it never fires a
    guardrail on its own; the content travels in UserContext, where the portal shows it as Tool Output."""
    names = sorted({p.name or "result" for p in batch if p.kind == "tool"})
    if names and all(p.kind == "tool" for p in batch):
        return ("Tool results returned to the agent: " + ", ".join(names))[:200]
    if all(p.kind == "client" for p in batch):
        return "Context the client application added to the conversation"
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


def close_queue_route() -> int:
    """Remove /queue/chat/completions, an experiment LiteLLM still carries and does not document. It does what /v1/chat/completions does,
    without LiteLLM's guardrails (measured 2026-12-23, 1.83 to 1.114)."""
    from litellm.proxy.proxy_server import router

    return _remove_routes(lambda r: getattr(r, "path", "") == "/queue/chat/completions", router)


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
        self.blocked: OrderedDict[str, float] = OrderedDict()  # the scopes in which something is blocked
        self.inflight: dict[tuple[int, str], asyncio.Future] = {}

    @staticmethod
    def key(scope: str, text: str) -> str:
        return hashlib.sha256((scope + "\x00" + text.strip()).encode("utf-8", "replace")).hexdigest()

    def get(self, scope: str, text: str) -> Optional[Verdict]:
        key = self.key(scope, text)
        item = self.items.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self.items.pop(key, None)
            return None
        return Verdict(item[1], item[2])

    def put(self, scope: str, text: str, blocked: bool, event_id: str = "") -> None:
        key = self.key(scope, text)
        current = self.items.get(key)
        if current and current[1] and not blocked and current[0] > time.monotonic():
            return  # an allow never replaces a block that is still in force (a vouch from a check that carried the notice)
        self.items[key] = (time.monotonic() + (self.blocked_ttl if blocked else self.allowed_ttl), blocked, event_id)
        self.items.move_to_end(key)
        while len(self.items) > self.max_entries:
            self.items.popitem(last=False)
        if blocked:
            self.blocked[scope] = time.monotonic() + self.blocked_ttl
            self.blocked.move_to_end(scope)
            while len(self.blocked) > self.max_entries:
                self.blocked.popitem(last=False)

    def any_blocked(self, scope: str) -> bool:
        return self.blocked.get(scope, 0) > time.monotonic()


class RequestChecks:
    """What all checks of one request share."""

    __slots__ = ("data", "inputs", "run", "plain_error", "scope", "slots", "searched")

    def __init__(self, data: dict, inputs: Any, run: str, plain_error: bool, scope: str) -> None:
        self.data, self.inputs, self.run, self.plain_error, self.scope = data, inputs, run, plain_error, scope
        self.slots = asyncio.Semaphore(HISTORY_CHECKS_AT_ONCE)
        self.searched = 0  # the checks made so far to find what is blocked in text a client added (CLIENT_CHECKS)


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
        return "2\x00" + session + "\x00" + hashlib.sha256(prompt.encode("utf-8", "replace")).hexdigest()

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
        while True:
            cached = self.get(key)
            if cached is not None:
                return cached, "cache"
            pending = self.inflight.get(key)
            if pending is None:
                break
            verdict = await asyncio.shield(pending)
            if verdict is not None:
                return verdict, "shared"
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.inflight[key] = future
        try:
            verdict, source = await self._resolve_across_workers(key, check)
        except InspectionError as error:
            future.set_exception(error)
            future.exception()  # mark retrieved when nobody else is waiting
            raise
        except BaseException:  # the client of this request went away: a request that waits for the answer asks itself
            future.set_result(None)
            raise
        finally:
            self.inflight.pop(key, None)
        self.put(key, *verdict)
        future.set_result(verdict)
        return verdict, source

    def _paths(self, key: str) -> tuple[str, str]:
        name = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:40]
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


_PARTIAL_VALUES = ("stringValue", "string_value", "numberValue", "number_value", "boolValue", "bool_value")


def _google_calls(chunks: list) -> list:
    """The calls in Google's answers, one or the chunks of a stream. A stream can bring the arguments of a call in pieces (partialArgs),
    in parts with no name after the one that names it. They are joined under their paths, as LiteLLM does it."""
    calls: list = []
    latest: dict = {}  # the call each candidate is writing
    for chunk in chunks:
        for position, candidate in enumerate(_items(chunk, "candidates")):
            number = str(_value(candidate, "index") or position)
            for part in _items(_value(candidate, "content"), "parts"):
                call = _value(part, "functionCall") or _value(part, "function_call")
                if call is None:
                    continue
                args = _value(call, "args") or {}
                if _value(call, "name") or number not in latest:
                    latest[number] = {"id": _value(call, "id"), "name": _value(call, "name"), "arguments": dict(args) if isinstance(args, dict) else args}
                    calls.append(latest[number])
                known = latest[number]["arguments"]
                if isinstance(known, dict) and isinstance(args, dict):
                    if any(known.get(key, value) != value for key, value in args.items()):
                        calls.append({**latest[number], "arguments": dict(known)})  # what was said first stays a call
                    known.update(args)
                for piece in _items(call, "partialArgs") or _items(call, "partial_args"):
                    path = str(_value(piece, "jsonPath") or _value(piece, "json_path") or "").replace("$.", "", 1)
                    value = next((found for found in (_value(piece, name) for name in _PARTIAL_VALUES) if found is not None), None)
                    if isinstance(known, dict):
                        known[path] = known[path] + value if isinstance(known.get(path), str) and isinstance(value, str) else value
    return calls


# The built-in tools of the Responses API that the client runs: the tool's name, and the field with what it is to do.
BUILT_IN_CALLS = {"shell_call": ("shell", "action"), "local_shell_call": ("local_shell", "action"), "apply_patch_call": ("apply_patch", "operation"),
                  "computer_call": ("computer", "action")}


def _responses_call(item: Any) -> Optional[dict]:
    """A tool call in the Responses API that the client runs, or lets the provider run (mcp_approval_request): with JSON arguments, with free
    text ("custom_tool_call"), or of a built-in tool."""
    kind = str(_value(item, "type"))
    if kind in BUILT_IN_CALLS:
        name, field = BUILT_IN_CALLS[kind]
        arguments = _plain(_value(item, field))
        steps = _value(item, "actions") or []  # newer versions of the computer tool send several at once
        steps = [_plain(step) for step in (steps if isinstance(steps, list) else [steps])]
        if steps:
            arguments = [arguments, *steps] if arguments else steps
    elif kind in ("function_call", "custom_tool_call", "mcp_approval_request"):
        name, arguments = _value(item, "name"), _value(item, "input" if kind == "custom_tool_call" else "arguments")
    else:
        return None
    return {"type": kind, "id": _value(item, "call_id") or _value(item, "id"), "name": name, "arguments": arguments}


def _plain(value: Any) -> Any:
    return value.model_dump(exclude_none=True) if hasattr(value, "model_dump") else value


def _calls_in_answer(answer: Any) -> list:
    """Tool calls in a finished answer of Chat Completions, the Responses API or Anthropic Messages."""
    calls: list = []
    if answer is None:
        return calls
    for choice in map(_fields, _items(answer, "choices")):
        message = _value(choice, "message")
        calls.extend(_items(message, "tool_calls"))
        older = _value(message, "function_call")
        if _value(older, "name") or _value(older, "arguments"):
            calls.append({"type": "older", "name": _value(older, "name"), "arguments": _value(older, "arguments")})
    calls.extend(filter(None, map(_responses_call, _items(answer, "output"))))
    for block in _items(answer, "content"):
        if _value(block, "type") == "tool_use":
            calls.append({"type": "tool_use", "id": _value(block, "id"), "name": _value(block, "name"), "arguments": _value(block, "input") or {}})
    return calls


def tool_calls_in_response(response: Any) -> list:
    """Tool calls in a finished response: Chat Completions, Responses API, Anthropic Messages or Google."""
    return _calls_in_answer(response) + _google_calls([response])


def _raw_events(chunks: list) -> list:
    """The events in the raw frames of a held stream, which can be split anywhere."""
    raw = [chunk.encode("utf-8", "replace") if isinstance(chunk, str) else chunk for chunk in chunks if isinstance(chunk, (bytes, bytearray, str))]
    return _sse_events(b"".join(raw).decode("utf-8", "replace"))


def _sse_events(raw: str) -> list:
    """The JSON events of a raw stream: server-sent frames, the JSON array Google sends without ?alt=sse, or one whole answer, which some
    models send although a stream was asked for. Only these three end a line there: a JSON text can hold other line separators as they
    are, and str.splitlines() cuts at those too."""
    stripped = raw.strip()
    if stripped.startswith(("[", "{")):
        try:
            events = json.loads(stripped)
            return events if isinstance(events, list) else [events]
        except ValueError:
            pass
    events = []
    for line in re.split(r"\r\n|\n|\r", raw):
        text = line[5:].strip() if line.startswith("data:") else ""
        if text.startswith("{"):
            try:
                events.append(json.loads(text))
            except ValueError:
                continue
    return events


# The Responses API sends the text of a call in pieces, between the event that opens the item and the one that ends it.
_ITEM_PIECES = {"response.function_call_arguments": "arguments", "response.custom_tool_call_input": "input"}


def _complete(arguments: Any) -> bool:
    """Whether the arguments of a call are all there: none, an object, or a whole JSON text."""
    if arguments and isinstance(arguments, str):
        try:
            json.loads(arguments)
        except (ValueError, RecursionError):
            return False
    return True


def _in_pieces(kind: str = "function") -> dict:
    """A call that a stream brings in pieces: what the event that opens it says already, the pieces, and the whole text at its end."""
    return {"type": kind, "id": None, "name": "", "opened": "", "arguments": "", "ends": []}


def _written(entry: dict) -> list:
    """A call that came in pieces, once for each text a client may take. The opening event mostly says nothing, or the whole text too (LiteLLM
    sends it so for a chat model on the Responses API). Only where neither it nor the pieces are complete do the two make one text."""
    opened, pieces, ends = entry["opened"], entry["arguments"], entry["ends"]
    if opened and pieces and not (opened in ends or pieces in ends or _complete(opened) or _complete(pieces)):
        opened, pieces = "", opened + pieces
    if opened == "{}" or not _complete(opened):  # it says nothing yet, or half a command, which can look worse than the whole one
        opened = "" if any(opened == "{}" or (isinstance(text, str) and text.startswith(opened)) for text in (*ends, pieces) if text) else opened
    if ends and entry["type"] in BUILT_IN_CALLS:
        opened = ""  # what a built-in tool is to do may be there only in part when its item opens
    return [{**entry, "arguments": text} for text in (*ends, pieces, opened) if text] or [entry]


def tool_calls_in_stream(chunks: list) -> list:
    """Tool calls assembled from a held stream, each one once. The Chat Completions and Responses routes yield objects; the Anthropic and
    Google routes can yield raw frames, split anywhere, so those are joined first. A call is read wherever a client may take it from: in
    pieces, in an event of its own, or in a whole answer, which the first or the last event of a stream can hold too. A provider may
    leave out any of them (measured 2026-12-23: LiteLLM 1.106 and later hands a guardrail only the calls of the last event)."""
    events = [c for c in chunks if not isinstance(c, (bytes, bytearray, str))] + _raw_events(chunks)
    whole: list = []
    latest: dict = {}  # the call that is being written, by its place in the answer
    pieces: list = []

    def grow(place: str, kind: Any, call_id: Any, name: Any, arguments: Any) -> None:
        entry = latest.get(place)
        # Some models give every call the index 0, and a new id. The new id begins a new call only when the one before it is complete.
        new_id = entry is not None and name and call_id and entry["id"] and call_id != entry["id"]
        if entry is None or (new_id and (entry["type"] == "custom" or _complete(entry["arguments"]))):
            entry = latest[place] = _in_pieces()
            pieces.append(entry)
        entry.update({field: value for field, value in (("type", kind), ("id", call_id), ("name", name)) if value})
        if arguments:
            entry["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)

    def item_event(chunk: Any, event: str, step: str) -> None:
        """The Responses API: an item opens, its text comes in pieces, and it comes whole at its end. Some models give all their items the
        same number, so an item is known by its id first, and what one of them said is never written over by another."""
        item, number = _value(chunk, "item"), _value(chunk, "output_index")
        ids = [name for name in (_value(item, "id"), _value(chunk, "item_id")) if name]
        places = [f"item/{name}/{number}" for name in ids] + [f"item/{name}" for name in ids] + [f"output/{number}"]
        entry = next(filter(None, map(latest.get, places)), None)
        call = _responses_call(item) if event == "response.output_item" else None
        if event in _ITEM_PIECES:
            if entry is None:  # nothing opened it
                entry = _in_pieces("function_call")
                pieces.append(entry)
                latest.update(dict.fromkeys(places, entry))
            entry["name"] = entry["name"] or _value(chunk, "name")
            text = _value(chunk, "delta") if step == "delta" else _value(chunk, _ITEM_PIECES[event])
            if isinstance(text, str) and step == "delta":
                entry["arguments"] += text
            elif text:
                entry["ends"].append(text)
        elif call and step == "done":
            if entry is None or (entry["name"] and call["name"] and entry["name"] != call["name"]):
                whole.append(call)
            else:
                entry.update(type=call["type"], id=call["id"], name=entry["name"] or call["name"])
                entry["ends"].extend([call["arguments"]] if call["arguments"] else [])
            for place in places:
                if latest.get(place) is entry:
                    latest.pop(place, None)
        elif call:
            entry = {**_in_pieces(), **call, "opened": call["arguments"], "arguments": ""}
            pieces.append(entry)
            latest.update(dict.fromkeys(places, entry))

    for chunk in map(_fields, events):
        kind = _value(chunk, "type")
        kind = kind if isinstance(kind, str) else ""
        for answer in (chunk, _value(chunk, "message"), _value(chunk, "response")):
            whole.extend(_calls_in_answer(answer))
        for choice in map(_fields, _items(chunk, "choices")):  # Chat Completions
            delta, number = _value(choice, "delta"), _value(choice, "index") or 0
            for part in map(_fields, _items(delta, "tool_calls")):
                custom, place = _value(part, "custom"), f"{number}/{_value(part, 'index') or 0}"
                if custom is not None:
                    grow(place, "custom", _value(part, "id"), _value(custom, "name"), _value(custom, "input"))
                    continue
                function = _value(part, "function")
                grow(place, _value(part, "type"), _value(part, "id"), _value(function, "name"), _value(function, "arguments"))
            older = _value(delta, "function_call")
            if older is not None:
                grow(f"{number}/older", "older", None, _value(older, "name"), _value(older, "arguments"))
        if kind.startswith("response."):
            item_event(chunk, *kind.rpartition(".")[::2])
        # Anthropic: the block opens with the tool's name, the arguments follow as JSON fragments.
        block, delta, place = _value(chunk, "content_block"), _value(chunk, "delta"), f"block/{_value(chunk, 'index') or 0}"
        if kind == "content_block_start":
            latest.pop(place, None)  # a new block, whatever number it has
            if _value(block, "type") == "tool_use":
                grow(place, "tool_use", _value(block, "id"), _value(block, "name"), "")
                latest[place]["opened"] = _value(block, "input")
            else:  # a text, or a tool the provider runs itself: what follows is no call for the client
                latest[place] = _in_pieces()
        if kind == "content_block_delta" and _value(delta, "type") == "input_json_delta":
            grow(place, "", None, "", _value(delta, "partial_json"))
    once: dict = {}
    for call in whole + [call for entry in pieces for call in _written(entry)] + _google_calls(events):
        name, arguments = tool_call_parts(call)
        if name or arguments:
            once.setdefault((name, json.dumps(arguments, sort_keys=True, default=str)), call)
    return list(once.values())


def _set(obj: Any, name: str, value: Any) -> None:
    if isinstance(obj, dict):
        obj[name] = value
    else:
        setattr(obj, name, value)


def blocked_stream(chunks: list, message: str) -> Optional[list]:
    """A held stream replaced by a normal answer that carries the notice, in the stream's own format, with the tokens the model used where the
    stream told them. Raising here instead reaches the client as a 500 without the notice, which clients retry."""
    if not chunks:
        return None
    first = chunks[0]
    if isinstance(first, (bytes, bytearray, str)):  # Anthropic Messages, raw frames
        frames = _anthropic_notice_frames(_raw_events(chunks), message)
        return [frame if isinstance(first, str) else frame.encode() for frame in frames]
    usage = _last_usage(chunks)
    for chunk in chunks:  # Chat Completions: LiteLLM's own chunk object keeps each version's format
        for choice in _items(chunk, "choices"):
            delta = _value(choice, "delta")
            if delta is None:
                continue
            _set(delta, "role", "assistant")
            _set(delta, "content", message)
            _set(delta, "tool_calls", None)
            if _value(delta, "function_call") is not None:
                _set(delta, "function_call", None)
            _set(choice, "finish_reason", "stop")  # after "content_filter" opencode shows an error of its own below the notice
            _set(chunk, "choices", [choice])
            if usage is not None:
                _set(chunk, "usage", usage)
            return [chunk]
    for chunk in chunks:  # Responses API: the first event that carries the answer (LiteLLM leaves out events it cannot read)
        answer = _value(chunk, "response")
        if answer is not None:
            usage = _last_usage([_value(event, "response") for event in chunks])
            return _responses_notice_events(_value(answer, "id"), _value(answer, "model"), _value(answer, "created_at"), message, usage)
    return None


def _last_usage(chunks: list) -> Any:
    """The tokens the model used, as the last of these that tells them has them."""
    return next((found for found in (_value(chunk, "usage") for chunk in reversed(chunks)) if found is not None), None)


def _anthropic_notice_frames(events: list, message: str) -> list:
    def frame(kind: str, **data: Any) -> str:
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"
    begun = next((found for found in (_value(event, "message") for event in events) if isinstance(found, dict)), {})
    return [
        frame("message_start", message={"id": begun.get("id") or f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "content": [],
                                        "model": begun.get("model") or "", "stop_reason": None, "stop_sequence": None,
                                        "usage": begun.get("usage") or {"input_tokens": 0, "output_tokens": 0}}),
        frame("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        frame("content_block_delta", index=0, delta={"type": "text_delta", "text": message}),
        frame("content_block_stop", index=0),
        frame("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage=_last_usage(events) or {"output_tokens": 0}),
        frame("message_stop"),
    ]


def _responses_notice_events(response_id: Any, model: Any, created_at: Any, message: str, usage: Any) -> list:
    """In the object LiteLLM itself uses for an event it has no class for. Measured on 1.74 to 1.114: a dict goes out as
    Python's repr() on some versions, on 1.106 even one that writes itself as JSON, and text fails where a later layer calls chunk.get()."""
    from litellm.types.llms.openai import GenericEvent
    item_id = f"msg_{uuid.uuid4().hex}"
    part = {"type": "output_text", "text": message, "annotations": []}
    item = {"type": "message", "id": item_id, "status": "completed", "role": "assistant", "content": [part]}
    base = {"id": response_id, "object": "response", "model": model, "created_at": created_at}
    where = {"item_id": item_id, "output_index": 0, "content_index": 0}
    return [GenericEvent(**event) for event in (
        {"type": "response.created", "response": {**base, "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
        {"type": "response.content_part.added", **where, "part": {**part, "text": ""}},
        {"type": "response.output_text.delta", **where, "delta": message},
        {"type": "response.output_text.done", **where, "text": message},
        {"type": "response.content_part.done", **where, "part": part},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {**base, "status": "completed", "output": [item], **({"usage": _plain(usage)} if usage else {})}},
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
# Calls that carry no conversation for the guardrails: high-volume, and nothing answers them, or no more than the address of a document
# (OCR). Everything else is read, or reported as unknown.
NOT_A_CONVERSATION = frozenset({"embedding", "embeddings", "aembedding", "moderation", "amoderation", "rerank", "arerank", "ocr", "aocr"})
# The request LiteLLM is about to have checked, and the kind of its call.
_ANNOUNCED: ContextVar = ContextVar("radware_announced_call", default=(None, ""))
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
        # WITHHOLD-1: verdicts on pieces of conversations, and the history checks that run at the same time (HISTORY_CHECKS_IN_ALL).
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
        queue_route: Any = 0
        if not truthy(pick(allow_uninspected_routes, "allow_uninspected_routes", "", False)):
            try:
                if not google_routes_run_hooks():
                    closed_routes = close_google_routes()
                    verbose_proxy_logger.warning("Radware guardrail: this LiteLLM version runs no hooks on the Google routes, so they were closed (%s)",
                                                 closed_routes)
            except Exception as error:  # a version without those routes, or with another layout
                closed_routes = f"not checked: {type(error).__name__}"
            try:
                queue_route = close_queue_route()
                verbose_proxy_logger.info("Radware guardrail: closed /queue/chat/completions, where no guardrail runs (%s routes)", queue_route)
            except Exception as error:
                queue_route = f"not checked: {type(error).__name__}"
        self._log({"stage": "setup", "version": __version__, "pid": os.getpid(), "endpoint": self.radware_url,
                   "fallbackEndpoint": self.fallback_url, "endpointFile": self.endpoint_file,
                   "keySource": "file" if self.radware_api_key_file else ("value" if self.radware_api_key else "none"),
                   "keyPresent": bool(self._api_key()), "failMode": "open" if self.fail_open else "close",
                   "proxy": bool(self.proxy_url), "caFile": bool(self.ca_file),
                   "websocketRoutesRemoved": websocket_routes, "closedGoogleRoutes": closed_routes, "closedQueueRoute": queue_route,
                   "sharedVerdicts": bool(self.prompt_verdicts.shared_dir), "callScopedPrompts": self.call_scoped_prompts,
                   "interface": "unified" if UNIFIED_INTERFACE else "classic", "otherRoutes": self.other_routes})
        if not self._api_key():
            verbose_proxy_logger.warning("Radware guardrail: no API key found; every request will follow the fail mode")
        # Hold streamed responses until the post-call check passes, so a malicious tool call in
        # a stream is stopped before the client sees it.
        self.streaming_buffer_until_moderated = True

    @property
    def scan_raw_request(self) -> bool:
        return False

    @scan_raw_request.setter
    def scan_raw_request(self, wanted: Any) -> None:
        # LiteLLM 1.104 and later: with this option in config.yaml a guardrail works on a copy of the request. It could still stop one, but
        # what it withholds would reach the model all the same.
        if wanted:
            verbose_proxy_logger.warning("Radware guardrail: scan_raw_request is not used, LiteLLM would then send on what is withheld")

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
        # Half of a surrogate pair, which JSON can carry and UTF-8 cannot, would make every attempt fail: "?" goes in its place.
        body = json.loads(json.dumps(body, ensure_ascii=False).encode("utf-8", "replace"))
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
        # API below 1.106; on a streamed /v1/messages prompt one frame the Anthropic client cannot assemble. And a 500 for
        # an answer that is fetched later (GET /v1/responses/<id>, 2026-12-23), whose request has no conversation.
        passthrough = getattr(self, "raise_passthrough_exception", None)
        shape = _api_shape(request_data)
        if (self.block_as_error or plain_error or passthrough is None or shape == "google" or (shape == "other" and stage == "tool")
                or (request_data.get("stream") and not STREAMED_PASSTHROUGH_WORKS)
                or (shape == "responses" and not RESPONSES_PASSTHROUGH_WORKS)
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
                       use_cache: bool = True, blocked_before: bool = False) -> Optional[Verdict]:
        """One check: Radware's verdict (a KnownVerdict when an earlier check of the same prompt gave it), or None when Radware gave none
        and the fail mode is open. With the fail mode close a failure stops the request here, unless the check only asks which part of a
        text is blocked that Radware has blocked already (`blocked_before`): the caller withholds what is in question. `conversation`
        gives the check a ConversationID of its own."""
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
            if blocked_before:
                verbose_proxy_logger.warning("Radware %s inspection failed (%s) while looking for what is blocked: all in question is withheld", stage, reason)
                return None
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
        return (Verdict if meta.get("verdictSource", "radware") == "radware" else KnownVerdict)(blocked, event_id)

    async def _enforce(self, stage: str, fields: dict, request_data: dict, plain_error: bool = False,
                       sizes: Optional[dict] = None, run: str = "") -> None:
        verdict = await self._verdict(stage, fields, request_data, plain_error, sizes, run)
        if verdict and verdict.blocked:
            self._stop(stage, block_message(stage, verdict.event_id), request_data, verdict.event_id, plain_error)

    # -- WITHHOLD-1: blocked content in the history (see withheld_notice)

    def _context_of(self, messages: list, without_prompt: str = "") -> tuple[str, str]:
        """(whole conversation text, the newest context_chars of it), as tool checks carry it."""
        full = conversation_text(messages, without_prompt=without_prompt)
        return full, (full[-self.context_chars:] if len(full) > self.context_chars else full)

    def _context_before_prompt(self, messages: list) -> tuple[str, str]:
        """The same for a prompt check: what came before the new prompt. Without the text a client added, which has a check of its
        own (CLIENT-TEXT-1), so the two can run at the same time."""
        full = conversation_text(messages[:new_prompt_index(messages)], client_text=False)
        return full, (full[-self.context_chars:] if len(full) > self.context_chars else full)

    def _scope(self, request_data: dict) -> str:
        """Where content verdicts are kept: the session (a session header or LiteLLM's session), else the user. A session's
        first sight of a blocked piece is checked, so the portal records it for that session's user. Sub-agents share it: they carry
        the same project files. Not the agent run of RUN-1: a run has no id until its first tool call, so its prompt and its steps
        would be kept apart."""
        session = client_session(request_data, self.session_headers)
        return "s:" + session if session else "u:" + resolve_identity(request_data, self.user_fields, self.user_fallback)[0]

    def _history(self, request_data: dict, scope: str, conversation: Optional[Conversation] = None) -> list:
        """The pieces to check or withhold, each with the verdict known for it. With send_context off these are what a client added and
        the rest of the newest user message, where Claude Code puts a prompt that was stopped together with the next one. A request with
        more than one conversation in it (Conversation) is checked as a whole."""
        conversation = conversation or Conversation(request_data)
        pieces = [p for p in history_pieces(request_data, conversation)
                  if self.send_context or p.kind == "client" or p.newest or conversation.fields > 1]
        for piece in pieces:
            piece.verdict = self.content_verdicts.get(scope, piece.text)
        return pieces

    def _withhold(self, pieces: list, scope: str) -> list:
        """Writes the notice in place of each piece that is blocked, all those of one user message at once. Returns the (old, new)
        texts."""
        changed: list = []
        turns: dict = {}
        for piece in pieces:
            if piece.withheld or not piece.verdict or not piece.verdict.blocked:
                continue
            notice = withheld_notice(piece.kind, piece.verdict.event_id)
            if piece.kind == "tool" and piece.text.startswith(SKILL_STARTED):  # UserTurn knows the skill's text by these words
                notice = SKILL_STARTED + notice
            if piece.turn:
                turns.setdefault(id(piece.turn), (piece.turn, {}))[1].update(dict.fromkeys(piece.places, notice))
            else:
                changed.extend(piece.put(notice) or [])
            piece.withheld = True
            for text in (notice, json.dumps({"result": notice}, ensure_ascii=False)):  # our own notice needs no check
                self.content_verdicts.put(scope, text, False)
        for turn, notices in turns.values():
            changed.extend(turn.withhold(notices))
        return changed

    def reapply_withheld(self, request_data: dict) -> list:
        """The notices again, from verdicts already known, with no Radware call: for a hook that may run after LiteLLM
        wrote its own copy of the texts back into the request."""
        scope = self._scope(request_data)
        return self._withhold(self._history(request_data, scope), scope) if self.content_verdicts.any_blocked(scope) else []

    async def _protect_history(self, pieces: list, checks: RequestChecks) -> list:
        """Checks those of these pieces that have no verdict yet and withholds the blocked ones. Returns the (old, new) texts."""
        unknown = [piece for piece in pieces if piece.verdict is None]
        if not unknown:
            return []
        started = time.monotonic()
        await self._check_pieces(unknown, checks)
        changed = self._withhold(unknown, checks.scope)
        self._log({"stage": "history", "pieces": len(pieces), "checked": len(unknown),
                   "withheld": sum(1 for piece in pieces if piece.withheld), "ms": int((time.monotonic() - started) * 1000)})
        return changed

    async def _check_pieces(self, pieces: list, checks: RequestChecks) -> None:
        """Gives each piece its verdict, in as few checks as the context limit allows. Two requests that carry the same new piece at once
        share one check. Another request knows a verdict only when the search in its batch is over (_judge): two halves of an attack pass
        one by one."""
        loop = asyncio.get_running_loop()
        inflight = self.content_verdicts.inflight
        same: dict = {}
        for piece in pieces:
            same.setdefault((id(loop), ContentVerdicts.key(checks.scope, piece.text)), []).append(piece)
        waiting = {key: inflight[key] for key in same if key in inflight}
        mine = {key: loop.create_future() for key in same if key not in waiting}
        inflight.update(mine)
        try:
            await asyncio.gather(*(self._judge(batch, checks) for batch in pack_pieces([same[key][0] for key in mine], self.context_chars)))
        finally:
            for key, future in mine.items():
                inflight.pop(key, None)
                future.set_result(same[key][0].verdict)
        for key, future in waiting.items():
            same[key][0].verdict = await asyncio.shield(future)
        # The other request's check may have failed or been stopped: what is still unknown is checked here.
        rest = [same[key][0] for key in waiting if same[key][0].verdict is None]
        await asyncio.gather(*(self._judge(batch, checks) for batch in pack_pieces(rest, self.context_chars)))
        for first, *others in same.values():
            for piece in others:
                piece.verdict = first.verdict

    async def _judge(self, batch: list, checks: RequestChecks) -> None:
        """Gives every piece of a batch its verdict, and none when Radware gave none (fail mode open). What is let through was allowed by
        Radware in one check, all of it together: an attack cut into parts does not pass in one batch. In different batches it can: what
        goes in which one is up to pack_pieces."""
        verdict = await self._ask(batch, checks)
        if verdict is None:
            return
        final = await self._search(batch, verdict, checks) if verdict.blocked else True
        for piece in batch:
            piece.verdict = piece.verdict or Verdict(False)
            if final:
                self.content_verdicts.put(checks.scope, piece.text, *piece.verdict)

    async def _search(self, batch: list, verdict: Verdict, checks: RequestChecks) -> bool:
        """Finds what to withhold in a blocked batch, until Radware allows all that is left as a whole.

        First the pieces that are blocked by themselves, in as many parts as may be checked at once, since the user waits for each round.
        Then the rest is asked about as a whole, also when no piece was found: Radware blocked a harmless batch once and passed it from
        then on (measured 2026-12-22). When it is blocked, although none of its pieces is, the first piece goes with which the text up to
        it is blocked, such as the second half of an attack that was cut in two, and the rest is asked about again. After SEARCH_CUTS such
        pieces all that follows goes too. In text a client added, all that is in question goes after CLIENT_CHECKS checks.

        Returns False when an answer is missing. Then what is in question is withheld in this request, in either fail mode, since Radware
        did block it, and the next request asks again."""
        client = batch[0].kind == "client"

        def spent() -> bool:
            return client and checks.searched >= CLIENT_CHECKS

        async def answers(parts: list) -> list:
            checks.searched += len(parts) if client else 0
            return await asyncio.gather(*(self._ask(part, checks, True) for part in parts))

        async def by_themselves(part: list, found: Verdict) -> None:
            if len(part) == 1:
                part[0].verdict = found
            elif not spent():
                size = -(-len(part) // HISTORY_CHECKS_AT_ONCE)
                parts = [part[start:start + size] for start in range(0, len(part), size)]
                await asyncio.gather(*(by_themselves(some, answer) for some, answer in zip(parts, await answers(parts)) if answer and answer.blocked))

        def ends(low: int, high: int, count: int = HISTORY_CHECKS_AT_ONCE) -> list:  # up to `count` numbers after `low`, the last one `high`
            count = min(count, high - low)
            return [low + (high - low) * number // count for number in range(1, count + 1)]

        def withhold(pieces: list) -> None:
            for piece in pieces:
                piece.verdict = verdict

        await by_themselves(batch, verdict)
        rest = [piece for piece in batch if piece.verdict is None]
        passed, cuts, count = 0, 0, HISTORY_CHECKS_AT_ONCE if len(rest) == len(batch) else 1
        while passed < len(rest):  # rest[:passed] was allowed as a whole
            if spent():
                withhold(rest[passed:])
                return True
            low, high = passed, len(rest)
            tried = ends(low, high, count)
            found = await answers([rest[:end] for end in tried])
            if found[-1] and not found[-1].blocked:
                return True
            while None not in found:
                for end, answer in zip(tried, found):
                    if answer.blocked:
                        high, verdict = end, answer
                        break
                    low = end
                if high - low < 2:
                    break
                tried = ends(low, high - 1)
                found = await answers([rest[:end] for end in tried])
            if None in found:
                withhold(rest[passed:])
                return False
            cuts += 1
            high = len(rest) if cuts == SEARCH_CUTS else high
            withhold(rest[low:high])
            del rest[low:high]
            passed, count = low, HISTORY_CHECKS_AT_ONCE
        return True

    async def _ask(self, pieces: list, checks: RequestChecks, blocked_before: bool = False) -> Optional[Verdict]:
        """Radware's verdict on these pieces together. A text longer than the limit goes in overlapping parts, and is blocked when one of
        them is. None when an answer is missing."""
        text = batch_text(pieces)
        limit = max(2000, self.context_chars)
        parts = [text[start:start + limit] for start in range(0, max(1, len(text) - 500), limit - 500)] if len(text) > limit else [text]
        verdicts = await asyncio.gather(*(self._ask_history(part, pieces, checks, blocked_before) for part in parts))
        return next((verdict for verdict in verdicts if verdict and verdict.blocked), None if None in verdicts else Verdict(False))

    async def _ask_history(self, context: str, batch: list, checks: RequestChecks, blocked_before: bool = False) -> Optional[Verdict]:
        """A history check: plain words as UserPrompt, the pieces as UserContext, in a conversation of its own so it never
        mixes with the session's steps that Behavioral Protection reads."""
        slots = self._history_slots.setdefault(id(asyncio.get_running_loop()), asyncio.Semaphore(HISTORY_CHECKS_IN_ALL))
        prompt = history_check_prompt(batch)
        session = resolve_session(checks.data, self.session_headers, checks.run)
        sizes = {"conversationChars": len(context), "contextChars": len(context), "promptChars": len(prompt), "pieces": len(batch)}
        async with checks.slots, slots:
            return await self._verdict("history", {"UserPrompt": prompt, "UserContext": context}, checks.data, checks.plain_error,
                                       sizes, checks.run, conversation=f"{session}~h{uuid.uuid4().hex[:8]}", blocked_before=blocked_before)

    async def _check_prompt(self, prompt: str, before: tuple, pieces: list, checks: RequestChecks) -> list:
        """The prompt stage. `before` is the conversation before the prompt (_context_before_prompt). WITHHOLD-1: when the check is blocked
        and carried history, the prompt is asked about alone; if Radware allows it alone, the block came from the history, so the pieces it
        carried are checked, the blocked ones withheld, and the prompt checked again with the notice in their place."""
        changed: list = []
        pieces = [piece for piece in pieces if piece.kind != "client"]
        session = resolve_session(checks.data, self.session_headers, checks.run)
        settled = True
        attempt = 1
        while True:
            full, context = before if self.send_context else (before[0], "")
            fields = {"UserPrompt": prompt, **({"UserContext": context} if context else {})}
            sizes = {"conversationChars": len(full), "contextChars": len(context), "promptChars": len(prompt)}
            verdict = await self._verdict("prompt", fields, checks.data, checks.plain_error, sizes, checks.run, use_cache=attempt == 1)
            if verdict is None:  # no verdict, fail mode open
                return changed
            if not (verdict.blocked and attempt == 1 and context):
                break
            if self.content_verdicts.get(checks.scope, prompt) == verdict:
                break  # this very verdict stood before: the client repeats a stopped request (Claude Code does so 3 times)
            alone = await self._verdict("prompt", {"UserPrompt": prompt}, checks.data, checks.plain_error,
                                        {"conversationChars": 0, "contextChars": 0, "promptChars": len(prompt)}, checks.run,
                                        conversation=f"{session}~p{uuid.uuid4().hex[:8]}")
            if alone is None:  # no answer, fail mode open: this request is stopped, and the next one asks again
                settled = False
                break
            if alone.blocked:
                break  # the prompt itself
            suspects = [piece for piece in pieces if not piece.withheld and piece.line() in context]
            for piece in suspects:
                piece.verdict = None
            if suspects:
                await self._check_pieces(suspects, checks)
            found = self._withhold(suspects, checks.scope)
            self._log({"stage": "history-blocked-prompt", "suspects": len(suspects), "withheld": len(found), "eventId": verdict.event_id})
            if not found:
                break  # nothing in the history is blocked alone: the block stands
            changed += found
            before = self._context_before_prompt(request_messages(checks.data, checks.inputs))
            attempt = 2
        if attempt == 2:
            self.prompt_verdicts.replace(PromptVerdicts.key(session, prompt), *verdict)
        if verdict.blocked:
            if settled:  # The client keeps a blocked prompt in its history: later requests withhold it.
                self.content_verdicts.put(checks.scope, prompt, *verdict)
            self._stop("prompt", block_message("prompt", verdict.event_id), checks.data, verdict.event_id, checks.plain_error)
            return changed
        self.content_verdicts.put(checks.scope, prompt, False)
        if not isinstance(verdict, KnownVerdict):  # what this check carried and Radware allowed needs no check of its own
            for piece in pieces:
                if piece.verdict is None and piece.line() in context:
                    piece.verdict = Verdict(False)
                    self.content_verdicts.put(checks.scope, piece.text, False)
        return changed + await self._protect_history(pieces, checks)

    # -- LiteLLM entry points. The core; which methods expose it depends on the LiteLLM version.

    async def _inspect_call(self, inputs: dict, request_data: dict, input_type: str, call_type: Any = None, plain_error: bool = False) -> list:
        """Returns the (old, new) texts of what was withheld, for LiteLLM's own write-back (see _apply_unified)."""
        conversation = Conversation(request_data, inputs)
        messages = conversation.messages
        api = _api_shape(request_data)
        run = ""
        if self.group_runs:
            run = run_session(messages, inputs.get("tool_calls") if input_type != "request" else None,
                              resolve_identity(request_data, self.user_fields, self.user_fallback)[0])
        if self.diagnostics_payload:
            self._log({"stage": "hook", "inputType": input_type, "api": api,
                       "stream": request_data.get("stream"), "toolCalls": len(inputs.get("tool_calls") or [])})

        if input_type == "request":
            texts = [text for text in inputs.get("texts") or [] if isinstance(text, str) and text.strip()]
            if texts and messages:
                # The texts of a request stand in it. Only LiteLLM's own page to try a guardrail sends one text and, if the caller likes, the
                # conversation before it, and nothing else: no model, and LiteLLM notes no kind of call. Its last question can be that text.
                before, tried = _items(request_data, "messages"), not call_type and "model" not in request_data
                said = set(_strings(before if len(texts) > 1 else before[-1:] if last_role(messages) == "user" else ()))
                texts, plain_error = [text for text in texts if tried and text not in said], plain_error or tried
            if texts:
                # A text with no request around it: typed in a realtime session, or on that page.
                asked = {**request_data, "messages": [*_items(request_data, "messages"), "\n".join(texts)]}
                return await self._inspect_call({}, with_key_identity(asked, request_data.get("user_api_key_dict")), input_type, call_type, plain_error=True)
            if not messages:
                # Not a conversation this module can read: said out loud, by its field names only.
                self._log({"stage": "unknown-format", "callType": call_type, "api": api,
                           "keys": sorted(k for k in request_data if k not in INTERNAL_REQUEST_KEYS)[:20]})
                return []
            prompt = latest_user_prompt(messages) if new_prompt_index(messages) >= 0 else ""
            checks = RequestChecks(request_data, inputs, run, plain_error, self._scope(request_data))
            # WITHHOLD-1: each piece of the conversation is checked once, when it first reaches the gateway; a blocked
            # piece is withheld from the model and from later checks, in this request and in every later one.
            pieces = self._history(request_data, checks.scope, conversation)
            changed = self._withhold(pieces, checks.scope)
            if changed:
                self._log({"stage": "history", "pieces": len(pieces), "checked": 0, "withheld": sum(1 for p in pieces if p.withheld)})
                messages = request_messages(request_data, inputs)
            # Only a new user prompt is a prompt-stage event. Agent steps that carry tool results are judged through
            # their history check and the tool calls they lead to.
            if not prompt:
                changed += await self._protect_history(pieces, checks)
                self._log({"stage": "prompt-skipped", "lastRole": last_role(messages),
                           "roles": [m.get("role") for m in messages[-4:] if isinstance(m, dict)],
                           "api": api})
                return changed
            # The model's own replies that the prompt check carries in its context are left to that check: in a running session they are
            # the only new pieces, so a prompt costs no extra check. Tool results and earlier prompts this process does not know (after an
            # upgrade or a restart) are checked first, so a prompt check never carries a piece that is still to be found blocked (measured
            # 2026-12-02: otherwise the portal shows the user's "hi" blocked once before the session recovers).
            before = self._context_before_prompt(messages)
            found = await self._protect_history([p for p in pieces if p.verdict is None and p.kind != "client"
                                                 and not (p.kind == "assistant" and self.send_context and p.line() in before[1])], checks)
            if found:
                changed += found
                before = self._context_before_prompt(request_messages(request_data, inputs))
            # CLIENT-TEXT-1: a new chat brings the prompt and the project's instructions together; neither check waits for the other.
            for found in await asyncio.gather(self._check_prompt(prompt, before, pieces, checks),
                                              self._protect_history([p for p in pieces if p.kind == "client"], checks)):
                changed += found
            return changed

        # Response: each tool call the model asks for, before the caller runs it. The context carries the notice in place
        # of withheld content, whatever request object LiteLLM hands this hook.
        if self.reapply_withheld(request_data):
            messages = request_messages(request_data, inputs)
        tools = request_tools(request_data, inputs)
        prompt = latest_user_prompt(messages)
        # The latest user message travels as UserPrompt; the context carries the rest.
        full, context = self._context_of(messages, without_prompt=prompt)
        calls = [tool_call_parts(call) for call in inputs.get("tool_calls") or []]
        known = [args for name, args in calls if name]
        for name, args in calls:
            if not name:  # a piece of a call whose name this module could not read: checked all the same
                if not args or args in known:
                    continue
                name = UNNAMED_TOOL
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
        # What the call is for, as LiteLLM notes it itself, and never by the address of the request, part of which can be the client's own
        # words. A call to rerank and the texts LiteLLM itself turns into vectors have no such note (measured 2026-12-23, 1.83 to 1.114):
        # there it is what LiteLLM told OtherRoutes about the same request just before.
        announced, kind = _ANNOUNCED.get()
        call = str(getattr(logging_obj or request_data.get("litellm_logging_obj"), "call_type", None) or (kind if announced is request_data else ""))
        # The answers and the rest of the routes go through OtherRoutes, which sees them whole.
        if self.other_routes and (input_type != "request" or _api_shape(request_data) == "google" or call == "pass_through_endpoint"):
            return inputs
        if call in NOT_A_CONVERSATION:
            self._log({"stage": "not-inspected", "callType": call})
            return inputs
        changed = await self._inspect_call(inputs, request_data, input_type, call or None)
        # WITHHOLD-1: LiteLLM writes the texts it handed this method back into the request after it returns, so the
        # withheld texts are swapped there too; otherwise its write-back would put the blocked content back. A text with two
        # withheld paragraphs changed twice, so each change is followed to the last one.
        texts = inputs.get("texts") if isinstance(inputs, dict) else None
        if changed and isinstance(texts, list):
            swap = {old: new for old, new in changed if isinstance(old, str) and old != new}
            # The new prompt can have the words of an older message: when it was allowed, the last text with these words is left as it is.
            allowed = [text for text in newest_user_texts(request_data) if text in swap]
            for index in range(len(texts) - 1, -1, -1):
                text = texts[index]
                if text in allowed:
                    allowed.remove(text)
                    continue
                for _ in swap:
                    if not isinstance(text, str) or text not in swap:
                        break
                    text = swap[text]
                texts[index] = text
        return inputs

    # Classic hooks: the raw request and the raw response, on any route of any LiteLLM version.

    async def _classic_pre_call(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> Any:
        call = str(getattr(call_type, "value", call_type))
        if call in NOT_A_CONVERSATION:
            self._log({"stage": "not-inspected", "callType": call})
            return data
        await self._inspect_request(data, user_api_key_dict, call, plain_error=call not in UNIFIED_CALL_TYPES)
        return data

    async def _inspect_request(self, data: dict, user_api_key_dict: Any, call: str, plain_error: bool) -> None:
        known = with_key_identity(data, user_api_key_dict)
        await self._inspect_call({}, known, "request", call_type=call, plain_error=plain_error)
        # A notice can stand in place of a whole field.
        data.update({field: value for field, value in known.items() if field in data and field != "metadata" and data[field] is not value})

    async def _classic_post_call(self, data: dict, user_api_key_dict: Any, response: Any) -> Any:
        calls = tool_calls_in_response(response)
        if calls:
            try:
                await self._inspect_call({"tool_calls": calls}, with_key_identity(data, user_api_key_dict), "response")
            except Exception as stop:
                if getattr(stop, "original_response", response) is None:
                    stop.original_response = response  # from 1.98 on LiteLLM reads there what the model used
                raise
        return response

    async def _classic_stream(self, user_api_key_dict: Any, response: Any, request_data: dict) -> Any:
        # Nothing reaches the client until the tool calls in the stream have been checked.
        chunks = [chunk async for chunk in response]
        calls = tool_calls_in_stream(chunks)
        try:
            if calls:
                await self._inspect_call({"tool_calls": calls}, with_key_identity(request_data, user_api_key_dict), "response", plain_error=True)
        except HTTPException as stop:
            detail = stop.detail if isinstance(stop.detail, dict) else {}
            replacement = None if self.block_as_error or _api_shape(request_data) == "google" else blocked_stream(chunks, str(detail.get("error")))
            if replacement is None:
                raise
            chunks = replacement
        for chunk in chunks:
            yield chunk


class OtherRoutes(CustomLogger):
    """Every answer, and the routes apply_guardrail does not cover, on LiteLLM versions that use it.

    apply_guardrail only runs where LiteLLM has a translation for the route, with what that translation
    passes on. Measured 2026-11-02: the Google routes have none before 1.106; on 1.106 a tool-only response
    never reaches it, and the Interactions API and pass-through routes get no response stage at all. Measured
    2026-12-23 on ten versions: which tool calls of an answer it is given depends on the version, the kind of the
    call, the event it stands in and the request's own `stream` value. A plain callback sees the raw request
    and response on every route, so the module reads those itself.
    """

    def __init__(self, guardrail: RadwareAgenticGuardrail) -> None:
        super().__init__()
        self.guardrail = guardrail
        self.unified_call_types = _unified_call_types_here()

    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> Any:
        call = str(getattr(call_type, "value", call_type))
        if call == "apply_guardrail":  # LiteLLM's own page to try a guardrail, which hands it the text after this
            return data
        _ANNOUNCED.set((data, call))
        if call not in self.unified_call_types or _api_shape(data) == "google":
            await self.guardrail._classic_pre_call(user_api_key_dict, cache, data, call_type)
        elif not _litellm_sees_text(data, call):  # apply_guardrail may not even be called (what it asks again after this is already known)
            await self.guardrail._inspect_request(data, user_api_key_dict, call, plain_error=True)
        else:
            # WITHHOLD-1: whether this hook runs before or after the guardrail's own, the request leaves with the notice in
            # place of content already known to be blocked.
            self.guardrail.reapply_withheld(data)
        return data

    async def async_post_call_success_hook(self, data: dict, user_api_key_dict: Any, response: Any) -> Any:
        return await self.guardrail._classic_post_call(data, user_api_key_dict, response)

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict: Any, response: Any, request_data: dict) -> Any:
        async for chunk in self.guardrail._classic_stream(user_api_key_dict, response, request_data):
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
