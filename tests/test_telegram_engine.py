import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from edging_hub.cache import MIB, MediaCache
from edging_hub.media_queue import ReadDelivery
from edging_hub.player_media import player_media_router
from edging_hub.prefetch import Prefetch
from edging_hub.presets import Media
from edging_hub.store import Store
from edging_hub.telegram import TelegramError
from telegram_fixture import ACCOUNT, CHAT, DESTINATION, PEER, FakeTelegram, photo


def player(directory, tg, store, media):
    buffer = Prefetch(tg, store, MediaCache(directory, lambda: 16 * MIB))
    live = SimpleNamespace(owner="owner", tickets={"owner"}, active=lambda: True, game=SimpleNamespace(id="game"),
                           retry_at=None, state={"phase": "playing", "elapsed": 1}, preset="preset", media=media)
    app = FastAPI()
    delivery = None if getattr(buffer, "diagnostic", False) else ReadDelivery(store, tg)
    app.include_router(player_media_router(live, tg, delivery, buffer))

    @app.exception_handler(TelegramError)
    async def error(request, exc):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        return JSONResponse({}, status_code=exc.status, headers=headers)

    buffer.prepare(ACCOUNT, live.preset, media)
    http = AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/telegram/",
                       headers={"X-Controller": "owner", "X-Session": "game"})
    return buffer, http


async def fill(buffer):
    assert await buffer.queue.populate(36)
    buffer.pump()
    await asyncio.gather(*list(buffer.cache.tasks.values()))


@pytest.mark.parametrize("change", ["none", "deleted", "edited", "read", "release", "replay"])
def test_retained_offer_is_rechecked_after_rate_limit(tmp_path, change):
    class Limited(FakeTelegram):
        limited = False

        async def attachment(self, peer, message, **kwargs):
            if self.limited:
                raise TelegramError("wait", 429, 93)
            return await super().attachment(peer, message, **kwargs)

    async def run():
        tg = Limited()
        tg.data[PEER] = [photo(12)]
        store = Store(tmp_path / "test.db")
        buffer, http = player(tmp_path / "cache", tg, store, Media(sources=[f"tg:{ACCOUNT}:{PEER}"]))
        async with http:
            await fill(buffer)
            http.headers["X-Offer"] = (await http.post("next")).headers["x-offer"]
            if change == "replay":
                assert (await http.post("ready")).status_code == 204
                assert (await http.post("shown", json={})).status_code == 204
                await http.post("release")
                http.headers["X-Offer"] = (await http.post("replay/0")).headers["x-offer"]
            tg.limited = True
            wait = await http.post("ready")
            assert wait.status_code == 429 and wait.headers["Retry-After"] == "93"
            assert wait.headers.get("X-Offer-Retained") == "1"
            assert (await http.post("shown", json={})).status_code == 409
            assert bool(store.pending_reads()) == (change == "replay")
            tg.limited = False
            if change == "deleted":
                tg.data[PEER].clear()
            if change == "edited":
                tg.data[PEER][0] = replace(photo(12), identity=44)
            if change == "read":
                tg.reads[PEER] = 12
            if change == "release":
                assert (await http.post("release")).status_code == 204
            valid = change in {"none", "replay"}
            assert (await http.post("ready")).status_code == (204 if valid else 409)
            assert (await http.post("shown", json={})).status_code == (204 if valid else 409)
            assert bool(store.pending_reads()) == valid
            assert tg.calls == [("download", PEER, 12)]
            await http.post("release")
            assert not buffer.cache.pins

    asyncio.run(run())


def test_diagnostic_loop_is_isolated_read_only_and_channel_bound(tmp_path):
    from edging_hub.telegram_diagnostics import DiagnosticTelegram

    async def run():
        tg = FakeTelegram()
        tg.data[DESTINATION] = [photo(1, 4), photo(2, 4)]
        tg.reads[DESTINATION] = 55
        with pytest.raises(ValueError):
            DiagnosticTelegram(tg, account=ACCOUNT, peer=CHAT)
        diagnostic = DiagnosticTelegram(tg, account=ACCOUNT, peer=DESTINATION)
        with pytest.raises(TelegramError):
            await diagnostic.attachment(PEER, 12, expected_account=ACCOUNT)
        store = Store(tmp_path / "test.db")
        store.confirm_shown(ACCOUNT, DESTINATION, photo(1, 4), "actual", 5)
        before = store.pending_reads()
        media = Media(sources=[f"tg:{ACCOUNT}:{PEER}"])
        buffer, http = player(tmp_path / "cache", diagnostic, store, media)
        assert buffer.queue.peers == [DESTINATION]
        assert media.sources == [f"tg:{ACCOUNT}:{PEER}"]
        async with http:
            for _ in range(2):
                await fill(buffer)
                for mid in (1, 2):
                    http.headers["X-Offer"] = (await http.post("next")).headers["x-offer"]
                    assert buffer.queue.offer.item.id == mid
                    assert (await http.post("ready")).status_code == 204
                    assert (await http.post("shown", json={})).status_code == 204
                    assert (await http.post("repost", json={"selection": "any"})).status_code == 403
                    assert (await http.post("release")).status_code == 204
            http.headers["X-Offer"] = (await http.post("replay/0")).headers["x-offer"]
            assert (await http.post("ready")).status_code == 204
            assert (await http.post("shown", json={})).status_code == 204
            assert len(buffer.history) == 4
            await http.post("release")
            await fill(buffer)
            http.headers["X-Offer"] = (await http.post("next")).headers["x-offer"]
            tg.owner = "99"
            assert (await http.post("ready")).status_code == 409
            assert not buffer.cache.pins
        assert store.pending_reads() == before
        assert store.media_plan(buffer.queue.plan_key) is None
        assert not store.already_shown(ACCOUNT, DESTINATION, 2)
        assert tg.calls == [("download", DESTINATION, 1), ("download", DESTINATION, 2)]

    asyncio.run(run())


def test_buffer_expands_after_slow_transfers_and_stops_at_missing_head(tmp_path):
    tg = FakeTelegram()
    store = Store(tmp_path / "test.db")
    buffer = Prefetch(tg, store, MediaCache(tmp_path / "cache", lambda: MIB))
    buffer.prepare(ACCOUNT, "preset", Media(sources=[f"tg:{ACCOUNT}:{PEER}"], photo_seconds=5))
    for mid in range(12, 20):
        item = photo(mid)
        key = buffer.file_key(PEER, item)
        buffer.queue.batch.append((PEER, item))
        (buffer.cache.directory / f"{key}.media").write_bytes(b"x")
        buffer.cache.files[key] = 1
    assert buffer.buffered(buffer.order())
    buffer.transfer_seconds = 4.
    assert not buffer.buffered(buffer.order())
    buffer.transfer_seconds = 0.
    buffer.cache.discard(buffer.file_key(PEER, photo(12)))
    assert not buffer.buffered(buffer.order())
    assert buffer.last_coverage == (0., 30.)


def test_diagnostic_channel_repeats_own_album_and_nine_posts_across_runs(tmp_path, monkeypatch):
    from telethon import functions, types, utils
    from edging_hub.telegram import Telegram
    from edging_hub.telegram_diagnostics import DiagnosticTelegram
    from edging_hub.telegram_rpc import TelegramReads

    monkeypatch.setattr(TelegramReads, "background_interval", 0.)
    channel = types.Channel(222, "Library", types.ChatPhotoEmpty(), None, broadcast=True, access_hash=11)
    peer = str(utils.get_peer_id(channel))
    posts = {}
    files = Path(__file__).parent / "fixtures" / "media"
    bodies = {mid: mid.to_bytes(4) for mid in range(1, 13)}
    bodies[5] = (files / "short.gif").read_bytes()
    bodies[7] = (files / "clip.webm").read_bytes()
    bodies[9] = (files / "brief.webm").read_bytes()
    for mid in range(1, 13):
        mime = {5: "image/gif", 7: "video/webm", 9: "video/webm"}.get(mid, "image/jpeg")
        attributes = [types.DocumentAttributeVideo(duration=2, w=320, h=180)] if mid == 7 else []
        doc = types.Document(mid, 4, b"", None, mime, len(bodies[mid]), 3, attributes)
        posts[mid] = types.Message(id=mid, peer_id=types.PeerChannel(222), out=True,
                                   grouped_id=7 if mid <= 3 else None, media=types.MessageMediaDocument(document=doc))

    class SDK:
        def is_connected(self):
            return True

        async def get_input_entity(self, target):
            assert target == int(peer)
            return utils.get_input_peer(channel)

        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetPeerDialogsRequest)
            dialog = SimpleNamespace(peer=utils.get_peer(channel), top_message=12, read_inbox_max_id=12)
            return SimpleNamespace(dialogs=[dialog], chats=[channel], users=[])

        async def iter_messages(self, target, *, min_id, reverse, limit):
            assert reverse and limit == 100
            for mid in range(min_id + 1, 13):
                yield posts[mid]

        async def get_messages(self, target, *, ids):
            return [posts[i] for i in ids] if isinstance(ids, list) else posts[ids]

        async def download_media(self, message, *, file):
            return file.write(bodies[message.id])

    async def probe(path):
        assert path.read_bytes() == bodies[9]
        return .53

    monkeypatch.setattr("edging_hub.prefetch.video_duration", probe)

    async def run():
        tg = Telegram(tmp_path)
        tg._client, tg._account, tg._checked = SDK(), ACCOUNT, True
        store = Store(tmp_path / "test.db")
        for attempt in range(2):
            diagnostic = DiagnosticTelegram(tg, account=ACCOUNT, peer=peer)
            buffer, http = player(tmp_path / str(attempt), diagnostic, store, Media())
            async with http:
                for _ in range(2):
                    while not buffer.queue.loop_pending:
                        assert await buffer.queue.populate(36)
                    assert buffer.queue.positions() == 10
                    for mid in range(1, 13):
                        buffer.pump()
                        await asyncio.gather(*list(buffer.cache.tasks.values()))
                        response = await http.post("next")
                        assert response.content == bodies[mid]
                        assert response.headers["X-Media-Kind"] == {5: "gif", 7: "video", 9: "video"}.get(mid, "photo")
                        if mid in (5, 7, 9):
                            assert float(response.headers["X-Media-Duration"]) == (.53 if mid == 9 else 2)
                        http.headers["X-Offer"] = response.headers["X-Offer"]
                        assert (await http.post("ready")).status_code == 204
                        assert (await http.post("shown", json={})).status_code == 204
                        assert (await http.post("release")).status_code == 204
                    assert not buffer.queue.batch and not buffer.cache.pins
                    assert await buffer.queue.populate(36)
                assert len(buffer.history) == 24
                await buffer.cache.close()
            for mid in (1, 5, 7, 9):
                assert not (await tg.attachment(peer, mid, expected_account=ACCOUNT)).kind
        assert store.pending_reads() == [] and not store.last_shown(ACCOUNT)

    asyncio.run(run())


def test_replay_metrics_count_local_limit_and_failed_restore_once(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr("edging_hub.player_media.diagnostic_metric",
                        lambda component, op, outcome, *args: events.append((op, outcome)))

    class Limited(FakeTelegram):
        limited = None

        async def attachment(self, *args, **kwargs):
            if self.limited == "check":
                raise TelegramError("wait", 429, 31)
            return await super().attachment(*args, **kwargs)

        async def download(self, *args, **kwargs):
            if self.limited == "restore":
                raise TelegramError("wait", 429, 17)
            await super().download(*args, **kwargs)

    async def run():
        tg = Limited()
        tg.data[PEER] = [photo(12)]
        buffer, http = player(tmp_path / "cache", tg, Store(tmp_path / "test.db"),
                              Media(sources=[f"tg:{ACCOUNT}:{PEER}"]))
        async with http:
            await fill(buffer)
            http.headers["X-Offer"] = (await http.post("next")).headers["x-offer"]
            assert (await http.post("ready")).status_code == 204
            assert (await http.post("shown", json={})).status_code == 204
            await http.post("release")
            buffer.cache.discard(buffer.file_key(PEER, photo(12)))
            assert (await http.post("ready")).status_code == 409
            assert (await http.post("replay/99")).status_code == 404
            for stage, seconds in [("check", "31"), ("restore", "17")]:
                tg.limited = stage
                response = await http.post("replay/0")
                assert response.status_code == 429 and response.headers["Retry-After"] == seconds
                assert "X-Offer-Retained" not in response.headers
                assert not buffer.cache.pins and buffer.queue.offer is None
        assert events == [("cache", "hit"), ("next", "ok"), ("ready", "ok"), ("ready", "invalid"),
                          ("replay", "invalid"), ("replay", "retry"), ("cache", "miss"), ("replay", "retry")]

    asyncio.run(run())
