"""Rooster: durable, event-driven wake-ups for coding agents."""

__version__ = "0.7.0"

APP_NAME = "Rooster"
MCP_NAME = "rooster"

# Frozen v1 contracts. They predate the rename and are referenced by running
# Temporal executions, registered adapters and Desktop queue ids; changing any
# of them is a migration (ARCHITECTURE.md "Naming and migration"), not a rename.
TASK_QUEUE = "codex-monitor-v1"
NAMESPACE = "codex-monitor"
MONITOR_WORKFLOW_NAME = "codex-monitor.v1.MonitorWorkflow"
DISPATCHER_WORKFLOW_NAME = "codex-monitor.v1.WakeDispatcherWorkflow"
ADAPTER_PROTOCOL = "codex-monitor/v1"

# Pre-rename installation, recognised only to migrate it.
LEGACY_APP_NAME = "Codex Monitor"
LEGACY_MCP_NAME = "codex-monitor"
