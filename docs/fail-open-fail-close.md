# Fail mode: when Radware cannot answer

The module asks Radware for a verdict on every new prompt and on every tool call the model asks for, and waits for
it. When Radware cannot give a verdict, the **fail mode** decides what happens to the request. It is your choice.

| Fail mode | When Radware cannot answer | Use it for |
|---|---|---|
| **close** (recommended) | The request is stopped. The caller gets a reply that says Radware could not check it. | Production. Nothing reaches the model, and no tool call reaches the caller, unchecked. |
| **open** | The request goes through as if it had been allowed, and the gateway log gets a warning line for it. | A proof of concept, or a gateway where availability matters more than the check. |

The installer asks during a first install. To set it without the question, or to change it later:

```bash
sudo bash /opt/radware-litellm/install.sh --fail-mode open
```

The installer restarts the gateway once with the new setting and proves the protection again. For a hand-made
installation, set `"fail_mode"` in `settings.json` and restart the gateway: the module reads its settings when the
gateway starts.

## What counts as "cannot answer"

- Radware cannot be reached: DNS, connection or TLS failure, or the proxy refuses.
- No verdict within `radware_timeout` seconds (20 by default).
- Radware answers an error: HTTP 401 (key refused), 429 or 5xx after the retries, or a body without a verdict.
- No key is configured, or the key file cannot be read.

Quick failures (a refused connection, HTTP 429 or 5xx) are retried twice, with a short pause. A timeout is not
retried: the request has already waited `radware_timeout`, and the fail mode decides either way.

**A text that Radware has blocked never goes through because of an outage.** When Radware blocks several texts together, such
as new tool results, the module asks again to find the one to withhold. If Radware stops answering in the middle of that
search, all that is still in question is withheld from this request, in either fail mode. The next request asks again.

## What the user waits for during an outage

Each check waits at most `radware_timeout`. The checks of one request run one after another: the prompt first, then
each tool call of the model's answer. So when Radware does not answer at all, a request with a new prompt waits about
20 seconds, and one whose answer asks for a tool call about 40 seconds, before the fail mode decides. The next step of an
agent, which brings the tool's result, waits the same way (`history` in the log). Streamed replies are held until they
are checked, so the first streamed word comes after the same wait. When Radware refuses the connection outright, the
checks fail at once.

Claude Code sends a failed request up to three more times, so with fail mode close its user waits up to four times as
long before the message appears.

## Seeing it happen

In fail mode open, every request that went through unchecked writes a line like this to the gateway log:

```text
Radware prompt inspection failed (no answer within 20 seconds); fail mode open, allowed
```

Every 10 minutes the gateway log also gets one summary line per stage, with the number of checks, their waits and the
failures. To find both:

```bash
docker logs <gateway container> 2>&1 | grep -E "Radware (prompt|tool|history) inspection failed|Radware guardrail stats"
```

A check that Radware never answered does not appear in the Radware portal, so the gateway log is where an outage
shows. `install.sh status` reports recent failures too.
