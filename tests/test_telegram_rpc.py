import asyncio
from types import SimpleNamespace

import pytest
from telethon import errors, functions, types, utils

from edging_hub.telegram import Telegram, TelegramError, metadata
from edging_hub.telegram_rpc import background_rpc


class SDK:
    def __init__(self):
        self.entity = types.Channel(42, "Source", types.ChatPhotoEmpty(), None, broadcast=True)
        self.peer = str(utils.get_peer_id(self.entity))
        self.dialog = SimpleNamespace(peer=utils.get_peer(self.entity), top_message=105, read_inbox_max_id=0)
        self.posts = {mid: self.message(mid) for mid in range(1, 106)}
        self.calls = []
        self.failure = None

    def message(self, mid, *, identity=None, outgoing=False):
        doc = types.Document(identity or mid, 1, b"", None, "image/jpeg", 4, 1, [])
        return types.Message(mid, self.dialog.peer, out=outgoing, media=types.MessageMediaDocument(document=doc))

    def is_connected(self):
        return True

    async def get_input_entity(self, peer):
        assert peer == int(self.peer)
        return types.InputPeerChannel(42, 1)

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetPeerDialogsRequest)
        self.calls.append("dialog")
        if self.failure:
            raise self.failure
        return SimpleNamespace(dialogs=[self.dialog], chats=[self.entity], users=[])

    async def iter_messages(self, target, *, min_id, reverse, limit):
        assert reverse and limit == 100
        self.calls.append(("history", min_id))
        for mid in sorted(self.posts):
            if mid > min_id:
                yield self.posts[mid]

    async def get_messages(self, target, *, ids):
        self.calls.append(("messages", ids))
        if isinstance(ids, list):
            return [self.posts.get(mid) for mid in reversed(ids)]
        return self.posts.get(ids)

    async def send_read_acknowledge(self, target, *, max_id):
        self.calls.append(("mark", max_id))
        return True


def connected(tmp_path):
    tg = Telegram(tmp_path)
    sdk = SDK()
    tg._client, tg._account, tg._checked = sdk, "14", True
    return tg, sdk


def test_ready_rechecks_deleted_edited_read_and_revoked(tmp_path):
    tg, sdk = connected(tmp_path)
    item = metadata(sdk.posts[1])

    async def run():
        async def check(**options):
            return await tg.check_attachment(sdk.peer, item, expected_account="14", **options)

        assert await check() == (True, item)
        assert sdk.calls == ["dialog", ("messages", 1)]
        sdk.posts[1] = sdk.message(1, identity=200)
        assert (await check())[1].identity == 200
        del sdk.posts[1]
        assert await check() == (True, None)
        sdk.dialog.read_inbox_max_id = 1
        assert await check() == (False, None)
        assert sdk.calls[-1] == "dialog"
        assert await check(replay=True) == (True, None)
        sdk.entity = types.ChannelForbidden(42, 1, "Forbidden")
        with pytest.raises(TelegramError) as exc:
            await check()
        assert exc.value.status == 403
        assert sdk.calls.count("dialog") == 6

    asyncio.run(run())


def test_planning_pages_and_diagnostic_isolation(tmp_path):
    tg, sdk = connected(tmp_path)
    sdk.posts[2] = sdk.message(2, outgoing=True)

    async def run():
        async def plan(after):
            async with tg.scan(sdk.peer, expected_account="14") as scan:
                assert await scan.boundary() == 0
                return [item async for item in scan.messages(after)]

        all_items = await plan(0)
        assert [item.id for item in all_items] == list(range(1, 106))
        assert not all_items[1].kind
        assert sdk.calls == ["dialog", ("history", 0), ("history", 100)]
        assert await plan(102) == all_items[102:]
        assert sdk.calls[-2:] == [("history", 100), "dialog"]
        sdk.dialog.top_message = 106
        sdk.posts[106] = sdk.message(106)
        assert (await plan(102))[-1].id == 106
        assert sdk.calls[-1] == ("history", 102)
        stream = tg.messages(sdk.peer, 0, expected_account="14", include_outgoing=True)
        assert [m.kind async for m in stream] == ["photo"] * 106
        assert not (await tg.attachment(sdk.peer, 2, expected_account="14")).kind
        sdk.entity.broadcast = False
        with pytest.raises(TelegramError) as exc:
            await tg.attachment(sdk.peer, 2, expected_account="14", include_outgoing=True)
        assert exc.value.status == 403
        assert sdk.calls[-1] == "dialog"

    asyncio.run(run())


def test_forum_planning_refreshes_history_even_when_dialog_boundary_is_unchanged(tmp_path):
    tg, sdk = connected(tmp_path)
    sdk.entity.forum = True
    sdk.entity.broadcast = False

    async def run():
        async with tg.scan(sdk.peer, expected_account="14") as scan:
            stream = scan.messages(0)
            assert (await anext(stream)).topic == 1
            await stream.aclose()
        sdk.posts[2].reply_to = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=2)
        async with tg.scan(sdk.peer, expected_account="14") as scan:
            stream = scan.messages(1, can_reuse=lambda item: True)
            assert (await anext(stream)).topic == 2
            await stream.aclose()
        assert sdk.calls == ["dialog", ("history", 0), "dialog", ("history", 1)]

    asyncio.run(run())


def test_background_batches_missing_ids_and_does_not_block_foreground(tmp_path):
    tg, sdk = connected(tmp_path)
    del sdk.posts[2]

    async def run():
        async def fetch(mid):
            with background_rpc():
                return await tg.attachment(sdk.peer, mid, expected_account="14")

        first, deleted, third = await asyncio.gather(*(fetch(mid) for mid in (1, 2, 3)))
        assert (first.id, deleted, third.id) == (1, None, 3)
        assert sdk.calls == ["dialog", ("messages", [1, 2, 3])]
        async with tg._reads.background:
            one = asyncio.create_task(fetch(1))
            two = asyncio.create_task(fetch(2))
            await asyncio.sleep(0)
            one.cancel()
            with pytest.raises(asyncio.CancelledError):
                await one
            assert await asyncio.wait_for(tg.boundary(sdk.peer, expected_account="14"), 1) == 0
            assert not two.done()
        assert await two is None
        assert not tg._reads.pending

    asyncio.run(run())


def test_flood_wait_does_not_round_up_an_integral_deadline(tmp_path, monkeypatch):
    tg, sdk = connected(tmp_path)
    clock = [38.009]  # Adding 90 and subtracting this clock gives 90.00000000000001.
    monkeypatch.setattr("edging_hub.telegram.monotonic", lambda: clock[0])
    sdk.failure = errors.FloodWaitError(None, capture=90)

    async def run():
        for elapsed, expected in [(0, 90), (0, 90), (0.999, 90), (1, 89), (89.999, 1)]:
            clock[0] = 38.009 + elapsed
            with pytest.raises(TelegramError) as exc:
                await tg.boundary(sdk.peer, expected_account="14")
            assert exc.value.retry_after == expected
        assert sdk.calls == ["dialog"]
        clock[0] = 38.009 + 90
        sdk.failure = None
        assert await tg.boundary(sdk.peer, expected_account="14") == 0

    asyncio.run(run())


def test_flood_wait_is_preserved_and_distinct_from_cooldown(tmp_path, monkeypatch):
    tg, sdk = connected(tmp_path)
    clock = [100.]
    outcomes = []
    monkeypatch.setattr("edging_hub.telegram.monotonic", lambda: clock[0])
    monkeypatch.setattr("edging_hub.telegram.diagnostic_metric", lambda *args: outcomes.append(args[2]))
    sdk.failure = errors.FloodWaitError(None, capture=30)

    async def run():
        for elapsed, expected in [(0, 30), (10.2, 20), (29.9, 1)]:
            clock[0] = 100 + elapsed
            with pytest.raises(TelegramError) as exc:
                await tg.boundary(sdk.peer, expected_account="14")
            assert (exc.value.status, exc.value.retry_after) == (429, expected)
        assert sdk.calls == ["dialog"]
        assert outcomes == ["flood", "cooldown", "cooldown"]
        clock[0] = 130
        sdk.failure = None
        assert await tg.boundary(sdk.peer, expected_account="14") == 0

    asyncio.run(run())


@pytest.mark.parametrize("changed", ["flood", "account"])
def test_dialog_resolution_rechecks_session_and_cooldown_before_request(tmp_path, changed):
    tg, sdk = connected(tmp_path)

    async def run():
        resolving, release = asyncio.Event(), asyncio.Event()
        resolve = sdk.get_input_entity

        async def delayed(peer):
            if not resolving.is_set():
                resolving.set()
                await release.wait()
            return await resolve(peer)

        sdk.get_input_entity = delayed
        with background_rpc():
            task = asyncio.create_task(tg.boundary(sdk.peer, expected_account="14"))
        await asyncio.wait_for(resolving.wait(), 1)
        if changed == "flood":
            sdk.failure = errors.FloodWaitError(None, capture=90)
            with pytest.raises(TelegramError) as foreground:
                await tg.boundary(sdk.peer, expected_account="14")
            assert foreground.value.retry_after == 90
        else:
            tg._account = "15"
        release.set()
        with pytest.raises(TelegramError) as background:
            await task
        if changed == "flood":
            assert (background.value.status, background.value.retry_after) == (429, 90)
            assert sdk.calls == ["dialog"]
        else:
            assert background.value.status == 409
            assert sdk.calls == []

    asyncio.run(run())


def test_download_rechecks_session_after_shared_message_lookup(tmp_path):
    tg, sdk = connected(tmp_path)

    async def run():
        def invalidate():
            tg._account, tg._client = "15", SDK()
            tg._clear_challenge()

        async def lookup(target, *, ids):
            asyncio.get_running_loop().call_soon(invalidate)
            return sdk.posts[ids]

        async def download(message, *, file):
            sdk.calls.append("download")
            return file.write(b"data")

        sdk.get_messages, sdk.download_media = lookup, download
        path = tmp_path / "media"
        with pytest.raises(TelegramError) as exc:
            await tg.download(sdk.peer, 1, path, expected_account="14")
        assert exc.value.status == 409
        assert sdk.calls == ["dialog"]
        assert not path.exists()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["destination", "message"])
def test_repost_checks_flood_before_next_rpc_and_forward(tmp_path, stage):
    tg, sdk = connected(tmp_path)

    async def run():
        async def limit():
            sdk.failure = errors.FloodWaitError(None, capture=90)
            with pytest.raises(TelegramError) as exc:
                await tg.boundary(sdk.peer, expected_account="14")
            assert exc.value.retry_after == 90

        async def channel(peer):
            if stage == "destination":
                await limit()
            return types.Channel(85, "Destination", types.ChatPhotoEmpty(), None, broadcast=True,
                                 creator=True, access_hash=1)

        async def lookup(target, *, ids):
            await limit()
            return sdk.posts[ids]

        async def send(request, **kwargs):
            sdk.calls.append("forward")

        async def call(sender, request):
            await sender.send(request)

        sdk.get_entity, sdk.get_messages = channel, lookup
        sdk._sender, sdk._call = SimpleNamespace(send=send), call
        with pytest.raises(TelegramError) as exc:
            await tg.repost(sdk.peer, metadata(sdk.posts[1]), "-1000000000085", "test",
                            expected_account="14", authorize=lambda: None)
        assert (exc.value.status, exc.value.retry_after) == (429, 90)
        assert sdk.calls == ["dialog"] * (1 if stage == "destination" else 2)

    asyncio.run(run())


def test_parallel_flood_stops_forum_pagination_before_next_rpc(tmp_path):
    class ForumSDK(SDK):
        async def __call__(self, request):
            if not isinstance(request, functions.messages.GetForumTopicsRequest):
                return await super().__call__(request)
            self.calls.append(("topics", request.offset_topic))
            self.first_page.set()
            await self.release.wait()
            topic = types.ForumTopic(1, None, self.dialog.peer, "General", 0, 10, 5, 6, 1, 0, 0, 0,
                                     self.dialog.peer, types.PeerNotifySettings())
            return types.messages.ForumTopics(2, [topic], [types.Message(10, self.dialog.peer, date=100)], [], [], 0)

    async def run():
        tg = Telegram(tmp_path)
        tg._account, tg._checked = "14", True
        client = tg._client = ForumSDK()
        client.first_page, client.release = asyncio.Event(), asyncio.Event()
        client.entity.forum = True
        client.entity.broadcast = False

        async def scan():
            with background_rpc():
                await tg.boundary(client.peer, expected_account="14")

        task = asyncio.create_task(scan())
        await asyncio.wait_for(client.first_page.wait(), 1)
        client.failure = errors.FloodWaitError(None, capture=90)
        with pytest.raises(TelegramError) as foreground:
            await tg.boundary(client.peer, expected_account="14")
        assert foreground.value.retry_after == 90
        client.release.set()
        with pytest.raises(TelegramError) as background:
            await task
        assert (background.value.status, background.value.retry_after) == (429, 90)
        assert client.calls == ["dialog", ("topics", 0), "dialog"]

    asyncio.run(run())


def test_background_mark_read_does_not_merge_writes(tmp_path):
    tg, sdk = connected(tmp_path)

    async def run():
        with background_rpc():
            await asyncio.gather(*(tg.mark_read(sdk.peer, 2, expected_account="14") for _ in range(2)))
        assert sdk.calls == ["dialog", ("mark", 2), ("mark", 2)]

    asyncio.run(run())
