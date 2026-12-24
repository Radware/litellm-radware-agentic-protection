# Changelog

## [0.5.3] - 2026-12-24

For gateways that serve **Claude Code** or another coding agent. The module now tells what the user typed from what the
coding agent added to the conversation. Up to 0.5.2 it read both as the user's prompt, and Radware stopped harmless work.

**To upgrade** an installation made with the installer, download the new `install.sh` and run it again (customer
guide, section 6, "Upgrade the protection"). It keeps the key, the fail mode and the endpoint. A hand-made
installation: replace `radware_agentic_guardrail.py`, then recreate the gateway (section 9).

### Fixed
- **Claude Code works behind the gateway.** It writes text of its own into the user's messages: the project's
  `CLAUDE.md`, reminders, the text of commands and skills. What the user typed is now the prompt, checked on its own and
  shown in the portal as typed. What Claude Code added is checked once per session, apart from the prompt. A paragraph
  that Radware blocks is withheld from the model, as a blocked tool result is since 0.5.1, and the work goes on.
- **The first prompt of a chat gets its prompt check** when the request ends with a system message, as it does with
  Claude Code and newer models. Before, such a request counted as a step of an agent.
- **A stopped prompt no longer stops the prompts after it.** Claude Code puts a prompt that got no answer and the next
  one into the same message. They are now read as two prompts.
- **Earlier user messages are checked as they were typed**, with no label in front of them, so they get the verdict they
  would get as a prompt.
- **Fewer texts are withheld when Radware blocks several together** and none of them alone. Before, all of them went. Now
  Radware is asked again, and only the text goes that completes what it blocks, such as the second half of an attack that
  was cut in two. What stays was allowed as a whole.
- **Pictures that a tool returns are no longer sent as text** (Responses API, for example Codex). One picture of 900 x 600
  points cost 74 checks and kept the user waiting for 49 seconds.
- **More kinds of tool calls are checked:** the built-in shell, patch and computer tools of the Responses API, a request to
  approve a call to an MCP server, tools that take free text (type `custom`), the older `function_call` of the chat API,
  and a call that comes without a name.
  LiteLLM does not hand all of these to guardrails, and which ones changes with the version. So the module now reads
  every answer itself, streamed or not, also one that is fetched later.
- **What the model provider's own tools returned is checked** when it comes back with the next request: web search and web
  pages, the code interpreter, file search and MCP servers that the provider calls. So are documents and search results
  that an application adds to a request. Before, they went to the model unchecked.
- **Tool results of clients that keep the conversation at the model provider** (`previous_response_id`) are checked on
  LiteLLM below 1.110 too. LiteLLM does not hand such a request to guardrails there.
- **Text in less usual places is checked as well:** a plain string in a list of parts, a single part in place of a list,
  a tool result that is an object, a message whose role the API does not know, a request that holds more than one
  conversation, and text in LiteLLM's own request fields, such as prompt variables.
- **How a call is checked depends on LiteLLM's own note of what it is for,** and no longer on the address or the fields of
  the request.
- **Text typed in a realtime session is checked** on LiteLLM 1.83 and later, and a text on LiteLLM's own page to try a
  guardrail gets Radware's verdict. LiteLLM hands both over without a request around them, and the module passed over them.
- **LiteLLM's option `scan_raw_request` has no effect on this guardrail** (LiteLLM 1.104 and later). With it, LiteLLM would send
  on to the model what the module withholds. The gateway's log says when the option is set.
- **When Radware stops answering while the module looks for the part of a text to withhold**, all that is still in question
  is withheld from that request, in either fail mode, and Radware is asked again with the next one.
- **Two requests that bring the same new text at the same moment** both wait until it is known what to withhold.

### Added
- **Claude Code's sessions and users in the portal.** Each Claude Code session is one session, and each sub-agent a
  conversation of its own. The user is the LiteLLM user that owns the key, else the key's alias. With neither, the name
  is `claude-code-` and eight characters that stay the same for one installation of Claude Code, in place of a long id
  that was different in every chat.
- The customer guide has a part on coding agents (section 13).

### Changed
- Text that Codex adds, such as `AGENTS.md`, is read the same way.
- **`/queue/chat/completions` is closed.** It is a second address of the chat API, on which LiteLLM runs no guardrail. Use
  `/v1/chat/completions`.
- On the routes that LiteLLM passes on as they are, such as `/anthropic/...`, the portal shows the owner of the LiteLLM key
  as the user, whatever the request says.
- `check` and `status` name more routes where LiteLLM runs no guardrail, such as `/v1/rag/query`.
- **A stopped streamed answer looks the same on every LiteLLM version.** On the chat API it ends with `finish_reason: stop`.
  On LiteLLM 1.106 and later it was `content_filter`, and opencode showed an error of its own below the notice. The answer
  also tells how many tokens the model used. On versions below 1.106 it said none.
- A client that repeats a stopped request, as Claude Code does, gets the same answer with no further check, so the
  portal shows one event and not one for each repeat.

## [0.5.2] - 2026-12-17

Includes 0.5.1, which was not released on its own (its entry is below in CHANGELOG.md): content that Radware blocks
in a conversation's history is withheld from the model in place of blocking every later step of the session, and
tool results are checked the first time they reach the gateway.

**To upgrade** an installation made with the installer, download the new `install.sh` and run it again (customer
guide, section 6, "Upgrade the protection"). It keeps the key, the fail mode and the endpoint. A hand-made
installation: replace `radware_agentic_guardrail.py` and `set-key.sh`, then recreate the gateway (section 9).

### Changed
- **The Radware key now travels only in the `Authorization: Bearer` header**, never in the request body. Radware
  counts a key in the body (`ApiKey`) as its old API and asks every integration to move off it. The module, the
  installer's key check and the hand-made kit's `set-key.sh` all send it this way. The installer's connectivity
  check sends no key at all. No setting changes: replace the files and restart the gateway.

### Fixed
- **Running the installer again now puts a change in force on a Docker Compose gateway.** A newer module, or another
  fail mode, reached the files but not the running gateway: Docker Compose kept the container, because its
  definition had not changed, so the gateway went on with the earlier module or fail mode until its next restart.
  The installer now recreates the gateway in that case.
- **A run again that stops before it finishes keeps the gateway's key in reach.** When a run that changed files was
  declined, was a `--dry-run`, or failed a check, the earlier files came back as new folders, and the running gateway,
  which mounts the folder, was left with an empty one: no key until its next restart, so every request was stopped
  (fail mode close) or went through unchecked (fail mode open). The files are now put back in place, and after a
  failure on a running gateway, the gateway is recreated with them.
- **Running the installer again keeps the Radware endpoint of the installation** (`--endpoint`), instead of checking
  the key on the default endpoint, where a key from another region does not work.

## [0.5.1] - 2026-12-02

### Fixed
- **A tool result that Radware blocks no longer blocks every later step of the session.** Before, the request that
  brought a tool result to the model was not checked, and every later check carried it in the conversation context.
  With a guardrail such as Credential & API Keys on Block and Report, a file with a password that an agent read
  reached the model unchecked, and then every prompt and tool call of the session was blocked, a user's "hi"
  included, because clients send the whole history to the model with every call.

### Added
- **Tool results are checked the first time they reach the gateway**, before the model gets them (one check per
  agent step that brings new tool results).
- **Blocked content is withheld, not the whole request.** A tool result, a user's message or a model reply that
  Radware blocks is replaced, in that request and in every later one of the session, by a notice with the Event ID.
  The model never gets the content, later checks carry the notice, and the session goes on. A session that already
  carries blocked content recovers on its next call after the upgrade.

### Changed
- Prompt verdicts kept by 0.5.0 and earlier are not reused, since some were judged with history that is now withheld.

## [0.5.0] - 2026-11-30

First public release. One version number for the module, the installer and the pre-check.

### Added
- **Agent runs without a session are grouped automatically** (`group_runs`, on by default). Radware's Behavioral
  Protection judges a tool call together with the earlier steps of the same conversation. When a client sends no
  session, the module now gives every step of one agent run the same conversation, known by the user, the run's
  first message and its first tool call. Measured through a gateway: a hijacked agent run was stopped 4 of 4 times
  with a session and 0 of 2 times without one before this change.
- The installer asks, during a first install, what happens when Radware cannot answer: stop the request
  (recommended) or let it through with a warning in the gateway log. `--fail-mode` still sets it without a question,
  and a re-run keeps the choice in force.
- Support for LiteLLM up to 1.111 (module unit tests and the gateway version matrix from 1.74.9 to 1.111.1).
- `manual/`: the hand-made kit for teams that manage the gateway configuration themselves: `settings.json` and
  `set-key.sh`, which finds the gateway that mounts its folder, checks a new key with Radware from inside the gateway
  before using it, and switches the Radware endpoint with `--endpoint` (no restart).
- Public documentation: customer guide, troubleshooting, fail mode, design, validation summary; CI.

### Changed
- **A timeout is no longer retried.** A Radware that does not answer now costs one `radware_timeout` (20 seconds by
  default) per check, not one per attempt. Quick failures (a refused connection, HTTP 429 or 5xx) are still retried.
- The default and only built-in Radware endpoint is `https://api-agentic-eu.radwarecloud.com`. `--endpoint URL` sets
  another one.
- A tool check's conversation context no longer repeats the prompt it already carries (from 0.4.5).
- Every 10 minutes the gateway log gets one summary line per check stage: counts, sizes, waits and failures, numbers
  only (from 0.4.5, `stats_minutes`).

## [0.4.x] - 2026-11-05 to 2026-11-18

Releases for customer proofs of concept, not published.

- Read-only pre-check (`radware-precheck.sh`) that writes a report before the installation day.
- `--persist-in FILE` for deployments that run Docker Compose with their own list of files.
- `api_base_file`: the Radware endpoint in a one-line file, read again when it changes.
- Rollback on Ctrl+C and a dropped SSH session, detection of a run that was killed, symbolic links resolved before
  backups, support file with both files and their differences.
- Every prompt check gets its own Radware conversation (`prompt_conversation_scope: call`), so a blocked prompt sent
  again is evaluated again.

## [0.3.0] - 2026-11-03

- Every API format on every LiteLLM version: OpenAI chat and Responses, Anthropic `/v1/messages`, Google
  `generateContent` and `streamGenerateContent`, pass-through routes (prompts).
- A block that every real client library can read; a plain HTTP 400 where LiteLLM cannot render one.
- A caller cannot switch the protection off per request.

## [0.2.0] - 2026-11-01

- One-command installer: finds the gateway (Docker Compose, `docker run`, Podman, Kubernetes, systemd, a process),
  checks everything, tries the change on a temporary copy, installs, proves it, and rolls back on any failure.

## [0.1.0] - 2026-10-28

- The LiteLLM guardrail module: prompts before the model, tool calls before the caller runs them.
