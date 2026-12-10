# Contributing

Rooster is a local reliability and delivery system. Changes must preserve explicit state ownership, fail-closed delivery semantics and reversible installation.

## Local checks

Create an isolated environment and install the pinned runtime plus development tools:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock.txt
.venv/bin/pip install --no-deps -e .
.venv/bin/pip install -e '.[dev]'
```

Run deterministic checks first:

```bash
.venv/bin/ruff check rooster tests templates
.venv/bin/python -m compileall -q rooster tests templates
.venv/bin/python -m pytest -q --ignore=tests/test_workflows.py
```

Then run Temporal time-skipping tests when the Temporal test server is available:

```bash
.venv/bin/python -m pytest -q tests/test_workflows.py
```

Changes to Desktop wake delivery additionally require a live release gate against the current Codex Desktop bundle. A private IPC acknowledgement is not delivery proof unless the deterministic queue ID or event marker can be reconciled.

## Compatibility

Workflow names and task queues are versioned. Incompatible workflow changes require new V2 names while the V1 worker remains available for existing executions. Never edit an installed immutable release in place.
