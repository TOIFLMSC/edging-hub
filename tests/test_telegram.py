import asyncio
from concurrent.futures import ThreadPoolExecutor
from random import Random
from dataclasses import replace
import sqlite3
from threading import Event

from fastapi.testclient import TestClient

from edging_hub.app import create_app
from edging_hub.cache import MediaCache
from edging_hub.media_queue import MediaQueue, ReadDelivery
from edging_hub.presets import Media as Settings
from edging_hub.store import Store
from edging_hub.telegram import Media, TelegramError
from telegram_fixture import ACCOUNT, CHAT, DESTINATION, PEER, FakeTelegram, photo


def settings(*peers):
    return Settings(sources=[f"tg:{ACCOUNT}:{peer}" for peer in peers])


def test_repost_uses_only_the_confirmed_album_item_even_after_cache_release(tmp_path):
    checking, resume = Event(), Event()
    resume.set()

    class DelayedTelegram(FakeTelegram):
        async def repost(self, *args, **kwargs):
            if not resume.is_set():
                checking.set()
                while not resume.is_set():
                    await asyncio.sleep(.01)
            await super().repost(*args, **kwargs)

    telegram = DelayedTelegram()
    url = "http://127.0.0.1:8764"
    target = {"account": ACCOUNT, "peer": DESTINATION}
    with TestClient(create_app(tmp_path / "hub.db", telegram=telegram), base_url=url) as client:
        assert client.get("/api/settings").json().get("telegram_repost") is None
        response = client.put("/api/settings", json={"telegram_repost": target})
        assert response.status_code == 200, response.json()
        assert response.json()["telegram_repost"] == target | {"title": "Канал для репостов"}
        assert client.put("/api/settings", json={"telegram_repost": target | {"peer": PEER}}).status_code == 403
        assert client.put("/api/settings", json={"max_bpm": 100}).status_code == 200
        assert client.get("/api/settings").json()["telegram_repost"]["peer"] == DESTINATION
        preset = client.get("/api/defaults").json()
        preset["media"]["sources"] = settings(PEER).sources
        key = client.post("/api/presets", json=preset).json()["id"]
        with client.websocket_connect("ws://127.0.0.1:8764/api/live/ws", headers={"origin": url}) as ws:
            ticket = ws.receive_json()["ticket"]
            game = client.post("/api/live", json=dict(ticket=ticket, preset=key, action="play",
                                                       command_id="start")).json()["id"]
            headers = {"X-Session": game, "X-Controller": ticket}

            def selected_command(previous=None):
                for _ in range(20):
                    frame = ws.receive_json()
                    selection = (frame.get("repost_target") or {}).get("selection")
                    if selection and selection != previous:
                        return {"selection": selection}
                raise AssertionError("Channel selection was not published to the controlling tab")

            def post(path, *, token=None, data=None, controller=ticket):
                return client.post(f"/api/telegram/{path}", json=data or {}, headers=headers | {
                    "X-Controller": controller, "X-Offer": token or ""})

            command = selected_command()
            shown = post("next").headers["x-offer"]
            assert post("ready", token=shown).status_code == 204
            assert post("repost", token=shown, data=command).status_code == 409
            assert post("shown", token=shown).status_code == 204
            pending = post("next").headers["x-offer"]
            assert post("ready", token=pending).status_code == 204
            assert post("repost", token=pending, data=command).status_code == 409
            assert post("release", token=shown).status_code == 204
            assert post("repost", token=shown, data=command, controller="viewer").status_code == 403
            assert post("repost", token=shown, data={"selection": "obsolete"}).status_code == 409
            assert post("repost", token=shown, data=command).status_code == 204
            assert post("repost", token=shown, data=command).status_code == 204
            local = dict(ticket=ticket, game=game, action="shown", command_id="local-frame")
            assert client.post("/api/live", json=local).status_code == 200
            assert post("repost", token=shown, data=command).status_code == 409
            assert post("shown", token=pending).status_code == 409
            pending = post("next").headers["x-offer"]
            assert post("ready", token=pending).status_code == 204
            assert post("shown", token=pending).status_code == 204
            assert client.post("/api/live", json=local).status_code == 200
            assert post("repost", token=shown, data=command).status_code == 409
            resume.clear()
            with ThreadPoolExecutor() as caller:
                sending = caller.submit(post, "repost", token=pending, data=command)
                try:
                    assert checking.wait(3)
                    assert client.put("/api/settings", json={"telegram_repost": None}).status_code == 200
                    assert client.put("/api/settings", json={"telegram_repost": target}).status_code == 200
                finally:
                    resume.set()
                assert sending.result(timeout=3).status_code == 409
            assert post("repost", token=pending, data=command).status_code == 409
            command = selected_command(previous=command["selection"])
            checking.clear()
            resume.clear()
            with ThreadPoolExecutor() as caller:
                sending = caller.submit(post, "repost", token=pending, data=command)
                try:
                    assert checking.wait(3)
                    assert client.post("/api/live", json=local | {"command_id": "another-local-frame"}).status_code == 200
                    pending = post("next").headers["x-offer"]
                    assert post("ready", token=pending).status_code == 204
                    assert post("shown", token=pending).status_code == 204
                finally:
                    resume.set()
                assert sending.result(timeout=3).status_code == 409
            checking.clear()
            resume.clear()
            with ThreadPoolExecutor() as caller:
                sending = caller.submit(post, "repost", token=pending, data=command)
                try:
                    assert checking.wait(3)
                    pending = post("next").headers["x-offer"]
                    assert post("ready", token=pending).status_code == 204
                    assert post("shown", token=pending).status_code == 204
                    assert client.put("/api/settings", json={"max_bpm": 120}).status_code == 200
                finally:
                    resume.set()
                assert sending.result(timeout=3).status_code == 204
            ruin = client.post("/api/live", json=dict(ticket=ticket, game=game, action="R", command_id="ruin"))
            assert ruin.status_code == 200 and ruin.json()["phase"] == "ruin_manual" and ruin.json()["actions"] == []
            assert post("repost", token=pending, data=command).status_code == 409
            telegram.owner = "99"
            unavailable = post("repost", token=pending, data=command)
            assert unavailable.status_code == 409 and unavailable.json()["detail"] == "Аккаунт Telegram сменился"
            assert [call for call in telegram.calls if call[0] == "repost"] == [
                ("repost", PEER, 12), ("repost", PEER, 14)]


def test_rounds_filters_and_external_read(tmp_path):
    async def verify():
        tg = FakeTelegram()
        tg.data[PEER] = [photo(9), Media(11, None, "", 0, ""),
                         Media(12, None, "video", 241, "video/mp4"),
                         Media(13, None, "video", 240, "video/mp4"),
                         Media(14, 10, "gif", 2, "video/mp4"), photo(15, 10), photo(16)]
        tg.data[CHAT] = [photo(i) for i in range(1, 9)]
        store = Store(tmp_path / "rounds.db")
        queue = MediaQueue(tg, store, ACCOUNT, settings(PEER, CHAT), plan_key='rounds', rng=Random(7))
        while await queue.populate(36):
            pass
        order = [(peer, item.id) for peer, item in queue.batch]
        assert [mid for peer, mid in order if peer == PEER] == [13, 14, 15, 16]
        assert [mid for peer, mid in order if peer == CHAT] == list(range(1, 9))
        first_chat = order.index((CHAT, 1))
        first_main = order.index((PEER, 13))
        assert min(first_main, first_chat) == 0
        assert 2 <= max(first_main, first_chat) <= 4
        assert order.index((PEER, 15)) == order.index((PEER, 14)) + 1
        assert not tg.calls
        tg.reads[CHAT] = 9
        assert not await queue.unread(CHAT, tg.data[CHAT][-1])
    asyncio.run(verify())


def test_forward_and_original_share_seen_history_per_album_item(tmp_path):
    path = tmp_path / 'forwards.db'
    telegram, store = FakeTelegram(), Store(path)
    original = photo(12, 10)
    forwarded = replace(photo(41, 99), origin_peer=PEER, origin_message=12)
    next_item = replace(photo(42, 99), origin_peer=PEER, origin_message=13)
    # Original viewed before provenance was recorded.
    store.confirm_shown(ACCOUNT, PEER, original, 'previous', 1)
    queue = MediaQueue(telegram, Store(path), ACCOUNT, settings(PEER, CHAT), plan_key='forward')
    assert not queue.eligible(CHAT, forwarded)
    assert queue.eligible(CHAT, next_item)
    assert queue.eligible(CHAT, photo(12))
    assert store.pending_reads() == [(ACCOUNT, PEER, 0, 12)]

    store.confirm_shown(ACCOUNT, CHAT, next_item, 'current', 2)
    queue = MediaQueue(telegram, Store(path), ACCOUNT, settings(PEER, CHAT), plan_key='next')
    assert not queue.eligible(PEER, photo(13, 10))
    assert not queue.eligible(CHAT, replace(next_item, id=50))
    assert queue.eligible(PEER, photo(14, 10))
    other = MediaQueue(telegram, Store(path), 'other', settings(PEER), plan_key='other')
    assert other.eligible(PEER, photo(13, 10))
    assert store.pending_reads() == [(ACCOUNT, PEER, 0, 12), (ACCOUNT, CHAT, 0, 42)]


def test_interrupted_album_durable_delivery_and_account_isolation(tmp_path):
    async def verify():
        path = tmp_path / "queue.db"
        tg, store = FakeTelegram(), Store(path)
        for mid in [12, 13]:
            item = next(item for item in tg.data[PEER] if item.id == mid)
            store.confirm_shown(ACCOUNT, PEER, item, 'first', 1)
        tg.offline = True
        await ReadDelivery(store, tg).flush()
        assert store.pending_reads() == [(ACCOUNT, PEER, 0, 13)]
        store = Store(path)
        tg.offline = False
        tg.owner = "99"
        await ReadDelivery(store, tg).flush()
        assert not tg.calls
        tg.owner = ACCOUNT
        queue = MediaQueue(tg, store, ACCOUNT, settings(PEER), plan_key='restart')
        assert await queue.populate(36)
        await ReadDelivery(store, tg).flush()
        assert tg.calls == [("read", PEER, 13)]
        assert not store.pending_reads()
        assert [item.id for _, item in queue.batch] == [14, 15, 16, 17]
    asyncio.run(verify())


def test_inaccessible_source_after_planning_does_not_starve_other_peer(tmp_path):
    class LostSource(FakeTelegram):
        async def boundary(self, peer, *, expected_account, item=None):
            if peer == PEER:
                raise TelegramError("Доступ к источнику потерян", 403)
            return await super().boundary(peer, expected_account=expected_account, item=item)
    async def verify():
        tg = LostSource()
        tg.data[CHAT] = [photo(1)]
        queue = MediaQueue(tg, Store(tmp_path / "queue.db"), ACCOUNT, settings(PEER, CHAT), plan_key='lost')
        queue.round.extend([PEER, CHAT])
        assert await queue.populate(36)
        assert await queue.populate(36)
        assert [(peer, item.id) for peer, item in queue.batch] == [(CHAT, 1)]
        assert not tg.calls
    asyncio.run(verify())


def test_read_receipts_for_two_topics_of_one_chat_do_not_coalesce(tmp_path):
    store = Store(tmp_path / "threads.db")
    store.confirm_shown(ACCOUNT, CHAT, replace(photo(110), topic=7), "one", 2)
    store.confirm_shown(ACCOUNT, CHAT, replace(photo(105), topic=9), "one", 3)
    store.confirm_shown(ACCOUNT, CHAT, replace(photo(111), topic=7), "one", 4)
    assert store.pending_reads() == [(ACCOUNT, CHAT, 7, 111), (ACCOUNT, CHAT, 9, 105)]
    store.delivered(ACCOUNT, CHAT, 7, 110)
    assert len(store.pending_reads()) == 2
    store.delivered(ACCOUNT, CHAT, 7, 111)
    assert store.pending_reads() == [(ACCOUNT, CHAT, 9, 105)]


def test_interrupted_forum_album_resumes_ahead_of_other_sources(tmp_path):
    class Forum(FakeTelegram):
        async def boundary(self, peer, *, expected_account, item=None):
            if peer == PEER:
                return 300 if item and item.topic == 7 else 0
            return await super().boundary(peer, expected_account=expected_account, item=item)

    async def verify():
        tg = Forum()
        tg.data[CHAT] = [photo(1)]
        album = [replace(photo(i, 42), topic=9) for i in range(301, 306)]
        tg.data[PEER] = [replace(photo(i), topic=7) for i in range(1, 301)] + album
        store = Store(tmp_path / "forum.db")
        for item in album[:2]:
            store.confirm_shown(ACCOUNT, PEER, item, "earlier", 2)
        queue = MediaQueue(tg, store, ACCOUNT, settings(CHAT, PEER), plan_key='forum')
        queue.round.extend([CHAT, PEER])
        assert await queue.populate(36)
        assert list(queue.batch) == [(PEER, item) for item in album[2:]] + [(CHAT, photo(1))]
    asyncio.run(verify())


def test_controller_frame_receipt_and_revalidation(tmp_path, monkeypatch):
    tg = FakeTelegram()
    url = "http://127.0.0.1:8764"
    with TestClient(create_app(tmp_path / "hub.db", telegram=tg), base_url=url) as client:
        preset = client.get("/api/defaults").json()
        preset["media"]["sources"] = settings(PEER).sources
        key = client.post("/api/presets", json=preset).json()["id"]
        with client.websocket_connect("ws://127.0.0.1:8764/api/live/ws", headers={"origin": url}) as ws:
            ticket = ws.receive_json()["ticket"]
            cmd = dict(ticket=ticket, command_id="play", action="play", preset=key)
            game = client.post("/api/live", json=cmd).json()["id"]
            headers = {"X-Session": game, "X-Controller": ticket}
            def post(action, data=None, **extra):
                return client.post("/api/telegram/" + action, json=data or {}, headers=headers | extra)
            assert post("next", **{"X-Controller": "viewer"}).status_code == 403
            first = post("next")
            assert first.status_code == 200
            headers["X-Offer"] = first.headers["x-offer"]
            assert post("shown").status_code == 409
            tg.reads[PEER] = 12  # Opened on another Telegram client during download/decode.
            assert post("ready").status_code == 409
            assert post("shown").status_code == 409
            assert all(call[0] == "download" for call in tg.calls)
            second = post("next")
            assert second.status_code == 200
            headers["X-Offer"] = second.headers["x-offer"]
            # A saved/cached copy can gain provenance during the final metadata check.
            tg.data[PEER] = [replace(item, origin_peer=CHAT, origin_message=50) if item.id == 13 else item
                             for item in tg.data[PEER]]
            assert post("ready").status_code == 204
            assert tg.reads[PEER] == 12
            original_confirm = Store.confirm_shown
            frame_times = []

            def confirm(store, account, peer, item, session, elapsed, **kwargs):
                frame_times.append(elapsed)
                if len(frame_times) == 1:
                    raise sqlite3.OperationalError('busy')
                return original_confirm(store, account, peer, item, session, elapsed, **kwargs)

            monkeypatch.setattr(Store, 'confirm_shown', confirm)
            assert post("shown", {'elapsed': 0}).status_code == 503
            assert post("shown", {'elapsed': 10}).status_code == post("shown").status_code == 204
            assert len(frame_times) == 2
            assert frame_times[0] == frame_times[1]
            assert post("shown", **{"X-Controller": "viewer"}).status_code == 403
            store = Store(tmp_path / "hub.db")
            assert store.already_shown(ACCOUNT, PEER, 13)
            assert store.already_shown(ACCOUNT, CHAT, 50)
            assert tg.calls.count(("download", PEER, 13)) == 1
            assert not store.already_shown(ACCOUNT, PEER, 12)
            third = post('next')
            assert third.status_code == 200
            headers['X-Offer'] = third.headers['x-offer']
            assert post('ready').status_code == 204
            tg.owner = '99'
            assert post('shown').status_code == 409
            assert not store.already_shown(ACCOUNT, PEER, 14)
            tg.owner = None
            disconnected = post('next')
            assert disconnected.status_code == 409
            assert disconnected.json()['detail'] == 'Подключите аккаунт Telegram в настройках'
            assert disconnected.headers['Retry-After'] == '5'
            tg.owner = ACCOUNT
            client.post("/api/live", json=dict(cmd, action="pause",command_id="pause",game=game))
            assert post("next").status_code == 409


def test_hidden_album_skip_and_replay_after_eviction(tmp_path):
    tg = FakeTelegram()
    tg.data[PEER] = [
        replace(item, link=f"https://t.me/c/111/{item.id}?single") if item.group else item
        for item in tg.data[PEER]
    ]
    url = "http://127.0.0.1:8764"
    with TestClient(create_app(tmp_path / "hub.db", telegram=tg), base_url=url) as client:
        preset = client.get("/api/defaults").json()
        preset["media"]["sources"] = settings(PEER).sources
        key = client.post("/api/presets", json=preset).json()["id"]
        with client.websocket_connect("ws://127.0.0.1:8764/api/live/ws", headers={"origin": url}) as ws:
            ticket = ws.receive_json()["ticket"]
            cmd = dict(ticket=ticket, command_id="play", action="play", preset=key)
            game = client.post("/api/live", json=cmd).json()["id"]
            headers = {"X-Session": game, "X-Controller": ticket}

            def post(action):
                return client.post("/api/telegram/" + action, json={}, headers=headers)

            def enter(action, message):
                response = post(action)
                assert response.status_code == 200, response.text
                headers["X-Offer"] = response.headers["x-offer"]
                ready = post("ready")
                assert ready.status_code == 204, ready.text
                assert ready.headers["x-media-link"] == f"https://t.me/c/111/{message}?single"
                return response

            enter("next", 12)
            assert post("shown").headers["x-history-index"] == "0"
            assert post("release").status_code == 204
            enter("next", 13)
            assert post("skip").status_code == 204
            assert post("shown").status_code == 409
            enter("next", 14)
            assert post("shown").headers["x-history-index"] == "1"
            assert post("release").status_code == 204

            store = Store(tmp_path / "hub.db")
            assert not store.already_shown(ACCOUNT, PEER, 13)
            assert store.already_shown(ACCOUNT, PEER, 14)
            assert post("replay/2").status_code == 404
            item = next(item for item in tg.data[PEER] if item.id == 12)
            cached = MediaCache.key(ACCOUNT, PEER, item)
            (tmp_path / "media-cache" / f"{cached}.media").unlink()
            response = enter("replay/0", 12)
            assert response.headers["x-history-index"] == "0"
            assert post("shown").headers["x-history-count"] == "2"
            assert post("release").status_code == 204
            assert tg.calls.count(("download", PEER, 12)) == 2
            assert not any(call == ("read", PEER, 13) for call in tg.calls)

            original = tg.data[PEER]
            tg.data[PEER] = [replace(media, identity=12345) if media.id == 12 else media for media in original]
            assert post("replay/0").status_code == 404
            assert tg.calls.count(("download", PEER, 12)) == 2
            tg.data[PEER] = original

            # A replay response can be lost after the service already pinned it.
            lost = post("replay/0")
            assert lost.status_code == 200
            headers["X-Media-Queue"] = "next"
            enter("next", 15)
            del headers["X-Media-Queue"]
            token = headers["X-Offer"]
            headers["X-Offer"] = lost.headers["x-offer"]
            assert post("shown").status_code == 409
            headers["X-Offer"] = token
            assert post("shown").headers["x-history-index"] == "2"
            client.post("/api/live/" + game + "/finish", json={})
            journal = store.result(game)["journal"]
            assert sum(entry["kind"] == "media_shown" for entry in journal) == 3


def test_inaccessible_previous_album_is_deferred_without_losing_its_tail(tmp_path, monkeypatch):
    class LostSource(FakeTelegram):
        lost = True

        async def messages(self, peer, after, *, expected_account):
            if self.lost and peer == PEER:
                yield photo(13, 700)
                raise TelegramError("Доступ к источнику потерян", 403)
            async for item in super().messages(peer, after, expected_account=expected_account):
                yield item

    async def verify():
        clock = [100.]
        monkeypatch.setattr("edging_hub.media_queue.monotonic", lambda: clock[0])
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        tg.data[CHAT] = [photo(1)]
        store.confirm_shown(ACCOUNT, PEER, photo(12, 700), "first", 1)
        queue = MediaQueue(tg, store, ACCOUNT, settings(PEER, CHAT), plan_key="resume")
        queue.round.extend([PEER, CHAT])
        for _ in range(3):
            await queue.populate(36)
        assert list(queue.batch) == [(CHAT, photo(1))]
        assert queue.cursor == {CHAT: 1}
        assert store.pending_reads() == [(ACCOUNT, PEER, 0, 12)]
        assert not tg.calls
        tg.lost = False
        clock[0] += 60
        queue = MediaQueue(tg, Store(store.path), ACCOUNT, settings(PEER, CHAT), plan_key="resume")
        for _ in range(3):
            await queue.populate(36)
            clock[0] += 6
        assert [item.id for peer, item in queue.batch if peer == PEER] == [13, 14, 15, 16, 17]
        assert [item.id for peer, item in queue.batch if peer == CHAT] == [1]
        assert queue.albums == [(PEER, 700)]
        assert queue.cursor == {CHAT: 1, PEER: 17}

    asyncio.run(verify())


def test_private_source_does_not_acknowledge_its_read_or_block_the_next(tmp_path):
    class LostSource(FakeTelegram):
        async def mark_read(self, peer, message, **kwargs):
            if peer == PEER:
                raise TelegramError("Доступ к источнику потерян", 403)
            await super().mark_read(peer, message, **kwargs)

    async def verify():
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        store.confirm_shown(ACCOUNT, PEER, photo(12, 700), "first", 1)
        store.confirm_shown(ACCOUNT, CHAT, photo(1), "first", 2)
        await ReadDelivery(store, tg).flush()
        assert store.pending_reads() == [(ACCOUNT, PEER, 0, 12)]
        assert tg.calls == [("read", CHAT, 1)]

    asyncio.run(verify())


def test_ready_denial_releases_offer_without_acknowledging_access_lost_media(tmp_path, monkeypatch):
    clock = [100.]
    monkeypatch.setattr("edging_hub.media_queue.monotonic", lambda: clock[0])
    downloaded = Event()

    class LostSource(FakeTelegram):
        lost = False

        async def download(self, peer, *args, **kwargs):
            await super().download(peer, *args, **kwargs)
            if peer == CHAT:
                downloaded.set()

        async def attachment(self, peer, message, **kwargs):
            if self.lost and peer == PEER:
                raise TelegramError("Доступ к источнику потерян", 403)
            return await super().attachment(peer, message, **kwargs)

    tg = LostSource()
    tg.data[PEER] = [photo(12, 700), photo(13, 700)]
    url = "http://127.0.0.1:8764"
    with TestClient(create_app(tmp_path / "hub.db", telegram=tg), base_url=url) as client:
        preset = client.get("/api/defaults").json()
        preset["media"]["sources"] = settings(PEER, CHAT).sources
        key = client.post("/api/presets", json=preset).json()["id"]
        with client.websocket_connect("ws://127.0.0.1:8764/api/live/ws", headers={"origin": url}) as ws:
            ticket = ws.receive_json()["ticket"]
            game = client.post("/api/live", json=dict(ticket=ticket, preset=key, action="play",
                                                       command_id="play")).json()["id"]
            headers = {"X-Session": game, "X-Controller": ticket}

            def post(action):
                return client.post("/api/telegram/" + action, json={}, headers=headers)

            first = post("next")
            assert first.status_code == 200
            headers["X-Offer"] = first.headers["x-offer"]
            tg.lost = True
            assert post("ready").status_code == 403
            assert post("shown").status_code == 409
            store = Store(tmp_path / "hub.db")
            assert not store.pending_reads() and not store.already_shown(ACCOUNT, PEER, 12)
            assert not any(call[0] == "read" for call in tg.calls)
            assert post("next").status_code == 202  # No new offer from the same blocked album.
            tg.data[CHAT] = [photo(1)]
            clock[0] += 6  # Advance past the idle scan delay without polling the endpoint.
            assert downloaded.wait(timeout=10)
            other = post("next")
            assert other.status_code == 200
            headers["X-Offer"] = other.headers["x-offer"]
            assert post("ready").status_code == 204
            assert not any(call[0] == "read" for call in tg.calls)


def test_previous_album_can_recover_through_a_full_blocked_plan(tmp_path, monkeypatch):
    class LostSource(FakeTelegram):
        async def messages(self, peer, after, *, expected_account):
            if peer == PEER and clock[0] < 130:
                raise TelegramError("Доступ к источнику потерян", 403)
            async for item in super().messages(peer, after, expected_account=expected_account):
                yield item

    async def verify():
        tg, store = LostSource(), Store(tmp_path / "queue.db")
        tg.data[CHAT] = [photo(i) for i in range(1, 37)]
        store.confirm_shown(ACCOUNT, PEER, photo(12, 700), "first", 1)
        queue = MediaQueue(tg, store, ACCOUNT, settings(PEER, CHAT), plan_key="resume")
        while await queue.populate(36):
            pass
        assert queue.positions() == 36 and queue.cursor == {CHAT: 36}
        assert not await queue.probe_unplanned([CHAT], 36, 40)
        clock[0] = 131
        assert await queue.probe_unplanned([CHAT], 36, 40)
        assert queue.positions() == 36
        assert queue.cursor == {PEER: 16, CHAT: 35}
        assert [item.id for peer, item in queue.batch if peer == PEER] == [13, 14, 15, 16]
        assert queue.albums == [(PEER, 700)]
        assert not queue.previous
        assert store.media_plan(queue.plan_key)["cursor"] == queue.cursor

    clock = [100.]
    monkeypatch.setattr("edging_hub.media_queue.monotonic", lambda: clock[0])
    asyncio.run(verify())
