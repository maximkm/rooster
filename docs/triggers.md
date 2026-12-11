# Built-in Triggers Guide

Choose a trigger by what you are waiting for. All 11 built-in triggers work in foreground CLI (`rooster watch ...`, add `--json` for scripts), durable MCP (`create_*_monitor`), and Streamable HTTP MCP Events (`rooster serve-events`).

## Quick Chooser

| What are you waiting for? | CLI Example | Prerequisite |
| :--- | :--- | :--- |
| **GitHub Actions CI run** | `rooster watch ci owner/repo --branch main` | Authenticated `gh` CLI |
| **GitHub PR review / checks / merge** | `rooster watch pr owner/repo 42 --watch-checks` | Authenticated `gh` CLI |
| **Jira comment / status / assignee** | `rooster watch jira PROJ-1234 --ignore-author alice` | `JIRA_URL` + Keychain/env PAT |
| **Git remote push or new tag** | `rooster watch git main --remote origin` | Local `git` CLI |
| **Kubernetes Job or Pod Ready** | `rooster watch k8s train-job-1 -n ml` | Authenticated `kubectl` |
| **Local PID / training script exit** | `rooster watch pid train 48192 --log-file train.log` | None (stdlib only) |
| **Local/remote TCP port or HTTP health** | `rooster watch ready db localhost:5432` | None (stdlib only) |
| **File / artifact created or modified** | `rooster watch file ckpt outputs/model.pt --mode exists` | None (stdlib only) |
| **Log pattern (success / OOM / error)** | `rooster watch log train train.log --success "Done" --failure "OOM"` | None (stdlib only) |
| **HTTP JSON status field** | `rooster watch http job-42 https://api.example.com/jobs/42` | None (stdlib only) |
| **YTsaurus YQL query** | `rooster watch yql <query_id> --proxy ytsaurus.example.com` | `yt` CLI + `ROOSTER_YQL_ALLOWED_PROXIES` |
| **Any SSH / shell probe** *(CLI-only)* | `rooster watch cmd run-7 --success "Done" -- ssh box "tail train.log"` | None |

---

## Common Examples

```bash
# GitHub Actions CI (reports failed job & step names on failure)
rooster watch ci owner/repo --branch main --interval 30 --for 2h

# GitHub PR (reviews, comments, CI checks, or merge/close)
rooster watch pr owner/repo 42 --watch-checks --ignore-author my-handle

# Jira ticket (ignores your own replies, wakes on new comment or status change)
rooster watch jira PROJ-1234 --ignore-author alice --any-status-change --interval 60

# Local PID exit with PID-reuse & zombie detection + optional log tail
rooster watch pid train-job 48192 --exit-code-file job.exit --log-file logs/train.log

# TCP port or HTTP health endpoint with JSON output for scripts
rooster watch ready postgres localhost:5432 --interval 5 --for 10m --json
rooster watch ready api http://localhost:8000/health --body-regex "ok"

# Git remote branch push or new release tag
rooster watch git main --remote origin --interval 30 --for 6h
rooster watch git refs/tags/v1.0.0 --mode exists

# Kubernetes Job completion or Pod Ready (wakes early on CrashLoopBackOff)
rooster watch k8s train-job-1 -n ml --interval 30 --for 12h
rooster watch k8s trainer-0 --kind pod -n ml --wait-ready
```

---

## Full Transport & Sandbox Reference

| Trigger | MCP Tool | CLI `watch` | MCP Events Name | Sandbox / Security Notes |
| :--- | :--- | :--- | :--- | :--- |
| **GitHub Actions** | `create_github_actions_monitor` | `rooster watch ci` | `rooster.github.actions.finished` | Uses local `gh` CLI; no inline tokens |
| **GitHub PR** | `create_github_pr_monitor` | `rooster watch pr` | `rooster.github.pr.updated` | Uses local `gh` CLI; no inline tokens |
| **Jira Issue** | `create_jira_monitor` | `rooster watch jira` | `rooster.jira.issue.updated` | PAT pinned to `JIRA_URL` / `ROOSTER_JIRA_ALLOWED_HOSTS`; redirects blocked |
| **Local Process** | `create_process_monitor` | `rooster watch pid` | `rooster.process.exited` | `exit_code_file` / `log_file` sandboxed inside `workspace_cwd` |
| **Endpoint Ready** | `create_endpoint_monitor` | `rooster watch ready` | `rooster.endpoint.ready` | Loopback + public IPs allowed; blocks non-loopback private IPs by default |
| **Git Remote Ref** | `create_git_monitor` | `rooster watch git` | `rooster.git.ref.updated` | `GIT_ALLOW_PROTOCOL` hardened; blocks `ext::` helpers and inline passwords |
| **Kubernetes Job/Pod** | `create_k8s_monitor` | `rooster watch k8s` | `rooster.k8s.resource.ready` | Uses local `kubectl` / `KUBECONFIG`; DNS-1123 name validation |
| **Local Log** | `create_log_monitor` | `rooster watch log` | `rooster.log.pattern.matched` | Inode/rotation-aware scan sandboxed inside `workspace_cwd` |
| **File / Path** | `create_file_monitor` | `rooster watch file` | `rooster.file.changed` | Sandboxed inside `workspace_cwd` |
| **HTTP JSON** | `create_http_json_monitor` | `rooster watch http` | `rooster.http.status.changed` | Blocks private/loopback/metadata IPs (`ROOSTER_HTTP_ALLOW_PRIVATE=1` opt-in) & redirects |
| **YQL Query** | `create_yql_monitor` | `rooster watch yql` | `rooster.yql.query.finished` | Proxy allowlist via `ROOSTER_YQL_ALLOWED_PROXIES` |
| **CLI Probe** | *(CLI-only)* | `rooster watch cmd` | *(not exposed)* | Local foreground CLI only |
| **Custom JSON** | `create_json_monitor` | `rooster watch json` | *(not exposed)* | Hash-pinned executable in `adapters.toml` |
