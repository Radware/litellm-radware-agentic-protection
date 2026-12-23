# Radware Agentic AI Protection for LiteLLM

Protect every application behind a **LiteLLM gateway** with **Radware Agentic AI Protection**, with no change to the
applications:

- **Every new user prompt is checked before the model sees it** - prompt injection, personal data and the other
  AI Guardrails of your Radware agent.
- **Every tool call the model asks for is checked before the application or agent runs it** - Radware's Behavioral
  Protection and Tool Control.
- **Every tool result is checked the first time it reaches the gateway, before the model gets it.** Content your
  policy blocks, such as a file with a password that an agent read, is withheld: the model gets a short notice in its
  place, in that request and every later one, and the conversation goes on.

Coding agents such as **Claude Code**, Codex and opencode work through the gateway with nothing to install on the
developers' machines. The module tells what the developer typed from what the coding agent added to the conversation, such
as the project's `CLAUDE.md`.

A blocked request gets a normal reply that carries the block notice and a Radware **Event ID**, so the user sees why
and the event can be found in the Radware portal, with the user's name and the session.

Installation is **one command**. A wizard finds your gateway, checks everything, asks for your Radware key, tries the
change on a temporary copy of the gateway, installs, and proves the protection with a test prompt that Radware must
block. On any failure it puts the gateway back as it was. Your LiteLLM configuration file is not edited.

## How it works

```text
 chat apps, agents,         LiteLLM gateway                          model providers
 automations  --------->  +------------------------------+  ------>  OpenAI, Azure, Anthropic,
                          |  Radware guardrail module    |           Google, Bedrock, ...
                          |  1. new prompt -> verdict    |
                          |  2. tool calls -> verdict    |
                          +--------------+---------------+
                                         | out-of-path verdict API (HTTPS)
                                         v
                            Radware Agentic AI Protection  ------>  Radware portal: events, users, sessions
```

The module is a LiteLLM guardrail (one Python file, LiteLLM's public API only, no extra packages). LiteLLM keeps
calling your providers directly: Radware is not placed in the path to them, and your provider keys never leave the
gateway. The steps of one agent run reach Radware as one conversation, from the application's session ID or, when it
sends none, grouped by the module itself, so Behavioral Protection sees an attack that unfolds over several steps.

## Quick start

On the machine that runs the gateway, while the gateway is up:

```bash
curl -fsSLO https://github.com/Radware/litellm-radware-agentic-protection/releases/latest/download/install.sh
curl -fsSLO https://github.com/Radware/litellm-radware-agentic-protection/releases/latest/download/SHA256SUMS
sha256sum -c SHA256SUMS --ignore-missing
sudo bash install.sh
```

The wizard asks for the Radware key (hidden as you type), asks what should happen when Radware cannot answer, shows
what it will change and asks you to confirm. It ends with the Event IDs of its test prompts, to find in the portal.

Before the installation day you can run the read-only pre-check. It changes nothing, needs no key, and writes a report
to send to Radware:

```bash
curl -fsSLO https://github.com/Radware/litellm-radware-agentic-protection/releases/latest/download/radware-precheck.sh
sudo bash radware-precheck.sh
```

## What you need

| You need | Where it comes from |
|---|---|
| A Radware agent and its API key | Radware portal (console.radwarecloud.com) - Agentic AI Protection - add a **Homegrown** agent with **Out-of-Path Enforcement**. The key is shown once: keep it safe. |
| Guardrails switched on for that agent | AI Guardrails: at least Prompt Injection and PII in **Block and Report**. Behavioral Protection in Block and Report for tool calls. |
| Root on the gateway machine | `sudo`. For Kubernetes: a machine where `kubectl` reaches the cluster, with rights to change the gateway's Deployment. |
| Outbound HTTPS from the gateway | To `api-agentic-eu.radwarecloud.com` on port 443, directly or through your proxy. For a Radware account in the US region: `api-agentic-us.radwarecloud.com`, set with `--endpoint`. |

## Commands

After the installation a copy of the installer stays in `/opt/radware-litellm/install.sh`.

| Command | What it does |
|---|---|
| `sudo bash install.sh` | Install. Run it again at any time: it proves the protection, and puts it back if an upgrade dropped it. |
| `sudo bash install.sh check` | Checks everything and writes a report. Changes nothing, needs no key. |
| `sudo bash /opt/radware-litellm/install.sh status` | Is the protection in force? Which users does the portal see? |
| `sudo bash /opt/radware-litellm/install.sh test` | Sends a test prompt through the gateway. It must be blocked. |
| `sudo bash /opt/radware-litellm/install.sh rotate-key` | Replaces the Radware key, with no restart. |
| `sudo bash /opt/radware-litellm/install.sh uninstall` | Puts everything back as it was. `--purge` also removes the logs. |
| `sudo bash /opt/radware-litellm/install.sh support` | Writes a support file for Radware, with secrets removed. |

## Rotate your Radware key

```bash
sudo bash /opt/radware-litellm/install.sh rotate-key
```

It asks for the new key, checks it with Radware from inside the gateway, and puts it in force only if Radware accepts
it. A refused key, or no answer from Radware, changes nothing. There is no restart and no interruption (in Kubernetes
the pods get the new key within about two minutes). It proves the new key with a test prompt whose Event ID now starts
with the name of the agent that owns the new key: that is how you know it is in force. Then retire the old key in the
portal.

## Upgrade

Download the new `install.sh` and `SHA256SUMS` as in the quick start, check the installer alone, and run it:

```bash
grep ' install.sh$' SHA256SUMS | sha256sum -c
sudo bash install.sh
```

It keeps the key, the fail mode and the endpoint, tries the new version on a temporary copy of the gateway, asks
before it applies it, and restarts the gateway once. For a hand-made installation, see section 9 of the customer
guide.

## Supported

| | |
|---|---|
| LiteLLM | 1.74 to 1.111 |
| How the gateway runs | Docker Compose, `docker run`, Podman, Kubernetes (including the official Helm chart and k3s), a systemd service, a process started by hand |
| Operating systems | Ubuntu 22.04 and 24.04, Red Hat Enterprise Linux 9 with SELinux enforcing |
| API formats | OpenAI chat completions and Responses, Anthropic `/v1/messages`, Google `generateContent` and `streamGenerateContent`, streamed or not |

Routes that LiteLLM passes on as they are (`/anthropic/...`, `/gemini/...` and similar) get the prompt check. The
customer guide lists every route.

## Installing by hand

For gateways whose configuration you manage yourself (GitOps, change control), [`manual/`](manual/) holds what the
installer would add: the module, `settings.json` and `set-key.sh`, which sets and rotates the key and checks it with
Radware first. The steps are in the [customer guide](docs/customer-guide.md), section 9.

## Documentation

| Document | What |
|---|---|
| [docs/customer-guide.md](docs/customer-guide.md) | Installation guide (also as a PDF on each release) |
| [docs/troubleshooting.md](docs/troubleshooting.md) | What to do when something does not work |
| [docs/fail-open-fail-close.md](docs/fail-open-fail-close.md) | What happens when Radware cannot answer |
| [docs/design.md](docs/design.md) | How it works and why it is built this way |
| [docs/validation.md](docs/validation.md) | What was tested, where and when |
| [CHANGELOG.md](CHANGELOG.md) | Changes per version |
| [SECURITY.md](SECURITY.md) | Reporting a vulnerability, key handling |

## Building from source

```bash
python3 scripts/build-release.py
```

It writes `dist/`: `install.sh` (with the module inside), `radware-precheck.sh`, the module, the hand-made kit and
`SHA256SUMS`. The unit tests need LiteLLM installed:

```bash
python3 -m pip install "litellm[proxy]" pyyaml
python3 -m unittest discover -s tests -p "test_*.py"
```

## License

MIT - see [LICENSE](LICENSE).
