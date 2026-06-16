# github-mcp

An MCP server for DevOps and incident triage on top of the GitHub REST API.
An assistant connected to it can find failed GitHub Actions runs, read why they
failed, look at what changed recently and check whether the problem is already
reported.

It runs over stdio and is read-only by default. Needs Python 3.12 and
[uv](https://docs.astral.sh/uv/).

## Tools

Every tool takes an optional `repo` (`owner/name`); without it, `GITHUB_REPO`
is used.

| Tool | Arguments | Returns |
|---|---|---|
| `list_failed_workflow_runs` | `repo`, `branch`, `limit=10` | Failed runs: id, workflow, branch, short sha, commit subject, actor, time, URL |
| `get_workflow_run_failure` | `run_id`, `repo` | Failed jobs and steps, `##[error]` lines and the last 80 log lines of each |
| `list_recent_commits` | `repo`, `branch`, `since_hours=48`, `limit=20` | Short sha, author, date, subject |
| `get_commit_diff_summary` | `sha`, `repo` | Files with additions, deletions and truncated patches |
| `search_issues` | `query`, `repo`, `state="open"`, `limit=10` | Issues and PRs: number, title, state, labels, URL, `is_pr` |
| `get_issue` | `number`, `repo` | Title, body, labels, state, last 10 comments |
| `create_issue` | `title`, `body`, `labels`, `repo` | New issue number and URL. Only with `GITHUB_MCP_ALLOW_WRITE=1` |

## Authentication

The server reads a token from `GITHUB_TOKEN` and sends it as
`Authorization: Bearer <token>`. A fine-grained personal access token or a
GitHub App installation token both work.

### Create a fine-grained PAT

1. On GitHub, open Settings, Developer settings, Personal access tokens,
   Fine-grained tokens, then Generate new token.
2. Set a short expiration.
3. Choose the resource owner, then "Only select repositories" and pick the
   repositories to triage.
4. Under repository permissions, grant only:

| Permission | Access | Needed for |
|---|---|---|
| Actions | Read-only | Workflow runs, jobs and logs |
| Contents | Read-only | Commits and diffs |
| Issues | Read-only | Issue search and reading |
| Metadata | Read-only | Required by GitHub, selected automatically |
| Pull requests (optional) | Read-only | Pull requests in `search_issues` and `get_issue` on private repositories |

To enable `create_issue`, change Issues to Read and write. Leave it read-only
otherwise.

Organizations may require an owner to approve the token before it works.

### GitHub App installation tokens

Give the app the same permissions. Installation tokens expire after one hour
and this server does not refresh them: it reads `GITHUB_TOKEN` from its
environment, so restart it with a new token.

## Environment variables

| Variable | Required | Meaning |
|---|---|---|
| `GITHUB_TOKEN` | yes | Token used for all API calls |
| `GITHUB_REPO` | no | Default `owner/name` |
| `GITHUB_MCP_ALLOW_WRITE` | no | Set to `1` to register `create_issue` |

## Add to Claude Code

```sh
claude mcp add github-triage -e GITHUB_TOKEN=... -e GITHUB_REPO=owner/name -- uv run --directory /home/abi/stuff/github-mcp server.py
```

Replace the path with where you cloned the project. Claude Code stores the
value of `-e` in its configuration file, and typing the token on the command
line can leave it in your shell history, so use a narrowly scoped token with an
expiration.

Then ask, for example: "Why did the last CI run on main fail, and which commit
caused it?"

## Errors and reliability

- Requests time out after 20 seconds (10 to connect).
- Reads are retried with exponential backoff on 502, 503, 504 and network
  errors, up to 4 attempts. `create_issue` is not retried on these, to avoid
  duplicate issues.
- On a rate limit the server waits if the wait is 30 seconds or less,
  otherwise it reports when the limit resets.
- 401, 403 and 404 become short messages the model can act on: bad token,
  missing permission (with the permission GitHub asks for), or repo not visible.

## Design decisions

- **Task-shaped tools, not one tool per endpoint.** `get_workflow_run_failure`
  lists jobs, picks the failed ones and fetches their logs in one call. The
  model makes fewer calls and cannot get the sequence wrong.
- **Compact outputs.** Only the fields useful for triage are returned. Bodies,
  patches and logs are truncated, with a marker saying so.
- **Writes are opt-in.** `create_issue` is not registered unless enabled, so the
  model cannot see or call it. The token's permissions are the second barrier.
- **Narrow inputs.** `repo` and `sha` are validated before being put in a URL,
  and `search_issues` rejects `repo:`, `org:` and `user:` qualifiers.
- **Token handling.** The token is not logged and is not forwarded when a log
  download redirects to another host.

## Limitations

- Logs, commit messages and issue text are written by other people and can
  contain prompt injection. The server tells the model to treat them as data,
  which is not a guarantee. Be careful when enabling writes, especially on
  public repositories.
- Logs can contain sensitive values that GitHub did not mask. They are passed
  to the model as they are.
- The failed run list uses GitHub's `failure` status, so runs that timed out or
  failed at startup may not appear.
- `get_workflow_run_failure` reads logs for at most 5 failed jobs, from the
  first 100 jobs of the latest attempt.
- stdio only, and github.com only (no GitHub Enterprise Server).

## Tests

```sh
uv run pytest
```

GitHub is mocked with respx, so no token or network access is needed. One test
starts the server over stdio with the MCP client.
