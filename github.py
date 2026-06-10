"""Minimal async GitHub REST client: auth, retries and error mapping.

The token comes from GITHUB_TOKEN (a fine-grained PAT or a GitHub App
installation token) and is only ever sent to api.github.com. httpx drops the
Authorization header when a redirect leaves that origin, which is what happens
for job log downloads.

Every failure the model can act on is raised as a ToolError.
"""

import asyncio
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone

import httpx
from mcp.server.mcpserver.exceptions import ToolError

API_URL = "https://api.github.com"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 30
MAX_LOG_LINE_CHARS = 500


def client() -> httpx.AsyncClient:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise ToolError("GITHUB_TOKEN is not set.")
    return httpx.AsyncClient(
        base_url=API_URL,
        timeout=TIMEOUT,
        follow_redirects=True,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-mcp",
        },
    )


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        message = body["message"]
        details = [e.get("message") for e in body.get("errors", []) if isinstance(e, dict)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return resp.reason_phrase
    return "; ".join([message, *filter(None, details)])


def _rate_limit_wait(resp: httpx.Response) -> float | None:
    """Seconds to wait if this response is a rate limit, else None."""
    if resp.status_code not in (403, 429):
        return None
    retry_after = resp.headers.get("retry-after", "")
    if retry_after.isdigit():
        return float(retry_after)
    if resp.headers.get("x-ratelimit-remaining") == "0":
        reset = resp.headers.get("x-ratelimit-reset", "")
        return max(float(reset) - time.time(), 0) + 1 if reset.isdigit() else 60
    # GitHub asks for at least a minute when a secondary limit has no headers.
    if resp.status_code == 429 or "rate limit" in _message(resp).lower():
        return 60
    return None


def _error(resp: httpx.Response) -> ToolError:
    status, message = resp.status_code, _message(resp)
    if status == 401:
        return ToolError("GitHub 401: token invalid or expired.")
    if status == 403:
        needed = resp.headers.get("x-accepted-github-permissions")
        hint = f" Required permission: {needed}." if needed else ""
        return ToolError(f"GitHub 403: token lacks permission ({message}).{hint}")
    if status == 404:
        return ToolError(
            "GitHub 404: repo not found or token cannot see it (or the run, commit "
            f"or issue number does not exist): {resp.request.url.path}"
        )
    return ToolError(f"GitHub {status}: {message}")


async def request(
    http: httpx.AsyncClient, method: str, url: str, *, stream: bool = False, **kwargs
) -> httpx.Response:
    """Send a request, retrying what is safe to retry.

    Rate-limited requests were not processed, so any method is retried. Gateway
    errors and network failures are only retried for GET: a POST may already
    have created something.

    With stream=True the caller must close the returned response.
    """
    idempotent = method == "GET"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        last = attempt == MAX_ATTEMPTS
        try:
            resp = await http.send(http.build_request(method, url, **kwargs), stream=stream)
            if resp.is_success:
                return resp
            await resp.aread()
        except httpx.TransportError as e:
            if not idempotent or last:
                unsure = "" if idempotent else " The request may still have been applied."
                raise ToolError(f"GitHub request failed: {type(e).__name__}.{unsure}") from e
            wait = 2 ** (attempt - 1)
        else:
            wait = _rate_limit_wait(resp)
            if wait is not None:
                if wait > MAX_WAIT_SECONDS or last:
                    reset = datetime.fromtimestamp(time.time() + wait, timezone.utc)
                    raise ToolError(
                        f"GitHub rate limit hit. It resets at {reset:%Y-%m-%d %H:%M:%S} UTC "
                        f"(in about {wait:.0f}s). Try again after that."
                    )
            elif resp.status_code in (502, 503, 504) and idempotent and not last:
                wait = 2 ** (attempt - 1)
            else:
                raise _error(resp)
        print(f"retrying {method} {url} in {wait:.0f}s (attempt {attempt})", file=sys.stderr)
        await asyncio.sleep(wait)
    raise AssertionError("unreachable")


async def get_json(http: httpx.AsyncClient, url: str, **params):
    params = {k: v for k, v in params.items() if v is not None}
    return (await request(http, "GET", url, params=params)).json()


async def get_log(http: httpx.AsyncClient, url: str, tail: int) -> tuple[list[str], list[str]]:
    """Stream a plain-text log; return its last lines and its last error lines."""
    lines: deque[str] = deque(maxlen=tail)
    errors: deque[str] = deque(maxlen=10)
    resp = await request(http, "GET", url, stream=True)
    try:
        async for line in resp.aiter_lines():
            line = line[:MAX_LOG_LINE_CHARS]
            lines.append(line)
            if "##[error]" in line:
                errors.append(line)
    except httpx.TransportError as e:
        raise ToolError(f"Log download failed: {type(e).__name__}.") from e
    finally:
        await resp.aclose()
    return list(lines), list(errors)
