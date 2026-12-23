# Troubleshooting

Start with the command that matches what you see. All commands run on the machine that runs the gateway (or, for
Kubernetes, where `kubectl` reaches the cluster).

| You see | Run | Section |
|---|---|---|
| The installer stopped with a code such as `[E411]` | read the message, then the table in the guide | [1](#1-the-installer-stopped-with-a-code) |
| A test prompt is not blocked | `sudo bash /opt/radware-litellm/install.sh test` | [2](#2-a-test-prompt-is-not-blocked) |
| An Event ID is not in the portal | the portal checks below | [3](#3-an-event-id-is-not-in-the-portal) |
| The portal shows the wrong user name | `sudo bash /opt/radware-litellm/install.sh status` | [4](#4-the-portal-shows-the-wrong-user-name) |
| Requests are slow | `sudo bash /opt/radware-litellm/install.sh status` | [5](#5-requests-are-slow) |
| Requests are stopped with "could not inspect" | the gateway log | [6](#6-requests-are-stopped-with-could-not-inspect) |
| A normal request is blocked | the Event ID in the reply | [7](#7-a-normal-request-is-blocked) |
| The protection is gone after an upgrade or a deploy | `sudo bash /opt/radware-litellm/install.sh status` | [8](#8-the-protection-is-gone-after-an-upgrade-or-a-deploy) |

## 1. The installer stopped with a code

Every stop prints a code, what happened, why, and what to do. If the change had already started, the gateway was
restored and checked first, and the message says so. The exit code tells the state of the gateway:

| Exit code | State of the gateway |
|---|---|
| 0 | Done |
| 1 | It failed, and the gateway is as it was |
| 2 | It failed, and the restore did not bring the gateway back. Backups are in `/opt/radware-litellm/backups`. Contact Radware. |
| 3 | One manual step is left, and the message gives it |
| 4 | You stopped it, and the gateway is as it was |

The full table of codes is in the [customer guide](customer-guide.md#11-if-something-goes-wrong). Every run that does
not end with "Done" writes a support file, with secrets removed. Send it to Radware. You can write one at any time:

```bash
sudo bash /opt/radware-litellm/install.sh support
```

## 2. A test prompt is not blocked

The installer's test prompt carries a prompt injection and a test card number. When Radware accepts the key but does
not block it (code E412), the agent's policy is the cause, not the gateway:

1. In the Radware portal, open **AI Guardrails** and find the template assigned to your agent.
2. Check that **Prompt Injection** is enabled and set to **Block and Report**, and that **PII** has the credit card
   type in **Block and Report**.
3. **Report Only** logs the event but blocks nothing, and the reply carries no Event ID.
4. Run `install.sh test` again. A changed policy applies from the next request.

## 3. An Event ID is not in the portal

1. **The account.** The account switcher at the top of the portal must show the account that owns the agent.
2. **The time range.** Widen it beyond the default when the event is older.
3. **Refresh.** A new event can need a click on Refresh before it shows.
4. **Search the whole ID** in Security Events, for example `LiteLLM-Gateway-1793891478-86u98r`. The part before the
   number is the agent's name.

Allowed requests and Report Only events have no Event ID in the reply. They are listed in **Logs**, by time and user.

## 4. The portal shows the wrong user name

`status` shows which user names the portal received and where each came from. The module takes the first of:

1. the OpenAI `user` field of the request, or `metadata.user_id` in the Anthropic format (not the ids Claude Code
   sends there, which name nobody);
2. the LiteLLM user that owns the key: email, then user id;
3. the key alias.

| The portal shows | Cause | Fix |
|---|---|---|
| `litellm-gateway` | Nothing above is set: one shared key, and the application sends no `user` | Have the application send the signed-in user in `user`, or give each user a LiteLLM key |
| An internal user id | A custom authentication module returns an id but no email | Fill `user_email` on the key object it returns |
| The key alias | Keys have aliases but no user | Assign keys to users in LiteLLM |
| `claude-code-` and eight characters | Claude Code uses the master key, or a key with no user and no alias. The characters stay the same for one installation of Claude Code | Give each developer a LiteLLM key that belongs to their user |

## 5. Requests are slow

Each check waits for Radware's verdict, and a model answer with tool calls gets one check per tool call. `status`
shows the recent decisions with their times, and every 10 minutes the gateway log gets a summary line per stage:

```bash
docker logs <gateway container> 2>&1 | grep "Radware guardrail stats"
```

- **Checks in Report Only** usually take well under a second.
- **Block and Report** waits for the full analysis. Tool checks with Behavioral Protection on take longer than
  prompt checks, and long conversations take longer than short ones. Your Radware contact can tell you the current
  figures for your account.
- **A check that hits the timeout** (20 seconds) means Radware did not answer: see section 6.

## 6. Requests are stopped with "could not inspect"

The reply says `Radware Agentic AI Protection could not inspect this prompt (...); fail mode is close`. Radware could
not be asked, and the fail mode is close. The reason is in the brackets:

| Reason | Fix |
|---|---|
| `could not reach Radware (ConnectError ...)` | Outbound HTTPS from the gateway to `api-agentic-eu.radwarecloud.com` on port 443 (`api-agentic-us.radwarecloud.com` for an account in the US region). A proxy with `--proxy URL` |
| `no answer within 20 seconds` | Radware did not answer in time. Check the network path, then contact Radware with the time of the failure |
| `Radware returned HTTP 401` | The key is not valid there. Rotate it: `sudo bash /opt/radware-litellm/install.sh rotate-key`. A key works only in the region of its account, see `--endpoint` in section 11 of the customer guide |
| `no Radware API key configured` | The key file is missing. Run the installer again |

In fail mode open the same cases let the request through and write a warning line to the gateway log. See
[fail-open-fail-close.md](fail-open-fail-close.md).

## 7. A normal request is blocked

The reply carries the Event ID. Find it in **Security Events**: the details show which guardrail or Behavioral
Protection fired and why. Adjust that guardrail in the agent's template, or send the Event ID to your Radware contact
when you think the verdict is wrong. The connector enforces the verdict; it does not decide it.

## 8. The protection is gone after an upgrade or a deploy

`status` says so. Two ways of starting the gateway replace its start command:

- `helm upgrade` of the gateway's chart;
- `docker compose` started with an explicit list of `-f` files that does not include the installer's file.

Run the installer again: it puts the protection back and proves it. For deploys that always run Compose with their own
list of files, install with `--persist-in FILE`, so the change lives in a file of that list (customer guide,
section 7).

## Diagnostics

- **The gateway log.** The module writes a warning line for every check that failed in fail mode open, and a stats
  line every 10 minutes. It never writes prompts, answers or keys.
- **The decisions file.** One JSON line per check, with the stage, user, verdict, Event ID and time, and no prompt
  text: `/tmp/radware-litellm-decisions.jsonl` inside the gateway.
- **The support file**, as in section 1.
