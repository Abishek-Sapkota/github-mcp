"""Tools against a mocked GitHub API. Nothing here touches the network."""

import asyncio
import importlib
import json
import time

import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError

import github
import server

API = "https://api.github.com"
REPO = "/repos/octo/app"
READ_TOOLS = {
    "list_failed_workflow_runs",
    "get_workflow_run_failure",
    "list_recent_commits",
    "get_commit_diff_summary",
    "search_issues",
    "get_issue",
}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPO", "octo/app")
    monkeypatch.delenv("GITHUB_MCP_ALLOW_WRITE", raising=False)
    importlib.reload(server)


@pytest.fixture
def api():
    with respx.mock(base_url=API, assert_all_called=False) as router:
        yield router


@pytest.fixture
def sleeps(monkeypatch):
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(github.asyncio, "sleep", fake_sleep)
    return waited


def call(tool, **args):
    return asyncio.run(getattr(server, tool)(**args))


def tool_names():
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


def issue(number, **extra):
    return {
        "number": number,
        "title": f"Issue {number}",
        "state": "open",
        "labels": [{"name": "bug"}],
        "html_url": f"https://github.com/octo/app/issues/{number}",
        "updated_at": f"2026-01-{number % 28 + 1:02}T00:00:00Z",
        "user": {"login": "ann"},
        "body": "text",
        "comments": 0,
    } | extra


def test_list_failed_workflow_runs(api):
    route = api.get(f"{REPO}/actions/runs").respond(
        json={
            "workflow_runs": [
                {
                    "id": 7,
                    "name": "CI",
                    "head_branch": "main",
                    "head_sha": "abcdef0123456789",
                    "head_commit": {"message": "Break it\n\nmore"},
                    "actor": {"login": "ann"},
                    "created_at": "2026-01-01T00:00:00Z",
                    "html_url": "https://github.com/octo/app/actions/runs/7",
                }
            ]
        }
    )
    [run] = call("list_failed_workflow_runs", branch="main", limit=500)["runs"]
    assert (run["id"], run["sha"], run["message"]) == (7, "abcdef0", "Break it")
    request = route.calls.last.request
    assert dict(request.url.params) == {"status": "failure", "branch": "main", "per_page": "50"}
    assert request.headers["authorization"] == "Bearer test-token"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == "2022-11-28"


def test_get_workflow_run_failure(api):
    job = {
        "id": 11,
        "name": "test",
        "conclusion": "failure",
        "html_url": "u",
        "steps": [
            {"number": 1, "name": "checkout", "conclusion": "success"},
            {"number": 2, "name": "pytest", "conclusion": "failure"},
        ],
    }
    api.get(f"{REPO}/actions/runs/7/jobs").respond(
        json={"total_count": 2, "jobs": [job, job | {"id": 12, "conclusion": "success"}]}
    )
    api.get(f"{REPO}/actions/jobs/11/logs").respond(
        302, headers={"Location": "https://logs.example.test/11"}
    )
    lines = [f"2026-01-01T00:00:00.000Z line {i}" for i in range(200)]
    lines.insert(5, "2026-01-01T00:00:00.000Z ##[error]boom")
    blob = api.get("https://logs.example.test/11").respond(text="\n".join(lines))

    [failed] = call("get_workflow_run_failure", run_id=7)["failed_jobs"]
    assert failed["failed_steps"] == [{"number": 2, "name": "pytest"}]
    tail = failed["log_tail"].splitlines()
    assert (len(tail), tail[0], tail[-1]) == (80, "line 120", "line 199")
    assert failed["error_lines"] == ["##[error]boom"]
    # The token must not follow the redirect to log storage.
    assert "authorization" not in blob.calls.last.request.headers


def test_expired_log_still_reports_job(api):
    api.get(f"{REPO}/actions/runs/7/jobs").respond(
        json={
            "total_count": 1,
            "jobs": [{"id": 11, "name": "test", "conclusion": "failure", "html_url": "u"}],
        }
    )
    api.get(f"{REPO}/actions/jobs/11/logs").respond(410, json={"message": "Gone"})
    [failed] = call("get_workflow_run_failure", run_id=7)["failed_jobs"]
    assert "410" in failed["log_unavailable"]


def test_list_recent_commits(api):
    route = api.get(f"{REPO}/commits").respond(
        json=[
            {
                "sha": "abcdef0123456789",
                "author": None,
                "commit": {"author": {"name": "Ann", "date": "d"}, "message": "Fix\nbody"},
            }
        ]
    )
    [commit] = call("list_recent_commits", branch="dev")["commits"]
    assert commit == {"sha": "abcdef0", "author": "Ann", "date": "d", "message": "Fix"}
    params = route.calls.last.request.url.params
    assert params["sha"] == "dev" and params["per_page"] == "20" and params["since"].endswith("Z")


def test_get_commit_diff_summary_caps_size(api):
    changed = {"status": "modified", "additions": 1, "deletions": 0, "patch": "x" * 5000}
    api.get(f"{REPO}/commits/abcdef0").respond(
        json={
            "sha": "abcdef0123456789",
            "author": {"login": "ann"},
            "commit": {"author": {"name": "Ann"}, "message": "m"},
            "stats": {"additions": 60, "deletions": 0},
            "files": [changed | {"filename": f"f{i}"} for i in range(60)],
        }
    )
    result = call("get_commit_diff_summary", sha="abcdef0")
    assert len(result["files"]) == 50 and result["files_omitted"] == "10"
    assert "truncated 3000 chars" in result["files"][0]["patch"]
    assert sum("patch" in f for f in result["files"]) == 10
    assert "patch_omitted" in result["files"][10]


def test_invalid_sha(api):
    with pytest.raises(ToolError, match="Invalid sha"):
        call("get_commit_diff_summary", sha="../../x")


def test_search_issues_queries_both_types(api):
    def reply(request):
        is_pr = "is:pull-request" in request.url.params["q"]
        item = issue(2, pull_request={}) if is_pr else issue(1)
        return httpx.Response(200, json={"total_count": 1, "items": [item]})

    route = api.get("/search/issues").mock(side_effect=reply)
    result = call("search_issues", query="timeout")
    assert result["total_matches"] == 2
    assert [(r["number"], r["is_pr"]) for r in result["results"]] == [(2, True), (1, False)]
    assert route.calls[0].request.url.params["q"] == "timeout repo:octo/app state:open is:issue"


def test_search_issues_with_type_and_all_states(api):
    route = api.get("/search/issues").respond(json={"total_count": 0, "items": []})
    call("search_issues", query="is:pr x", state="all")
    assert route.call_count == 1
    assert route.calls.last.request.url.params["q"] == "is:pr x repo:octo/app"


def test_search_issues_rejects_scope_qualifiers(api):
    with pytest.raises(ToolError, match="repo argument"):
        call("search_issues", query="x repo:other/thing")


def test_get_issue_returns_last_ten_comments(api):
    api.get(f"{REPO}/issues/3").respond(json=issue(3, comments=105, body="b" * 5000))

    def reply(request):
        page = int(request.url.params["page"])
        numbers = range(100) if page == 1 else range(100, 105)
        return httpx.Response(
            200,
            json=[{"user": None, "created_at": "d", "body": str(n)} for n in numbers],
        )

    api.get(f"{REPO}/issues/3/comments").mock(side_effect=reply)
    result = call("get_issue", number=3)
    assert [c["body"] for c in result["comments"]] == [str(n) for n in range(95, 105)]
    assert "truncated" in result["body"] and result["labels"] == ["bug"]


def test_create_issue(api):
    route = api.post(f"{REPO}/issues").respond(201, json=issue(9))
    result = call("create_issue", title="t", body="b", labels=["bug"])
    assert result["number"] == 9
    assert json.loads(route.calls.last.request.content) == {
        "title": "t",
        "body": "b",
        "labels": ["bug"],
    }


def test_create_issue_gateway_error_is_not_retried(api, sleeps):
    route = api.post(f"{REPO}/issues").respond(502)
    with pytest.raises(ToolError, match="502"):
        call("create_issue", title="t", body="b")
    assert route.call_count == 1 and not sleeps


@pytest.mark.parametrize("flag", [None, "0", "true"])
def test_create_issue_absent_by_default(monkeypatch, flag):
    if flag:
        monkeypatch.setenv("GITHUB_MCP_ALLOW_WRITE", flag)
        importlib.reload(server)
    assert tool_names() == READ_TOOLS


def test_create_issue_registered_with_flag(monkeypatch):
    monkeypatch.setenv("GITHUB_MCP_ALLOW_WRITE", "1")
    importlib.reload(server)
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools) == READ_TOOLS | {"create_issue"}
    hints = tools["create_issue"].annotations
    assert hints.read_only_hint is False and hints.destructive_hint is False


@pytest.mark.parametrize(
    "status, expected",
    [
        (401, "token invalid or expired"),
        (403, "token lacks permission.*Resource not accessible.*actions=read"),
        (404, "repo not found or token cannot see it"),
    ],
)
def test_error_mapping(api, status, expected):
    api.get(f"{REPO}/actions/runs").respond(
        status,
        json={"message": "Resource not accessible by personal access token"},
        headers={"x-accepted-github-permissions": "actions=read"},
    )
    with pytest.raises(ToolError, match=expected):
        call("list_failed_workflow_runs")


def test_error_reaches_mcp_caller(api):
    api.get(f"{REPO}/actions/runs").respond(401)
    with pytest.raises(ToolError, match="token invalid or expired"):
        asyncio.run(server.mcp.call_tool("list_failed_workflow_runs", {}))


@pytest.mark.parametrize(
    "limited",
    [
        httpx.Response(429, headers={"retry-after": "2"}),
        httpx.Response(403, headers={"retry-after": "2"}),
        httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}),
    ],
)
def test_rate_limit_retry(api, sleeps, limited):
    api.get(f"{REPO}/commits").mock(side_effect=[limited, httpx.Response(200, json=[])])
    assert call("list_recent_commits")["commits"] == []
    assert len(sleeps) == 1 and sleeps[0] <= 2


def test_long_rate_limit_reports_reset(api, sleeps):
    api.get(f"{REPO}/commits").respond(
        403,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 900)},
    )
    with pytest.raises(ToolError, match=r"resets at .* UTC"):
        call("list_recent_commits")
    assert not sleeps


def test_gateway_errors_back_off_then_fail(api, sleeps):
    route = api.get(f"{REPO}/commits").respond(503)
    with pytest.raises(ToolError, match="503"):
        call("list_recent_commits")
    assert route.call_count == 4 and sleeps == [1, 2, 4]


def test_timeout_is_retried(api, sleeps):
    api.get(f"{REPO}/commits").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json=[])]
    )
    assert call("list_recent_commits")["commits"] == []


@pytest.mark.parametrize(
    "repo", ["app", "a/b/c", "../x", "octo/..", "octo/app?x=1", "octo/app\n", "o o/app"]
)
def test_invalid_repo(api, repo):
    with pytest.raises(ToolError, match="Invalid repo"):
        call("list_recent_commits", repo=repo)
    assert not api.calls


def test_missing_repo(monkeypatch):
    monkeypatch.delenv("GITHUB_REPO")
    importlib.reload(server)
    with pytest.raises(ToolError, match="GITHUB_REPO is not set"):
        call("list_recent_commits")


def test_missing_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(ToolError, match="GITHUB_TOKEN is not set"):
        call("list_recent_commits")
