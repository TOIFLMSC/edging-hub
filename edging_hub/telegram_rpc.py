"""Schedule short Telegram reads per account, independently of media transfers."""
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic

from .telegram_metrics import diagnostic_metric


_background = ContextVar("telegram_background", default=False)


@contextmanager
def background_rpc():
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


@dataclass
class PendingRead:
    task: asyncio.Task
    waiters: int = 0
    ids: set = field(default_factory=set)


class TelegramReads:
    # Allow foreground work to start even during a slow background request.
    background_interval = .075

    def __init__(self, client, account):
        self.client, self.account = client, account
        self.foreground = asyncio.Lock()
        self.background = asyncio.Lock()
        self.next_background = 0.
        self.pending = {}
        self.history = OrderedDict()

    async def run(self, operation, call, *, key=None, message_id=None):
        # Share only reads still waiting to start. A new validation must never
        # inherit a result from a request sent before that validation began.
        background = _background.get()
        if key is None:
            return await self._execute(operation, call, background)
        if message_id is not None and not background:
            key = (key, message_id)
        pending_key = (background, operation, key)
        entry = self.pending.get(pending_key)
        if entry is not None and len(entry.ids) >= 32 and message_id not in entry.ids:
            pending_key = (background, operation, key, message_id)
            entry = self.pending.get(pending_key)
        if entry is None:
            task = asyncio.create_task(self._execute(operation, call, background, pending_key))
            entry = self.pending[pending_key] = PendingRead(task)
        else:
            diagnostic_metric("telegram", operation, "shared")
        if message_id is not None:
            entry.ids.add(message_id)
        entry.waiters += 1
        try:
            result = await asyncio.shield(entry.task)
            return result.get(message_id) if message_id is not None else result
        finally:
            entry.waiters -= 1
            if not entry.waiters and not entry.task.done():
                entry.task.cancel()
                if self.pending.get(pending_key) is entry:
                    self.pending.pop(pending_key)

    async def _execute(self, operation, call, background, pending_key=None):
        start = monotonic()
        lock = self.background if background else self.foreground
        try:
            async with lock:
                if background:
                    delay = self.next_background - monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    async with self.foreground:
                        self.next_background = monotonic() + self.background_interval
                entry = self.pending.pop(pending_key, None)
                if (wait := monotonic() - start) >= .001:
                    diagnostic_metric("telegram", operation, "wait", wait * 1000)
                if entry and entry.ids:
                    return await call(sorted(entry.ids))
                return await call()
        finally:
            entry = self.pending.get(pending_key)
            if entry and entry.task is asyncio.current_task():
                self.pending.pop(pending_key)
