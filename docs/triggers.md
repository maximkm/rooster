# Built-in Triggers Reference

Every built-in trigger works in three modes using the exact same observation contract:

1. **Foreground CLI (`rooster watch ...`)** — zero background daemon, runs on **macOS & Linux** (add `--json` for structured output).
2. **Durable MCP (`create_*_monitor`)** — Temporal-backed, survives sleep/restart/closed chats.
3. **Streamable HTTP MCP Events (`rooster serve-events`)** — signed Standard Webhooks (`events/subscribe`).

## Complete Catalog

| Trigger | MCP Tool | CLI `watch` | MCP Events Name | Auth / Sandbox Notes |
| :--- | :--- | :--- | :--- | :--- |
| **GitHub Actions** | `create_github_actions_monitor` | `rooster watch ci` | `rooster.github.actions.finished` | Uses local `gh` CLI; reports failed job & step names |
| **GitHub PR** | `create_github_pr_monitor` | `rooster watch pr` | `rooster.github.pr.updated` | Uses local `gh` CLI (`--watch-checks`, `--ignore-author`) |
| **Jira Issue** | `create_jira_monitor` | `rooster watch jira` | `rooster.jira.issue.updated` | Reads `JIRA_URL` + `JIRA_PERSONAL_TOKEN` / Keychain `JIRA_PERSONAL_TOKEN_COMMAND`; PAT pinned to allowlisted hosts |
| **Local Process** | `create_process_monitor` | `rooster watch pid` | `rooster.process.exited` | PID-reuse (`ps lstart`) + zombie (`Z`) detection; optional `exit_code_file` & `log_file` tail inside `workspace_cwd` |
| **Endpoint Ready** | `create_endpoint_monitor` | `rooster watch ready` | `rooster.endpoint.ready` | TCP (`localhost:5432`) or HTTP(S) status + optional `body_regex`; blocks non-loopback private IPs by default |
| **Git Remote Ref** | `create_git_monitor` | `rooster watch git` | `rooster.git.ref.updated` | `changed` / `exists` / `matches` via `git ls-remote`; `GIT_ALLOW_PROTOCOL` hardened |
| **Kubernetes Job/Pod** | `create_k8s_monitor` | `rooster watch k8s` | `rooster.k8s.resource.ready` | Uses local `kubectl`; wakes early with `ANOMALY` on `CrashLoopBackOff` / `ImagePullBackOff` |
| **Local Log** | `create_log_monitor` | `rooster watch log` | `rooster.log.pattern.matched` | Incremental UTF-8 log scan (inode/rotation-aware) inside `workspace_cwd` |
| **File / Path** | `create_file_monitor` | `rooster watch file` | `rooster.file.changed` | `exists` / `missing` / `modified` (`sha256`+mtime) / `size_at_least` inside `workspace_cwd` |
| **HTTP JSON** | `create_http_json_monitor` | `rooster watch http` | `rooster.http.status.changed` | Dotted `status_path` classification; SSRF & redirect blocked (`ROOSTER_HTTP_ALLOW_PRIVATE=1` for local opt-in) |
| **YQL Query** | `create_yql_monitor` | `rooster watch yql` | `rooster.yql.query.finished` | YTsaurus Query Tracker via `yt` CLI (`ROOSTER_YQL_ALLOWED_PROXIES`) |
| **CLI Probe** | *(CLI-only)* | `rooster watch cmd` | — | Any read-only command + stdout regexes (`-- ssh box "tail -n 30 train.log"`) |
| **Custom JSON** | `create_json_monitor` | `rooster watch json` | — | Any hash-pinned executable registered via `rooster adapter register` |

## Everyday CLI Examples

```bash
# GitHub Actions CI run
rooster watch ci owner/repo --branch main --interval 30 --for 2h

# GitHub PR review, comment, or CI checks
rooster watch pr owner/repo 42 --watch-checks --ignore-author my-handle

# Jira ticket reply or status transition
rooster watch jira PROJ-1234 --ignore-author alice --any-status-change

# Local PID exit with log tail
rooster watch pid train-job 48192 --log-file logs/train.log --interval 15

# TCP port or HTTP health endpoint (JSON output for scripts)
rooster watch ready postgres localhost:5432 --interval 5 --for 10m --json
rooster watch ready api http://localhost:8000/health --body-regex "ok"

# Git remote branch push or new tag
rooster watch git main --remote origin --interval 30 --for 6h
rooster watch git refs/tags/v1.0.0 --mode exists

# Kubernetes Job or Pod
rooster watch k8s train-job-1 -n ml --interval 30 --for 12h
rooster watch k8s trainer-0 --kind pod -n ml --wait-ready

# Remote SSH command probe (replaces `while ssh ...; sleep`)
rooster watch cmd train-run-7 \
  --success "Training complete" --failure "CUDA out of memory|Traceback" \
  --interval 60 --for 12h -- ssh gpu-box "tail -n 30 /workspace/train.log"
```
