# Security Policy

## Threat Model & Core Invariants

Rooster is designed as a **local-first, fail-closed** event-driven wake engine for AI coding agents. Its security boundaries are enforced in code and tested in CI:

1. **No inline credentials in monitor state:** Monitor configs reject embedded URL credentials (`user:pass@host`) and secret-looking keys/values before reaching Temporal SQLite or logs. Secrets stay in local auth stores (macOS Keychain via `JIRA_PERSONAL_TOKEN_COMMAND`, authenticated `gh` / `kubectl` / `git` CLIs, or allowlisted env vars).
2. **Hash-pinned adapter execution (Temporal / MCP):** Durable monitors can only run executables explicitly listed in `adapters.toml` with a verified `sha256` digest, `allowed_cwd_roots`, and a minimal allowlisted environment (`shell=False`).
3. **SSRF & redirect protection:**
   - `http-json` blocks non-global/private/loopback/IPv4-mapped IPv6 IPs by default (explicit local opt-in via `ROOSTER_HTTP_ALLOW_PRIVATE=1`) and disables HTTP redirects.
   - `jira-issue` pins `Authorization: Bearer` transmission to allowlisted hosts (`JIRA_URL` or `ROOSTER_JIRA_ALLOWED_HOSTS`) and disables HTTP redirects.
   - `mcp_events` (`rooster serve-events`) enforces HTTPS callbacks, pins DNS resolution to public IPs (blocking RFC1918, loopback, link-local, and IPv4-mapped IPv6), disables redirects, signs webhooks with Standard Webhooks HMAC-SHA256, and refuses local file/log/process subscriptions when `--workspace` is `/` or `$HOME`.
4. **Prompt-injection boundary:** External summaries and evidence are treated as untrusted data, bounded in size, redacted before logging/storage, and accompanied by a reminder to verify the primary source before acting.
5. **Local trust boundary:** `dev.rooster.temporal` binds exclusively to `127.0.0.1` without mTLS. Rooster assumes a single-user local workstation trust boundary.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities. Instead, report it privately via [GitHub Security Advisories](https://github.com/maximkm/rooster/security/advisories/new) with reproduction steps and impact. We aim to acknowledge reports within 72 hours.
