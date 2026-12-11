## Summary

<!-- Describe what this PR changes and why. -->

## Verification

- [ ] `ruff check rooster templates tests`
- [ ] `python -m compileall -q rooster templates tests`
- [ ] `pytest -q --ignore=tests/test_workflows.py`
- [ ] `pytest -q tests/test_workflows.py`
- [ ] No credentials, internal URLs, or runtime state committed
