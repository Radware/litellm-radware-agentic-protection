# AGENTS.md - working in this repository (Claude, Codex, or any coding agent)

This repository is the Radware Agentic AI Protection connector for LiteLLM gateways: a LiteLLM guardrail module, a
one-command installer with a read-only pre-check, a hand-made kit, and their documentation. Customers run the
installer on production gateways, so the bar is: **every change is proven on a real gateway before it ships, and
every block is found in the Radware portal.**

## Layout

| Path | What |
|---|---|
| `litellm/radware_agentic_guardrail.py` | The module LiteLLM loads (version in `__version__`, the release version) |
| `litellm/config.example.yaml` | The guardrail block and every setting |
| `installer/install.sh.in`, `installer/helper.py` | The installer. `helper.py` runs inside the gateway's own Python |
| `installer/precheck.sh.in`, `installer/precheck_helper.py` | The read-only pre-check |
| `manual/` | The hand-made kit: `settings.json`, `set-key.sh` |
| `scripts/build-release.py` | Builds every release file into `dist/` with one `SHA256SUMS` |
| `scripts/check-repo.py` | Hygiene gate run by CI: no keys, internal names, private addresses, long dashes or CRLF |
| `tests/test_*.py` | Unit tests (the module's need LiteLLM installed) |
| `tests/e2e/install-cycle.sh` | The installer on a real Compose gateway with mocks, as CI runs it |
| `tests/mocks/` | A mock model and a mock Radware for tests |
| `docs/` | Customer guide (source of the PDF), troubleshooting, fail mode, design, validation |

## Rules

- **Never print or commit a key.** Radware keys (`sk-rdwr-...`) are read from files and travel only in the
  `Authorization` header, so never log the headers of a request, and never read an HTTP error body (it can echo the
  request).
- **Normal hyphens only, never long dashes**, in code, docs and generated documents. `check-repo.py` enforces it.
- **No customer, lab or person names** in this public repository. `check-repo.py` enforces the known ones.
- **Every documented command is executed before it ships**, on the OS it is written for, as a non-root user with
  `sudo`. A guide command that was not run is removed, not left looking tested.
- **The connector enforces Radware's verdict and waits for it.** No mode that skips or defers a check: a switch to
  Block and Report in the portal must take effect at once.
- **The fail mode is the customer's choice**, close recommended; open always logs a warning line.
- **A block is proven only when its Event ID is found in the Radware portal**, in the right account.
- Bump `__version__` and add a `CHANGELOG.md` section for every release; the tag is `v<version>`.

## Change workflow

1. Edit, then `python3 scripts/check-repo.py` and `python3 scripts/build-release.py`.
2. Unit tests on several LiteLLM versions (CI runs 1.74 to the latest):
   `python -m pip install "litellm[proxy]==<version>" pyyaml && python -m unittest discover -s tests -p "test_*.py"`.
3. `bash tests/e2e/install-cycle.sh` on a Linux host with Docker.
4. For installer or module changes: the full deployment-shape and failure suites on a lab host, live checks against
   Radware with the Event IDs found in the portal, and a clean-machine run of the guide. Record the round in
   `docs/validation.md`.
5. Tag `v<version>`: the release workflow builds `dist/`, attests it, and publishes the release with the guide PDF.

## Facts that cost time before

- LiteLLM loads a custom guardrail relative to the config file it was started with: the module goes beside it.
- After changing mounts or the config, `docker compose up -d`, not `restart`.
- An import error in a guardrail module makes LiteLLM exit at startup, so the installer proves the change on a
  temporary copy of the gateway first.
- LiteLLM runs no guardrails in its Responses WebSocket mode and on `/queue/chat/completions`: the module removes those
  routes.
- LiteLLM hands a guardrail only some of the tool calls in an answer, and which ones changes with the version. The module
  reads every answer itself (`OtherRoutes`).
- What a call is for comes from LiteLLM's own note (`call_type`), never from the address or the body of the request.
- A caller can send `disable_global_guardrails`: the module ignores it.
- Radware out-of-path allowed an identical prompt repeated in one ConversationID (2026-11), so every prompt check gets
  its own conversation.
- Validate with the real client libraries (openai, anthropic, google-genai): a block a client cannot parse is a pass in
  disguise.
