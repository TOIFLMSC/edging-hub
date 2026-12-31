"""Route only a live diagnostic reservation to its own ephemeral player."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from weakref import WeakSet

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .cache import MIB, MediaCache
from .diagnostic_lab import can_diagnose, diagnostic_channel, unfinished
from .player_media import player_media_router
from .prefetch import Prefetch
from .presets import Settings
from .telegram import TelegramError

from .telegram_diagnostics import DiagnosticTelegram


def bind_profiles(live, keys, connecting):
    # Account runtimes share one registry and event loop in the single preview worker.
    if keys is None:
        return
    profiles = keys.accounts.__dict__.setdefault('_diagnostic_profiles', WeakSet())
    profiles.add(live)
    live.diagnostic_connecting = connecting
    live.diagnostic_busy = lambda: any(
        other.active() or other.diagnostic_connecting.locked() or getattr(other, 'diagnostic_starting', False)
        or unfinished(other)
        for other in profiles if other is not live)
    live.diagnostic_locked = lambda: any(
        getattr(other.browser_run, 'diagnostic', False) or getattr(other, 'diagnostic_starting', False)
        for other in profiles if other is not live)


class Player:
    """An in-flight request cannot follow the owner into a later session."""
    retry_at = None
    preset = 'diagnostic'

    def __init__(self, live, telegram, run, handler):
        self.live, self.run = live, run
        self.game = live.game
        self.account = telegram.linked_account()
        tg = DiagnosticTelegram(telegram, account=self.account, peer=run.peer)
        self.media = tg.media(live.media)
        self.directory = TemporaryDirectory(prefix='diagnostic-media-')
        cache = MediaCache(Path(self.directory.name), lambda: 32 * MIB)
        limits = SimpleNamespace(settings=lambda: Settings(media_cache_mib=32, media_file_limit_mib=32))
        self.buffer = Prefetch(tg, limits, cache)
        self.app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self.app.add_exception_handler(TelegramError, handler)
        self.app.include_router(player_media_router(self, tg, None, self.buffer))
        self.task = asyncio.create_task(self.buffer.run(self))

    @property
    def owner(self):
        return self.live.owner if self.active() else None

    @property
    def tickets(self):
        return self.live.tickets

    @property
    def state(self):
        return self.live.state

    def active(self):
        return self.live.browser_run is self.run and self.live.owner == self.run.ticket

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.directory.cleanup()


class LabMedia:
    def __init__(self, live, telegram, keys, origin, root):
        self.live, self.telegram, self.keys = live, telegram, keys
        self.origin, self.root = origin, root
        self.player = None
        self.recheck_at = 0.
        live.diagnostic_account = lambda: telegram.linked_account()
        live.diagnostic_restore = self.restore
        live.diagnostic_media_available = self.available

    async def restore(self):
        # On a cold Stage process no ordinary account UI or catalog may have opened Telegram yet.
        if self.telegram.linked_account() is None:
            try:
                await asyncio.wait_for(self.telegram.account(), timeout=4)
            except (TelegramError, OSError):
                pass  # Tests without media remain available when Telegram is offline.

    def available(self, peer):
        if not peer or not DiagnosticTelegram or not self.telegram.linked_account():
            return False
        try:
            DiagnosticTelegram(self.telegram, account=self.telegram.linked_account(), peer=peer)
        except ValueError:
            return False
        return True

    def valid(self, run):
        return (run.scenario in {'media', 'history'} and run.peer and self.live.diagnostic_media_available(run.peer)
                and self.telegram.linked_account() == run.account
                and diagnostic_channel(self.origin, self.root) == run.peer
                and self.live.owner == run.ticket and run.ticket in self.live.tickets
                and self.live.owner_checks.get(run.ticket, lambda: False)())

    async def cleanup(self, *, force=False):
        player = self.player
        if player and not force and player.active():
            now = asyncio.get_running_loop().time()
            if now >= self.recheck_at:
                self.recheck_at = now + 1
                if diagnostic_channel(self.origin, self.root) != player.run.peer:
                    self.live.access_revoked = True
                    player.run.expire()
        if player and (force or not player.active() or player.account != self.telegram.linked_account()):
            self.player = None
            await player.close()

    def middleware(self, app, *, handler):
        async def dispatch(scope, receive, send):
            run = self.live.browser_run
            path = scope.get('path', '')
            if (scope['type'] != 'http' or not getattr(run, 'diagnostic', False)
                    or not path.startswith('/api/telegram/')):
                return await app(scope, receive, send)
            request = Request(scope)
            if (not can_diagnose(request, self.keys, self.origin, self.root)
                    or not self.valid(run) or request.headers.get('x-session') != run.game
                    or request.headers.get('x-controller') != run.ticket
                    or path.endswith('/repost') or '/prepare/' in path):
                return await JSONResponse({'detail': 'Медиа недоступны'}, 403)(scope, receive, send)
            with run.meter.bind() if run.meter else nullcontext():
                if self.player is None:
                    self.player = Player(self.live, self.telegram, run, handler)
                player = self.player
                if player.run is not run or player.account != self.telegram.linked_account():
                    return await JSONResponse({'detail': 'Сессия сменилась'}, 409)(scope, receive, send)
                return await player.app(scope, receive, send)
        return dispatch
