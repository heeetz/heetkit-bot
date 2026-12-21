"""Sandboxed JavaScript for Script-mode custom commands (V8 through mini-racer).

A fresh V8 context per run: no files, keys, profile, timers that outlive the run or
network except ``api(url)``. Viewer input reaches the script only as JSON data, never
as code. Limits: wall time, V8 heap, ``api()`` calls, response size. The returned
value becomes the chat reply.
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx

from app.services.custom_ai_network import CustomAddressRefused, public_https_transport

SCRIPT_TIMEOUT_SECONDS = 5.0
SCRIPT_MEMORY_BYTES = 32 * 1024 * 1024
MAX_CONCURRENT_SCRIPTS = 2
MAX_WAITING_SCRIPTS = 8
MAX_API_CALLS = 3
API_TIMEOUT_SECONDS = 4.0
MAX_API_BYTES = 64 * 1024
MAX_URL_LENGTH = 2048

_slots = asyncio.Semaphore(MAX_CONCURRENT_SCRIPTS)
_waiting = 0

# The source is a function body: top-level ``return`` and ``await`` work.
_WRAPPER = """(async () => {{
const {{user, target, args, query, channel}} = {inputs};
const api = async (url) => {{ const r = JSON.parse(await __heetkit_api(String(url))); return r.error ? r : r.data; }};
const __result = await (async () => {{
{code}
}})();
return __result === undefined || __result === null ? "" :
  typeof __result === "object" ? JSON.stringify(__result) : String(__result);
}})()"""


class ScriptError(RuntimeError):
    """A script failed; ``reason`` is a short code safe for logs (no script or chat text)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _error(message: str, status: int | None = None) -> str:
    return json.dumps({"error": True, "status": status, "message": message})


async def _fetch(client: httpx.AsyncClient, url: str) -> str:
    parts = urlsplit(url)
    if len(url) > MAX_URL_LENGTH or parts.scheme.lower() != "https" or not parts.hostname:
        return _error("api() accepts public https:// addresses only.")
    try:
        async with client.stream("GET", url, headers={"Accept": "application/json, text/plain"}) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_API_BYTES:
                    return _error("The API reply is too large.", response.status_code)
            if response.status_code >= 400:
                return _error(f"The API returned HTTP {response.status_code}.", response.status_code)
    except CustomAddressRefused:
        return _error("api() accepts public https:// addresses only.")
    except httpx.TimeoutException:
        return _error("The API did not answer in time.")
    except httpx.HTTPError:
        return _error("The API could not be reached.")
    text = body.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        data = text.strip()
    return json.dumps({"data": data})


async def run_script(code: str, *, user: str, target: str, arguments: str, channel: str) -> str:
    """Run one Script-mode command and return its reply text ('' sends nothing)."""
    inputs = json.dumps({"user": user, "target": target, "args": arguments.split(),
                         "query": arguments, "channel": channel}, ensure_ascii=True)
    source = _WRAPPER.format(inputs=inputs, code=code)
    # The time limit includes waiting for a free slot, so a queue never answers stale chat.
    global _waiting
    if _waiting >= MAX_WAITING_SCRIPTS:
        raise ScriptError("busy")
    deadline = asyncio.get_running_loop().time() + SCRIPT_TIMEOUT_SECONDS
    _waiting += 1
    try:
        async with asyncio.timeout_at(deadline):
            await _slots.acquire()
    except TimeoutError:
        raise ScriptError("timeout") from None
    finally:
        _waiting -= 1
    try:
        return await _run(source, deadline)
    finally:
        _slots.release()


async def _run(source: str, deadline: float) -> str:
    from py_mini_racer import JSEvalException, JSOOMException, JSPromiseError, JSTimeoutException, MiniRacer

    calls = 0
    async with httpx.AsyncClient(transport=public_https_transport(), timeout=API_TIMEOUT_SECONDS,
                                 follow_redirects=False, trust_env=False) as client:
        async def api(url):
            nonlocal calls
            calls += 1
            if calls > MAX_API_CALLS:
                return _error(f"A script can call api() at most {MAX_API_CALLS} times.")
            return await _fetch(client, url if isinstance(url, str) else "")

        # mini-racer binds a context to the running loop, so it is created here (~50 ms).
        # shortcut: blocks the loop briefly per run; move to a worker if scripts get busy.
        context = MiniRacer()
        try:
            context.set_hard_memory_limit(SCRIPT_MEMORY_BYTES)
            async with context.wrap_py_function(api) as js_api:
                context.eval("this")["__heetkit_api"] = js_api
                async with asyncio.timeout_at(deadline):
                    promise = await context.eval_cancelable(source)
                    result = await promise
        except TimeoutError:
            raise ScriptError("timeout") from None
        except JSTimeoutException:
            raise ScriptError("timeout") from None
        except JSOOMException:
            raise ScriptError("memory") from None
        except (JSEvalException, JSPromiseError) as error:
            raise ScriptError(_js_error_name(error)) from None
        finally:
            context.close()
    return result if isinstance(result, str) else ""


def _js_error_name(error: Exception) -> str:
    """'SyntaxError', 'TypeError'... from V8's report, without the message itself."""
    match = re.search(r"\b([A-Z][A-Za-z]*Error):", str(error))
    return match[1] if match else "error"
