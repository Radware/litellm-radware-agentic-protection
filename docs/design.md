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
- `OtherRoutes` is a plain LiteLLM callback the module registers next to itself. It gets the raw request and
  response on any route, so Google routes (no translation before 1.106, tool-only answers skipped on 1.106),
  the Interactions API and pass-through prompts go through it.
- Streams are held until checked. On 1.106 LiteLLM does that and renders the notice. Measured below it: 1.83 and
  1.90 deliver the frames anyway, 1.98 answers 500. So below 1.106 `OtherRoutes` holds the stream and replaces it
  with the notice in the stream's own format.
- LiteLLM 1.79 to 1.83 serve the Google routes straight from the router, so no hook runs at all. The module
  removes those routes at startup, as it does with the Responses WebSocket: a refused call is visible, an
  uninspected one is not. The installer stops with E231 when real traffic uses them.
- LiteLLM has no response hook on pass-through routes unless each endpoint is configured for it, so those get
  the prompt stage only. `check` and `status` read the gateway's access log (paths and counts only) and warn.
- A block has to be readable by the caller's client, not only present in the body. Measured with the Google,
  Anthropic and OpenAI client libraries: a reply LiteLLM renders can read as empty or fail to parse. Where it does,
  the module answers a plain HTTP 400 with the notice instead.
- A caller cannot opt out: `should_run_guardrail` ignores `disable_global_guardrails` and its relatives.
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

## Conversations

Tool checks of one session share a `ConversationID`, so the portal shows one Execution Timeline per session. The
session comes from the header `x-radware-agentic-session-id` (or `x-opencode-session-id`, `x-session-id`) or from
`litellm_session_id`. When a client sends none, the module derives one per agent run (`run_session`, setting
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
  still seen. A blocked batch is split until the blocked pieces are known; pieces blocked only together are all
  withheld. In a running session the only new pieces are the latest tool results, so this is one check per agent
  step; a model reply is left to the prompt check that carries it anyway, so a user's prompt costs no extra check.
- **Withholding.** A blocked piece is replaced in the request itself, in that request's API format (a tool message, a
  `tool_result` block, a `function_call_output`, a Google `functionResponse`, message text), by a notice with the Event
  ID. LiteLLM writes the texts it handed the guardrail back into the request after the guardrail returns, so those
  texts get the notice too, and the OtherRoutes hook applies known notices again whichever hook runs last. The model
  never gets the content, later checks carry the notice, and the session goes on.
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

## Key handling and rotation

- The key lives in a file (`api_key_file`), read on every call. Replacing the file rotates the key with no restart.
- The installer's `rotate-key` and the kit's `set-key.sh` check the new key with Radware from inside the gateway and
  put it in force only if Radware accepts it.
- Request bodies carry the key, so diagnostics are sanitized and an HTTP error body is never read.

## Fail mode

The customer chooses: the installer asks during a first install, `--fail-mode` sets it. **close** (recommended):
when Radware cannot answer, times out, answers without a boolean `IsBlocked`, or no key is configured, the request
is stopped. **open**: the request goes through, and the gateway log gets a warning line for each one, so an outage
never passes silently. A timeout is not retried (0.5.0): one check waits at most `radware_timeout` (20 seconds by
default), and quick failures (a refused connection, HTTP 429 or 5xx) are retried up to twice. See
[fail-open-fail-close.md](fail-open-fail-close.md).
