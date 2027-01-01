import asyncio
from contextlib import closing
from dataclasses import replace
from errno import ENOSPC
from io import BytesIO
import os
from pathlib import Path
import sqlite3

import pytest

from edging_hub.cache import MIB, MediaCache, NoDiskSpace
from edging_hub.gif import cycle_seconds
from edging_hub.prefetch import Prefetch, SkippedDownload
from edging_hub.presets import Media as MediaSettings, Settings
from edging_hub.store import Store
from edging_hub.telegram import Media, TelegramError
from edging_hub.telegram_errors import SourceUnavailable
from telegram_fixture import ACCOUNT, CHAT, PEER, FakeTelegram, photo


def test_cache_publishes_complete_files_and_reuses_after_restart(tmp_path):
    async def verify():
        source = FakeTelegram()
        body = source.picture()
        item = replace(photo(12), size=len(body), identity=123)
        cache = MediaCache(tmp_path, lambda: 100 * len(body))
        key = cache.key(ACCOUNT, PEER, item)
        assert not cache.ready(key, item)
        assert cache.start(key, item, lambda stream: source.download(
            PEER, item.id, stream, expected_account=ACCOUNT))
        assert not cache.ready(key, item)
        await cache.tasks[key]
        path = cache.ready(key, item)
        assert path.read_bytes() == body
        assert not list(tmp_path.glob('*.part'))
        cache = MediaCache(tmp_path, lambda: 100 * len(body))
        assert cache.ready(key, item) == path
        assert cache.key(ACCOUNT, PEER, replace(item, identity=124)) != key
        assert cache.key('other', PEER, item) != key
        cache.pin(key)
        cache.discard(key)
        assert path.exists()
        cache.release(key)
        assert not path.exists()

    asyncio.run(verify())


def test_oversize_excludes_work_until_released_and_recovers_from_disk_failure(tmp_path):
    async def verify():
        cache = MediaCache(tmp_path, lambda: 100 * MIB)
        big, small = replace(photo(12), size=120 * MIB), replace(photo(13), size=12)
        big_key, small_key = (cache.key(ACCOUNT, PEER, item) for item in (big, small))
        gate = asyncio.Event()

        async def large(stream):
            await gate.wait()
            stream.seek(big.size - 1)
            stream.write(b'x')

        async def short(stream):
            stream.write(b'x' * small.size)

        assert cache.start(big_key, big, large, allow_large=True)
        large_task = cache.tasks[big_key]
        assert not cache.start(small_key, small, short)
        gate.set()
        await large_task
        cache.pin(big_key)
        assert not cache.start(small_key, small, short)
        cache.release(big_key)
        assert cache.start(small_key, small, short)
        await cache.tasks[small_key]

        async def disk_error(stream):
            stream.write(b'x')
            raise OSError(ENOSPC, 'disk full')

        assert cache.start(big_key, big, disk_error, allow_large=True)
        with pytest.raises(NoDiskSpace):
            await cache.tasks[big_key]
        assert not cache.ready(big_key, big)
        assert not list(tmp_path.glob('*.part'))

    asyncio.run(verify())


def test_cancel_unleased_releases_file_before_task_cleanup_callback(tmp_path):
    async def verify():
        cache = MediaCache(tmp_path, lambda: 16 * MIB)
        large = replace(photo(12), size=20 * MIB)
        key = cache.key(ACCOUNT, PEER, large)
        loop = asyncio.get_running_loop()
        observed = loop.create_future()

        def cancel_between_publication_and_cleanup():
            observed.set_result((cache.tasks[key].done(), cache.ready(key, large) is not None))
            cache.cancel_unleased(key)

        async def download(stream):
            stream.seek(large.size - 1)
            stream.write(b'x')
            loop.call_soon(cancel_between_publication_and_cleanup)

        assert cache.start(key, large, download, allow_large=True)
        await cache.tasks[key]
        assert await observed == (True, True)
        assert cache.large is None and cache.ready(key, large) is None

    asyncio.run(verify())


def test_video_length_and_native_gif_duration(tmp_path):
    tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
    cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB)
    buffer = Prefetch(tg, store, cache)
    media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
    buffer.prepare(ACCOUNT, 'preset', media)
    assert buffer.queue.eligible(PEER, Media(20, None, 'video', 240, 'video/webm'))
    assert not buffer.queue.eligible(PEER, Media(21, None, 'video', 241, 'video/webm'))
    assert buffer.queue.eligible(PEER, Media(22, None, 'video', 0, 'video/webm'))
    buffer.prepare(ACCOUNT, 'preset', media.model_copy(update={'video_limit': 300}))
    assert buffer.queue.eligible(PEER, Media(21, None, 'video', 241, 'video/webm'))
    data = Path(__file__).parent / 'fixtures/media'
    assert cycle_seconds(data / 'short.gif') == 2
    assert cycle_seconds(data / 'long.gif') == 14


def test_video_probe_runs_before_publication_and_honors_file_cap(tmp_path, monkeypatch):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=1))
        cached = tmp_path / 'media'
        cache = MediaCache(cached, lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'], video_limit=30)
        buffer.prepare(ACCOUNT, 'preset', media)
        video = Media(22, None, 'video', 0, 'video/webm', size=len(tg.picture()))
        assert not buffer.queue.eligible(PEER, replace(video, size=MIB + 1))
        assert buffer.queue.eligible(PEER, replace(video, size=MIB))
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def probe(path):
            assert path.read_bytes() == tg.picture()
            entered.set()
            await gate.wait()
            return 27.65

        monkeypatch.setattr('edging_hub.prefetch.video_duration', probe)
        buffer.queue.batch.append((PEER, video))
        buffer.pump()
        await asyncio.wait_for(entered.wait(), 2)
        assert buffer.select() is None
        tasks = list(cache.tasks.values())
        gate.set()
        await asyncio.gather(*tasks)
        offer = buffer.select()
        assert await buffer.duration(offer, cache.ready(buffer.file_key(PEER, video), video)) == 27.65
        assert not any(action == 'read' for action, *_ in tg.calls)
        reopened = Prefetch(tg, store, MediaCache(cached, lambda: 16 * MIB))
        reopened.prepare(ACCOUNT, 'preset', media)
        offer = reopened.select()
        assert offer and await reopened.duration(offer, None) == 27.65

    asyncio.run(verify())


def test_prefetch_skips_overlong_probe_and_never_downloads_oversized_file(tmp_path, monkeypatch):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=1))
        body_size = len(tg.picture())
        tg.data[PEER] = [Media(22, None, 'video', 0, 'video/webm', size=body_size),
                         Media(23, None, 'video', 0, 'video/webm', size=MIB + 1),
                         replace(photo(24), size=body_size)]
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'], video_limit=30))

        async def probe(_path):
            return 31.

        monkeypatch.setattr('edging_hub.prefetch.video_duration', probe)
        await buffer.queue.populate(10)
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()), return_exceptions=True)
        assert [message for action, _, message in tg.calls if action == 'download'] == [22, 24]
        assert buffer.select().item.id == 24
        assert 'лимит длительности' in buffer.status(launch=True)['message']
        assert buffer.status()['message'] is None
        assert not list(cache.directory.glob('*.part'))

    asyncio.run(verify())


@pytest.mark.parametrize('switch_preset', (False, True))
def test_lowering_file_limit_cancels_active_download_and_updates_queue(tmp_path, switch_preset):
    async def verify():
        started = asyncio.Event()

        class SlowTelegram(FakeTelegram):
            async def download(self, peer, message, stream, **kwargs):
                started.set()
                await asyncio.Event().wait()

        tg, store = SlowTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
        buffer.prepare(ACCOUNT, 'preset', media)
        large = replace(photo(24), size=2 * MIB)
        buffer.queue.batch.append((PEER, large))
        buffer.pump()
        task = cache.tasks[buffer.file_key(PEER, large)]
        await asyncio.wait_for(started.wait(), 2)
        if switch_preset:
            buffer.prepare(ACCOUNT, 'another', media)
        store.settings(Settings(media_file_limit_mib=1))
        try:
            buffer.set_file_limit(MIB)
            assert task.cancelling() and not buffer.queue.eligible(PEER, large)
            assert not buffer.queue.batch and buffer.select() is None
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled() and not list(cache.directory.glob('*.part'))
        finally:
            await cache.close()

    asyncio.run(verify())


def test_raising_file_limit_reconsiders_an_unread_skipped_attachment(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=1))
        large = replace(photo(24), size=2 * MIB)
        small = replace(photo(25), size=100)
        tg.data[PEER] = [large, small]
        buffer = Prefetch(tg, store, MediaCache(tmp_path / 'media', lambda: 16 * MIB))
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}']))
        await buffer.queue.populate(10)
        assert [item.id for _, item in buffer.queue.batch] == [25]
        store.settings(Settings(media_file_limit_mib=3))
        buffer.set_file_limit(3 * MIB)
        await buffer.queue.populate(10)
        assert [item.id for _, item in buffer.queue.batch] == [24, 25]

    asyncio.run(verify())


def test_raising_limit_rebuilds_full_plan_before_offering_later_posts(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=1))
        large = replace(photo(24), size=2 * MIB)
        tg.data[PEER] = [large, *(replace(photo(mid), size=100) for mid in range(25, 61))]
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}']))
        while buffer.queue.positions() < 36:
            await buffer.queue.populate(36)
        small = buffer.queue.batch[0][1]
        key = buffer.file_key(PEER, small)

        async def download(stream):
            stream.write(b'x' * small.size)

        cache.start(key, small, download)
        await cache.tasks[key]
        assert buffer.select().item.id == 25
        buffer.set_file_limit(3 * MIB)
        assert buffer.select() is None
        await buffer.queue.populate(36)
        assert buffer.queue.batch[0][1].id == 24
        assert not any(action == 'read' for action, *_ in tg.calls)

    asyncio.run(verify())


@pytest.mark.parametrize(('old_mib', 'new_mib'), [(1, 3), (3, 1)])
def test_file_limit_change_preserves_already_visible_receipt_after_storage_failure(tmp_path, old_mib, new_mib):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=old_mib))
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}']))
        item = replace(photo(24), size=2 * MIB if old_mib > new_mib else 100)
        buffer.queue.batch.append((PEER, item))
        key = buffer.file_key(PEER, item)

        async def download(stream):
            stream.seek(item.size - 1)
            stream.write(b'x')

        cache.start(key, item, download)
        await cache.tasks[key]
        offer = buffer.select()
        offer.shown_at = 4
        with closing(store.connect()) as conn, conn:
            conn.execute("CREATE TRIGGER fail_shown BEFORE INSERT ON shown_media "
                         "BEGIN SELECT RAISE(ABORT, 'busy'); END")
        with pytest.raises(sqlite3.IntegrityError):
            buffer.confirm('game', offer.shown_at)
        buffer.set_file_limit(new_mib * MIB)
        assert buffer.queue.offer is offer and not store.already_shown(ACCOUNT, PEER, item.id)
        with closing(store.connect()) as conn, conn:
            conn.execute('DROP TRIGGER fail_shown')
        buffer.confirm('game', offer.shown_at)
        assert buffer.queue.file_limit == new_mib * MIB
        assert buffer.last_receipt.token == offer.token
        assert store.already_shown(ACCOUNT, PEER, item.id)
        assert [(peer, mid) for _, peer, _, mid in store.pending_reads()] == [(PEER, item.id)]

    asyncio.run(verify())


@pytest.mark.parametrize('loaded', [False, True])
def test_raising_limit_releases_unshown_large_slot_for_earlier_post(tmp_path, loaded):
    async def verify():
        started = asyncio.Event()

        class LargeTelegram(FakeTelegram):
            async def download(self, peer, message, stream, *, expected_account, expected_item=None):
                if message == 25 and not loaded:
                    started.set()
                    await asyncio.Event().wait()
                stream.seek(expected_item.size - 1)
                stream.write(b'x')

        tg, store = LargeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=20))
        earlier, later = replace(photo(24), size=22 * MIB), replace(photo(25), size=19 * MIB)
        tg.data[PEER] = [earlier, later]
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}']))
        await buffer.queue.populate(36)
        buffer.pump()
        earlier_key, later_key = (buffer.file_key(PEER, item) for item in (earlier, later))
        task = cache.tasks[later_key]
        if loaded:
            await task
        else:
            await asyncio.wait_for(started.wait(), 2)
        try:
            assert cache.large == later_key
            buffer.set_file_limit(32 * MIB)
            assert task.done() or task.cancelling()
            await asyncio.gather(task, return_exceptions=True)
            assert cache.large is None
            await buffer.queue.populate(36)
            buffer.pump()
            await cache.tasks[earlier_key]
            assert buffer.select().item.id == 24
        finally:
            await cache.close()

    asyncio.run(verify())


@pytest.mark.parametrize('settle', ['shown', 'defer', 'release'])
def test_file_limit_change_honors_prepared_offer_until_settled(tmp_path, settle):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        store.settings(Settings(media_file_limit_mib=1))
        cache = MediaCache(tmp_path / 'media', lambda: 16 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}']))
        item = replace(photo(24), size=100)
        buffer.queue.batch.append((PEER, item))
        key = buffer.file_key(PEER, item)

        async def download(stream):
            stream.write(b'x' * item.size)

        cache.start(key, item, download)
        await cache.tasks[key]
        offer = buffer.select()
        offer.ready_at = 3
        buffer.set_file_limit(3 * MIB)
        assert buffer.queue.offer is offer
        if settle == 'shown':
            offer.shown_at = 4
            buffer.confirm('game', offer.shown_at)
            assert store.already_shown(ACCOUNT, PEER, item.id)
        elif settle == 'defer':
            buffer.defer()
        else:
            buffer.finish_offer()
        assert buffer.queue.offer is None and buffer.queue.file_limit == 3 * MIB

    asyncio.run(verify())


def test_busy_source_never_yields_its_newer_message(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{peer}' for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, 'preset', media)
        a1, a2, b1 = photo(105), photo(106), photo(1)
        buffer.queue.batch.extend([(PEER, a1), (PEER, a2), (CHAT, b1)])

        async def add(peer, item):
            key = cache.key(ACCOUNT, peer, item)
            cache.start(key, item, lambda stream: tg.download(peer, item.id, stream, expected_account=ACCOUNT))
            await cache.tasks[key]

        await add(PEER, a2)
        await add(CHAT, b1)
        assert buffer.select().item == b1
        buffer.confirm('game', 1)
        assert not buffer.select()
        assert not store.already_shown(ACCOUNT, PEER, a2.id)
        await add(PEER, a1)
        assert buffer.select().item == a1
        buffer.confirm('game', 2)
        assert buffer.select().item == a2

    asyncio.run(verify())


@pytest.mark.parametrize('album', [None, 700])
def test_launch_readiness_skips_media_shown_through_another_preset(tmp_path, album):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
        buffer.prepare(ACCOUNT, 'preset', media)
        stale, fresh = photo(12, album), photo(13)
        buffer.queue.batch.extend([(PEER, stale), (PEER, fresh)])
        if album is not None:
            buffer.queue.albums.append((PEER, album))
        for item in (stale, fresh):
            key = buffer.file_key(PEER, item)
            cache.start(key, item, lambda stream: tg.download(PEER, item.id, stream, expected_account=ACCOUNT))
            await cache.tasks[key]
        store.confirm_shown(ACCOUNT, PEER, stale, 'other-game', 1)
        assert buffer.status(launch=True)['playable'] is True
        assert buffer.queue.offer is None
        assert buffer.select() is None  # Removes the stale head before the next offer.
        assert buffer.select().item == fresh

    asyncio.run(verify())


def test_album_blocks_during_normal_wait_yet_survives_disk_deferral_and_restart(tmp_path):
    async def verify():
        class LargeTelegram(FakeTelegram):
            async def download(self, peer, message, stream, *, expected_account, expected_item=None):
                if expected_item and expected_item.size > 100 * MIB:
                    stream.seek(expected_item.size - 1)
                    stream.write(b'x')
                else:
                    await super().download(peer, message, stream, expected_account=expected_account,
                                           expected_item=expected_item)

        tg, store = LargeTelegram(), Store(tmp_path / 'hub.db')
        free = 10 * MIB
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB, free_space=lambda: free)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{peer}' for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, 'preset', media)
        a1, a2, b1 = photo(105, 20), replace(photo(106, 20), size=120 * MIB), photo(1)
        buffer.queue.batch.extend([(PEER, a1), (PEER, a2), (CHAT, b1)])

        async def add(peer, item):
            key = cache.key(ACCOUNT, peer, item)
            cache.start(key, item, lambda stream: tg.download(peer, item.id, stream, expected_account=ACCOUNT))
            await cache.tasks[key]

        await add(PEER, a1)
        await add(CHAT, b1)
        offer = buffer.select()
        assert offer.item == a1
        buffer.confirm('game', 1)
        buffer.release(offer.token)
        assert buffer.select() is None
        assert buffer.status(launch=True)['playable'] is False  # Cached B cannot interrupt album A.
        waiting = buffer.file_key(PEER, a2)
        buffer.fail(waiting, 'Telegram просит подождать', 1)
        assert buffer.select() is None  # A transient retry keeps the album consecutive.
        assert buffer.status(launch=True)['playable'] is False
        buffer.failed.pop(waiting)
        buffer.pump()
        assert 'места' in buffer.status()['message']
        assert buffer.status(launch=True)['playable'] is True
        assert buffer.select().item == b1
        buffer.confirm('game', 2)
        assert not store.already_shown(ACCOUNT, PEER, a2.id)
        buffer.retire()
        resumed = Prefetch(tg, Store(store.path), cache)
        resumed.prepare(ACCOUNT, 'preset', media)
        assert resumed.queue.albums == [(PEER, 20)]
        assert list(resumed.queue.batch) == [(PEER, a2)]
        assert resumed.select() is None
        free = 150 * MIB
        resumed.pump()
        await cache.tasks[resumed.file_key(PEER, a2)]
        assert resumed.select().item == a2

    asyncio.run(verify())


def test_cache_setting_preserves_existing_bpm_on_partial_update(tmp_path):
    store = Store(tmp_path / 'hub.db')
    assert store.settings().media_cache_mib == 512
    store.settings(Settings(max_bpm=300))
    assert store.settings(Settings(media_cache_mib=100)).max_bpm == 300
    assert Store(store.path).settings().media_cache_mib == 100


def test_plan_counts_albums_once_and_keeps_36_positions_after_restart(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        album = [photo(i, 800) for i in range(11, 21)]
        tg.data[PEER] = album + [photo(i) for i in range(21, 70)]
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', media)
        while await buffer.queue.populate(36):
            pass
        assert buffer.status()['planned'] == 36
        assert len(buffer.queue.batch) == 45
        assert [item for _, item in list(buffer.queue.batch)[:10]] == album
        resumed = Prefetch(tg, Store(store.path), cache)
        resumed.prepare(ACCOUNT, 'preset', media)
        assert resumed.queue.batch == buffer.queue.batch
        assert not tg.calls

    asyncio.run(verify())


def test_temporarily_locked_oversize_file_is_counted_until_cleanup_can_retry(tmp_path, monkeypatch):
    async def verify():
        cache = MediaCache(tmp_path, lambda: 100, free_space=lambda: 1000)
        big, small = replace(photo(12), size=120), replace(photo(13), size=12)
        big_key, small_key = (cache.key(ACCOUNT, PEER, item) for item in (big, small))

        async def write_big(stream):
            stream.write(b'x' * big.size)

        async def write_small(stream):
            stream.write(b'x' * small.size)

        cache.start(big_key, big, write_big, allow_large=True)
        await cache.tasks[big_key]
        path = cache.ready(big_key, big)
        cache.pin(big_key)
        unlink = Path.unlink
        externally_open = True

        def temporarily_locked(file, *args, **kwargs):
            if file == path and externally_open:
                raise PermissionError('file held open')
            return unlink(file, *args, **kwargs)

        if os.name != 'nt':
            monkeypatch.setattr(Path, 'unlink', temporarily_locked)
        with path.open('rb'):
            cache.release(big_key)
            cache.retry_deletions()
            assert path.exists() and cache.files[big_key] == 120
            assert not cache.start(small_key, small, write_small)
        externally_open = False
        cache.retry_deletions()
        assert not path.exists()
        assert cache.start(small_key, small, write_small)
        await cache.tasks[small_key]

    asyncio.run(verify())


def test_open_partial_at_restart_never_becomes_available(tmp_path, monkeypatch):
    item = replace(photo(12), size=16)
    key = MediaCache.key(ACCOUNT, PEER, item)
    path = tmp_path / f'{key}.part'
    path.write_bytes(b'incomplete')
    unlink = Path.unlink
    externally_open = True

    def temporarily_locked(file, *args, **kwargs):
        if file == path and externally_open:
            raise PermissionError('file held open')
        return unlink(file, *args, **kwargs)

    if os.name != 'nt':
        monkeypatch.setattr(Path, 'unlink', temporarily_locked)
    with path.open('rb'):
        cache = MediaCache(tmp_path, lambda: 100)
        assert cache.partials[key] == len(b'incomplete')
        assert cache.ready(key, item) is None
    externally_open = False
    cache.retry_deletions()
    assert key not in cache.partials and not path.exists()


def test_a_speculative_large_file_does_not_deadlock_the_album_already_playing(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{peer}' for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, 'preset', media)
        large = replace(photo(20), size=120 * MIB)
        first, second = photo(1, 51), photo(2, 51)
        buffer.queue.batch.extend([(PEER, large), (CHAT, first), (CHAT, second)])
        first_key = cache.key(ACCOUNT, CHAT, first)
        cache.start(first_key, first, lambda stream: tg.download(CHAT, first.id, stream, expected_account=ACCOUNT))
        await cache.tasks[first_key]
        large_key = cache.key(ACCOUNT, PEER, large)

        async def slow(_):
            await asyncio.Event().wait()

        assert cache.start(large_key, large, slow, allow_large=True)
        task = cache.tasks[large_key]
        offer = buffer.select()
        assert offer.item == first
        buffer.confirm('game', 1)
        buffer.pump()
        await asyncio.sleep(0)
        assert task.cancelling()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # Run the cache's task-completion callback.
        buffer.pump()
        await cache.tasks[buffer.file_key(CHAT, second)]
        assert buffer.select().item == second

    asyncio.run(verify())


@pytest.mark.parametrize("downloaded", [False, True])
@pytest.mark.parametrize("preflight", [False, True])
def test_skipped_large_forward_releases_cache_slot(tmp_path, downloaded, preflight):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: len(tg.picture()) * 2)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{CHAT}']))
        forward = replace(photo(1), size=cache.budget() + 1, origin_peer=PEER, origin_message=12)
        following = replace(photo(2), size=len(tg.picture()))
        buffer.queue.batch.extend([(CHAT, forward), (CHAT, following)])
        key = buffer.file_key(CHAT, forward)

        async def download(stream):
            if not downloaded:
                await asyncio.Event().wait()
            stream.write(b'x' * forward.size)

        assert cache.start(key, forward, download, allow_large=True)
        task = cache.tasks[key]
        if downloaded:
            await task
        store.confirm_shown(ACCOUNT, PEER, photo(12), 'other', 1)
        if preflight:
            buffer.pump()
        else:
            assert buffer.select() is None
        assert (CHAT, forward) not in buffer.queue.batch
        if not downloaded:
            assert task.cancelling()
            await asyncio.gather(task, return_exceptions=True)
        assert cache.large is None
        buffer.pump()
        await cache.tasks[buffer.file_key(CHAT, following)]
        assert buffer.select().item == following
        assert store.pending_reads() == [(ACCOUNT, PEER, 0, 12)]
        buffer.finish_offer(discard=True)

    asyncio.run(verify())


def test_prefetch_retries_a_duplicate_skip_after_a_locked_plan_write(tmp_path, monkeypatch):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: len(tg.picture()) * 2)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{CHAT}']))
        queue = buffer.queue
        queue.scan_at = float('inf')
        duplicate = replace(photo(1), size=cache.budget() + 1, origin_peer=PEER, origin_message=12)
        following = replace(photo(2), size=len(tg.picture()))
        queue.batch.extend([(CHAT, duplicate), (CHAT, following)])
        queue.save()
        key = buffer.file_key(CHAT, duplicate)

        async def download(stream):
            stream.write(b'x' * duplicate.size)

        assert cache.start(key, duplicate, download, allow_large=True)
        await cache.tasks[key]
        store.confirm_shown(ACCOUNT, PEER, photo(12), 'previous', 1)
        save = store.media_plan
        locked = True
        attempted = asyncio.Event()

        def write_plan(key, value=None):
            if value is not None and locked:
                attempted.set()
                raise sqlite3.OperationalError('database is locked')
            return save(key, value)

        monkeypatch.setattr(store, 'media_plan', write_plan)
        worker = asyncio.create_task(buffer.run(None))
        try:
            await asyncio.wait_for(attempted.wait(), 2)
            assert not worker.done()
            assert (CHAT, duplicate) in queue.batch and cache.large == key
            assert save(queue.plan_key)['batch'][0][1]['id'] == duplicate.id
            locked = False
            for _ in range(50):
                if buffer.ready(buffer.file_key(CHAT, following), following):
                    break
                await asyncio.sleep(.05)
            assert buffer.select().item == following
            assert cache.large is None
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(verify())


def test_legacy_forward_plan_updates_provenance_without_a_download_backoff(tmp_path):
    class WithForwardMetadata(FakeTelegram):
        async def download(self, peer, message, stream, *, expected_account, expected_item=None):
            if expected_item.origin is None:
                raise TelegramError('Метаданные вложения изменились', 409)
            await super().download(peer, message, stream, expected_account=expected_account)

    async def verify():
        legacy = photo(1)
        updated = replace(legacy, origin_peer=PEER, origin_message=12)
        tg, store = WithForwardMetadata(), Store(tmp_path / 'hub.db')
        tg.data[CHAT] = [updated]
        buffer = Prefetch(tg, store, MediaCache(tmp_path / 'media', lambda: 16 * MIB))
        buffer.prepare(ACCOUNT, 'preset', MediaSettings(sources=[f'tg:{ACCOUNT}:{CHAT}']))
        buffer.queue.batch.append((CHAT, legacy))
        stream = BytesIO()
        with pytest.raises(SkippedDownload):
            await buffer.download(buffer.queue, CHAT, legacy)(stream)
        assert list(buffer.queue.batch) == [(CHAT, updated)]
        assert buffer.file_key(CHAT, updated) == buffer.file_key(CHAT, legacy)
        await buffer.download(buffer.queue, CHAT, updated)(stream)
        assert stream.getvalue() == tg.picture()

    asyncio.run(verify())


def test_blocked_head_cannot_reserve_the_buffer_with_its_newer_messages(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB, free_space=lambda: 110 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{peer}' for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, 'preset', media)
        a1 = replace(photo(20), size=120 * MIB)
        a2 = replace(photo(21), size=100 * MIB)
        b1 = replace(photo(1), size=len(tg.picture()))
        buffer.queue.batch.extend([(PEER, a1), (PEER, a2), (CHAT, b1)])
        buffer.pump()
        assert list(cache.tasks) == [buffer.file_key(CHAT, b1)]
        await cache.tasks[buffer.file_key(CHAT, b1)]
        assert buffer.select().item == b1
        assert 'места' in buffer.status()['message']
        assert not store.already_shown(ACCOUNT, PEER, a2.id)

    asyncio.run(verify())


def test_full_blocked_plan_can_discover_media_in_a_previously_empty_source(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB, free_space=lambda: 110 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{peer}' for peer in (PEER, CHAT)])
        tg.data[PEER] = [replace(photo(mid), size=120 * MIB) for mid in range(11, 47)]
        buffer.prepare(ACCOUNT, 'preset', media)
        queue = buffer.queue
        while await queue.populate(36):
            pass
        assert queue.positions() == 36 and not tg.data[CHAT]
        tg.data[CHAT].append(photo(1))
        buffer.pump()
        assert buffer.select() is None
        assert await buffer.probe_alternative(queue)
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()))
        assert buffer.select().peer == CHAT
        assert queue.positions() == 36
        assert queue.cursor[PEER] == 45
        assert store.media_plan(queue.plan_key)['cursor'][PEER] == 45

    asyncio.run(verify())


def test_restart_reconciles_cached_files_against_unseen_plan(tmp_path):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        directory = tmp_path / 'media'
        cache = MediaCache(directory, lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
        buffer.prepare(ACCOUNT, 'preset', media)
        await buffer.queue.populate(36)
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()))
        offer = buffer.select()
        key = buffer.file_key(PEER, offer.item)
        other = buffer.file_key(PEER, photo(13, 700))
        partial = directory / ('1' * 64 + '.part')
        partial.write_bytes(b'incomplete')
        buffer.confirm('game', 1)
        assert (directory / f'{key}.media').exists()
        recovered = MediaCache(directory, lambda: 100 * MIB)
        Prefetch(tg, Store(store.path), recovered).reconcile()
        assert key not in recovered.files
        assert other in recovered.files
        assert not partial.exists()

    asyncio.run(verify())


@pytest.mark.parametrize('change', ['read', 'deleted', 'replaced'])
def test_deferred_head_is_revalidated_without_having_to_download_it(tmp_path, change):
    async def verify():
        tg, store = FakeTelegram(), Store(tmp_path / 'hub.db')
        cache = MediaCache(tmp_path / 'media', lambda: 100 * MIB, free_space=lambda: 110 * MIB)
        media = MediaSettings(sources=[f'tg:{ACCOUNT}:{PEER}'])
        big, following = replace(photo(20), size=120 * MIB), photo(21)
        tg.data[PEER] = [big, following]
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, 'preset', media)
        await buffer.queue.populate(36)
        buffer.pump()
        assert 'места' in buffer.status()['message']
        assert not cache.tasks
        if change == 'read':
            tg.reads[PEER] = big.id
        elif change == 'deleted':
            tg.data[PEER].pop(0)
        else:
            tg.data[PEER][0] = replace(big, size=len(tg.picture()), identity=456)
        blocked = buffer.file_key(PEER, big)
        buffer.recheck_at[blocked] = 0
        await buffer.recheck_deferred(buffer.queue)
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()))
        assert buffer.select().item == (tg.data[PEER][0] if change == 'replaced' else following)
        assert not store.already_shown(ACCOUNT, PEER, big.id)
        assert all(call[0] == 'download' for call in tg.calls)

    asyncio.run(verify())


def test_full_plan_keeps_the_blocked_head_and_probes_other_sources(tmp_path):
    class LostSource(FakeTelegram):
        async def boundary(self, peer, **kwargs):
            if peer == PEER:
                raise TelegramError("Доступ к источнику потерян", 403)
            return await super().boundary(peer, **kwargs)

    async def verify():
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        cache = MediaCache(tmp_path / "media", lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f"tg:{ACCOUNT}:{peer}" for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, "preset", media)
        queue = buffer.queue
        tg.data[PEER] = [photo(i) for i in range(11, 47)]
        tg.data[CHAT] = [photo(1)]
        queue.batch.extend((PEER, item) for item in tg.data[PEER])
        queue.cursor[PEER] = 46
        queue.save()
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()))
        offer = buffer.select()
        assert offer.peer == PEER
        with pytest.raises(TelegramError) as lost:
            await queue.unread(offer.peer, offer.item)
        buffer.defer(lost.value)
        assert not buffer.status(launch=True)["playable"]
        assert not store.pending_reads()
        assert not store.already_shown(ACCOUNT, PEER, offer.item.id)
        assert await buffer.probe_alternative(queue)
        buffer.pump()
        await asyncio.gather(*list(cache.tasks.values()))
        assert buffer.select().peer == CHAT
        assert queue.positions() == 36 and queue.cursor == {PEER: 45, CHAT: 1}
        assert store.media_plan(queue.plan_key)["cursor"] == queue.cursor
        assert (PEER, offer.item) in queue.batch
        assert tg.calls.count(("download", PEER, offer.item.id)) == 1

    asyncio.run(verify())


def test_inaccessible_head_does_not_starve_other_deferred_validation(tmp_path):
    class LostSource(FakeTelegram):
        async def boundary(self, peer, **kwargs):
            if peer == PEER:
                raise TelegramError("Доступ к источнику потерян", 403)
            return await super().boundary(peer, **kwargs)

    async def verify():
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        cache = MediaCache(tmp_path / "media", lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        media = MediaSettings(sources=[f"tg:{ACCOUNT}:{peer}" for peer in (PEER, CHAT)])
        buffer.prepare(ACCOUNT, "preset", media)
        queue = buffer.queue
        queue.batch.extend([(PEER, photo(12, 700)), (CHAT, photo(1))])
        for peer, item in queue.batch:
            buffer.recheck_at[buffer.file_key(peer, item)] = 0
        await buffer.recheck_deferred(queue)
        await buffer.recheck_deferred(queue)
        assert list(queue.batch) == [(PEER, photo(12, 700))]
        assert not store.pending_reads()
        assert not store.already_shown(ACCOUNT, CHAT, 1)

    asyncio.run(verify())


def test_missing_source_is_not_retried_as_a_changed_attachment(tmp_path):
    class LostSource(FakeTelegram):
        async def download(self, peer, message, stream, **kwargs):
            raise SourceUnavailable(404)

        async def attachment(self, *args, **kwargs):
            pytest.fail("A missing source cannot be revalidated by requesting the same peer again")

    async def verify():
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        cache = MediaCache(tmp_path / "media", lambda: 100 * MIB)
        buffer = Prefetch(tg, store, cache)
        buffer.prepare(ACCOUNT, "preset", MediaSettings(sources=[f"tg:{ACCOUNT}:{PEER}"]))
        item = photo(12, 700)
        buffer.queue.batch.append((PEER, item))
        with pytest.raises(SourceUnavailable):
            await buffer.download(buffer.queue, PEER, item)(BytesIO())
        assert list(buffer.queue.batch) == [(PEER, item)]

    asyncio.run(verify())
