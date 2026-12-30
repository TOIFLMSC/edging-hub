"""Plan metadata in source rounds. Only a displayed item creates a read receipt."""
import asyncio
from collections import deque
from contextlib import aclosing
from dataclasses import asdict
from math import isfinite
from random import Random
from time import monotonic
import sqlite3

from .cache import MIB, MediaCache
from .telegram import Media, TelegramError
from .telegram_diagnostics import DiagnosticTelegram
from .telegram_rpc import background_rpc


def needs_video_probe(item):
    return item.kind == 'video' and (not isfinite(item.duration) or item.duration <= 0)


class MediaQueue:
    def __init__(self, telegram, store, account, settings, *, plan_key, file_limit=None, rng=None):
        self.telegram, self.store, self.account = telegram, store, account
        self.settings = settings
        self.rng = rng or Random()
        prefix = f"tg:{account}:"
        self.peers = list(dict.fromkeys(source[len(prefix):] for source in settings.sources
                                        if source.startswith(prefix) and source[len(prefix):].lstrip("-").isdigit()))
        self.round = deque()
        self.batch = deque()
        self.cursor = {}
        self.offer = None
        self.previous = store.last_shown(account)
        self.resume_at = 0
        self.plan_key = plan_key
        self.file_limit = store.settings().media_file_limit_mib * MIB if file_limit is None else file_limit
        self.durations = {}
        self.albums = []
        self.warning = self.plan_error = None
        self.scan_at = self.scanned_posts = 0
        self.probe_at = self.probe_index = 0
        self.loop_pending = False
        saved = store.media_plan(plan_key)
        if saved:
            self.batch.extend((peer, Media(**item)) for peer, item in saved['batch']
                              if item.get('size', 0) <= self.file_limit)
            self.cursor.update(saved['cursor'])
            self.round.extend(saved['round'])
            self.albums.extend(tuple(album) for album in saved['albums'])
            self.durations.update(saved.get('durations', {}))
            self.previous = saved.get("previous")

    def save(self):
        self.store.media_plan(self.plan_key, self.snapshot())

    def snapshot(self, *, without=None, albums=None, batch=None):
        source = self.batch if batch is None else batch
        batch = [(peer, item) for peer, item in source if (peer, item) != without]
        keys = {MediaCache.key(self.account, peer, item) for peer, item in batch if needs_video_probe(item)}
        return dict(account=self.account,
                    batch=[(peer, asdict(item)) for peer, item in batch],
                    durations={key: self.durations[key] for key in keys & self.durations.keys()},
                    cursor=self.cursor, round=list(self.round), previous=self.previous,
                    albums=self.albums if albums is None else albums)

    def positions(self):
        return len({(peer, item.group is not None, item.group if item.group is not None else item.id)
                    for peer, item in self.batch})

    async def populate(self, limit):
        if self.loop_pending:
            if self.batch:
                return False
            self.loop_pending = False
            self.cursor.clear()
            self.scan_at = 0
        if self.positions() >= limit or self.scan_at > monotonic():
            return False
        if self.previous and self.resume_at <= monotonic():
            try:
                await self._resume_previous()
            except TelegramError as exc:
                self.scan_at = monotonic() + (exc.retry_after or 5)
                self.plan_error = str(exc)
                return False
        if not self.round:
            if not self.peers:
                return False
            self.round.extend(self.peers)
            self.rng.shuffle(self.round)
            self.scanned_posts = 0
        peer = self.round[0]
        try:
            if not self.previous or self.previous[0] != peer:
                posts = await self._batch(peer, limit - self.positions())
                self.scanned_posts += posts
                if not self.previous:
                    self.plan_error = None
        except TelegramError as exc:
            self.plan_error = str(exc)
            if exc.retry_after:
                self.scan_at = monotonic() + exc.retry_after
                return False
        self.round.popleft()
        self.save()
        if not self.round and not self.scanned_posts:
            self.scan_at = monotonic() + 5
        return True

    async def probe_unplanned(self, blocked, limit, ceiling):
        if self.probe_at > monotonic():
            return False
        represented = {peer for peer, _ in self.batch}
        for offset in range(len(self.peers)):
            index = (self.probe_index + offset) % len(self.peers)
            peer = self.peers[index]
            if peer in represented:
                continue
            if self.previous and self.previous[0] == peer and self.resume_at > monotonic():
                continue
            break
        else:
            return False
        candidate = self.replaceable_tail(blocked)
        if self.positions() >= ceiling and candidate is None:
            return False
        self.probe_index = index + 1
        self.probe_at = monotonic() + 1
        try:
            posts = 0
            if self.previous and self.previous[0] == peer:
                posts = await self._resume_previous()
                if self.previous:
                    return False
            if not posts:
                posts = await self._batch(peer, 1)
        except TelegramError as exc:
            self.plan_error = str(exc)
            if exc.retry_after:
                self.probe_at = monotonic() + exc.retry_after
            return False
        if posts and self.positions() > limit:
            tail = self.replaceable_tail(blocked)
            if tail:
                self.rewind_tail(*tail)
            elif self.positions() > ceiling:
                self.rewind_tail(peer, [item for owner, item in self.batch if owner == peer])
                posts = 0
        self.save()
        return bool(posts)

    def replaceable_tail(self, blocked):
        for peer in blocked:
            last = next((item for owner, item in reversed(self.batch) if owner == peer), None)
            if not last or (peer, last.group) in self.albums:
                continue
            items = [item for owner, item in self.batch if owner == peer and
                     (item == last or (last.group is not None and item.group == last.group))]
            if self.offer and self.offer.peer == peer and self.offer.item in items:
                continue
            return peer, items
        return None

    def rewind_tail(self, peer, items):
        self.batch = deque((p, item) for p, item in self.batch if p != peer or item not in items)
        before = min(item.id for item in items) - 1
        self.cursor[peer] = min(self.cursor.get(peer, before), before)

    def drop(self, peer, item, *, replacement=None):
        batch = deque((p, replacement if (p, m) == (peer, item) else m)
                      for p, m in self.batch if (p, m) != (peer, item) or replacement is not None)
        self.store.media_plan(self.plan_key, self.snapshot(batch=batch))
        self.batch = batch
        key = MediaCache.key(self.account, peer, item)
        if replacement is None or MediaCache.key(self.account, peer, replacement) != key:
            self.durations.pop(key, None)

    async def unread(self, peer, item):
        boundary = await self.telegram.boundary(peer, expected_account=self.account, item=item)
        return item.id > boundary and not self.already_shown(peer, item)

    async def check_attachment(self, peer, item, *, replay=False):
        check = getattr(self.telegram, "check_attachment", None)
        if check is not None:
            unread, latest = await check(peer, item, expected_account=self.account, replay=replay)
            if not replay and self.already_shown(peer, item):
                return False, None
            return unread, latest
        if not replay and not await self.unread(peer, item):
            return False, None
        return True, await self.telegram.attachment(peer, item.id, expected_account=self.account)

    def already_shown(self, peer, item):
        return self.store.already_shown(self.account, peer, item.id, origin=item.origin)

    def eligible(self, peer, item, *, warn=True):
        if item.kind not in self.settings.formats or self.already_shown(peer, item):
            return False
        if item.size > self.file_limit:
            if warn:
                self.warning = 'Файл превышает лимит размера вложения'
            return False
        return item.kind != 'video' or needs_video_probe(item) or item.duration <= self.settings.video_limit

    async def _resume_previous(self):
        peer, group, last = self.previous
        if group is None or peer not in self.peers:
            self.previous = None
            return False
        try:
            resumed = await self._resume_album(peer, group, last)
        except TelegramError as exc:
            if exc.status not in (403, 404):
                raise
            # Preserve the interrupted album while other sources advance.
            self.resume_at = monotonic() + 30
            self.plan_error = str(exc)
            return False
        self.previous = None
        self.albums.append((peer, group))
        return resumed

    async def _resume_album(self, peer, group, last):
        messages = self.telegram.messages(peer, last, expected_account=self.account)
        tail = []
        async with aclosing(messages):
            async for item in messages:
                if item.group != group:
                    break
                if self.eligible(peer, item):
                    tail.append((peer, item))
        self.batch.extend((owner, item) for owner, item in tail if item.size <= self.file_limit)
        if tail:
            self.cursor[peer] = tail[-1][1].id
        return bool(tail)

    async def _batch(self, peer, remaining=3):
        scan = getattr(self.telegram, "scan", None)
        if scan is not None:
            async with scan(peer, expected_account=self.account) as session:
                boundary = await session.boundary()
                after = max(boundary, self.cursor.get(peer, 0))
                # A filtered-out cached item would otherwise advance the durable
                # cursor without ever going through the fresh /ready check.
                messages = session.messages(after, can_reuse=lambda item: (
                    item.topic is None and self.eligible(peer, item, warn=False)))
                return await self._collect(peer, remaining, boundary, after, messages, session)
        boundary = await self.telegram.boundary(peer, expected_account=self.account)
        after = max(boundary, self.cursor.get(peer, 0))
        messages = self.telegram.messages(peer, after, expected_account=self.account)
        posts = await self._collect(peer, remaining, boundary, after, messages)
        if (not posts and after and self.cursor[peer] == after
                and isinstance(self.telegram, DiagnosticTelegram)):
            # Rewind only at EOF, after the last pending album has been consumed.
            if self.batch:
                self.loop_pending = True
                return 0
            self.cursor[peer] = 0
            messages = self.telegram.messages(peer, 0, expected_account=self.account)
            return await self._collect(peer, remaining, 0, 0, messages)
        return posts

    async def _collect(self, peer, remaining, boundary, after, messages, session=None):
        limit = min(remaining, self.rng.randint(2, 3))
        items = []
        boundaries = {None: boundary}
        posts, last_group, scanned = 0, None, 0
        async with aclosing(messages):
            async for item in messages:
                same_album = item.group is not None and item.group == last_group
                if (posts >= limit or scanned >= 256) and not same_album:
                    break
                after = item.id
                scanned += 1
                if not self.eligible(peer, item):
                    continue
                if item.topic not in boundaries:
                    boundaries[item.topic] = (await session.boundary(item) if session else
                                              await self.telegram.boundary(peer, expected_account=self.account, item=item))
                if item.id <= boundaries[item.topic]:
                    continue
                if not same_album:
                    posts += 1
                last_group = item.group
                items.append((peer, item))
        # A failed metadata request never leaves a cursor ahead of the queued items.
        self.cursor[peer] = after
        self.batch.extend((owner, item) for owner, item in items if item.size <= self.file_limit)
        return posts

class ReadDelivery:
    def __init__(self, store, telegram):
        self.store, self.telegram = store, telegram
        self.wake = asyncio.Event()

    async def flush(self):
        pending = self.store.pending_reads()
        if not pending:
            return
        account = await self.telegram.account()
        for owner, peer, topic, message in pending:
            if owner == account:
                try:
                    with background_rpc():
                        await self.telegram.mark_read(peer, message, expected_account=owner, topic=topic or None)
                except TelegramError as exc:
                    if exc.status == 429:
                        return
                    continue
                self.store.delivered(owner, peer, topic, message)

    async def run(self):
        while True:
            self.wake.clear()
            try:
                await self.flush()
            except (TelegramError, sqlite3.OperationalError):
                pass  # Durable work remains eligible after a reconnect or store recovery.
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=10)
            except TimeoutError:
                pass
