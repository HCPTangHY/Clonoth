"""Bound live work separately from tasks sleeping between connection attempts."""
from __future__ import annotations

import asyncio


class ExecutionSlot:
    """One claim sharing the worker's execution and network waiting limits."""

    def __init__(self, running: asyncio.BoundedSemaphore, waiting: asyncio.BoundedSemaphore):
        self.running = running
        self.waiting = waiting
        self.held = False

    async def acquire(self) -> None:
        await self.running.acquire()
        self.held = True

    def release(self) -> None:
        # Cancellation while waiting to resume must not release a second permit.
        if self.held:
            self.held = False
            self.running.release()

    async def park(self, delay: float) -> bool:
        if self.waiting.locked():
            return False
        async with self.waiting:
            self.release()
            # Count scheduled waits only. A resumed timer must not charge hours
            # during which the host was paused against the recovery budget.
            while delay > 0:
                interval = min(1.0, delay)
                await asyncio.sleep(interval)
                delay -= interval
            await self.acquire()
        return True
