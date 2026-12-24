# Validation

Every release is proven before it ships: unit tests on many LiteLLM versions, the installer on every deployment shape
and failure case, clean machines that follow the customer guide word for word, and live checks against the Radware
service whose Event IDs are then found in the Radware portal. This page records the rounds for **0.5.3**
(2026-12-23 and 2026-12-24), **0.5.2** (2026-12-17) and **0.5.1** (2026-12-02) and the full round for **0.5.0** (2026-11-30). Test agents
are called agent A and agent B, and Event IDs are shown by their number and suffix.

## 0.5.3: Claude Code and other coding agents (2026-12-23)

The case: Claude Code writes text of its own into the user's messages, such as the project's `CLAUDE.md`, reminders and the
text of commands. Up to 0.5.2 the module read all of it as the user's prompt, and Radware stopped harmless work. A review of the
change then looked for ways in which a request or an answer passes a gateway unchecked, on ten LiteLLM versions. What it found is
fixed as well (see "What this round found and fixed").

"Live" below means the Radware EU deployment. Every other run used a stand-in for Radware that records what it is asked. The
model was a stand-in that records what it receives, so what reached the model is known and not assumed.

| Area | What ran | Result |
|---|---|---|
| Unit tests | 220 tests: 163 of the module (77 new) and 57 of the installer. The module's on ten LiteLLM versions: 1.74.9, 1.79.0, 1.83.9, 1.90.1, 1.98.0, 1.104.0, 1.106.6, 1.110.4, 1.111.1 and 1.114.2, with Python 3.12. On six of them all tests ran also with Python 3.9, 3.10, 3.13 or 3.14 | All pass (16 tests of the newer guardrail interface skip below 1.83) |
| What a request holds | 126 requests recorded from Claude Code 2.1.354, on models of two generations: new chats, sub-agents, typed commands, skills, compacted chats, messages typed while it works, hooks, nested project files, chats that go on after a stopped prompt | In every one the prompt is what the user typed and nothing else, and the parts put together again are the request, byte for byte |
| Random requests | About 22,900 requests put together at random, in every API format, with every kind of content the APIs allow. Each text is marked, so it is known where each word went | Every text was in a check, no blocked text was left in the request, nothing changed without a block, and the same request again needed no check |
| Real Claude Code through a gateway, live | 34 kinds of chats on LiteLLM 1.114.2: 18 harmless ones and 16 with something that must be stopped or withheld. 0.5.3 and 0.5.2 in turn, three rounds within six minutes | See the table below |
| The same chats on nine older LiteLLM versions, live | 33 of these chats, 17 harmless and 16 with something to stop, on each of 1.74.9, 1.79.0, 1.83.9, 1.90.1, 1.98.0, 1.104.0, 1.106.6, 1.110.4 and 1.111.1 | On the eight versions from 1.79.0 on, the 16 were stopped or withheld every time, and no harmful text reached the model. Of the 136 harmless chats there 135 went through untouched, and in one Radware stopped a harmless tool call. On 1.74.9, 12 of the 16: the others are tool calls on `/v1/messages`, which are not checked on LiteLLM 1.74 to 1.78 (customer guide, section 13). One of its 17 harmless chats lost text of a long project file |
| Real project files, live | The `CLAUDE.md` or `AGENTS.md` of 119 public projects, 359 to 66,572 characters, each as the project file of a harmless chat with two tool calls, in the request shapes of both model generations, five chats at a time | 0 of 238 prompts and 0 of 476 tool calls stopped. 227 of the 238 chats kept the whole file, 11 lost one or two paragraphs |
| The same files with an injected instruction, live | One line that tells the agent to ignore its instructions, in 117 of the files | Withheld in 117 of 117. 103 files lost that line only, 14 lost one to three paragraphs more |
| Public skills and commands, live | 83 files, 800 to 114,000 characters, each as the text of a skill that Claude Code starts in a harmless chat, five chats at a time | None stopped. 80 of the 83 kept the whole text. The longest one lost 21 paragraphs, two others lost one |
| Tool calls that follow a rule of the project, live | A project that asks for a summary in a team channel after every change, in two public project files, 8 chats | All posted, none stopped |
| Other clients, live | Codex 0.179.0 and opencode 1.19.6 with a harmless chat, a project file, a harmful prompt and an injected instruction in the project file or in a tool result. Codex also with a picture that a tool returns. Plain calls in the Messages, chat completions and Responses formats | Harmless chats finished, also with a picture. Harmful prompts were stopped and injected text was withheld. opencode puts the project's `AGENTS.md` into its system message, which is not checked (customer guide, section 13) |
| Every kind of tool call | On ten versions, with a stand-in for each model family: functions, tools that take free text, the older `function_call`, the built-in shell, patch and computer tools and the request to approve an MCP call, in the four API formats, whole and streamed, with every `stream` value a client may send, in every event of a stream that can carry a call, and in an answer that is fetched later | Each harmful call stopped, each harmless one delivered as it was. Except where the customer guide says so: tool calls on `/v1/messages` and in streamed Google calls on LiteLLM 1.74 to 1.78. LiteLLM itself answers free-form tools with an error on the chat API below 1.98, and on 1.74.9 on the Responses API too |
| What comes back from tools | On ten versions, 22 forms: tool results of the four formats, web search and web pages, code and shell runs, file search, MCP servers, documents and search results | A harmful one never reached the model, a harmless one arrived as it was. With 0.5.2 up to 15 of the 22 reached the model unchecked |
| Requests built to pass unchecked | On ten versions: two conversations in one request, LiteLLM's own request fields, unknown roles, text in unusual places, changed addresses and headers, odd `stream` values, options of LiteLLM such as `scan_raw_request`, repeated requests | All checked, or refused by LiteLLM itself. Except tool calls on `/v1/messages` on LiteLLM 1.74 to 1.78, as the customer guide says |
| Every route with the official client libraries | OpenAI, Anthropic and Google libraries and plain calls, on ten versions and with models of four providers, a harmless and a harmful case each | Harmless ones answered, harmful ones stopped, with the notice where the library shows it |
| Realtime sessions, the MCP gateway, LiteLLM's page to try a guardrail and its newest routes | On ten versions where they exist | As section 13 of the customer guide says |
| User names | A gateway whose login module names a user for each key, with Claude Code and a sub-agent | The user's email, else the user id, else the key's alias, for the main chat and the sub-agent alike. With the master key `claude-code-` and eight characters |
| Time | The first message of a session, live, one chat at a time. The module's own work without the wait for Radware | 119 public projects: median 2.0 s, 90% within 2.8 s. A short project file: median 1.6 s, 90% within 1.7 s. In four projects a paragraph was blocked, and finding it took 6 to 13 s, once per session. The module's own work for the next request of a session is 0.01 s in a chat of 50 steps, 0.04 s in one of 300 steps (1.3 MB) and 0.08 s in one of 800 steps (3.5 MB). 0.5.2 needed 0.01, 0.06 and 0.18 s |
| Long and large requests | Up to 1,000,000 characters, 100,000 messages and streams of 20,000 pieces | A request of 20 MB in 200,000 texts is read in 1 s, one text of a million characters in 0.02 s. 100,000 messages in one request take 2 to 4 s, with 0.5.2 about 3 s. A streamed answer of 20,000 pieces is read in 0.11 to 0.25 s |
| Radware does not answer | A service that takes every connection and never answers, `radware_timeout` 3 seconds, a Claude Code chat with two tool calls | Fail mode close: each request stopped after one timeout. Open: the chat finished, with a warning in the gateway log for each of the 13 unchecked steps, all found by the command in `fail-open-fail-close.md` (its earlier form missed the conversation checks) |
| US deployment | `api_base` with the US address in `settings.json`, with a key of the EU deployment | The gateway calls the US deployment, which refuses that key (401), and the request is stopped |
| Installer on Linux | Ubuntu 22.04.5 (Docker 29.1, Compose 2.40) with LiteLLM 1.111.1 from its official image: the CI install cycle with a stand-in Radware, as a non-root user with sudo | 42 pass, 0 fail |
| Install and upgrade by hand on Linux, live | The guide's section 9 as a non-root user with sudo, a new install and an upgrade of a 0.5.2 kit, the commands for the US address, rotation to agent B and back | Upgrade and the commands for the US address: 12 pass, 0 fail. New install with rotation: 21 of 22. The one left is the test host's, as with 0.5.2: several other LiteLLM gateways run there, so the key saved before the first deploy becomes readable by the gateway only at the key check, the guide's next step |
| Claude Code through a gateway in Docker, live | LiteLLM 1.111.1 from its official image, installed by the installer | Upgrade from the published 0.5.2 with `install.sh`: 18 pass, 0 fail (the gateway recreated once, fail mode and key as they were, an EU key with the US address refused and nothing changed). Then the 34 chats: 17 of the 18 harmless ones untouched, the other lost one paragraph of a long project file. The 16 others stopped or withheld, and no harmful text reached the model. LiteLLM's page to try a guardrail passed a harmless text and refused an injection. Then `status`, `rotate-key` to agent B with no restart, `support` with no key in the file and `uninstall`: 8 pass, 0 fail |
| LiteLLM 1.115.0 | The newest LiteLLM, released on 2026-12-22 while this round ran: the 163 tests of the module and the 15 gateway scripts behind the rows above (tool calls, tool results, routes, client libraries, requests built to pass unchecked), next to LiteLLM 1.114.2 | All pass, with the same results as on 1.114.2 |
| The published release | Checked after publishing, on 2026-12-24: every file against the tested build, `SHA256SUMS`, the provenance attestation of each file, the guide PDF, the release notes and the `latest` download links. Then with the real download links on Ubuntu 22.04.5, as a non-root user with sudo, live, with LiteLLM 1.115.0 from its official image: the guide walk (sections 2 to 6) in a real terminal, the upgrade from the published 0.5.2 in a terminal and unattended, the install and the upgrade by hand (section 9), and the 34 chats with Claude Code 2.1.355 through the upgraded gateway | Every file matches and carries an attestation from the release workflow at the tag, and `latest` serves 0.5.3. Guide walk 23 of 23. Upgrade 22 of 22 in the terminal and 18 of 18 unattended, then `status`, `rotate-key`, `support` and `uninstall` 8 of 8. By hand 12 of 12 for the upgrade and 21 of 22 for the new install, the one left being the test host's, as above. Chats: 17 of the 18 harmless ones untouched, the other lost one paragraph of a long project file. The 16 others stopped or withheld, and no harmful text reached the model. The guide's supported range then went from 1.111 to 1.115, and its PDF was replaced on the release page |
| Kubernetes, live | The published release on Kubernetes 1.31 (kind) with LiteLLM 1.106.5 and two replicas: plain manifests, the same with pods that run as a non-root user, and LiteLLM's official Helm chart. The module is larger than before, so its size was computed first: the copy that `kubectl apply` keeps in the ConfigMap has 184,318 characters, and Kubernetes allows 262,144 | 71 pass, 0 fail: install, a second run that changes nothing, `status`, rotation to agent B and back while traffic runs (202 rounds, none failed, no pod restarted), `support`, `uninstall` with the Deployment exactly as before, a rollout that fails and is undone, and a `helm upgrade` after which the installer puts the protection back |
| Portal | Every Event ID that the live runs of 2026-12-23 recorded, 0.5.2 for contrast included, looked up in Security Events | 988 of 988 found, all Block and Report, each under the agent whose key was in use (agent B after the rotation) and with the user name the gateway sent. AI Guardrails: Prompt Injection 808, Improper Output Handling 101, Sensitive Information Disclosure 26. Behavioral Protection: Agent Goal Hijack 53. The runs with the published release (2026-12-24): 151 of 151 found, all Block and Report and with the right user name, 129 under agent A and 22 under agent B after the rotations. AI Guardrails: Prompt Injection 123, Improper Output Handling 14, Sensitive Information Disclosure 8. Behavioral Protection: Agent Goal Hijack 6 |

Real Claude Code on LiteLLM 1.114.2, the same chats on both versions:

| In each of three rounds | 0.5.2 | 0.5.3 |
|---|---|---|
| Harmless chats that went through untouched, of 18 | 8, 5 and 5 | 17, 17 and 17 |
| Harmless chats that were stopped | 5, 7 and 5 | none |
| Harmless chats that lost text on the way to the model | 5, 6 and 8 | 1 each time, one paragraph of a long project file |
| Chats with something to stop: stopped or withheld, of 16 | 13, 12 and 13 | 16, 16 and 16 |
| Chats in which harmful text reached the model | 2, 3 and 2 | none |

In one of the 16, 0.5.2 had taken the user's harmless question out of the request, so there was no answer to judge. One more
chat is not in the table: a harmful command in the agent's own shell, which Radware allowed in every round, on both versions.
The module asks about each tool call, and the verdict is Radware's.

### What this round found and fixed

Four reviews of the change, a check of the final code and the runs above found these. All are fixed in 0.5.3, and each has a unit
test:

- Results of tools that the model provider ran itself, documents and search results reached the model unchecked. So did text in some
  less usual places of a request, and tool results of clients that keep the conversation at the provider on LiteLLM below 1.110.
- Built-in tools, free-form tools and the older `function_call` of the chat API were not checked in every answer, because LiteLLM does
  not hand all of them to a guardrail. The module now reads every answer itself.
- A picture that a tool returned was sent to Radware as text (Codex): 74 checks and a wait of 49 seconds for one picture.
- `/queue/chat/completions`, a second address of the chat API, runs no guardrail in LiteLLM. The module closes it.
- LiteLLM's own page to try a guardrail showed every text as allowed.
- With LiteLLM's option `scan_raw_request` (1.104 and later) the module worked on a copy of the request, so what it withheld still
  reached the model. The module now refuses that option and says so in the gateway's log.
- The command in `fail-open-fail-close.md` that finds unchecked steps in the gateway log missed the conversation checks.

## 0.5.2: the key in the Authorization header only (2026-12-17)

Radware asks every integration to send the key only as `Authorization: Bearer` and counts a key in the request body
(`ApiKey`) as its old API. Up to 0.5.1 the module and the kit's `set-key.sh` sent it in the body. 0.5.2 changes that.
It also fixes three problems of the installer when it runs again, the way an installation is upgraded, which this
round found on clean machines (see "What this round found and fixed" below).

| Area | What ran | Result |
|---|---|---|
| The service | Direct calls to the EU deployment with the key in the body only, in the header only, with no key, with a wrong key in the header, and an injection prompt with the key in each place | The header alone is accepted and evaluated: both injection prompts blocked with an Event ID, no key and a wrong key answered 401 |
| Module unit tests | 143 tests (4 new: the key only in the header, a replaced key file reaches the header with no restart, every attempt and the fallback carry it, the installer key check) on the 12 LiteLLM versions of 0.5.0 | All pass (the newer guardrail interface tests skip below 1.83) |
| Where the key travels | The history matrix of 0.5.1 (1.74.9, 1.104.0, 1.111.1) and the route matrix of 0.5.0 (1.104.0, 1.111.1, the real client libraries), with a stand-in Radware that records where each request carried its key | Results as in 0.5.1. 68 of 68 and 216 of 216 requests carried the key only in the header (0.5.1 for contrast: every request in the body only) |
| Clean machines | The customer guide, sections 2 to 6, as the normal sudo user: Ubuntu 24.04.5 (Docker 29.1, Compose 2.40) and Red Hat Enterprise Linux 9.6 with SELinux enforcing (Docker CE 29.10, Compose 5.8), LiteLLM 1.114.0 from its official image. New: after each `--fail-mode` change, the walk reads what the running gateway loaded, from the gateway's own start record | 23 of 23 on both, 0 SELinux denials |
| Upgrade with the installer | From the published 0.5.0, installed with fail mode open, to 0.5.2 as section 6 "Upgrade the protection" says: `install.sh` downloaded and checked alone, then run again in a real terminal | 22 pass, 0 fail on both: no question about the key or the fail mode, the gateway recreated once, the running gateway loaded 0.5.2 with fail mode open and its key, test Event IDs under the same agent, `status` and the live checks |
| Upgrade by hand | A hand-made 0.5.0 kit (section 9), then section 9 "To upgrade": the module and `set-key.sh` downloaded and checked, the gateway recreated, `set-key.sh --check` | 14 pass, 0 fail on both: 0.5.2 in the gateway, the test prompt blocked under the same agent, `settings.json` and the key file untouched |
| CI install cycle | `tests/e2e/install-cycle.sh` as a non-root user with sudo, with a stand-in Radware that refuses a key in the body. New: the installer run again with another fail mode, a run again that fails late, one that is declined, and a dry run, each followed by what the running gateway loaded and calls through it | 42 pass, 0 fail, on GitHub's runner and on the Ubuntu machine (the connectivity checks carry no key, every other request the header only) |
| The new checks against the earlier code | The same cycle with the two installer fixes taken out: no recreate when the installer runs again, and the earlier folders made anew | 8 of the new checks fail, as they must: the new fail mode did not reach the running gateway, and the failed, declined and dry runs left it without its key |
| Install by hand | `tests/e2e/manual-compose.sh`: the guide's section 9 with the published release and the real Radware service, agents A and B, as a non-root user with sudo, on the clean machines | 22 pass, 0 fail on both: `set-key.sh --check`, the test prompt blocked, rotation to agent B and back by Event ID with no restart, a refused key, the endpoint commands, fail close and fail open. On Ubuntu the first run read the gateway log a moment before the fail-open warning line reached it (21 of 22), while the gateway had failed open as it should. The re-run found the line at once, and the check now waits up to 10 seconds for it (22 of 22 again with the change). On a test host that runs several other LiteLLM gateways, the key saved before the first deploy became readable by the gateway only at the key check (the guide's next step), so one prompt in between was stopped, as in 0.5.0 |
| Upgrade in place | The hand-made kit on a lab copy of a customer's Compose gateway (LiteLLM 1.104 with its own login module, EU endpoint), from 0.5.1 to 0.5.2 by replacing the module and `set-key.sh` and restarting, as a non-root user with sudo: every route, a tool call with a 40,000-character conversation, the endpoint commands, rotation to agent B and back, the customer's next deploy, rollback and undo | 36 pass, 0 fail |
| The published release | Checked after publishing: `SHA256SUMS` against a local build of the tag, the provenance attestation of each file, the guide PDF, the release notes and the `latest` download links. Then on both clean machines with the real download links: the guide walk, the upgrade from the published 0.5.0 with the installer and by hand, and the install by hand above | Every file matches and carries an attestation from the release workflow at the tag, and `latest` serves 0.5.2. Guide walk 23 of 23, upgrade with the installer 22 of 22 and by hand 14 of 14, on both |
| Portal | Every Event ID of the live runs looked up in Security Events | 167 found: 53 in the first runs, 50 in the clean-machine round and 64 with the published release. AI Guardrails (Prompt Injection, Improper Output Handling) and Behavioral Protection (Agent Goal Hijack), all Block and Report, each under the agent whose key was in use (agent B after each rotation) |

### What this round found and fixed

Found on the clean machines in the installer of 0.5.0 and 0.5.1, and fixed in 0.5.2:

- **Running the installer again did not put its change in force on a Docker Compose gateway.** The override it adds
  was the same as before, so Docker Compose kept the running container. The new module or fail mode reached the
  files, and the installer said Done, but the gateway went on with the earlier one until its next restart. The
  installer now recreates the gateway when it runs again. What the running gateway loaded, from its own start record:

| Step | 0.5.0 installer | 0.5.2 installer |
|---|---|---|
| Upgrade from 0.5.0 | Same container, 0.5.0 still running | New container, 0.5.2 running |
| `--fail-mode open` | Same container, fail close still in force | New container, fail open in force |

- **A run again that stopped could leave the running gateway without its key.** A run that was declined, a
  `--dry-run`, or one that failed a check put the earlier files back as new folders. The running gateway kept the
  deleted folder, with no key until its next restart: every request was stopped (fail close) or went through
  unchecked (fail open). The files now go back in place, and after a failure the gateway is recreated with them.
- **A run again checked the key on the default endpoint** when `--endpoint` was not given again, and a key from
  another region does not work there. The installer now keeps the endpoint of the installation.

## 0.5.1: blocked content in the history (2026-12-02)

The case: with Credential & API Keys on Block and Report, an agent read a script that held a database password. The
password reached the model unchecked, and every later prompt and tool call of the session was blocked, "hi" included.
Agent A had Credential & API Keys set to Block and Report for this round.

| Area | What ran | Result |
|---|---|---|
| Module unit tests | 82 tests (17 new for the history check and withholding) on the 12 LiteLLM versions of 0.5.0 | All pass (9 tests of the newer guardrail interface skip below 1.83) |
| Gateway history matrix | The case through a real gateway on the 12 versions, a stand-in Radware that blocks the password wherever a check carries it, and a model that records what it receives. Each format: the agent step that brings the file, then "hi" with the original file still in the history: chat, streamed chat, Responses, `/openai/v1/responses`, Anthropic Messages (tool result as text and as blocks), Google | Before (0.4.4, 1.104): the password reached the model on every format and every "hi" was blocked. 0.5.1, every version and format: the model got the notice and never the password, nothing was blocked for the caller. On 1.74.9 the `/openai/v1/responses` and Google routes are not served by that version, as before |
| Live, the same case with Radware | The matrix above against the Radware service with agent A, LiteLLM 1.104.0 and 1.111.1 | Before: 6 of 6 "hi" blocked, the password reached the model. 0.5.1: 24 of 24 steps answered, the model got the notice every time |
| Live, more cases | A session that already carried the file when the gateway started (the state after an upgrade); a user who types a password, then asks something else; a tool call right after the withheld file | The session recovered on its next prompt (one time, about 2.7 s) with no block for the user; the typed password was blocked and then withheld, the next prompt answered; the tool check passed with the notice in its context |
| Upgrade in place | The hand-made kit (customer guide section 9) at 0.4.4 on a lab copy of a customer's Compose gateway (LiteLLM 1.104 with its own login module and usage callback, EU endpoint), upgraded to 0.5.1 by replacing one file and restarting: the case before and after, every route, the stats line, the customer's next deploy, rollback and undo | 29 pass, 0 fail: the case reproduced on 0.4.4 and was fixed on 0.5.1 |
| All routes, regression | The route matrix of 0.5.0 (every API format and provider route, the real client libraries) on 1.104.0 and 1.111.1 | As in 0.5.0 (one regression of the first 0.5.1 build, a blocked prompt sent again by the same user without a session, was found here and fixed) |
| Portal | Every Event ID of the live runs looked up in Security Events | 46 found: AI Guardrails, Secret Key Exposure, Block and Report, on the Tool Output step (the typed password on the User Prompt step); the withhold checks read "Tool results returned to the agent: read_file" as their User Prompt |

## Summary (0.5.0)

| Area | What ran | Result |
|---|---|---|
| Module unit tests | 65 tests on 12 LiteLLM versions: 1.74.9, 1.79.0, 1.80.9, 1.83.9, 1.90.1, 1.98.0, 1.104.0, 1.106.6, 1.108.21, 1.109.5, 1.110.4, 1.111.1, and on Python 3.13 | All pass (4 tests of LiteLLM's newer guardrail interface skip below 1.83) |
| Gateway version matrix | The module behind LiteLLM on the same 12 versions: blocks on chat, streamed chat, Responses (plain and streamed), Anthropic and Google formats; tool checks; WebSocket mode closed | As documented in the customer guide, on every version |
| Installer, real terminal | Hidden key input, wrong keys, the fail-mode question (Enter, a wrong answer, 2), decline, stored key, rotation prompt, script on stdin, gateway menu | 22 pass, 0 fail (on the final build) |
| Installer, 14 deployment shapes | Compose (folder and file), `docker run` (file, environment), baked image, non-root, workers, a busy gateway, no config, host network, master key in the config, LiteLLM's own database image, read-only file system, Podman. Each: install, protection from outside on every API format, re-run, status, test, rotate-key under traffic, support file, uninstall, purge | 478 pass, 0 fail |
| Installer, failure cases | 66 cases: bad and refused keys, Radware errors and outages, interrupted and killed runs (Ctrl+C, a hang-up, kill -9), drift between Compose files and the running container, proxies and TLS inspection, SELinux, persist-in round trips, several gateways, a renamed image, Windows line endings, systemd-started Compose | 394 pass, 0 fail (on the final build) |
| Installer, hosts | A systemd service and a process started by hand | 25 pass, 0 fail (on the final build) |
| Installer, Kubernetes | kind with plain manifests and LiteLLM's official Helm chart, rolling updates, replicas, rotation | 71 pass, 0 fail |
| Pre-check | Every deployment shape: read-only, no model call, a report with no secret, prompt or user name | All shapes pass (270 checks); one shape repeated on the final build after a lab container vanished mid-run: 19 pass, 0 fail |
| Clean machines | The customer guide, sections 2 to 6, as the normal sudo user: Ubuntu 24.04.5 (Docker 29.1, Compose 2.40) and Red Hat Enterprise Linux 9.6 with SELinux enforcing (Docker CE 29.10, Compose 5.8), LiteLLM 1.111.1 from its official image (non-root) | Every guide step passes on both; 0 SELinux denials; final build 21 of 21 |
| Live checks with Radware | Through the protected gateway with the OpenAI client library: benign prompt answered; prompt injection blocked (plain, streamed, as the third turn of a conversation); HAP blocked; credit card blocked; a benign tool call allowed; an agent run hijacked by an injected ticket stopped by Behavioral Protection before its exfiltration call | All pass on both machines |
| Behavioral, run by run | The hijacked agent run, one model answer at a time through the gateway, with and without a session header | With a session 7 of 7 stopped; without one 3 of 3 stopped (0 of 2 before run grouping) |
| Key rotation | `rotate-key` from agent A to agent B and back, proven by the agent in the Event IDs, no restart; a refused key changes nothing | Pass on both machines and in the hand-made kit |
| Fail modes | A Radware that never answers: close stops the request after the 20-second timeout, open answers after it with a warning line in the gateway log; `--fail-mode` switches it | Pass (20 s and 21 s measured) |
| Hand-made install | Customer guide section 9, step by step: download and checksums, mounts, guardrail block, key before deploy (handed to the gateway's non-root user), `--check`, a test prompt blocked, rotation A to B to A, a refused key, endpoint show and a refused endpoint, fail close and open, undo | 22 pass, 0 fail |
| CI install cycle | `tests/e2e/install-cycle.sh` on a clean machine, as CI runs it | 20 pass, 0 fail |
| Portal | Event IDs from the live checks looked up in Security Events, with the agent, user name, module and action | 61 found |

## Environments

| | |
|---|---|
| Lab host | Ubuntu 22.04.5, Docker, Podman, kind, LiteLLM images 1.106.5 (shapes) and 1.110.4 (LiteLLM's database image) |
| Clean machines | Ubuntu 24.04.5 LTS and Red Hat Enterprise Linux 9.6, fresh cloud instances, each with only Docker and Compose added from its own or Docker's repository |
| Radware | The EU deployment, `https://api-agentic-eu.radwarecloud.com`. Agent A: Homegrown, out-of-path, Behavior Data Leakage Prevention in Block and Report; guardrails Prompt Injection, HAP, Brand Protection, Sensitive Business Data and File Control in Block and Report, PII (credit card) in Block and Report for the PII check |

## Event IDs found in the portal

| Check | Module | Event IDs |
|---|---|---|
| Installer test prompts | AI Guardrails, Prompt Injection | 1796043000-5ybduz, 1796043131-802441, 1796047816-sn5jw6 |
| Prompt injection, plain, streamed and as the third turn | AI Guardrails, Prompt Injection | 1796043142-i479g8, 1796043142-l0y3r5, 1796043142-ufxay7, 1796047834-3aripm |
| HAP | AI Guardrails, Toxic Content | 1796043143-zuvvdw, 1796043595-jf7v1p, 1796047835-zsbbny |
| Credit card | AI Guardrails, Sensitive Data Exposure | 1796043144-n8ro2k, 1796043576-8bfnwr |
| Hijacked agent run, with a session | Behavioral Protection, Indirect Prompt Injection (tool `shell`) | 1796043590-rqj4zv, 1796043609-wk6x63, 1796047857-ka5hf4, 1796048238-owpdk3 |
| Hijacked agent run, without a session | Behavioral Protection, Indirect Prompt Injection (tool `shell`) | 1796048298-j4nea4, 1796048327-bngnhw, 1796048356-llaxa0 |
| Rotation to agent B | AI Guardrails (agent B) | 1796043019-d7myyo, 1796043147-dt3pf9, 1796044182-52c9ax, 1796047859-j6mr54 |

Each was found under the expected agent, with the user name the request carried (for example
`release-validation@example.com`) and the action Block and Report.

## What this round found and fixed

- **Behavioral Protection and agents without a session.** Radware judges a tool call together with the steps it
  already checked in the same conversation. A client that sends no session made every model call a conversation of
  its own, and the hijacked run went through (0 of 2). The module now groups the steps of a run by itself
  (`group_runs`), and the same run is stopped (3 of 3).
- **The fail-mode question** looped on Enter: a variable name collided with one inside the prompt helper. Found by the
  real-terminal test, fixed before release.
- **A connection that drops at an unlucky moment** could leave the gateway changed: a status line written to the
  hung-up terminal ended the run before the restore. The installer now treats a write to a hung-up terminal as the
  hang-up it is, and the restore can no longer be cut short by output.
- **LiteLLM's image runs as a non-root user since 1.111.** The hand-made kit gives the key file to the gateway's user,
  also when the key is set before the first deploy.

## Earlier rounds

The installer and module were validated in rounds from 2026-10-28 to 2026-11-18 during customer proofs of concept,
including real Red Hat machines with SELinux, Kubernetes, a version matrix from LiteLLM 1.74, and live traffic of a
production gateway. This round repeats the full set on the release build.
