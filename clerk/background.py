"""Run filings to completion even when the browser disconnects mid-stream."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import httpx

logger = logging.getLogger("petty_court.background")

SPRITE_SOCKET = Path("/.sprite/api.sock")
HOLD_EXPIRY = "5m"
HOLD_REFRESH_SECONDS = 60.0

_running: set[asyncio.Task[None]] = set()


async def _call_tasks_api(method: str, name: str) -> None:
    """Best-effort call to the in-Sprite Tasks API; a no-op outside a Sprite."""
    if not SPRITE_SOCKET.exists():
        return
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(SPRITE_SOCKET))
        async with httpx.AsyncClient(transport=transport, timeout=3.0) as client:
            resp = await client.request(
                method,
                f"http://sprite/v1/tasks/{name}",
                json={"expire": HOLD_EXPIRY} if method == "PUT" else None,
            )
        if resp.status_code >= 400:
            logger.warning("Sprite task %s returned HTTP %s", method, resp.status_code)
    except Exception as exc:
        logger.warning("Sprite task %s failed: %s", method, exc)


@asynccontextmanager
async def hold_sprite_awake() -> AsyncIterator[None]:
    """Keep this Sprite from pausing while a filing is still in progress."""
    name = f"filing-{uuid.uuid4().hex[:12]}"
    await _call_tasks_api("PUT", name)

    async def refresh() -> None:
        while True:
            await asyncio.sleep(HOLD_REFRESH_SECONDS)
            await _call_tasks_api("PUT", name)

    refresher = asyncio.create_task(refresh())
    try:
        yield
    finally:
        refresher.cancel()
        await asyncio.gather(refresher, return_exceptions=True)
        await _call_tasks_api("DELETE", name)


async def stream_detached(events: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """Relay events to the client while a separate task drives the work to the end."""
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def pump() -> None:
        try:
            async with hold_sprite_awake():
                async for chunk in events:
                    queue.put_nowait(chunk)
        except Exception:
            logger.exception("Filing failed before completion")
            payload = json.dumps({"stage": "server", "message": "The court could not finish this filing."})
            queue.put_nowait(f"event: error\ndata: {payload}\n\n".encode("utf-8"))
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(pump())
    _running.add(task)
    task.add_done_callback(_running.discard)

    while (chunk := await queue.get()) is not None:
        yield chunk


async def wait_for_running(timeout_s: float = 30.0) -> None:
    """Let in-flight filings finish during shutdown."""
    if _running:
        await asyncio.wait(set(_running), timeout=timeout_s)
