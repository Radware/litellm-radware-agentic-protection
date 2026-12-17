# Security Policy

## Reporting a vulnerability

If you believe you have found a security issue in this connector (the module, the installer, the pre-check, the
hand-made kit, or the documentation), please report it privately. **Do not open a public GitHub issue for security
reports.**

- Report it through Radware's official support channel ([support.radware.com](https://support.radware.com)) or your
  Radware account team, and ask that it reach Radware Product Security.
- Please include the affected file or function, a description, and steps to reproduce.

We will acknowledge your report, investigate, and keep you informed of the fix.

## Scope

This repository is the integration between a LiteLLM gateway and Radware Agentic AI Protection. The detection engine
and every enforcement decision live in the Radware service. This repository contains the guardrail module that LiteLLM
loads, the installer and pre-check scripts, and the documentation. Findings in those are in scope.

## Handling the Radware API key

- The key is a **Radware** key (`sk-rdwr-...`), not a model provider key.
- The installer asks for it with hidden input, or reads it from a file (`--key-file`). It stores it in
  `/opt/radware-litellm/key`, readable by root only, and passes it to the gateway as a mounted file or a Kubernetes
  Secret. It never goes on a command line, into an environment variable of the gateway, or into a log.
- The module reads the key file on every check, so `rotate-key` replaces it with no restart. `uninstall` removes it.
- Out-of-path requests carry the key **only in the `Authorization` header** (since 0.5.2, as Radware asks: up to
  0.5.1 it was in the request body as `ApiKey`). The module never logs request headers or bodies and never reads an
  HTTP error body, which can echo the request.
- The support file of the installer is scrubbed of secrets by their form and by their actual values, and is not
  written if a known secret is still found in it.
- **Never commit a real key** to source, screenshots or issues.

## Enforcement behaviour worth knowing

- **The fail mode is your choice.** `close` (recommended): when Radware cannot answer, the request is stopped. `open`:
  it goes through, and the gateway log gets a warning line for each one. See
  [docs/fail-open-fail-close.md](docs/fail-open-fail-close.md).
- **A blocked verdict is final.** The module never retries a request that Radware blocked; it retries only quick
  transport failures (a refused connection, HTTP 429 or 5xx).
- **A caller cannot switch the protection off.** The module ignores per-request opt-outs such as
  `disable_global_guardrails`.
- **LiteLLM's Responses WebSocket mode is turned off**, because LiteLLM applies no guardrails there. Clients fall back
  to HTTP by themselves.
- Streamed replies are held until they are checked.

## Supported versions

The latest release is the supported version.
