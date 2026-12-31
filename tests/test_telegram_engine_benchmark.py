"""Deterministic SDK operation counts. No network, user profile, or timing assumptions."""
import asyncio
from collections import Counter
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from telethon import functions, types

from edging_hub.cache import MIB, MediaCache
from edging_hub.media_queue import ReadDelivery
from edging_hub.player_media import player_media_router
from edging_hub.prefetch import Prefetch
from edging_hub.presets import Media
from edging_hub.store import Store
from edging_hub.telegram import Telegram


class OfflineSDK:
    def __init__(self):
        self.calls = Counter()
        self.user = types.User(67, access_hash=42)
        self.posts = {}
        for mid in range(1, 65):
            document = types.Document(mid, 9, b"", None, "image/jpeg", 4, 3, [])
            self.posts[mid] = types.Message(id=mid, peer_id=types.PeerUser(67),
                                            media=types.MessageMediaDocument(document=document))

    def is_connected(self):
        return True

    async def get_input_entity(self, peer):
        assert peer == 67
        return types.InputPeerUser(peer, 42)

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetPeerDialogsRequest)
        self.calls["GetPeerDialogs"] += 1
        dialog = SimpleNamespace(peer=types.PeerUser(67), top_message=64, read_inbox_max_id=0)
        return SimpleNamespace(dialogs=[dialog], users=[self.user], chats=[])

    async def iter_messages(self, target, *, min_id, reverse, **kwargs):
        assert reverse
        self.calls["History"] += 1
        for mid in range(min_id + 1, 65):
            yield self.posts[mid]

    async def get_messages(self, target, *, ids):
        self.calls["GetMessages"] += 1
        return [self.posts[i] for i in ids] if isinstance(ids, (tuple, list)) else self.posts[ids]

    async def download_media(self, message, *, file):
        self.calls["Download"] += 1
        return file.write(b"data")


async def measure(directory):
    client = OfflineSDK()
    tg = Telegram(directory)
    tg._client, tg._account, tg._checked = client, "14", True
    store = Store(directory / "synthetic.db")
    cache = MediaCache(directory / "cache", lambda: 8 * MIB)
    buffer = Prefetch(tg, store, cache)
    live = SimpleNamespace(owner="owner", tickets={"owner"}, active=lambda: True, game=SimpleNamespace(id="game"),
                           retry_at=None, state={"phase": "playing", "elapsed": 1}, preset="preset",
                           media=Media(sources=["tg:14:67"]))
    app = FastAPI()
    app.include_router(player_media_router(live, tg, ReadDelivery(store, tg), buffer))
    buffer.prepare("14", live.preset, live.media)
    queue = buffer.queue
    queue.rng = Random(11)
    results = {}

    def snapshot(label):
        results[label] = dict(client.calls)
        client.calls.clear()

    while queue.positions() < 36:
        assert await queue.populate(36)
    assert [item.id for _, item in queue.batch] == list(range(1, 37))
    snapshot("plan36")
    for _ in range(40):
        buffer.pump()
        if not cache.tasks:
            break
        await asyncio.gather(*list(cache.tasks.values()))
    snapshot("prefill")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/telegram/",
                           headers={"X-Controller": "owner", "X-Session": "game"}) as http:
        for phase, count in [("ready", 6), ("replay", 2)]:
            for i in range(count):
                response = await http.post("next" if phase == "ready" else f"replay/{i}")
                assert response.status_code == 200
                headers = {"X-Offer": response.headers["X-Offer"]}
                assert (await http.post("ready", headers=headers)).status_code == 204
                assert (await http.post("shown", headers=headers, json={})).status_code == 204
                assert (await http.post("release", headers=headers)).status_code == 204
            snapshot(phase)
    assert len(buffer.history) == 6
    await cache.close()
    return results


def test_sdk_call_budget(tmp_path):
    results = asyncio.run(measure(tmp_path))
    assert results["ready"] == {"GetPeerDialogs": 6, "GetMessages": 6}
    assert results["plan36"]["GetPeerDialogs"] <= 16
    assert results["plan36"]["History"] < 14
    assert 6 <= results["prefill"]["Download"] < 36
    assert results["prefill"]["GetMessages"] < results["prefill"]["Download"]
    assert results["replay"] == {"GetPeerDialogs": 4, "GetMessages": 4}


if __name__ == "__main__":
    with TemporaryDirectory() as path:
        print(asyncio.run(measure(Path(path))))


def test_cached_rejection_cannot_skip_an_edited_attachment(tmp_path):
    from edging_hub.media_queue import MediaQueue

    async def run():
        client = OfflineSDK()
        client.posts[4].media.document.size = 1024
        tg = Telegram(tmp_path)
        tg._client, tg._account, tg._checked = client, "14", True
        queue = MediaQueue(tg, Store(tmp_path / "test.db"), "14", Media(sources=["tg:14:67"]),
                           plan_key="edit", file_limit=16, rng=Random(11))
        assert await queue._batch("67", remaining=2) == 2
        assert queue.cursor["67"] == 2
        client.posts[4].media.document.size = 4
        assert await queue._batch("67", remaining=3) == 3
        assert [item.id for _, item in queue.batch] == [1, 2, 3, 4, 5]
        assert client.calls["History"] == 2

    asyncio.run(run())
