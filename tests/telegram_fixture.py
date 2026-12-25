"""Offline Telegram transport for backend tests and a real Chrome-to-ASGI smoke run."""
import asyncio
from pathlib import Path
import segno

from edging_hub.telegram import Media, TelegramError

ACCOUNT = "41"
PEER = "-100111"
CHAT = "312"
DESTINATION = "-1000000000222"


def photo(message, group=None):
    return Media(message, group, "photo", 0, "image/jpeg")


class FakeTelegram:
    def __init__(self, profile=None):
        self.profile = profile
        self.owner = ACCOUNT
        self.reads = {PEER: 10, CHAT: 0}
        self.data = {PEER: [photo(10), Media(11, None, "", 0, ""),
                            *(photo(i, 700) for i in range(12, 17)), photo(17)], CHAT: []}
        self.calls = []
        self.offline = False
        self.page_wait = True
        self.avatar_wait = True

    async def account(self):
        return self.owner

    def linked_account(self):
        return self.owner

    async def status(self):
        return {"state": "connected", "account": self.owner}

    async def qr(self, app):
        return {"state": "qr", "image": segno.make_qr("tg://login?token=offline-fixture").png_data_uri(scale=6)}

    async def sources(self, **kwargs):
        return [{"id": PEER, "title": "Канал Альфа", "kind": "channel",
                 "avatar": f"/api/telegram/avatar/{PEER}?account={ACCOUNT}"},
                {"id": CHAT, "title": "Чат Бета", "kind": "user", "avatar": None},
                {"id": "-45", "title": "Группа Гамма", "kind": "group", "avatar": None},
                {"id": DESTINATION, "title": "Канал для репостов", "kind": "channel",
                 "avatar": None, "can_post": True}]

    async def repost_channel(self, peer, *, expected_account):
        if expected_account != self.owner:
            raise TelegramError("Аккаунт Telegram сменился", 409)
        if peer != DESTINATION:
            raise TelegramError("Нет права публикации в канал", 403)
        return "Канал для репостов"

    async def repost(self, peer, item, destination, token, *, expected_account, authorize):
        await self.repost_channel(destination, expected_account=expected_account)
        authorize()
        self.record("repost", peer, item.id)

    async def avatar(self, peer, *, expected_account):
        assert expected_account == self.owner
        if peer == PEER and self.avatar_wait:
            self.avatar_wait = False
            raise TelegramError("Telegram просит подождать 1 с.", 429, 1)
        return self.picture()

    async def source_page(self, account, cursor=None, *, folders=False):
        page = await self._source_page(account, cursor)
        if not folders:
            return page
        memberships = {PEER: ["2"], "-45": ["archive", "2"], DESTINATION: ["archive"], CHAT: ["4"]}
        labels = [("archive", "Архив"), ("2", "Новости"), ("3", "Подборки фильмов"), ("4", "Видеотехнологии")]
        return {**page, "folders": [{"id": key, "title": title} for key, title in labels],
                "items": [{**item, "folders": memberships.get(item["id"], [])} for item in page["items"]]}

    def catalog(self):
        return None

    async def _source_page(self, account, cursor):
        assert account == self.owner
        sources = await self.sources()
        def cards(start, stop):
            return [{"id": str(i), "title": f"Чат {i}", "kind": "group",
                     "avatar": f"/api/telegram/avatar/{i}?account={ACCOUNT}" if i in (1000, 1001, 1062) else None}
                    for i in range(start, stop)]
        if cursor is None:
            return {"items": sources[:1] + cards(1000, 1031), "next": "fill"}
        if cursor == "fill":
            return {"items": cards(1031, 1063), "next": "second"}
        if cursor == "second":
            return {"items": sources[2:], "next": "third", "retry_after": 2}
        if cursor == "last":
            return {"items": sources[1:2], "next": None}
        assert cursor == "third"
        if self.page_wait:
            self.page_wait = False
            raise TelegramError("Telegram просит подождать 2 с.", 429, 2)
        return {"items": [], "next": "last"}

    def picture(self):
        return (Path(__file__).resolve().parents[1] / "docs/research/fap-instructor-ui/study.jpg").read_bytes()

    async def boundary(self, peer, *, expected_account, item=None):
        assert expected_account == self.owner
        return self.reads[peer]

    async def messages(self, peer, after, *, expected_account):
        assert expected_account == self.owner
        for msg in self.data[peer]:
            if msg.id > after:
                yield msg

    def record(self, action, peer, message):
        self.calls.append((action, peer, message))
        if self.profile:
            with (self.profile / "transport.log").open("a", encoding="utf-8") as log:
                log.write(f"{action} {peer} {message}\n")

    async def download(self, peer, message, stream, *, expected_account, expected_item=None):
        assert expected_account == self.owner
        self.record("download", peer, message)
        stream.write(self.picture())

    async def attachment(self, peer, message, *, expected_account):
        assert expected_account == self.owner
        return next((item for item in self.data[peer] if item.id == message), None)

    async def mark_read(self, peer, message, *, expected_account, topic=None):
        from edging_hub.telegram import TelegramError
        assert expected_account == self.owner
        if self.offline:
            raise TelegramError("Отключено", 503)
        self.record("read", peer, message)
        self.reads[peer] = max(self.reads[peer], message)

    async def close(self):
        pass


class BenchmarkTelegram(FakeTelegram):
    def __init__(self, profile, *, overrides=False, invalid_gif=False):
        super().__init__(profile)
        directory = Path(__file__).parent / 'fixtures/media'
        self.files = {
            12: self.picture(), 13: self.picture(), 14: (directory / 'short.gif').read_bytes(),
            15: (directory / 'clip.webm').read_bytes(), 16: self.picture(),
            17: (directory / 'long.gif').read_bytes(), 18: self.picture(),
            19: (directory / 'clip.webm').read_bytes(),
        }
        metas = [(12, 500, 'photo', 0, 'image/jpeg'), (13, 500, 'photo', 0, 'image/jpeg'),
                 (14, None, 'gif', 0, 'image/gif'), (15, None, 'video', 0, 'video/webm'),
                 (16, None, 'photo', 0, 'image/jpeg'), (17, None, 'gif', 0, 'image/gif'),
                 (18, None, 'photo', 0, 'image/jpeg'), (19, None, 'video', 2, 'video/webm')]
        if overrides:
            self.files[19] = (directory / 'brief.webm').read_bytes()
            self.files[20] = self.picture()
            metas[-1] = (19, None, 'video', .534, 'video/webm')
            metas.append((20, None, 'photo', 0, 'image/jpeg'))
        if invalid_gif:
            self.files[11] = b'GIF89a'
            metas.insert(0, (11, None, 'gif', 0, 'image/gif'))
        self.data[PEER] = [Media(*meta, size=len(self.files[meta[0]]), identity=meta[0],
                                link=f"https://t.me/c/111/{meta[0]}" + ("?single" if meta[1] else ""))
                           for meta in metas]

    async def download(self, peer, message, stream, *, expected_account, expected_item=None):
        assert expected_account == self.owner
        self.record('download', peer, message)
        await asyncio.sleep({11: .3, 12: .8, 13: 2.7, 14: .55, 15: 1.6, 16: .45, 17: .65, 18: .45, 19: .6, 20: .3}[message])
        stream.write(self.files[message])


if __name__ == "__main__":
    import sys
    import uvicorn
    from edging_hub.app import create_app
    from edging_hub.store import Store

    # This Chrome suite measures Telegram and the browser. The Windows audio
    # measurement runs separately and opens the actual endpoint.
    profile = Path(sys.argv[1])
    transport = (BenchmarkTelegram(profile, overrides='overrides' in sys.argv[3:], invalid_gif='invalid-gif' in sys.argv[3:])
                 if 'benchmark' in sys.argv[3:] else FakeTelegram(profile))
    database = profile / "browser.db"
    if 'forwards' in sys.argv[3:]:
        original = Media(10, None, 'video', 2, 'video/webm')
        transport.data[CHAT] = [Media(1, None, 'video', 2, 'video/webm', origin_peer=PEER, origin_message=10)]
        store = Store(database)
        store.confirm_shown(ACCOUNT, PEER, original, 'prior', 0)
        store.delivered(ACCOUNT, PEER, 0, original.id)
    handy = None
    if 'handy' in sys.argv[3:]:
        from handy_fixture import MockHandy
        handy = MockHandy()
    cloud = None
    remote = None
    if 'handy-cloud-mock' in sys.argv[3:]:
        from cloud_handy_fixture import MockCloud
        from edging_hub.handy_cloud import CloudHandy
        remote = MockCloud()
        cloud = CloudHandy(client_factory=lambda _: remote)
    elif 'handy-cloud' in sys.argv[3:]:
        import logging
        from edging_hub.handy_cloud import CloudHandy
        trace = logging.getLogger('edging_hub.handy_cloud')
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        trace.addHandler(handler)
        trace.setLevel(logging.INFO)
        trace.propagate = False
        cloud = CloudHandy()
    app = create_app(database, telegram=transport, handy_output=handy, handy_cloud=cloud)
    if handy is not None:
        handy.expose_state(app)
    if remote is not None:
        remote.expose_state(app)
    if 'slow-history' in sys.argv[3:]:
        @app.middleware('http')
        async def delay_history(request, call_next):
            if request.url.path.startswith('/api/history/'):
                await asyncio.sleep(1.5)
            return await call_next(request)
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning")
