"""Fill one sliding Telegram plan while the game and browser run independently."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_urlsafe
import sqlite3
from time import monotonic

from .cache import MIB, NoDiskSpace
from .gif import cycle_seconds
from .media_queue import MediaQueue, needs_video_probe
from .telegram import Media, TelegramError
from .telegram_diagnostics import DiagnosticPlan, DiagnosticTelegram
from .telegram_errors import SourceUnavailable
from .telegram_metrics import diagnostic_metric
from .telegram_rpc import background_rpc
from .video import video_duration


PLAN_SIZE = 36
PLAN_CEILING = 40
REPOST_GRACE_SECONDS = 5
DISK_MESSAGE = 'Недостаточно места на диске. Источник временно отложен.'


class SkippedDownload(Exception):
    pass


@dataclass
class Offer:
    peer: str
    item: Media
    token: str
    ready_at: float | None = None
    shown_at: float | None = None
    painted_at: float | None = None
    replay_index: int | None = None
    pinned: bool = True
    duration: float | None = None


@dataclass
class RepostState:
    key: str
    sending: set[str] = field(default_factory=set)
    sent: set[str] = field(default_factory=set)


@dataclass
class ShownMedia:
    token: str
    peer: str
    item: Media
    painted_at: float | None
    history_index: int
    repost: RepostState
    replaced_at: float | None = None


@dataclass(frozen=True)
class DownloadDelay:
    until: float
    message: str
    allow_fallback: bool


class Prefetch:
    def __init__(self, telegram, store, cache):
        self.diagnostic = isinstance(telegram, DiagnosticTelegram)
        if self.diagnostic:
            store = DiagnosticPlan(store.settings)
        self.telegram, self.store, self.cache = telegram, store, cache
        self.transfer_seconds = 0.
        self.last_coverage = None
        self.queue = self.identity = None
        self.queue_preset = None
        self.pending_file_limit = None
        self.generation = 0
        self.planner = None
        self.changed = asyncio.Event()
        self.failed = {}
        self.recheck_at = {}
        self.consumed = {}
        self.last_receipt = None
        self.recent_receipts = deque(maxlen=8)
        self.local_painted_at = None
        self.ready_at = 0
        self.history_identity = None
        self.history = []
        self.history_sends = {}

    def reconcile(self):
        unseen = {self.cache.key(account, peer, Media(**item))
                  for account, peer, item in self.store.planned_unseen_media()}
        for key in self.cache.files.keys() - unseen:
            self.cache.discard(key)
        self.cache.trim()

    @staticmethod
    def key(account, preset, settings, file_limit):
        value = (account, preset, sorted(set(settings.sources)), sorted(settings.formats), settings.video_limit,
                 file_limit)
        return sha256(repr(value).encode()).hexdigest()

    def prepare(self, account, preset, settings):
        if self.diagnostic:
            settings = self.telegram.media(settings)
        file_limit = self.store.settings().media_file_limit_mib * MIB
        key = self.key(account, preset, settings, file_limit)
        self.ready_at = monotonic() + 90
        if self.queue and self.queue.plan_key == key:
            self.queue.settings = settings
            return
        if self.planner:
            self.planner.cancel()
            self.planner = None
        self.retire()
        if self.cache.large:
            self.cache.cancel_unleased(self.cache.large)
        self.queue = MediaQueue(self.telegram, self.store, account, settings, plan_key=key, file_limit=file_limit)
        self.queue_preset = preset
        self.transfer_seconds = 0.
        self.last_coverage = None
        self.pending_file_limit = None
        self.failed.clear()
        self.recheck_at.clear()
        self.changed.set()

    def set_file_limit(self, limit):
        queue = self.queue
        self.pending_file_limit = None
        if queue is None or queue.file_limit == limit:
            return
        offer = queue.offer
        prepared = (offer.peer, offer.item) if offer and (offer.ready_at is not None or offer.shown_at is not None) else None
        if limit > queue.file_limit:
            if prepared:
                # The browser can paint after /ready and before /shown arrives.
                self.pending_file_limit = limit
                return
            if self.planner:
                self.planner.cancel()
                self.planner = None
            # A later queued post could advance Telegram's read boundary over an
            # earlier attachment that now fits. Rebuild upcoming offers first.
            if queue.offer:
                self.finish_offer()
            if self.cache.large:
                self.cache.cancel_unleased(self.cache.large)
            queue.batch.clear()
            queue.albums.clear()
            queue.previous = self.store.last_shown(queue.account)
            queue.cursor.clear()
            queue.round.clear()
            queue.scan_at = 0
        queue.file_limit = limit
        queue.warning = None
        if queue.offer and queue.offer.item.size > limit and not prepared:
            self.finish_offer(discard=True)
        oversized = {self.file_key(peer, item) for peer, item in queue.batch
                     if item.size > limit and (peer, item) != prepared}
        oversized.update(key for key, size in self.cache.reserved.items() if size > limit)
        for key in oversized:
            self.cache.cancel_unleased(key)
            self.failed.pop(key, None)
            self.recheck_at.pop(key, None)
            queue.durations.pop(key, None)
        queue.batch = deque((peer, item) for peer, item in queue.batch if item.size <= limit or (peer, item) == prepared)
        queue.plan_key = self.key(queue.account, self.queue_preset, queue.settings, limit)
        queue.save()
        self.changed.set()

    def retire(self):
        self.identity = self.last_receipt = None
        self.recent_receipts.clear()
        self.local_painted_at = None
        self.generation += 1
        if self.queue and self.queue.offer:
            self.finish_offer()
        for token in list(self.consumed):
            self.release(token)

    def record_local_frame(self, painted_at):
        latest = self.last_receipt
        if painted_at is None or not latest or latest.painted_at is None or latest.painted_at <= painted_at:
            self.retire()
            return
        # A delayed local confirmation only revokes the Telegram frames that preceded it.
        self.local_painted_at = max(self.local_painted_at or 0, painted_at)

    def valid_repost_frame(self, receipt):
        return self.local_painted_at is None or (receipt.painted_at is not None
                                                  and receipt.painted_at > self.local_painted_at)

    def file_key(self, peer, item):
        return self.cache.key(self.queue.account, peer, item)

    def bind_history(self, game, account):
        identity = (game, account)
        if identity != self.history_identity:
            self.history_identity = identity
            self.history.clear()
            self.history_sends.clear()

    def ready(self, key, item):
        if item.size > self.queue.file_limit or needs_video_probe(item) and key not in self.queue.durations:
            return None
        return self.cache.ready(key, item)

    def waiting(self, key):
        if key in self.failed and self.failed[key].until <= monotonic():
            del self.failed[key]
        return self.failed.get(key)

    def order(self):
        queue = self.queue
        batch = list(queue.batch)
        grouped = {(peer, item.group) for peer, item in batch if item.group is not None}
        queue.albums = [album for album in queue.albums if album in grouped]
        priorities = {album: index for index, album in enumerate(queue.albums)}
        return sorted(batch, key=lambda pair: priorities.get((pair[0], pair[1].group), len(priorities)))

    def heads(self, batch):
        seen = set()
        for peer, item in batch:
            if peer not in seen:
                seen.add(peer)
                yield peer, item

    def planned_seconds(self, key, item):
        settings = self.queue.settings
        if item.kind == "photo":
            return settings.photo_seconds
        if item.kind == "gif":
            return (settings.gif_seconds if settings.gif_mode == "fixed"
                    else max(settings.gif_min_seconds, item.duration))
        duration = self.queue.durations.get(key, item.duration)
        return min(duration, settings.video_seconds) if settings.video_mode == "limited" else duration

    def buffered(self, batch):
        # Only count the contiguous playable prefix. Never let a cached tail
        # hide a missing head, or a file currently offered to the browser.
        seconds, count = 0., 0
        for peer, item in batch:
            key = self.file_key(peer, item)
            if self.waiting(key) or not self.ready(key, item):
                break
            offer = self.queue.offer
            if offer and offer.replay_index is None and (peer, item) == (offer.peer, offer.item):
                continue
            seconds += self.planned_seconds(key, item)
            count += 1
        target = min(120., 30. + 4 * self.transfer_seconds)
        coverage = (seconds, round(target, 1))
        if coverage != self.last_coverage:
            self.last_coverage = coverage
            diagnostic_metric("telegram", "prefetch", "complete", value=seconds)
            diagnostic_metric("telegram", "prefetch", "pending", value=target)
        return count >= 3 and seconds >= target

    def pump(self):
        queue = self.queue
        if queue.offer and queue.offer.replay_index is not None and not queue.offer.pinned:
            return  # Leave the transfer slots to the explicit history restore.
        batch = self.order()
        if self.cache.large and not queue.offer:
            large = next((pair for pair in batch if self.file_key(*pair) == self.cache.large), None)
            if large and self.drop_shown(*large):
                batch = self.order()
        if self.buffered(batch):
            return
        # Give each source's playable head priority over speculative tails.
        heads = list(self.heads(batch))
        head_set = set(heads)
        unavailable = {peer for peer, item in heads if self.waiting(self.file_key(peer, item))}
        protected = set()
        first_available = next(((peer, item) for peer, item in heads if peer not in unavailable), None)
        if queue.albums and first_available and self.cache.large not in {None, self.file_key(*first_available)}:
            # An album selected while another source was busy takes over the slot.
            self.cache.cancel_unleased(self.cache.large)
        for peer, item in heads + [pair for pair in batch if pair not in head_set]:
            if item.size > queue.file_limit:
                if not queue.offer or (queue.offer.peer, queue.offer.item) != (peer, item):
                    queue.drop(peer, item)
                continue
            if peer in unavailable:
                continue
            key = self.file_key(peer, item)
            if self.ready(key, item):
                protected.add(key)
                continue
            if self.waiting(key):
                continue
            try:
                allow_large = (peer, item) == first_available and not queue.offer and not self.consumed
                validate = None
                if needs_video_probe(item):
                    if key not in queue.durations:
                        self.cache.discard(key)
                    validate = self.validate_video(queue, peer, item, key)
                with background_rpc():
                    started = self.cache.start(key, item, self.download(queue, peer, item), preserve=protected,
                                               allow_large=allow_large, validate=validate)
                if started:
                    diagnostic_metric("telegram", "cache", "miss")
            except NoDiskSpace:
                self.disk_full(key)
                if (peer, item) in head_set:
                    unavailable.add(peer)

    def download(self, queue, peer, item):
        async def run(stream):
            start = monotonic()
            try:
                await self.telegram.download(peer, item.id, stream, expected_account=queue.account, expected_item=item)
                if self.queue is queue:
                    self.transfer_seconds = .75 * self.transfer_seconds + .25 * (monotonic() - start)
            except TelegramError as exc:
                if isinstance(exc, SourceUnavailable):
                    raise
                if exc.status in {404, 409} and self.queue is queue:
                    newest = await self.telegram.attachment(peer, item.id, expected_account=queue.account)
                    if self.queue is queue and newest != item and (peer, item) in queue.batch:
                        usable = newest if newest and queue.eligible(peer, newest) else None
                        queue.drop(peer, item, replacement=usable)
                        if usable and self.file_key(peer, usable) == self.file_key(peer, item):
                            # A saved plan gained metadata about the same file. Retry without a backoff.
                            raise SkippedDownload from exc
                raise
        return run

    def validate_video(self, queue, peer, item, key):
        async def check(path):
            try:
                duration = await video_duration(path)
                if duration > queue.settings.video_limit:
                    raise ValueError('Видео превышает лимит длительности')
            except ValueError as exc:
                if self.queue is queue and (peer, item) in queue.batch:
                    queue.warning = str(exc)
                    queue.drop(peer, item)
                raise SkippedDownload from exc
            if self.queue is not queue or (peer, item) not in queue.batch:
                raise SkippedDownload
            queue.durations[key] = duration
            queue.save()
        return check

    def fail(self, key, message, delay, *, allow_fallback=False):
        self.failed[key] = DownloadDelay(monotonic() + delay, message, allow_fallback)

    def disk_full(self, key):
        self.fail(key, DISK_MESSAGE, 1, allow_fallback=True)
        self.recheck_at.setdefault(key, monotonic() + 5)

    async def run(self, live):
        tasks = {}
        try:
            while True:
                self.changed.clear()
                self.cache.retry_deletions()
                if self.identity and (not live.active() or (live.game.id, live.owner) != self.identity[:2]):
                    self.retire()
                for key, task in list(tasks.items()):
                    if not task.done():
                        continue
                    del tasks[key]
                    if task.cancelled():
                        continue
                    error = task.exception()
                    if isinstance(error, NoDiskSpace):
                        self.disk_full(key)
                    elif isinstance(error, TelegramError):
                        self.fail(key, str(error), error.retry_after or 30, allow_fallback=error.status in {403, 404})
                    elif error and not isinstance(error, SkippedDownload):
                        self.fail(key, 'Не удалось сохранить вложение Telegram', 30)
                if self.queue and (self.identity or monotonic() < self.ready_at):
                    if self.planner and self.planner.done():
                        self.planner.result()
                        self.planner = None
                    if not self.planner:
                        with background_rpc():
                            self.planner = asyncio.create_task(self.fill(self.queue))
                    try:
                        self.pump()
                    except sqlite3.OperationalError:
                        pass  # A locked plan remains eligible for the next pass.
                    for key, task in self.cache.tasks.items():
                        if key not in tasks:
                            tasks[key] = task
                            task.add_done_callback(lambda _: self.changed.set())
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=.2)
                except TimeoutError:
                    pass
        finally:
            if self.planner:
                self.planner.cancel()
                await asyncio.gather(self.planner, return_exceptions=True)
            await self.cache.close()
            self.retire()

    async def fill(self, queue):
        while self.queue is queue and (self.identity or monotonic() < self.ready_at):
            try:
                await self.recheck_deferred(queue)
                found = False if self.buffered(self.order()) else await queue.populate(PLAN_SIZE)
                if not found and queue.positions() >= PLAN_SIZE:
                    found = await self.probe_alternative(queue)
            except sqlite3.OperationalError:
                found = False
            if found:
                self.changed.set()
                await asyncio.sleep(0)  # The transport may be in-process in tests.
            else:
                await asyncio.sleep(.2)

    async def probe_alternative(self, queue):
        blocked = []
        for peer, item in self.heads(self.order()):
            key = self.file_key(peer, item)
            if waiting := self.waiting(key):
                if waiting.allow_fallback:
                    blocked.append(peer)
            elif self.ready(key, item):
                return False
        if blocked:
            return await queue.probe_unplanned(blocked, PLAN_SIZE, PLAN_CEILING)
        return False

    async def recheck_deferred(self, queue):
        for peer, item in self.heads(self.order()):
            key = self.file_key(peer, item)
            if self.recheck_at.get(key, float('inf')) > monotonic():
                continue
            if queue.offer and (queue.offer.peer, queue.offer.item) == (peer, item):
                continue  # The browser path will verify it before the visible frame.
            self.recheck_at[key] = monotonic() + 15
            try:
                _, latest = await queue.check_attachment(peer, item)
            except TelegramError as exc:
                if exc.retry_after:
                    self.recheck_at[key] = monotonic() + exc.retry_after
                return
            if self.queue is queue and latest != item and (peer, item) in queue.batch and not (
                queue.offer and (queue.offer.peer, queue.offer.item) == (peer, item)
            ):
                usable = latest if latest and queue.eligible(peer, latest) else None
                queue.drop(peer, item, replacement=usable)
                if usable is None or self.file_key(peer, usable) != key:
                    self.cache.cancel_unleased(key)
                self.recheck_at.pop(key, None)
                self.failed.pop(key, None)
                self.changed.set()
            return

    def drop_shown(self, peer, item):
        if not self.queue.already_shown(peer, item):
            return False
        key = self.file_key(peer, item)
        self.queue.drop(peer, item)
        self.cache.cancel_unleased(key)
        self.failed.pop(key, None)
        self.recheck_at.pop(key, None)
        return True

    def first_candidate(self, batch, *, remove_shown=False):
        queue = self.queue
        if not remove_shown:
            # A different preset may have shown files after this plan cached them.
            # Find the actual head of each source without consuming an offer.
            batch = [(peer, item) for peer, item in batch if not queue.already_shown(peer, item)]
            albums = {(peer, item.group) for peer, item in batch if item.group is not None}
            active_album = next((album for album in queue.albums if album in albums), None)
        else:
            active_album = queue.albums[0] if queue.albums else None
        for peer, item in self.heads(batch):
            if remove_shown and self.drop_shown(peer, item):
                return None
            key = self.file_key(peer, item)
            waiting = self.waiting(key)
            if active_album:
                if (peer, item.group) != active_album:
                    break
                if waiting and waiting.allow_fallback:
                    active_album = None
                    continue
            if waiting:
                continue
            if self.ready(key, item):
                return peer, item, key
        return None

    def select(self):
        queue = self.queue
        if queue.offer:
            return queue.offer
        if candidate := self.first_candidate(self.order(), remove_shown=True):
            peer, item, key = candidate
            self.cache.pin(key)
            queue.offer = Offer(peer, item, token_urlsafe(32))
        return queue.offer

    def status(self, *, launch=False):
        batch = self.order()
        ready = sum(bool(self.ready(self.file_key(peer, item), item)) for peer, item in batch)
        status = dict(ready=ready, planned=self.queue.positions(), message=self.message(include_warning=launch))
        if launch:
            status['playable'] = bool(ready and self.first_candidate(batch))
        return status

    def message(self, *, include_warning=False):
        for peer, item in self.heads(self.order()):
            if waiting := self.waiting(self.file_key(peer, item)):
                return waiting.message
        return (self.queue.warning if include_warning else None) or self.queue.plan_error

    async def duration(self, offer, path):
        if offer.duration is not None:
            return offer.duration
        item = offer.item
        if item.mime == 'image/gif':
            return await asyncio.to_thread(cycle_seconds, path)
        if needs_video_probe(item):
            return self.queue.durations[self.file_key(offer.peer, item)]
        return item.duration

    def finish_offer(self, *, discard=False):
        offer = self.queue.offer
        key = self.file_key(offer.peer, offer.item)
        if discard:
            self.cache.discard(key)
        if offer.pinned:
            self.cache.release(key)
        self._settle_offer()

    def _settle_offer(self):
        self.queue.offer = None
        if self.pending_file_limit is not None:
            self.set_file_limit(self.pending_file_limit)
        self.changed.set()

    def replace_offer(self, item=None):
        offer = self.queue.offer
        if item is not None and not self.queue.eligible(offer.peer, item):
            item = None
        self.queue.drop(offer.peer, offer.item, replacement=item)
        if item is not None and self.file_key(offer.peer, item) == self.file_key(offer.peer, offer.item):
            offer.item = item
            return True
        self.finish_offer(discard=True)
        return False

    def defer(self, error=None):
        offer = self.queue.offer
        if offer.replay_index is not None:
            self.finish_offer()
            return
        key = self.file_key(offer.peer, offer.item)
        if error:
            self.fail(key, str(error), error.retry_after or 30, allow_fallback=error.status in {403, 404})
        else:
            self.fail(key, 'Вложение не воспроизводится', 30, allow_fallback=True)
        self.finish_offer(discard=error is None)

    def confirm(self, game, elapsed):
        queue = self.queue
        offer = queue.offer
        peer, item = offer.peer, offer.item
        key = self.file_key(peer, item)
        if offer.replay_index is None:
            self.consume(game, elapsed)
            offer.replay_index = len(self.history)
            self.history.append((peer, item.id, key))
        self.consumed[offer.token] = key
        if previous := self.last_receipt:
            previous.replaced_at = offer.painted_at
            self.recent_receipts.append((monotonic() + REPOST_GRACE_SECONDS, previous))
        repost = self.history_sends.setdefault((peer, item.id), RepostState(offer.token))
        self.last_receipt = ShownMedia(offer.token, peer, item, offer.painted_at, offer.replay_index, repost)
        self._settle_offer()
        return offer.replay_index

    def consume(self, game=None, elapsed=None):
        queue = self.queue
        offer = queue.offer
        peer, item = offer.peer, offer.item
        albums = queue.albums.copy()
        if item.group is not None:
            album = (peer, item.group)
            albums = [album, *[pending for pending in albums if pending != album]]
        state = queue.snapshot(without=(peer, item), albums=albums)
        if game is None:
            self.store.media_plan(queue.plan_key, state)
        else:
            self.store.confirm_shown(queue.account, peer, item, game, elapsed, plan=(queue.plan_key, state))
        queue.batch = deque(pair for pair in queue.batch if pair != (peer, item))
        queue.albums = albums
        key = self.file_key(peer, item)
        queue.durations.pop(key, None)
        self.recheck_at.pop(key, None)

    def skip(self):
        if self.queue.offer.replay_index is None:
            self.consume()
        self.finish_offer()

    def repost_receipt(self, token, clicked_at):
        if self.last_receipt and self.last_receipt.token == token:
            return self.last_receipt
        if clicked_at is not None:
            now = monotonic()
            for expires, receipt in self.recent_receipts:
                # Paint and click come from the same tab clock. The server clock limits how long the receipt is usable.
                if (expires > now and receipt.token == token and receipt.painted_at is not None
                        and receipt.replaced_at is not None and receipt.painted_at <= clicked_at <= receipt.replaced_at):
                    return receipt
        return None

    def release(self, token):
        if key := self.consumed.pop(token, None):
            self.cache.release(key)
            self.changed.set()
