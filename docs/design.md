# Design and mode decision

How the LiteLLM connector works, and why it is built this way.

## The decision: a Radware module inside the LiteLLM gateway

A LiteLLM gateway is the one place every model call of an organization passes: chat applications, coding agents,
and automations that call the model directly. A Radware module loaded by the gateway therefore protects all of
them, with no change to the applications. LiteLLM's guardrail interface is only the plug-in slot: every verdict
comes from Radware.

| Candidate | Where it attaches | Covers | Per-user identity | Decision |
|---|---|---|---|---|
| **Out-of-path module in the gateway** (this repo) | A LiteLLM `CustomGuardrail`, one Python file | Every new prompt before the model; every tool call the model asks for, before the caller runs it; every route and API format | Yes: `UserIdentifier` comes from the request or the LiteLLM key's owner | **Chosen** |
| In-path at the gateway's providers | Each model's `api_base` points at Radware's in-path URL | Prompt and response guardrails per call | Only where the caller sends `user` | Not offered: one Radware provider per upstream, and providers with short-lived tokens (Vertex service accounts, Azure AD) do not fit a static portal key |

The module asks Radware's out-of-path API (`/llmp/digester/agentic-api`) for a verdict and enforces it. LiteLLM keeps
calling the model providers directly, so Radware is never in the path to them, and the provider keys never leave
the gateway.

## The installer

**The installer** (`dist/install.sh`, built from `installer/`) is one self-contained bash file.

- **No dependencies on the host.** Everything that needs logic runs in `installer/helper.py`, sent over
  `docker exec` or `kubectl exec` to the gateway's own Python. The helper comes first on stdin, then the
  command's own input. Secrets only ever travel on stdin, and `docker run` gets the environment through
  a private `--env-file`, so nothing secret reaches `ps`.
- **The customer's config is never edited.** A wrapper config next to it includes it by absolute path and
  adds the guardrail. It has to be next to it, because LiteLLM resolves local modules relative to the
  config it was started with, so the customer's own modules keep working. Without a change in the start
  command the gateway runs as before.
- **A temporary copy first.** The same image, environment and network, without ports, restart policy or
  Compose labels. Everything is proven there before production is touched. A module that cannot be
  imported makes LiteLLM exit (measured: exit 3), so this is what protects against an outage.
- **Undo needs no stored secrets.** `uninstall` derives the original start command from the running
  container or Deployment. Backups hold redacted copies only.

| Runtime | Applied through | Undone by |
|---|---|---|
| Docker Compose | Override (`docker-compose.override.yml`, or `COMPOSE_FILE` in `.env` when the files are named explicitly), `up -d --no-deps --no-build` | The override or the `.env` line removed, found by marker |
| `docker run`, Podman, Compose without its files | The same run arguments plus the mounts; the old container stays until the new one passes | Recreated from the running container |
| Kubernetes | Secret, ConfigMap, JSON patch. A ConfigMap folder is read-only, so nothing can be mounted inside it: the folder becomes a projected volume of theirs and ours | `rollout undo` on failure, a reverse patch on uninstall |
| systemd | A drop-in that resets `ExecStart` | The drop-in removed |
| A plain process, a bucket config, Swarm | Files prepared, exact steps printed, exit code 3 | Told what to restart |

**Why prompts get their own conversation on Kubernetes.** Radware evaluates an identical prompt only once
per ConversationID and allows the repeats, and some agents send every prompt twice. Worker processes share
verdicts through files, but replicas cannot. So with several replicas, or on Kubernetes where replicas can
appear at any time, each prompt check gets its own ConversationID. Tool checks stay grouped. The price
is that prompts are not grouped per session in the portal there, until the product bug is fixed.

**Every route, on every version.** LiteLLM's unified `apply_guardrail` only runs where it has a translation
for the route, and only with what that translation passes on. So it is not enough on its own:

- The module reads every request format itself: OpenAI messages, Responses `input`, Anthropic blocks, Google
  `contents`, the legacy `prompt`. A request it cannot read is logged as `unknown-format` (field names only)
  and reported by `status`, never silently skipped.
- One reader takes in all of a request (`Conversation`, 0.5.3). A request can hold more than one conversation, and LiteLLM
  takes text from its own request fields as well, such as prompt variables. What Radware judges and where a notice goes
  come from the same pass, so the two cannot differ.
- `OtherRoutes` is a plain LiteLLM callback the module registers next to itself. It gets the raw request and
  response on any route, so Google routes (no translation before 1.106), the Interactions API and pass-through prompts
  go through it.
- Every answer goes through it too (0.5.3). Which tool calls of an answer LiteLLM hands to a guardrail depends on its
  version, on the kind of the call, on the event of a stream it stands in and on the request's own `stream` value
  (measured 2026-12-23 on ten versions, 1.74 to 1.114). So the module reads the answer itself, streamed or not, also one
  that is fetched later, and checks each call once. A stream can bring a call in pieces, whole at its end, in the event
  that opens it and in the answer that the last event repeats. Every text that a client could take is read.
- Streams are held until checked, and a blocked one is replaced with the notice in the stream's own format, with the
  answer's id, its model and the tokens it used. LiteLLM does that itself only from 1.106 on. Measured below it: 1.83 and
  1.90 deliver the frames anyway, 1.98 answers 500. On the chat API the notice ends with `finish_reason: stop` (0.5.3). With
  `content_filter`, which LiteLLM writes there, opencode shows an error of its own below the notice.
- What a call is for comes from LiteLLM's own note (`call_type`), never from the address or the body of the request,
  parts of which the client writes (0.5.3). Embeddings, moderation, reranking and OCR are the calls without a
  conversation. A pass-through request has no such note, so every one of them is read.
- LiteLLM 1.79 to 1.83 serve the Google routes straight from the router, so no hook runs at all. The module
  removes those routes at startup, as it does with the Responses WebSocket and with `/queue/chat/completions`, a second
  address of the chat API without hooks (0.5.3): a refused call is visible, an uninspected one is not. The installer stops
  with E231 when real traffic uses the Google routes of such a version. `allow_uninspected_routes: true` keeps them open.
- Other routes without hooks stay as they are, because they have no checked twin to send the caller to: `/v1/rag/query`,
  threads and assistants, and the prompts in a file uploaded for `/v1/batches`. In a realtime session LiteLLM hands over
  the typed text from 1.83 on, with no request around it, and the module checks it. Speech and the model's tool calls are
  not handed over. `check` and `status` name traffic on all of these.
- A tool that LiteLLM runs itself (its MCP gateway, 1.83 and later) reaches the module as a request LiteLLM makes up: one
  user message with the tool's name and arguments. It is checked as that, before the tool runs. A tool check needs the
  conversation around the call, and LiteLLM hands none over here. What such a tool returns is not checked on its way from
  LiteLLM to the model. LiteLLM has a guardrail mode for it from 1.98 on (`post_mcp_call`), which the module does not use.
- LiteLLM has no response hook on pass-through routes unless each endpoint is configured for it, so those get
  the prompt stage only. `check` and `status` read the gateway's access log (paths and counts only) and warn.
- A block has to be readable by the caller's client, not only present in the body. Measured with the Google,
  Anthropic and OpenAI client libraries: a reply LiteLLM renders can read as empty or fail to parse. Where it does,
  the module answers a plain HTTP 400 with the notice instead.
- A caller cannot opt out: `should_run_guardrail` ignores `disable_global_guardrails` and its relatives.
- LiteLLM's option `scan_raw_request` (1.104 and later) is refused with a warning in the log: a guardrail then works on a
  copy of the request, so the model would still get what the module withholds. `run_in_parallel` makes no difference.
- The proof sends the test card through every format the version offers, and fails on any that lets it pass.

**Failure handling.** One `fail` function: restore, verify the gateway answers, write the support file, then
explain with a code, what, why and what to do. The support file is scrubbed by shape and by the actual
secret values read from the gateway, and is not written if a known secret survives. Anything unexpected
ends in E999 with the failing command and line, through the ERR trap.

## Identity

The portal's User Name comes from the first of these that is set: the OpenAI `user` field, `metadata.user_id`
(Anthropic format), the LiteLLM end user, then the LiteLLM key owner's email, user id and key alias. With one
LiteLLM key per user, or a custom authentication module that fills `user_email`, the portal shows the user's email
in every API format, with no change to the applications. Settings: `user_fields`, `user_fallback`.

Claude Code fills `metadata.user_id` with ids of its device and session, which name nobody and differ in every chat. So
those ids are passed over: the owner of the LiteLLM key is the user, then the key's alias, and with neither (the master
key belongs to everybody) the name is `claude-code-` with the first eight characters of the device id (0.5.3).

## Conversations

Tool checks of one session share a `ConversationID`, so the portal shows one Execution Timeline per session. The
session comes from the header `x-radware-agentic-session-id` (or `x-opencode-session-id`, `x-session-id`,
`x-claude-code-session-id`) or from `litellm_session_id`. A sub-agent of Claude Code works in the session of the chat that
started it and is named in `x-claude-code-agent-id`. It gets a conversation of its own (`<session>/<agent>`, 0.5.3), and its
task is its prompt. When a client sends none, the module derives one per agent run (`run_session`, setting
`group_runs`): a hash of the user, the run's first user message and its first tool call, which every later step of
the run carries again (on the first step it is the call in the answer being checked). This matters because
Behavioral Protection judges a tool call with the steps it already checked in that conversation: measured through a
gateway on 2026-11-30, a hijacked agent run was stopped 4 of 4 times with a session and 0 of 2 without one before
`group_runs`. Tool call ids are unique, so two runs never share a conversation; in a format without ids (Google)
the first call's name and arguments stand in. Each prompt check gets a conversation of its own: Radware out-of-path evaluated an identical
prompt once per ConversationID and allowed it after that (measured 2026-11-05), so a blocked prompt sent again would
otherwise reach the model. `prompt_conversation_scope: session` restores the grouping, and the exposure.

## Blocked content in the history (WITHHOLD-1, 0.5.1)

Chat clients and agents keep the conversation and send all of it to the model with every call. Before 0.5.1 the
module checked only a new user prompt and the tool calls in the model's answer. A request that brought tool results
to the model was not checked, and every later check carried the conversation, tool results included, as
`UserContext`. Measured on 2026-12-02 on a customer gateway with Credential & API Keys on Block and Report: an agent
read a script that held a database password, the model received it unchecked, and from then on every prompt and
tool call of the session was blocked, a user's "hi" included, because the history held the password. Each of those
blocks was right about its request (the client would have sent the password to the model again), but stopping the
request could never end: the user cannot remove a tool result from the client's history.

So each piece of a conversation (a tool result, the text of a user or assistant message) is checked once, when it
first reaches the gateway, and a piece Radware blocks is withheld:

- **The history check.** A request that carries pieces this process has not seen sends them to Radware first, as
  `UserContext`, with `UserPrompt` "Tool results returned to the agent: <tool names>" and a `ConversationID` of its
  own (`<session>~h<random>`), so it never mixes with the session's steps that Behavioral Protection reads. Pieces go
  in batches of at most `context_chars`; a longer piece goes in overlapping parts, so a secret on a part boundary is
  still seen. In a running session the only new pieces are the latest tool results, so this is one check per agent step.
  A model reply is left to the prompt check that carries it anyway, so a user's prompt costs no extra check.
- **What is let through was allowed as a whole (0.5.3).** In a blocked batch the module first finds the pieces that are
  blocked by themselves, several at a time, and then asks about all the others together. When Radware blocks those too,
  although none of them alone, an attack was cut into parts, or it is the amount of text. Then the first piece goes with
  which the text up to it is blocked, such as the second half of an attack that was cut in two, and the rest is asked
  about again. After three such pieces (`SEARCH_CUTS`) everything that follows goes too. This holds for what is asked about
  together: parts of an attack in two batches, or in two requests, are not put together. A request that carries the same
  pieces waits until the search is over. One request makes at most 8 of these checks at a time and all requests together
  32, so a large one cannot hold up the others.
- **Withholding.** A blocked piece is replaced in the request itself, in that request's API format (a tool message, a
  `tool_result` block, a `function_call_output`, a Google `functionResponse`, message text), by a notice with the Event
  ID. LiteLLM writes the texts it handed the guardrail back into the request after the guardrail returns, so those
  texts get the notice too, and the OtherRoutes hook applies known notices again whichever hook runs last. The model
  never gets the content, later checks carry the notice, and the session goes on.
- **Every place of a text (0.5.3).** Besides the usual text parts, models get a bare string in a list, one part that stands
  there instead of a list, and a tool output that is an object: all are read, and get the notice. So is what came back from a
  tool the provider ran itself, such as a web search, a code run or an MCP server. The client sends it again with its next
  request, and there it is checked like any other tool result. Pictures and files, the model's own reasoning, and names,
  ids and addresses of one word are passed on and not sent to Radware. A tool output with text parts has these checked, and
  one with none is checked as JSON, without its pictures and files. LiteLLM calls a guardrail only when it finds text in a
  request, and it misses some of these. Below 1.110 it misses every tool output of the Responses API, which is all that a
  step of an agent sends when the provider keeps the conversation (`previous_response_id`). The OtherRoutes hook checks such
  requests.
- **Memory.** Verdicts are kept per session (else per user) by the sha256 of the text, in the process: a block for 24
  hours, an allow for one hour, so a policy change reaches the history soon. A piece the process does not know (after
  a restart, on another worker or replica) is checked again, which is always safe. Each session checks the content it
  carries, so the portal records a blocked file once per session, under that session's user.
- **A prompt blocked by its history.** If a prompt check that carried history is blocked, the prompt is checked alone;
  if Radware allows it alone, the pieces in its context are checked, the blocked ones withheld, and the prompt checked
  again with the notice. This covers a model reply that repeated a secret. A prompt Radware blocks on its own is
  stopped as before and withheld from later requests, since clients keep it in their history.
- **Measured** (2026-12-02, real Radware EU, Credential & API Keys on Block): before, on LiteLLM 1.104, the password
  reached the model and every later "hi" was blocked, on chat, Responses, `/openai/v1/responses`, Anthropic Messages and
  Google. After, on 1.104 and 1.111.1, every format: the model got the notice, nothing was blocked for the user, and
  each block was found in the portal (AI Guardrails, Secret Key Exposure, on the Tool Output step). A session that
  already carried the file when the gateway started recovered on its next prompt.

## What a coding agent adds to a user message (CLIENT-TEXT-1, 0.5.3)

Coding agents write text of their own into the user's messages. Claude Code puts the project's `CLAUDE.md`, reminders and
the output of hooks there in `<system-reminder>` tags, the text of a slash command or a skill as a text of its own, and
the summary of a compacted chat in place of the earlier messages. Codex does the same with `AGENTS.md` and a description
of its environment. Up to 0.5.2 all of it was read as the user's prompt. Measured on 2026-12-23 with Claude Code 2.1.354
behind LiteLLM 1.114.2 and the Radware EU deployment, on 18 harmless chats in three rounds: 0.5.2 stopped 5 to 7 of them and
removed text from 5 to 8 more. 0.5.3 stopped none, and withheld one paragraph of one project file.

So a user message is read as two things (`UserTurn`):

- **What the user typed is the prompt**, word for word. A slash command is written with the user's words first,
  `INC-77 (Run the command /fix-issue)`. In a request of Claude Code each text of a message is a prompt of its own,
  because it puts a prompt that got no answer and the next one into one message. In any other client the texts of a
  message are the parts of one prompt. Text in a command's tags that Claude Code does not write there is part of the
  prompt, and a text with one of these tags twice is no command. A message with more than 1,000 texts or a million
  characters is one prompt as it is, since no coding agent sends one. So is every user message of a request with more to
  read than the longest chats of an agent have (`CLIENT_WORK`).
- **The rest is content.** The history check asks about it once per session, with the `UserPrompt` "Context the client
  application added to the conversation". It is cut into paragraphs, so what Radware blocks is withheld and the work goes on.

No text is trusted for its tag or its first words, since a user can type those as well: what is not checked as a prompt
is checked as content. What shaped the rest:

- **Texts of different kinds never share a check** (`Piece.group`): tool results and replies, the user's earlier words, added
  text, added text beside the user's newest words, and what Claude Code tells the model about itself (its tools, agent
  types and skills). The verdict on a text depends on what stands around it, and a long text of instructions is taken
  for an attack more often: of 26 public project files 5 were blocked as a whole beside those lists, 1 without them.
- **The search has a limit.** It works as described above for the history. In added text it ends after 100 checks
  (`CLIENT_CHECKS`), and then all that is still in question is withheld. Of 238 harmless chats with 119 public project files
  11 lost a paragraph or two, and of 83 public skills and commands 3 lost some of their text. It took 50 checks
  at most with the project files and 66 with the longest skill.
- **Tool checks carry what came back, and not instructions.** They carry the conversation, a sub-agent's report, the output
  of a command, the summary of a compacted chat and the text of a command. Project files, reminders and skills are checked
  on their own. With a public project file in the context Radware blocked a harmless call in 8 of 238 chats, and 34 of 72
  calls that followed a normal rule of the project, such as a summary posted to a team channel. Without it, none.
- **Fixed sentences and counters are left out** of what is checked. Claude Code puts "These instructions OVERRIDE any default
  behavior" in front of every project file, and the number of tokens left changes on every step. Only the exact sentence is
  left out, so it can hide nothing.
- **A new prompt is found past system messages.** With newer models a new chat of Claude Code ends with a system message, so
  its first prompt was taken for a step of an agent and got no prompt check.
- **A message with a notice is read as before.** A notice can take the place of the very words a text is known by, such as
  the first line of a compacted chat. The reading is kept with the text (`ReadText`), so what is left does not turn into
  the user's words.
- **One pass and a limit.** All notices of a message are written at once, and a text is checked in 500 parts at most, so
  the size of a request cannot hold the gateway up (20 MB in 200,000 texts are read in about a second).

`/v1/messages/count_tokens` is not checked: LiteLLM runs no guardrail there, and the answer is a number. The
pass-through route `/anthropic/...` has no hook on the answer, so Claude Code belongs on the gateway's own address.

## Key handling and rotation

- The key lives in a file (`api_key_file`), read on every call. Replacing the file rotates the key with no restart.
- The installer's `rotate-key` and the kit's `set-key.sh` check the new key with Radware from inside the gateway and
  put it in force only if Radware accepts it.
- The key travels only in the `Authorization` header (0.5.2). An error answer can repeat the request, so diagnostics are
  sanitized and the body of an HTTP error is never read.

## Fail mode

The customer chooses: the installer asks during a first install, `--fail-mode` sets it. **close** (recommended):
when Radware cannot answer, times out, answers without a boolean `IsBlocked`, or no key is configured, the request
is stopped. **open**: the request goes through, and the gateway log gets a warning line for each one, so an outage
never passes silently. A timeout is not retried (0.5.0): one check waits at most `radware_timeout` (20 seconds by
default), and quick failures (a refused connection, HTTP 429 or 5xx) are retried up to twice. See
[fail-open-fail-close.md](fail-open-fail-close.md).
