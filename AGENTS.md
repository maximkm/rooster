# Rooster contributor guidance

- Treat `ARCHITECTURE.md` as the canonical structural, operational, and rollback map.
- Keep Temporal as the only monitor lifecycle owner; MCP remains a stateless control plane.
- Do not call direct `turn/start` against an active Codex Desktop writer. Deliver through its owner (steer, then the native queued follow-up route on explicit rejection) and reconcile deterministic message IDs or event markers.
- Private Desktop IPC is versioned and must fail closed when owner discovery, queue state, or acknowledgement is uncertain.
- Preserve immutable releases, the durable `DISABLED` marker, and rollback behavior.
- Never commit runtime state, Temporal SQLite, logs, credentials, session data, adapter registry contents, or generated caches.
- Run targeted checks first, then non-Temporal tests, then Temporal time-skipping tests when infrastructure is available.
