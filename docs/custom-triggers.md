# Build Any Custom Trigger in 60 Seconds

Rooster's built-in triggers are just ordinary scripts implementing one tiny **stdin JSON → stdout JSON** contract (`codex-monitor/v1`). You can write a trigger for **Slurm, Airflow, Linear, GitLab MR, Buildkite, MLflow, or any internal API** in any language (Python, Bash, Go, Node) — and immediately get durable Temporal timers, retries, degradation detection, and same-chat wake-ups.

## 1. Scaffold from an existing template

```bash
rooster adapter init http-json ./my_trigger.py
```

Or write one from scratch — every poll receives one JSON object on `stdin` and prints one JSON object on `stdout`:

```python
#!/usr/bin/env python3
import json, sys

req = json.load(sys.stdin)
if req.get("phase") == "validate":
    print(json.dumps({"protocol": "codex-monitor/v1", "status": "pending", "summary": "ok"}))
    sys.exit(0)

# Replace with your read-only check (Slurm, Airflow, Linear, internal API...)
done = True
if done:
    print(json.dumps({
        "protocol": "codex-monitor/v1",
        "status": "terminal",
        "outcome": "succeeded",   # succeeded | failed | cancelled | anomaly
        "summary": "Slurm job 4812 completed.",
        "evidence": {"job_id": "4812"},
    }))
else:
    print(json.dumps({
        "protocol": "codex-monitor/v1",
        "status": "pending",
        "summary": "Still running.",
        "cursor": req.get("cursor", {}),
    }))
```

## 2. Register it (hash-pinned automatically)

```bash
chmod +x ./my_trigger.py
rooster adapter register slurm-job ./my_trigger.py \
  --allow-cwd-root "$HOME" \
  --env-var SLURM_CONF
```

Rooster records the script's **SHA-256 hash**, allowed workspace roots, and allowlisted env vars in `adapters.toml`. Now both foreground CLI and durable MCP work immediately:

```bash
rooster watch json slurm-job job-4812 --config '{"job_id": "4812"}'
```

Or via MCP from your agent: `create_json_monitor(adapter_name="slurm-job", subject_id="job-4812", config={"job_id": "4812"})`.

## 3. Or ask your AI agent to build it for you

Paste this into Antigravity, Codex, or Claude Code:

```text
Using `rooster adapter init http-json`, write a read-only Rooster trigger script for <Slurm / Linear / Airflow / our internal API>, test its `validate` and `observe` JSON output, and show me the `rooster adapter register` command so I can approve and register it.
```
