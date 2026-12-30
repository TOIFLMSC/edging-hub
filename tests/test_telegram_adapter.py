import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from telethon import TelegramClient, errors, functions, types, utils
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

from edging_hub.telegram import Media, Telegram, TelegramError, message_link, metadata
from edging_hub.telegram_routes import telegram_router


def test_message_link_points_to_exact_attachment_and_forum_topic():
    item = Media(45, 600, 'photo', 0, 'image/jpeg', topic=23)
    assert message_link(types.InputPeerChannel(85, 1), None, item) == "https://t.me/c/85/45?single&thread=23"
    assert message_link(types.InputPeerChannel(85, 1), "sample_channel", item) == (
        "https://t.me/sample_channel/45?single&thread=23")
    assert message_link(types.InputPeerUser(85, 1), None, item) is None


def document(mime="video/mp4", attrs=(), **kwargs):
    doc = types.Document(id=22, access_hash=9, file_reference=b"", date=None,
                         mime_type=mime, size=200, dc_id=3, attributes=list(attrs))
    return types.MessageMediaDocument(document=doc, **kwargs)


def message(mid, media=None, out=False):
    return types.Message(id=mid, peer_id=types.PeerUser(67), grouped_id=51, media=media, out=out)


def test_metadata_records_resolvable_channel_forward_per_attachment():
    forwarded = message(7, document())
    header = types.MessageFwdHeader(date=datetime.now(timezone.utc), from_id=types.PeerChannel(85), channel_post=42)
    forwarded.fwd_from = header
    assert (metadata(forwarded).origin_peer, metadata(forwarded).origin_message) == ("-1000000000085", 42)
    forwarded.fwd_from = types.MessageFwdHeader(date=header.date, from_name="Автор")
    assert metadata(forwarded).origin_peer is None


def test_metadata_distinguishes_direct_attachments_animations_and_service_messages():
    video = types.DocumentAttributeVideo(duration=7.5, w=256, h=144)
    animated = [video, types.DocumentAttributeAnimated()]
    assert metadata(message(1, document(attrs=animated))) == Media(1, 51, "gif", 7.5, "video/mp4", 200, identity=22)
    assert metadata(message(2, document(attrs=[video]))).kind == "video"
    assert metadata(message(3, document("image/gif"))).kind == "gif"
    assert metadata(message(4, document("image/jpeg"))).kind == "photo"
    assert not metadata(message(5, document(attrs=animated), out=True)).kind
    assert not metadata(message(6, document("text/html", attrs=[video]))).kind
    assert not metadata(message(7, document(attrs=[video], ttl_seconds=5))).kind
    assert not metadata(message(8, document("image/webp", [
        types.DocumentAttributeSticker("", types.InputStickerSetEmpty())]))).kind
    assert not metadata(message(9, types.MessageMediaWebPage(types.WebPageEmpty(45)))).kind
    photo = types.Photo(id=98, access_hash=9, file_reference=b"", date=None, dc_id=4,
                        sizes=[types.PhotoSizeProgressive("y", 640, 480, [8, 21])])
    assert metadata(message(10, types.MessageMediaPhoto(photo=photo))) == Media(
        10, 51, "photo", 0, "image/jpeg", 21, identity=98)
    service = types.MessageService(id=11, peer_id=types.PeerChat(55), action=types.MessageActionContactSignUp())
    assert not metadata(service).kind


def connected(path, client):
    tg = Telegram(path)
    tg._client = client
    tg._account = "14"
    tg._checked = True
    tg._state = "connected"
    return tg


def peer_dialog(entity, inbox=55):
    dialog = SimpleNamespace(peer=utils.get_peer(entity), top_message=950, read_inbox_max_id=inbox,
                             read_outbox_max_id=999)
    users, chats = ([entity], []) if isinstance(entity, types.User) else ([], [entity])
    return SimpleNamespace(dialogs=[dialog], users=users, chats=chats)


def test_telegram_repost_sends_one_captionless_attachment_and_preserves_restrictions(tmp_path):
    origin = types.User(67, access_hash=42)
    source = utils.get_input_peer(origin)
    channel = types.Channel(218, 'Канал', types.ChatPhotoEmpty(), None, broadcast=True, access_hash=91,
                            admin_rights=types.ChatAdminRights(post_messages=True))
    destination = str(utils.get_peer_id(channel))
    attachment = message(3, document('image/gif'))
    item = metadata(attachment)
    requests = []

    class Client(TelegramClient):
        def is_connected(self):
            return True

        async def __call__(self, request, **kwargs):
            assert isinstance(request, functions.messages.GetPeerDialogsRequest)
            return peer_dialog(origin)

    async def send(request, **kwargs):
        assert isinstance(request, functions.messages.ForwardMessagesRequest)
        requests.append(request)
        if len(requests) == 3:
            raise errors.ChatForwardsRestrictedError(request)
        return True

    async def run():
        sdk = Client(MemorySession(), 123, '1' * 32)
        sdk.get_entity = AsyncMock(return_value=channel)
        sdk.get_input_entity = AsyncMock(side_effect=lambda peer: source if peer == origin.id else peer)
        sdk.get_messages = AsyncMock(return_value=attachment)
        sdk._sender.send = send
        tg = connected(tmp_path, sdk)
        options = dict(expected_account='14', authorize=lambda: None)
        assert await tg.repost_channel(destination, expected_account='14') == 'Канал'
        await tg.repost('67', item, destination, 'frame-a', **options)
        await tg.repost('67', item, destination, 'frame-a', **options)
        first, repeat = requests
        assert first.id == [3] and first.from_peer == source and first.to_peer == utils.get_input_peer(channel)
        assert first.drop_author and first.drop_media_captions and not first.allow_paid_stars
        assert first.random_id == repeat.random_id
        with pytest.raises(TelegramError, match='запретил пересылку'):
            await tg.repost('67', item, destination, 'frame-b', **options)
        assert requests[-1].random_id != first.random_id
        sdk.get_messages.return_value = message(3, document('image/jpeg'))
        with pytest.raises(TelegramError, match='удалено или изменилось'):
            await tg.repost('67', item, destination, 'frame-c', **options)
        channel.admin_rights.post_messages = False
        with pytest.raises(TelegramError, match='Нет права публикации'):
            await tg.repost_channel(destination, expected_account='14')
        assert len(requests) == 3

    asyncio.run(run())


def test_telegram_repost_recognizes_lost_response_through_client_retry(tmp_path):
    origin = types.User(67, access_hash=42)
    source = utils.get_input_peer(origin)
    channel = types.Channel(218, 'Канал', types.ChatPhotoEmpty(), None, broadcast=True, access_hash=91,
                            creator=True)
    attachment = message(3, document('image/gif'))
    attempts = []
    revoked = False
    edited = False

    def authorize():
        if revoked:
            raise TelegramError('Канал для репоста отвязан', 409)

    async def send(request, **kwargs):
        nonlocal revoked, edited
        if isinstance(request, functions.InvokeWithoutUpdatesRequest):
            request = request.query
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            return peer_dialog(origin)
        assert isinstance(request, functions.messages.ForwardMessagesRequest)
        attempts.append(request.random_id)
        if len(attempts) == 1:
            revoked = True
            raise errors.RandomIdDuplicateError(request)
        if len(attempts) == 2:
            revoked = True
            raise errors.RpcCallFailError(request)
        if len(attempts) == 3:
            edited = True
            raise errors.RpcCallFailError(request)
        return True

    async def run():
        nonlocal revoked
        tg = Telegram(tmp_path)
        tg.directory.mkdir()
        sdk = tg._make_client(123, '1' * 32)
        sdk.is_connected = Mock(return_value=True)
        sdk.get_entity = AsyncMock(return_value=channel)
        sdk.get_input_entity = AsyncMock(side_effect=lambda peer: source if peer == origin.id else peer)
        sdk.get_messages = AsyncMock(side_effect=lambda *_args, **_kwargs: (
            message(3, document('image/jpeg')) if edited else attachment))
        sdk._sender.send = send
        sdk.session.process_entities = Mock()
        tg._client, tg._account, tg._checked = sdk, '14', True

        try:
            await tg.repost('67', metadata(attachment), str(utils.get_peer_id(channel)), 'frame',
                            expected_account='14', authorize=authorize)
            assert len(attempts) == 1
            revoked = False
            with pytest.raises(TelegramError, match='Канал для репоста отвязан'):
                await tg.repost('67', metadata(attachment), str(utils.get_peer_id(channel)), 'next-frame',
                                expected_account='14', authorize=authorize)
            assert len(attempts) == 2
            revoked = False
            with pytest.raises(TelegramError, match='удалено или изменилось'):
                await tg.repost('67', metadata(attachment), str(utils.get_peer_id(channel)), 'edited-frame',
                                expected_account='14', authorize=authorize)
            assert len(attempts) == 3
        finally:
            sdk.session.close()

    asyncio.run(run())


def test_source_pages_resume_telethon_offset_and_reuse_cached_dialogs(tmp_path, monkeypatch):
    offsets = []
    clock = [1000.]
    monkeypatch.setattr("edging_hub.telegram.monotonic", lambda: clock[0])
    monkeypatch.setattr("edging_hub.dialogs.monotonic", lambda: clock[0])

    class Client(TelegramClient):
        def is_connected(self):
            return True

        async def __call__(self, request, **kwargs):
            assert isinstance(request, functions.messages.GetDialogsRequest)
            offsets.append(request.offset_id)
            if len(offsets) == 2:
                raise errors.FloodWaitError(None, capture=360)
            dialogs, messages, users = [], [], []
            for i in range(request.offset_id + 1, min(request.offset_id + request.limit, 107) + 1):
                peer = types.PeerUser(i)
                dialogs.append(types.Dialog(peer, i, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings()))
                messages.append(types.Message(i, peer, date=datetime.now(timezone.utc), message=""))
                photo = types.UserProfilePhoto(i, 1, stripped_thumb=bytes([1, 16, 16, 0]) if i == 1 else None)
                users.append(types.User(i, access_hash=i, first_name=f"User {i}", photo=photo))
            return types.messages.DialogsSlice(107, dialogs, messages, [], users)

    async def run():
        sdk = Client(MemorySession(), 123, "1" * 32)
        sdk.download_profile_photo = AsyncMock(return_value=b"photo")
        tg = connected(tmp_path, sdk)
        first, repeated = await asyncio.gather(tg.source_page("14"), tg.source_page("14"))
        assert first == repeated and len(first["items"]) == 32 and offsets == [0]
        assert first["items"][0]["avatar"] == "/api/telegram/avatar/1?account=14&photo=1"
        sdk.download_profile_photo.assert_not_awaited()
        assert await asyncio.gather(*(tg.avatar("1", expected_account="14") for _ in range(2))) == [b"photo"] * 2
        sdk.download_profile_photo.assert_awaited_once()
        assert sdk.download_profile_photo.await_args.args[0].id == 1
        assert sdk.download_profile_photo.await_args.kwargs == {"file": bytes, "download_big": True}
        collected = list(first["items"])
        page = first
        for size in (32, 32, 4):
            page = await tg.source_page("14", page["next"])
            assert len(page["items"]) == size
            collected.extend(page["items"])
        assert page["retry_after"] == 360 and "retry_after" not in first
        clock[0] += 310
        assert await tg.source_page("14") == first
        with pytest.raises(TelegramError) as throttled:
            await tg.source_page("14", page["next"])
        assert throttled.value.status == 429 and offsets == [0, 100]
        with pytest.raises(TelegramError, match="аккаунт"):
            await tg.source_page("15", page["next"])
        with pytest.raises(TelegramError, match="аккаунт"):
            await tg.sources(expected_account="")
        clock[0] += 51
        last = await tg.source_page("14", page["next"])
        assert last["next"] is None and offsets == [0, 100, 100]
        assert [item["id"] for item in collected + last["items"]] == list(map(str, range(1, 108)))
        with pytest.raises(TelegramError, match="обновился"):
            await tg.source_page("14", "unknown")
        clock[0] += 301
        assert (await tg.source_page("14"))["next"] != first["next"]
        with pytest.raises(TelegramError, match="обновился"):
            await tg.source_page("14", first["next"])

    asyncio.run(run())


def test_source_pages_project_telegram_folder_rules_on_the_cached_catalog(tmp_path):
    def dialog(peer, *, archived=False, unread=False, mention=False, mute_until=None):
        return SimpleNamespace(id=peer, name=str(peer), is_user=True, is_group=False,
                               entity=types.User(peer), dialog=SimpleNamespace(
                                   folder_id=1 if archived else None, unread_count=0,
                                   unread_mark=unread, unread_mentions_count=int(mention),
                                   notify_settings=types.PeerNotifySettings(mute_until=mute_until)))

    rules = types.DialogFilter(
        2, types.TextWithEntities("Новости", []),
        [types.InputPeerUser(3, 0), types.InputPeerSelf()], [types.InputPeerUser(2, 0)],
        [types.InputPeerUser(3, 0)], non_contacts=True, exclude_muted=True,
        exclude_read=True, exclude_archived=True,
    )
    shared = types.DialogFilterChatlist(3, types.TextWithEntities("Общее", []), [], [types.InputPeerSelf()])
    mute = datetime.now(timezone.utc) + timedelta(hours=1)
    unmuted = datetime.fromtimestamp(0, timezone.utc)

    class Client:
        def __init__(self):
            self.filter_reads = 0

        def is_connected(self):
            return True

        async def iter_dialogs(self, **kwargs):
            for entry in [dialog(1, mention=True, mute_until=mute), dialog(2, archived=True),
                          dialog(3), dialog(4, archived=True, unread=True), dialog(5, unread=True),
                          dialog(6, unread=True, mute_until=unmuted), dialog(7, mute_until=unmuted), dialog(14)]:
                yield entry

        async def __call__(self, request):
            if isinstance(request, functions.messages.GetDialogFiltersRequest):
                self.filter_reads += 1
                return types.messages.DialogFilters([types.DialogFilterDefault(), rules, shared])
            assert isinstance(request, functions.account.GetNotifySettingsRequest)
            return types.PeerNotifySettings(mute_until=mute if isinstance(request.peer, types.InputNotifyUsers) else None)

    async def run():
        sdk = Client()
        tg = connected(tmp_path, sdk)
        page = await tg.source_page("14")
        assert "folders" not in page and sdk.filter_reads == 0
        tagged = await tg.source_page("14", folders=True)
        assert tagged["folders"] == [{"id": "archive", "title": "Архив"},
                                     {"id": "2", "title": "Новости"}, {"id": "3", "title": "Общее"}]
        assert {item["id"]: item["folders"] for item in tagged["items"]} == {
            "1": ["2"], "2": ["archive", "2"], "3": [], "4": ["archive"],
            "5": [], "6": ["2"], "7": [], "14": ["2", "3"],
        }
        assert tagged == await tg.source_page("14", folders=True)
        assert sdk.filter_reads == 1
        assert await tg.source_page("14") == page

    asyncio.run(run())


@pytest.mark.parametrize('revoked_error', [errors.AuthKeyUnregisteredError, errors.AuthKeyDuplicatedError])
def test_dialog_catalog_survives_restart_and_preserves_last_success(tmp_path, monkeypatch, revoked_error):
    archived = SimpleNamespace(id=1, name='Archived', is_user=True, is_group=False, entity=types.User(1),
                               dialog=SimpleNamespace(folder_id=1, unread_count=0, unread_mark=False,
                                                      unread_mentions_count=0,
                                                      notify_settings=types.PeerNotifySettings()))

    class Client:
        def __init__(self, key):
            self.session = MemorySession()
            self.session.auth_key = AuthKey(key)
            self.items = [archived]
            self.requests = 0
            self.offline = False
            self.revoked = False

        def is_connected(self):
            return True

        async def disconnect(self):
            pass

        async def log_out(self):
            return True

        async def iter_dialogs(self, **kwargs):
            self.requests += 1
            if self.revoked:
                raise revoked_error(request=None)
            if self.offline:
                raise OSError('offline')
            for item in self.items:
                yield item

        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetDialogFiltersRequest)
            return types.messages.DialogFilters([])

    async def run():
        sdk = Client(b'a' * 256)
        tg = connected(tmp_path, sdk)
        assert tg.catalog() is None
        await tg.source_page('14', folders=True)
        first = tg.catalog()
        assert first['items'][0]['folders'] == ['archive']
        assert tg.catalog() == first and sdk.requests == 1
        await tg.close()

        offline = Client(b'a' * 256)
        offline.offline = True
        reopened = Telegram(tmp_path)
        reopened.config.parent.mkdir(exist_ok=True)
        reopened.config.write_text('{"api_id":123,"api_hash":"test"}', encoding='utf-8')
        monkeypatch.setattr(reopened, '_make_client', lambda *args: offline)
        assert reopened.catalog() == first and offline.requests == 0
        reopened._account, reopened._checked = '14', True
        with pytest.raises(TelegramError):
            await reopened.refresh_catalog()
        assert reopened.catalog() == first
        offline.offline = False
        offline.items = []
        await reopened.refresh_catalog()
        second = reopened.catalog()
        assert second['generation'] != first['generation'] and second['items'] == []
        await reopened.logout()
        assert reopened.catalog() is None

        other = connected(tmp_path, Client(b'b' * 256))
        other._account = '15'
        assert other.catalog() is None

        sdk.items = [SimpleNamespace(id=peer, name=str(peer), is_user=True, is_group=False,
                                     entity=types.User(peer), dialog=archived.dialog) for peer in range(1, 36)]
        revoked = connected(tmp_path, sdk)
        first_page = await revoked.source_page('14', folders=True)
        last_page = await revoked.source_page('14', first_page['next'], folders=True)
        await revoked.refresh_catalog()
        assert await revoked.source_page('14', first_page['next'], folders=True) == last_page
        sdk.revoked = True
        with pytest.raises(TelegramError, match='недоступна'):
            await revoked.refresh_catalog()
        assert revoked.catalog() is None
        assert Telegram(tmp_path)._catalog is None
        await revoked.close()

    asyncio.run(run())


@pytest.mark.parametrize("peer, target, request_type", [
    ("-1000000000042", types.InputPeerChannel(42, 9), functions.channels.ReadHistoryRequest),
    ("-42", types.InputPeerChat(42), functions.messages.ReadHistoryRequest),
    ("42", types.InputPeerUser(42, 9), functions.messages.ReadHistoryRequest),
])
def test_boundary_and_read_route_on_real_telethon_client(tmp_path, peer, target, request_type):
    calls = []

    class TestClient(TelegramClient):
        def is_connected(self):
            return True

        async def get_input_entity(self, entity):
            assert entity in (target, int(peer))
            return target

        async def __call__(self, request, **kwargs):
            calls.append(request)
            if isinstance(request, functions.messages.GetPeerDialogsRequest):
                entities = {types.InputPeerChannel: types.Channel(42, "Channel", types.ChatPhotoEmpty(), None),
                            types.InputPeerChat: types.Chat(42, "Group", types.ChatPhotoEmpty(), 2, None, 1),
                            types.InputPeerUser: types.User(42)}
                return peer_dialog(entities[type(target)])
            return True

    async def run():
        tg = connected(tmp_path, TestClient(MemorySession(), 123, "1" * 32))
        assert await tg.boundary(peer, expected_account="14") == 55
        assert calls[0].peers[0].peer == target
        with pytest.raises(TelegramError):
            await tg.mark_read(peer, 57, expected_account="another")
        assert len(calls) == 1
        await tg.mark_read(peer, 57, expected_account="14")
        assert isinstance(calls[-1], request_type) and calls[-1].max_id == 57

    asyncio.run(run())


def test_messages_download_and_flood_control(tmp_path):
    client = AsyncMock(return_value=peer_dialog(types.User(67)))
    client.is_connected = Mock(return_value=True)
    client.get_input_entity = AsyncMock(return_value=67)
    tg = connected(tmp_path, client)
    selected = message(3, document("image/gif"))
    selected.media.document.size = 6

    async def history(peer, min_id, reverse):
        assert (peer, min_id, reverse) == (67, 1, True)
        for msg in [message(2), selected, message(4, document("image/gif"), out=True)]:
            yield msg

    async def download(msg, file):
        assert msg is selected
        file.write(b"GIF89a")
        return file

    client.iter_messages = history
    client.get_messages = AsyncMock(return_value=selected)
    client.download_media = download
    client.send_read_acknowledge = AsyncMock(side_effect=errors.FloodWaitError(None, capture=30))

    async def run():
        assert [m.kind async for m in tg.messages("67", 1, expected_account="14")] == ["", "gif", ""]
        destination = tmp_path / "download.part"
        with pytest.raises(TelegramError) as changed:
            await tg.download("67", 3, destination, expected_account="14",
                              expected_item=Media(3, 51, "photo", 0, "image/jpeg"))
        assert changed.value.status == 409 and not destination.exists()
        await tg.download("67", 3, destination, expected_account="14")
        assert destination.read_bytes() == b"GIF89a"
        with tempfile.TemporaryFile(dir=tmp_path) as stream:
            stream.write(b"previous data")
            await tg.download("67", 3, stream, expected_account="14")
            stream.seek(0)
            assert stream.read() == b"GIF89a"
        for _ in range(2):
            with pytest.raises(TelegramError) as failure:
                await tg.mark_read("67", 3, expected_account="14")
            assert failure.value.status == 429 and failure.value.retry_after >= 29
        client.send_read_acknowledge.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("entity,target", [
    (types.Channel(67, "Forum", types.ChatPhotoEmpty(), None, forum=True), types.InputPeerChannel(67, 1)),
    (types.User(67, bot=True, bot_forum_view=True), types.InputPeerUser(67, 1)),
])
def test_forum_scans_pages_and_marks_only_the_displayed_topic(tmp_path, entity, target):
    peer = str(utils.get_peer_id(entity))
    calls = []

    def make_topic(n, inbox):
        return types.ForumTopic(n, None, utils.get_peer(entity), "Topic", 0, 870 + n,
                                inbox, 999, 3, 0, 0, 0, utils.get_peer(entity), types.PeerNotifySettings())

    general, other = make_topic(1, 810), make_topic(20, 75)
    def rpc(request):
        calls.append(request)
        if isinstance(request, functions.messages.GetPeerDialogsRequest):
            return peer_dialog(entity, inbox=900)
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            if request.offset_topic == 0:
                rows = [general]
            else:
                assert (request.offset_topic, request.offset_id, request.offset_date) == (1, 871, 800)
                rows = [other]
            return types.messages.ForumTopics(2, rows, [types.Message(871, utils.get_peer(entity), date=800)], [], [], 0)
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
            rows = [t for t in (general, other) if t.id in request.topics]
            return types.messages.ForumTopics(2, rows, [], [], [], 0)
        assert isinstance(request, functions.messages.ReadDiscussionRequest)
        return True

    sdk = AsyncMock(side_effect=rpc)
    sdk.get_input_entity.return_value = target
    sdk.is_connected = Mock(return_value=True)
    items = [message(n, document("image/gif")) for n in (78, 79, 80, 81)]
    items[0].reply_to = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=20)
    items[1].reply_to = types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=78, reply_to_top_id=20)
    items[2].reply_to = types.MessageReplyHeader(reply_to_msg_id=5)
    async def history(*args, **kwargs):
        for m in items:
            yield m
    sdk.iter_messages = history
    sdk.get_messages.return_value = items[0]
    async def download(_, file):
        file.write(b"x" * 200)
        return file
    sdk.download_media = download
    async def run():
        tg = connected(tmp_path, sdk)
        assert await tg.boundary(peer, expected_account="14") == 75
        found = [m async for m in tg.messages(peer, 75, expected_account="14")]
        assert [m.topic for m in found] == [20, 20, 1, 1]
        assert await tg.boundary(peer, item=found[0], expected_account="14") == 75
        assert await tg.boundary(peer, item=found[2], expected_account="14") == 810
        await tg.download(peer, 78, tmp_path / "item", expected_account="14", expected_item=found[0])
        for n in (0, 2):
            await tg.mark_read(peer, found[n].id, topic=found[n].topic, expected_account="14")
            assert (calls[-1].peer, calls[-1].msg_id, calls[-1].read_max_id) == (target, found[n].topic, found[n].id)
        with pytest.raises(TelegramError, match="Режим тем"):
            await tg.boundary(peer, item=Media(78, 51, "gif", 0, "image/gif"), expected_account="14")
        with pytest.raises(TelegramError, match="Тема сохранённого"):
            await tg.mark_read(peer, 78, topic=None, expected_account="14")
        sdk.send_read_acknowledge.assert_not_called()
    asyncio.run(run())


def test_monoforum_excluded_from_sources_and_receipts(tmp_path):
    entity = types.Channel(67, "Channel DMs", types.ChatPhotoEmpty(), None, monoforum=True)
    sdk = AsyncMock(return_value=peer_dialog(entity))
    sdk.is_connected = Mock(return_value=True)
    async def dialogs(**kwargs):
        yield SimpleNamespace(entity=entity)
    sdk.iter_dialogs = dialogs
    async def run():
        tg = connected(tmp_path, sdk)
        peer = str(utils.get_peer_id(entity))
        assert await tg.sources() == []
        with pytest.raises(TelegramError, match="Личные сообщения канала"):
            await tg.boundary(peer, expected_account="14")
        with pytest.raises(TelegramError, match="Личные сообщения канала"):
            await tg.mark_read(peer, 99, expected_account="14")
        sdk.send_read_acknowledge.assert_not_called()
    asyncio.run(run())


def test_auth_routes_restore_and_redaction(tmp_path, monkeypatch):
    tg = Telegram(tmp_path)
    sdk = AsyncMock()
    sdk.is_connected = Mock(return_value=True)
    sdk.connect = AsyncMock()
    sdk.disconnect = AsyncMock()
    sdk.side_effect = [types.auth.SentCode(types.auth.SentCodeTypeApp(5), "private-challenge",
                                          next_type=types.auth.CodeTypeSms(), timeout=12),
                       types.auth.SentCode(types.auth.SentCodeTypeSms(5), "replacement-hash")]
    clock = [100.]
    monkeypatch.setattr("edging_hub.telegram.monotonic", lambda: clock[0])
    sdk.sign_in = AsyncMock(side_effect=[errors.SessionPasswordNeededError(None), SimpleNamespace(id=14)])
    sdk.get_me = AsyncMock(return_value=SimpleNamespace(id=14))
    sdk.log_out = AsyncMock(return_value=True)
    monkeypatch.setattr(Telegram, "_make_client", lambda *args: sdk)
    app = FastAPI()
    app.include_router(telegram_router(tg))
    with TestClient(app) as browser:
        assert browser.get("/api/telegram/status").json() == {"account": None, "state": "disconnected"}
        path = "/api/telegram/login/"
        data = {"api_id": 123, "api_hash": "a" * 32, "phone": "+1\u00a0(234)\u202f567-890"}
        invalid = browser.post(path + "start", json={**data, "api_hash": "sensitive-invalid"})
        assert invalid.status_code == 422 and "sensitive-invalid" not in invalid.text
        assert browser.post(path + "start", json={**data, "phone": "+123+45678"}).status_code == 400
        sdk.assert_not_awaited()
        started = browser.post(path + "start", json=data).json()
        assert started == {"state": "code", "account": None, "delivery": "app", "next_delivery": "sms",
                           "retry_after": 12, "phone_last4":"7890", "phone_digits":10}
        assert sdk.await_args.args[0].phone_number == "1234567890"
        assert browser.post(path + "resend", json={}).status_code == 429
        clock[0] += 12
        retry = browser.post(path + "resend", json={})
        assert retry.json()["delivery"] == "sms" and "replacement-hash" not in retry.text
        assert browser.get("/api/telegram/status").json() == retry.json()
        assert browser.post(path + "resend", json={}).status_code == 409
        assert browser.post(path + "code", json={"code": "12345"}).json() == {"state": "password", "account": None}
        assert sdk.sign_in.await_args.kwargs["phone_code_hash"] == "replacement-hash"
        assert browser.post(path + "start", json=data).json() == {"state": "password", "account": None}
        assert browser.post(path + "start", json={**data, "phone": "+99999001"}).status_code == 409
        assert browser.post(path + "password", json={"password": "private"}).json() == {"state": "connected", "account": "14"}
        assert data["phone"] not in tg.config.read_text()
        asyncio.run(tg.close())
        assert browser.get("/api/telegram/status").json() == {"state": "connected", "account": "14"}
        assert browser.get("/api/telegram/sources?account=15").status_code == 409
        assert browser.get("/api/telegram/avatar/17?account=15").status_code == 409
        assert browser.post("/api/telegram/logout", json={}).json() == {"state": "disconnected", "account": None}
        assert not tg.config.exists()


def test_email_code_uses_email_verification_and_keeps_secrets_private(tmp_path):
    tg = Telegram(tmp_path)
    tg._client = AsyncMock(side_effect=[
        types.auth.SentCode(types.auth.SentCodeTypeEmailCode("masked@example", 5), "private-hash"),
        types.auth.Authorization(types.User(17))])

    async def verify():
        await tg._request_code("12345678", Mock())
        assert tg._snapshot() == dict(state="code", account=None, delivery="email", next_delivery=None, retry_after=0,
                                      phone_digits=8, phone_last4="5678")
        assert (await tg.code("12345"))["state"] == "connected"
        req = tg._client.await_args.args[0]
        assert req.phone_code is None and req.email_verification.code == "12345"
    asyncio.run(verify())


@pytest.mark.parametrize("password_needed", [False, True])
def test_qr_refresh_and_confirmation_from_pending_phone(tmp_path, monkeypatch, password_needed):
    now = datetime.now(timezone.utc)
    qr_client = AsyncMock()
    qr_client.api_id, qr_client.api_hash = 123, "a"*32
    qr_client.add_event_handler = Mock()
    qr_client.remove_event_handler = Mock()
    qr_client.is_connected = Mock(return_value=True)
    qr_client.side_effect = [
        types.auth.LoginToken(now+timedelta(seconds=30), b"first-test-token"),
        types.auth.LoginToken(now+timedelta(seconds=60), b"second-test-token"),
        types.auth.LoginTokenMigrateTo(2, b"transfer"),
        errors.SessionPasswordNeededError(None) if password_needed else
        types.auth.LoginTokenSuccess(types.auth.Authorization(types.User(17)))]
    tg = Telegram(tmp_path)
    tg._client = AsyncMock()
    tg._client.api_id, tg._client.api_hash = qr_client.api_id, qr_client.api_hash
    tg._client.is_connected = Mock(return_value=True)
    tg._checked, tg._state, tg._phone = True, "code", "1234567890"
    factory = Mock(return_value=qr_client)
    monkeypatch.setattr(tg, "_make_client", factory)
    monkeypatch.setattr("edging_hub.telegram.time", lambda: now.timestamp())

    async def verify():
        image = await tg.qr()
        assert image["image"].startswith("data:image/png;base64,") and image["state"] == "qr"
        factory.assert_called_once_with(123, "a"*32, True)
        assert (await tg.status()) == {"state":"qr", "account":None}
        assert await tg.poll_qr() == image
        assert qr_client.await_count == 1
        qr_client.is_connected.return_value = False
        qr_client.get_me.return_value = None
        await tg.poll_qr()
        assert qr_client.connect.await_count == 2  # Initial connection and recovery.
        qr_client.is_connected.return_value = True
        monkeypatch.setattr("edging_hub.telegram.time", lambda: now.timestamp()+31)
        assert (await tg.poll_qr())["image"] != image["image"]
        handler = qr_client.add_event_handler.call_args.args[0]
        await handler(types.UpdateLoginToken())
        result = await tg.poll_qr()
        qr_client._switch_dc.assert_awaited_once_with(2)
        assert isinstance(qr_client.await_args.args[0], functions.auth.ImportLoginTokenRequest)
        qr_client.remove_event_handler.assert_called_once_with(handler)
        if password_needed:
            assert result == {"state":"password", "account":None}
            qr_client.sign_in.return_value = types.User(17)
            result = await tg.password("test")
        assert result == {"state":"connected", "account":"17"}
        assert await tg.poll_qr() == result
    asyncio.run(verify())


@pytest.mark.parametrize("owner", [False, True])
def test_first_qr_login_then_reopen_with_saved_app(tmp_path, monkeypatch, owner):
    tg = Telegram(tmp_path, keep_application=owner)
    client = AsyncMock()
    client.is_connected = Mock(return_value=True)
    client.api_id, client.api_hash = 123, "a"*32
    client.session.delete = Mock()
    client.get_me.return_value = None
    client.add_event_handler = Mock()
    client.remove_event_handler = Mock()
    client.return_value = types.auth.LoginToken(datetime.now(timezone.utc)+timedelta(seconds=30), b"fixture")
    monkeypatch.setattr(tg, "_make_client", lambda *args: client)
    app = FastAPI()
    app.include_router(telegram_router(tg))
    with TestClient(app) as browser:
        assert browser.post("/api/telegram/login/qr", json={}).status_code == 400
        first = browser.post("/api/telegram/login/qr", json={"app":{"api_id":123,"api_hash":"a"*32}})
        assert first.json()["image"].startswith("data:image/png;base64,")
        assert first.headers["Cache-Control"] == "no-store"
        assert browser.get("/api/telegram/status").json() == {"state":"qr","account":None}
        asyncio.run(tg.close())
        assert browser.get("/api/telegram/status").json()["saved_app"] is True
        assert browser.post("/api/telegram/login/qr", json={}).json()["state"] == "qr"
        signed_out = browser.post("/api/telegram/logout", json={}).json()
        assert signed_out.get("saved_app", False) is owner
        assert tg.config.exists() is owner
        assert tg._client is None
        client.session.delete.assert_called_once()
        if owner:
            assert browser.post("/api/telegram/login/qr", json={}).json()["state"] == "qr"


def test_forbidden_dialogs_are_absent_from_pages_folders_and_catalog(tmp_path):
    class Client(TelegramClient):
        def is_connected(self):
            return True

        async def __call__(self, request):
            if isinstance(request, functions.messages.GetDialogFiltersRequest):
                empty, me = types.InputPeerEmpty(), types.InputPeerSelf()
                rule = types.DialogFilter(2, types.TextWithEntities("Sources", []), [empty, me],
                                          [empty, types.InputPeerChannel(1, 42)], [empty], broadcasts=True)
                return types.messages.DialogFilters([rule])
            assert isinstance(request, functions.messages.GetDialogsRequest)
            assert request.folder_id is None
            chats = [types.ChannelForbidden(1, 42, "Unavailable", broadcast=True),
                     types.ChatForbidden(2, "Unavailable"),
                     types.Channel(3, "Public", types.ChatPhotoEmpty(), None, broadcast=True, access_hash=42)]
            users = [types.User(i, access_hash=i, first_name=str(i)) for i in range(14, 46)]
            entities = [chats[1], chats[2], *users[:29], chats[0], *users[29:]]
            dialogs = [types.Dialog(utils.get_peer(e), i, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings(),
                                    folder_id=1 if e in chats else None)
                       for i, e in enumerate(entities, 1)]
            return types.messages.Dialogs(dialogs, [], chats, users)

    async def run():
        tg = connected(tmp_path, Client(MemorySession(), 123, "1" * 32))
        first = await tg.source_page("14", folders=True)
        assert first["next"] and first == await tg.source_page("14", folders=True)
        last = await tg.source_page("14", first["next"], folders=True)
        assert last["next"] is None
        items = first["items"] + last["items"]
        assert [item["id"] for item in items] == ["-1000000000003", *map(str, range(14, 46))]
        assert items[0]["folders"] == ["archive", "2"]
        assert items[1]["folders"] == ["2"]
        assert tg.catalog()["items"] == items
        await tg.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure,status", [
    ("private", 403), ("invalid", 403), ("forbidden", 403), ("missing", 404),
    ("unresolved", 404), ("empty", 404), ("flood", 429), ("revoked", 409), ("cancelled", None),
])
def test_source_access_errors_stay_distinct_from_account_failure(tmp_path, failure, status):
    client = AsyncMock()
    client.is_connected = Mock(return_value=True)
    client.get_input_entity.return_value = types.InputPeerChannel(1, 42)
    entity = types.Channel(1, "Public", types.ChatPhotoEmpty(), None, broadcast=True)
    client.return_value = peer_dialog(entity)
    if failure == "forbidden":
        client.return_value = peer_dialog(types.ChannelForbidden(1, 42, "Unavailable", broadcast=True))
    if failure == "missing":
        client.return_value.chats = []
    if failure == "unresolved":
        client.get_input_entity.side_effect = ValueError("No input entity")
    if failure == "empty":
        client.get_input_entity.return_value = types.InputPeerEmpty()
    if failure in ("private", "invalid", "flood", "revoked", "cancelled"):
        client.side_effect = {"private": errors.ChannelPrivateError(None), "invalid": errors.ChannelInvalidError(None),
                              "flood": errors.FloodWaitError(None, capture=30),
                              "revoked": errors.AuthKeyUnregisteredError(None),
                              "cancelled": asyncio.CancelledError()}[failure]

    async def run():
        tg = connected(tmp_path, client)
        peer = str(utils.get_peer_id(entity))
        with pytest.raises(TelegramError if status else asyncio.CancelledError) as caught:
            await tg.boundary(peer, expected_account="14")
        if status:
            assert caught.value.status == status
        if failure == "flood":
            assert caught.value.retry_after == 30
        assert tg.linked_account() == (None if failure == "revoked" else "14")
        if status in (403, 404):
            client.get_input_entity.side_effect = client.side_effect = None
            client.get_input_entity.return_value = types.InputPeerChannel(1, 42)
            client.return_value = peer_dialog(entity)
            assert await tg.boundary(peer, expected_account="14") == 55

    asyncio.run(run())


def test_optional_dialog_fields_and_self_input_peer(tmp_path):
    class Client:
        def is_connected(self):
            return True

        async def iter_dialogs(self, **kwargs):
            yield SimpleNamespace(entity=types.User(14, is_self=True), id=14, is_user=True, is_group=False,
                                  dialog=SimpleNamespace())

        async def disconnect(self):
            pass

        async def get_input_entity(self, peer):
            return types.InputPeerSelf()

        async def __call__(self, request):
            if isinstance(request, functions.messages.GetDialogFiltersRequest):
                return types.messages.DialogFilters([])
            assert isinstance(request.peers[0].peer, types.InputPeerSelf)
            return peer_dialog(types.User(14, is_self=True))

    async def run():
        tg = connected(tmp_path, Client())
        page = await tg.source_page("14", folders=True)
        assert page["items"] == [dict(id="14", title="14", kind="user", avatar=None, can_post=False, folders=[])]
        assert await tg.boundary("14", expected_account="14") == 55
        await tg.close()

    asyncio.run(run())


@pytest.mark.parametrize("method", ["attachment", "messages"])
def test_channel_access_lost_after_dialog_validation(tmp_path, method):
    client = AsyncMock(return_value=peer_dialog(types.Channel(1, "Public", types.ChatPhotoEmpty(), None)))
    client.is_connected = Mock(return_value=True)
    client.get_input_entity.return_value = types.InputPeerChannel(1, 42)
    client.get_messages.side_effect = errors.ChannelPrivateError(None)

    async def history(*args, **kwargs):
        yield message(1, document("image/gif"))
        raise errors.ChannelPrivateError(None)

    async def run():
        client.iter_messages = history
        tg = connected(tmp_path, client)
        peer = "-1000000000001"
        with pytest.raises(TelegramError) as caught:
            if method == "attachment":
                await tg.attachment(peer, 1, expected_account="14")
            else:
                stream = tg.messages(peer, 0, expected_account="14")
                assert (await anext(stream)).id == 1
                await anext(stream)
        assert caught.value.status == 403
        assert tg.linked_account() == "14"

    asyncio.run(run())
