# MCP Events Guide (`rooster serve-events`)

Rooster includes a Streamable HTTP / MCP 2.0 **MCP Events** server (`rooster serve-events`) that delivers Temporal-backed external events over signed **Standard Webhooks**.

> **Note for local stdio clients:** Local stdio Codex CLI/Desktop uses Rooster's native Desktop IPC + App Server fallback; Antigravity and Claude Code use background `rooster watch` / `rooster wait`. Use `rooster serve-events` when connecting a Streamable HTTP MCP Events client.

## Starting the Server

```bash
export ROOSTER_EVENTS_AUTH_TOKEN="$(openssl rand -hex 32)"
rooster serve-events \
  --host 127.0.0.1 \
  --port 8765 \
  --workspace /path/to/your/project
```

- Binding to a non-loopback host (`0.0.0.0`) is refused unless `ROOSTER_EVENTS_AUTH_TOKEN` is set.
- Local file, log, and process events (`rooster.file.changed`, `rooster.log.pattern.matched`, `rooster.process.exited`) require a scoped `--workspace` directory (refused when serving from `/` or `$HOME`).
- For local testing against an HTTP loopback receiver, pass `--allow-private-callbacks` (and set `ROOSTER_EVENTS_ALLOW_PRIVATE_CALLBACKS=1` in the worker environment). In production, callbacks must use **HTTPS** and resolve only to public IPs.

## Supported JSON-RPC Methods

| Method | Description |
| :--- | :--- |
| `initialize` | Advertises `capabilities: { "events": {} }` (`protocolVersion: "2025-03-26"`). |
| `server/discover` | MCP 2.0 discovery (`supportedVersions: ["2026-07-28"]`, `capabilities: { "events": {} }`). |
| `events/list` | Returns all 11 built-in event types with `inputSchema` and `payloadSchema`. |
| `events/subscribe` | Validates callback URL + `whsec_` secret, performs signed challenge verification (`-32015` on failure), persists subscription, and starts a Temporal `MonitorWorkflow`. |
| `events/unsubscribe` | Removes subscription and cancels the backing Temporal monitor. Re-subscribing later cleanly increments `generation`. |

## Example: Subscribe to a GitHub Actions Run

```bash
curl -sS http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $ROOSTER_EVENTS_AUTH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "events/subscribe",
    "params": {
      "name": "rooster.github.actions.finished",
      "arguments": { "repo": "owner/repo", "branch": "main" },
      "delivery": {
        "mode": "webhook",
        "url": "https://your-client.example.com/mcp-events",
        "secret": "whsec_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
      },
      "ttlMs": 86400000
    }
  }'
```

## Verifying Standard Webhooks Signatures (Python)

Every verification challenge and event delivery includes `webhook-id`, `webhook-timestamp`, `webhook-signature`, and `X-MCP-Subscription-Id`:

```python
import base64, hashlib, hmac

def verify_rooster_webhook(headers: dict[str, str], body: bytes, secret: str) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    msg = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode("utf-8") + body
    expected = "v1," + base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode("ascii")
    return any(hmac.compare_digest(sig, expected) for sig in headers["webhook-signature"].split())
```
