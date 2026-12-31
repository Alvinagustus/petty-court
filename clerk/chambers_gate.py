"""Keep Box checks and chambers resets from interrupting each other."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator


class ChambersGate:
    """Many reads may overlap. A reset waits for them, and new reads wait for the reset."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._readers = 0
        self._resetting = False

    @asynccontextmanager
    async def read(self) -> AsyncIterator[None]:
        async with self._cond:
            await self._cond.wait_for(lambda: not self._resetting)
            self._readers += 1
        try:
            yield
        finally:
            async with self._cond:
                self._readers -= 1
                self._cond.notify_all()

    @asynccontextmanager
    async def reset(self) -> AsyncIterator[None]:
        async with self._cond:
            await self._cond.wait_for(lambda: not self._resetting)
            self._resetting = True
        try:
            async with self._cond:
                await self._cond.wait_for(lambda: self._readers == 0)
            yield
        finally:
            async with self._cond:
                self._resetting = False
                self._cond.notify_all()
