# Validation

Every release is proven before it ships: unit tests on many LiteLLM versions, the installer on every deployment shape
and failure case, clean machines that follow the customer guide word for word, and live checks against the Radware
service whose Event IDs are then found in the Radware portal. This page records the rounds for **0.5.2**
(2026-12-17) and **0.5.1** (2026-12-02) and the full round for **0.5.0** (2026-11-30). Test agents are called agent A
and agent B, and Event IDs are shown by their number and suffix.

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
