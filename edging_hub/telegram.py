import asyncio
from base64 import urlsafe_b64encode
import json
import re
from hashlib import blake2b
from math import isfinite
import sqlite3
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time

import segno
from telethon import TelegramClient, errors, events, functions, types, utils

from .dialog_catalog import DialogCatalog
from .dialogs import DialogDirectory, can_publish
from .telegram_errors import SourceUnavailable, TelegramError
from .telegram_metrics import diagnostic_metric
from .telegram_rpc import TelegramReads


DELIVERY = {
    types.auth.SentCodeTypeApp: "app", types.auth.SentCodeTypeSms: "sms",
    types.auth.SentCodeTypeEmailCode: "email", types.auth.SentCodeTypeCall: "call",
    types.auth.SentCodeTypeMissedCall: "missed_call", types.auth.SentCodeTypeFlashCall: "flash_call",
    types.auth.SentCodeTypeFragmentSms: "fragment", types.auth.SentCodeTypeSmsWord: "sms_word",
    types.auth.SentCodeTypeSmsPhrase: "sms_phrase", types.auth.SentCodeTypeFirebaseSms: "firebase",
    types.auth.SentCodeTypeSetUpEmailRequired: "setup_email",
}
NEXT_DELIVERY = {
    types.auth.CodeTypeSms: "sms", types.auth.CodeTypeCall: "call",
    types.auth.CodeTypeMissedCall: "missed_call", types.auth.CodeTypeFlashCall: "flash_call",
    types.auth.CodeTypeFragmentSms: "fragment",
}


@dataclass(frozen=True)
class Media:
    id: int
    group: int | None
    kind: str
    duration: float
    mime: str
    size: int = 0
    topic: int | None = None
    identity: int | None = None
    origin_peer: str | None = None
    origin_message: int | None = None
    link: str | None = field(default=None, compare=False)

    @property
    def origin(self):
        return (self.origin_peer, self.origin_message) if self.origin_peer and self.origin_message else None


class RepostSender:
    def __init__(self, sender, validate):
        self.sender, self.validate = sender, validate

    async def send(self, request, *, ordered=False):
        await self.validate()
        try:
            return await self.sender.send(request, ordered=ordered)
        except errors.RandomIdDuplicateError:
            # Telegram accepted this random ID before its previous response was lost.
            return None


def photo_size(photo):
    choices = []
    for thumb in photo.sizes:
        if isinstance(thumb, types.PhotoSize):
            size = thumb.size
        elif isinstance(thumb, types.PhotoSizeProgressive):
            size = max(thumb.sizes, default=0)
        elif isinstance(thumb, types.PhotoCachedSize):
            size = len(thumb.bytes)
        elif isinstance(thumb, types.PhotoStrippedSize):
            size = len(utils.stripped_photo_to_jpg(thumb.bytes))
        else:
            continue
        choices.append((size, thumb.type))
    return max(choices, default=(0, None))


def metadata(message, forum=False, *, include_outgoing=False):
    """Only inspect direct attachments. Link previews may also contain a photo."""
    media = message.media
    kind, mime, duration, size, identity = "", "", 0., 0, None
    if (include_outgoing or not message.out) and not getattr(media, "ttl_seconds", None):
        if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
            identity = media.photo.id
            size, thumb = photo_size(media.photo)
            if thumb:
                kind, mime = "photo", "image/jpeg"
        elif isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
            doc = media.document
            identity = doc.id
            attrs = doc.attributes
            video = next((a for a in attrs if isinstance(a, types.DocumentAttributeVideo)), None)
            sticker = any(isinstance(a, (types.DocumentAttributeSticker, types.DocumentAttributeCustomEmoji))
                          for a in attrs)
            mime, size = doc.mime_type.lower(), doc.size
            duration = video.duration if video and video.duration and isfinite(video.duration) else 0.
            if not sticker:
                if mime == "image/gif" or (mime == "video/mp4" and
                        any(isinstance(a, types.DocumentAttributeAnimated) for a in attrs)):
                    kind = "gif"
                elif mime in {"video/mp4", "video/webm", "video/quicktime", "video/ogg"}:
                    kind = "video"
                elif mime in {"image/jpeg", "image/png", "image/webp", "image/avif"}:
                    kind = "photo"
    topic = None
    if forum:
        reply = message.reply_to
        if isinstance(message.action, types.MessageActionTopicCreate):
            topic = message.id
        elif isinstance(reply, types.MessageReplyHeader) and reply.forum_topic:
            topic = reply.reply_to_top_id or reply.reply_to_msg_id
            if not topic:
                raise TelegramError("Telegram не указал тему сообщения.", 409)
        else:
            topic = 1  # General has no forum reply header, even for normal replies.
    origin = {}
    forward = getattr(message, "fwd_from", None)
    if kind and forward and isinstance(forward.from_id, types.PeerChannel) and forward.channel_post:
        origin = dict(origin_peer=str(utils.get_peer_id(forward.from_id)), origin_message=forward.channel_post)
    return Media(message.id, message.grouped_id, kind, duration, mime if kind else "", size, topic, identity, **origin)


def message_link(target, username, item):
    if not isinstance(target, types.InputPeerChannel):
        return None
    channel = username if username and re.fullmatch(r"[A-Za-z0-9_]+", username) else f"c/{target.channel_id}"
    flags = ["single"] if item.group is not None else []
    if item.topic is not None:
        flags.append(f"thread={item.topic}")
    query = "?" + "&".join(flags) if flags else ""
    return f"https://t.me/{channel}/{item.id}{query}"


async def dialog_info(client, peer, *, guard, require_broadcast=False):
    try:
        target = await client.get_input_entity(int(peer))
    except ValueError:
        raise SourceUnavailable(404) from None
    if target is None or isinstance(target, types.InputPeerEmpty):
        raise SourceUnavailable(404)
    guard()
    result = await client(functions.messages.GetPeerDialogsRequest([types.InputDialogPeer(target)]))
    entity = next((e for e in [*result.users, *result.chats] if utils.get_peer_id(e) == int(peer)), None)
    dialog = next((d for d in result.dialogs if utils.get_peer_id(d.peer) == int(peer)), None)
    if isinstance(entity, (types.ChannelForbidden, types.ChatForbidden)):
        raise SourceUnavailable()
    if not dialog or not isinstance(entity, (types.Channel, types.Chat, types.User)) or getattr(entity, "min", False):
        raise SourceUnavailable(404)
    if getattr(entity, "monoforum", False):
        raise TelegramError("Личные сообщения канала пока не поддерживаются.", 409)
    if require_broadcast and not (isinstance(target, types.InputPeerChannel)
                                  and isinstance(entity, types.Channel) and entity.broadcast and not entity.left):
        raise SourceUnavailable()
    forum = bool(getattr(entity, "forum", False) or getattr(entity, "bot_forum_view", False))
    return target, dialog, forum, getattr(entity, 'username', None)


async def topic_boundary(client, target, topic):
    result = await client(functions.messages.GetForumTopicsByIDRequest(target, [topic]))
    for entry in result.topics:
        if entry.id == topic and isinstance(entry, types.ForumTopic) and not entry.short:
            return entry.read_inbox_max_id
    raise TelegramError("Граница прочтения темы недоступна.", 404)


async def forum_scan_start(fetch_page, target, latest, boundaries=None):
    earliest = latest
    seen = set()
    offset_date, offset_id, offset_topic = None, 0, 0
    while True:
        page = await fetch_page(functions.messages.GetForumTopicsRequest(
            target, offset_date, offset_id, offset_topic, 100))
        previous_count = len(seen)
        for topic in page.topics:
            if isinstance(topic, types.ForumTopic) and not topic.short:
                seen.add(topic.id)
                if boundaries is not None:
                    boundaries[topic.id] = topic.read_inbox_max_id
                if topic.unread_count:
                    earliest = min(earliest, max(topic.id - 1, topic.read_inbox_max_id))
            else:
                # Missing scope data: begin at the start and verify each candidate by topic.
                return 0
        if len(seen) >= page.count:
            # A hidden General topic can be absent from the list.
            if 1 not in seen:
                return 0
            return earliest
        if len(seen) == previous_count:
            return 0
        last = page.topics[-1]
        if last.id == offset_topic:
            return 0
        offset_topic, offset_id = last.id, last.top_message
        if page.order_by_create_date:
            offset_date = last.date
        else:
            offset_date = next((m.date for m in page.messages if m.id == offset_id), None)
        if not offset_date:
            return 0


class SourceScan:
    """Use one verified dialog for a single planning pass, including its topics."""

    def __init__(self, telegram, reads, peer, info, include_outgoing):
        self.telegram, self.reads, self.peer = telegram, reads, peer
        self.include_outgoing = include_outgoing
        self.target, self.dialog, self.forum, self.username = info
        self.topics = {}

    async def boundary(self, item=None):
        if item is not None and self.forum != (item.topic is not None):
            raise TelegramError("Режим тем источника изменился. Обновите очередь.", 409)
        if not self.forum:
            return self.dialog.read_inbox_max_id
        if item is None:
            async def fetch_page(request):
                return await self.telegram._read(self.reads, "GetForumTopics", lambda: self.reads.client(request))

            return await forum_scan_start(fetch_page, self.target, self.dialog.top_message, self.topics)
        if item.topic not in self.topics:
            self.topics[item.topic] = await self.telegram._read(
                self.reads, "GetForumTopicsByID",
                lambda: topic_boundary(self.reads.client, self.target, item.topic), key=(self.peer, item.topic))
        return self.topics[item.topic]

    async def _page(self, after, include_outgoing):
        rows = []
        history = self.reads.client.iter_messages(self.target, min_id=after, reverse=True, limit=100)
        async for message in history:
            item = metadata(message, self.forum, include_outgoing=include_outgoing)
            rows.append(replace(item, link=message_link(self.target, self.username, item)))
            if len(rows) == 100:
                break
        return rows

    async def messages(self, after, *, include_outgoing=False, can_reuse=None):
        # Only a planning hint. Every candidate is validated afresh before display.
        history = self.reads.history
        # A topic can become unread independently of the dialog's read position.
        cacheable = not include_outgoing and not self.forum
        signature = (self.dialog.top_message, self.dialog.read_inbox_max_id, self.forum, self.username)
        while True:
            self.telegram._ensure_current(self.reads)
            cached = history.get(self.peer)
            reuse = (cacheable and cached is not None and cached[0] > monotonic() and cached[1] == signature
                     and cached[2] <= after < cached[3][-1].id)
            if reuse:
                page = cached[3]
                history.move_to_end(self.peer)
                diagnostic_metric("telegram", "GetHistory", "cache_hit")
            else:
                page = await self.telegram._read(
                    self.reads, "GetHistory", lambda: self._page(after, include_outgoing),
                    key=(self.peer, after, signature, include_outgoing))
                if not page or page[-1].id <= after:
                    return
                if cacheable:
                    history[self.peer] = (monotonic() + 3, signature, after, page)
                    history.move_to_end(self.peer)
                    if len(history) > 32:
                        history.popitem(last=False)
            for item in page:
                if item.id <= after:
                    continue
                self.telegram._ensure_current(self.reads)
                # An edit may have made a rejected item eligible. Invalidate the
                # page and retry from the last ID yielded, before passing the gap.
                if reuse and can_reuse is not None and not can_reuse(item):
                    if history.get(self.peer) is cached:
                        history.pop(self.peer)
                    break
                after = item.id
                yield item
            if after >= self.dialog.top_message and after == page[-1].id:
                return


class _Cooldown(TelegramError):
    """A local rejection while an earlier Telegram FloodWait is still active."""


def _wait_seconds(deadline, now):
    # Compare in the deadline's clock domain. ceil((now + 90) - now) can be 91.
    whole = max(0, int(deadline - now))
    return whole + int(now + whole < deadline)


class Telegram:
    CATALOG_TTL = 300

    def __init__(self, profile: Path, *, keep_application=False):
        self.keep_application = keep_application
        self.directory = Path(profile) / "telegram"
        self.config = self.directory / "application.json"
        self._client = None
        self._account = None
        self._checked = False
        self._state = "disconnected"
        self._phone = self._code_hash = None
        self._lock = asyncio.Lock()
        self._retry_at = 0.
        self._reads = None
        self._delivery = self._next_delivery = None
        self._resend_at = 0.
        self._qr_image = None
        self._qr_expires = 0.
        self._qr_update = asyncio.Event()
        self._directory = None
        self._catalog_directory = None
        self._directory_lock = asyncio.Lock()
        self._catalog_path = self.directory / 'dialog-catalog.json'
        self._catalog = DialogCatalog.read(self._catalog_path)
        self._catalog_task = None

    def _check_cooldown(self):
        remaining = _wait_seconds(self._retry_at, monotonic())
        if remaining > 0:
            raise _Cooldown(f"Telegram просит подождать {remaining} с.", 429, remaining)

    @contextmanager
    def _rpc(self, client=None):
        self._check_cooldown()
        try:
            yield
        except errors.FloodError as exc:
            seconds = max(1, getattr(exc, "seconds", 60))
            now = monotonic()
            self._retry_at = max(self._retry_at, now + seconds)
            raise self._flood(_wait_seconds(self._retry_at, now)) from None
        except (errors.PhoneCodeInvalidError, errors.PasswordHashInvalidError) as exc:
            label = "код" if isinstance(exc, errors.PhoneCodeInvalidError) else "пароль"
            raise TelegramError(f"Неверный {label}. Попробуйте ещё раз.", 400) from None
        except errors.PhoneCodeExpiredError:
            self._clear_challenge()
            raise TelegramError("Срок кода истёк. Запросите новый код.", 409) from None
        except (errors.PhoneNumberInvalidError, errors.ApiIdInvalidError):
            raise TelegramError("Проверьте номер телефона, API ID и API hash.", 400) from None
        except (errors.UnauthorizedError, errors.AuthKeyDuplicatedError):
            if self._client is client:
                self._checked = False
                self._account = None
                self._clear_challenge()
                self._clear_catalog()
            raise TelegramError("Сессия Telegram недоступна. Войдите снова.", 409) from None
        except (errors.RPCError, OSError, ValueError, sqlite3.Error):
            raise TelegramError("Не удалось выполнить операцию Telegram. Проверьте подключение и повторите.") from None

    @contextmanager
    def _source_rpc(self, client):
        with self._rpc(client):
            try:
                yield
            except (errors.ChannelPrivateError, errors.ChannelInvalidError, errors.ChannelBannedError,
                    errors.ChatForbiddenError, errors.ChatInvalidError, errors.ChatIdInvalidError,
                    errors.ChannelIdInvalidError, errors.PeerIdInvalidError):
                raise SourceUnavailable() from None

    @staticmethod
    def _flood(seconds):
        return TelegramError(f"Telegram просит подождать {seconds} с.", 429, seconds)

    def _clear_challenge(self):
        self._reads = None
        self._directory = None
        if self._state == "qr" and self._client:
            self._client.remove_event_handler(self._qr_accepted)
        self._qr_image = None
        self._qr_expires = 0.
        self._state = "connected" if self._account else "disconnected"
        self._phone = self._code_hash = None
        self._delivery = self._next_delivery = None
        self._resend_at = 0.

    def _snapshot(self):
        result = {"state": self._state, "account": self._account}
        if self._state == "disconnected" and self.config.exists():
            result["saved_app"] = True
        if self._state == "code":
            result.update(delivery=self._delivery, next_delivery=self._next_delivery,
                          retry_after=_wait_seconds(max(self._resend_at, self._retry_at), monotonic()))
            if self._phone and len(self._phone) > 4:
                result.update(phone_last4=self._phone[-4:], phone_digits=len(self._phone))
        return result

    def _need_password(self, phone):
        self._clear_challenge()
        self._phone = phone
        self._state = "password"

    async def _finish_raw_login(self, auth):
        if not isinstance(auth, types.auth.Authorization):
            self._clear_challenge()
            raise TelegramError("Сначала зарегистрируйте аккаунт в официальном приложении Telegram.", 409)
        # These MTProto variants bypass sign_in; initialize the same Telethon 1.x session state.
        self._checked = False
        await self._client._on_login(auth.user)
        self._checked = True
        return auth.user

    async def _request_code(self, phone, request):
        try:
            sent = await self._client(request)
        except errors.SessionPasswordNeededError:
            self._need_password(phone)
            return
        if isinstance(sent, types.auth.SentCodeSuccess):
            me = await self._finish_raw_login(sent.authorization)
            self._account = str(me.id)
            self._clear_challenge()
            return
        if isinstance(sent, types.auth.SentCodePaymentRequired):
            self._clear_challenge()
            raise TelegramError("Для этого номера Telegram требует подтверждения в официальном мобильном приложении.", 409)
        self._phone, self._code_hash = phone, sent.phone_code_hash
        self._delivery = DELIVERY.get(type(sent.type), "unknown")
        self._next_delivery = NEXT_DELIVERY.get(type(sent.next_type))
        self._resend_at = monotonic() + (sent.timeout or 0)
        self._state = "code"

    def _make_client(self, api_id, api_hash, updates=False):
        return TelegramClient(str(self.directory / "user.session"), api_id, api_hash,
                              flood_sleep_threshold=0, receive_updates=updates,
                              connection_retries=1, request_retries=1)

    def _load_client(self):
        if self._client is None and self.config.exists():
            with self._rpc():
                config = json.loads(self.config.read_text(encoding="utf-8"))
                self._client = self._make_client(config["api_id"], config["api_hash"])

    async def _restore(self):
        # Called under the login lock. A new profile never contacts Telegram.
        self._load_client()
        client = self._client
        if client is None:
            return
        if client.is_connected() and self._checked:
            return
        with self._rpc(client):
            if not client.is_connected():
                await client.connect()
            me = await client.get_me()
            self._account = str(me.id) if me else None
            self._checked = True
            if me is None:
                self._clear_catalog()
            if self._account or self._state not in {"code", "password", "qr"}:
                self._clear_challenge()

    async def status(self):
        async with self._lock:
            await self._restore()
            return self._snapshot()

    async def account(self):
        return (await self.status())["account"]

    def linked_account(self):
        return self._account

    async def _pinned(self, expected_account):
        async with self._lock:
            await self._restore()
            if not self._account or (expected_account is not None and expected_account != self._account):
                raise TelegramError("Выбранный аккаунт Telegram не подключён.", 409)
            return self._client, self._account

    async def _pinned_reads(self, expected_account):
        client, account = await self._pinned(expected_account)
        reads = self._reads
        if reads is None or reads.client is not client or reads.account != account:
            reads = self._reads = TelegramReads(client, account)
        return reads

    def _ensure_current(self, reads):
        if (self._reads is not reads or self._client is not reads.client or self._account != reads.account
                or not self._checked):
            raise TelegramError("Аккаунт Telegram изменился.", 409)

    def _guard(self, reads):
        self._ensure_current(reads)
        self._check_cooldown()

    async def _read(self, reads, operation, call, *, key=None, message_id=None):
        def check():
            try:
                self._guard(reads)
            except _Cooldown:
                diagnostic_metric("telegram", operation, "cooldown")
                raise

        async def execute(*args):
            check()
            start = monotonic()
            outcome = "error"
            try:
                with self._source_rpc(reads.client):
                    result = await call(*args)
                    self._ensure_current(reads)
                    outcome = "ok"
                    return result
            except _Cooldown:
                outcome = "cooldown"
                raise
            except TelegramError as exc:
                if exc.status == 429:
                    outcome = "flood"
                raise
            finally:
                diagnostic_metric("telegram", operation, outcome, (monotonic() - start) * 1000)

        check()
        result = await reads.run(operation, execute, key=key, message_id=message_id)
        self._ensure_current(reads)
        return result

    async def _scan(self, peer, expected_account, *, include_outgoing=False):
        reads = await self._pinned_reads(expected_account)
        info = await self._read(
            reads, "GetPeerDialogs",
            lambda: dialog_info(reads.client, peer, guard=lambda: self._guard(reads), require_broadcast=include_outgoing),
            key=(peer, include_outgoing))
        return SourceScan(self, reads, peer, info, include_outgoing)

    @asynccontextmanager
    async def scan(self, peer, *, expected_account):
        yield await self._scan(peer, expected_account)

    async def _login_client(self, api_id, api_hash, updates=False):
        if self._client:
            await self._client.disconnect()
        self._clear_challenge()
        self._clear_catalog()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory,
                                prefix="application-", suffix=".tmp", delete=False) as tmp:
            json.dump({"api_id": api_id, "api_hash": api_hash}, tmp)
        try:
            if self.directory.stat().st_mode & 0o2000:
                Path(tmp.name).chmod(0o660)
            Path(tmp.name).replace(self.config)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        self._client = self._make_client(api_id, api_hash, updates)
        self._checked = False
        await self._client.connect()
        return self._client

    async def _qr_accepted(self, update):
        self._qr_update.set()

    async def _qr_frame(self):
        if self._state != "qr":
            return self._snapshot()
        if self._qr_image and not self._qr_update.is_set() and time() < self._qr_expires:
            return {"state": "qr", "image": self._qr_image}
        self._qr_update.clear()
        self._qr_image = None
        client = self._client
        with self._rpc(client):
            try:
                result = await client(functions.auth.ExportLoginTokenRequest(client.api_id, client.api_hash, []))
                if isinstance(result, types.auth.LoginTokenMigrateTo):
                    await client._switch_dc(result.dc_id)
                    result = await client(functions.auth.ImportLoginTokenRequest(result.token))
                if isinstance(result, types.auth.LoginTokenSuccess):
                    user = await self._finish_raw_login(result.authorization)
                    self._account = str(user.id)
                    self._clear_challenge()
                elif isinstance(result, types.auth.LoginToken):
                    token = urlsafe_b64encode(result.token).decode("ascii").rstrip("=")
                    self._qr_image = segno.make_qr("tg://login?token=" + token).png_data_uri(scale=6)
                    self._qr_expires = result.expires.timestamp()
                    return {"state": "qr", "image": self._qr_image}
                else:
                    raise TelegramError("Telegram вернул неизвестный результат входа по QR.")
            except errors.SessionPasswordNeededError:
                self._need_password(None)
        return self._snapshot()

    async def qr(self, app=None):
        async with self._lock:
            await self._restore()
            if self._state in {"connected", "password"}:
                return self._snapshot()
            if self._state != "qr":
                if app is None and not self._client:
                    raise TelegramError("Введите API ID и API hash.", 400)
                api_id = app.api_id if app else self._client.api_id
                api_hash = app.api_hash if app else self._client.api_hash
                with self._rpc():
                    client = await self._login_client(api_id, api_hash, updates=True)
                    self._checked = True
                    self._state = "qr"
                    client.add_event_handler(self._qr_accepted, events.Raw(types.UpdateLoginToken))
            return await self._qr_frame()

    async def poll_qr(self):
        async with self._lock:
            if self._state == "qr":
                await self._restore()
            return await self._qr_frame()

    async def start(self, api_id, api_hash, phone):
        compact = re.sub(r"[()\s-]", "", phone)
        match = re.fullmatch(r"\+?([1-9][0-9]{4,14})", compact)
        if not match:
            raise TelegramError("Введите номер с кодом страны, например +7…", 400)
        phone = match[1]
        async with self._lock:
            await self._restore()
            if self._account:
                raise TelegramError("Перед сменой аккаунта выйдите из Telegram.", 409)
            if self._state == "qr":
                return self._snapshot()
            if self._state in {"code", "password"}:
                if self._phone != phone:
                    raise TelegramError("Уже начата другая попытка входа. Чтобы сменить номер, нажмите «Начать заново».", 409)
                return self._snapshot()
            with self._rpc():
                await self._login_client(api_id, api_hash)
                request = functions.auth.SendCodeRequest(phone, api_id, api_hash, types.CodeSettings())
                try:
                    await self._request_code(phone, request)
                except errors.AuthRestartError:
                    await self._request_code(phone, request)
                self._checked = True
            return self._snapshot()

    async def resend(self):
        async with self._lock:
            if self._state != "code" or not self._next_delivery:
                raise TelegramError("Для этой попытки Telegram не предложил повторную отправку.", 409)
            remaining = self._snapshot()["retry_after"]
            if remaining:
                raise self._flood(remaining)
            with self._rpc(self._client):
                try:
                    await self._request_code(self._phone, functions.auth.ResendCodeRequest(self._phone, self._code_hash))
                except errors.SendCodeUnavailableError:
                    self._next_delivery = None
                    raise TelegramError("Telegram исчерпал доступные способы отправки.", 409) from None
            return self._snapshot()

    async def _finish(self, step, **kwargs):
        async with self._lock:
            if self._state != step or not self._client:
                raise TelegramError("Этот шаг входа завершён или код ещё не запрошен.", 409)
            if step == "code":
                kwargs.update(phone=self._phone, phone_code_hash=self._code_hash)
            with self._rpc(self._client):
                try:
                    if step == "code" and self._delivery == "email":
                        auth = await self._client(functions.auth.SignInRequest(
                            self._phone, self._code_hash, email_verification=types.EmailVerificationCode(kwargs["code"])))
                        me = await self._finish_raw_login(auth)
                    else:
                        me = await self._client.sign_in(**kwargs)
                except errors.SessionPasswordNeededError:
                    self._need_password(self._phone)
                else:
                    self._account = str(me.id)
                    self._checked = True
                    self._clear_challenge()
            return self._snapshot()

    async def code(self, code):
        return await self._finish("code", code=code)

    async def password(self, password):
        return await self._finish("password", password=password)

    async def logout(self):
        async with self._lock:
            await self._restore()
            with self._rpc(self._client):
                if self._client:
                    if self._account:
                        if not await self._client.log_out():
                            raise TelegramError("Telegram не подтвердил выход. Повторите позже.")
                    else:
                        await self._client.disconnect()
                        self._client.session.delete()
                self._client = self._account = None
                self._checked = False
                self._clear_challenge()
                self._clear_catalog()
                if not self.keep_application:
                    self.config.unlink(missing_ok=True)
            return self._snapshot()

    async def source_page(self, expected_account, cursor=None, *, folders=False):
        async with self._directory_lock:
            client, account = await self._pinned(expected_account)
            directory = self._directory
            if (directory is None or directory.client is not client or directory.account != account
                    or (not cursor and directory.expired(self._retry_at))):
                directory = self._directory = DialogDirectory(client, account)
            page = await directory.page(cursor, self._rpc)
            if folders:
                page = await directory.folder_page(page, self._rpc)
            if self._directory is not directory or self._client is not client or self._account != account:
                raise TelegramError("Аккаунт Telegram изменился.", 409)
            if folders:
                if (not self._catalog or self._catalog.account != account) and (data := directory.catalog()):
                    self._publish_catalog(account, client, directory, data)
                self._schedule_catalog()
            return page

    def catalog(self):
        snapshot = self._catalog
        if snapshot is None:
            return None
        try:
            self._load_client()
        except TelegramError:
            return None
        if self._client is None or (self._checked and self._account != snapshot.account):
            return None
        authorization = DialogCatalog.authorization_for(self._client)
        if snapshot.authorization != authorization or (not self._checked and not authorization):
            return None
        self._schedule_catalog()
        return snapshot.payload()

    def _clear_catalog(self):
        if self._catalog_task and self._catalog_task is not asyncio.current_task():
            self._catalog_task.cancel()
        self._catalog_task = None
        self._catalog = None
        self._catalog_directory = None
        self._catalog_path.unlink(missing_ok=True)

    def _publish_catalog(self, account, client, directory, data):
        self._catalog_directory = directory
        self._catalog = DialogCatalog.from_directory(account, client, data, self._catalog)
        try:
            self._catalog.write(self._catalog_path)
        except OSError:
            pass  # The last valid on-disk snapshot remains available after a restart.

    def _schedule_catalog(self):
        if not self._catalog_task or self._catalog_task.done():
            self._catalog_task = asyncio.create_task(self._maintain_catalog())

    async def _maintain_catalog(self):
        snapshot = self._catalog
        delay = min(self.CATALOG_TTL, max(0., snapshot.updated + self.CATALOG_TTL - time())) if snapshot else 2
        while True:
            await asyncio.sleep(delay)
            try:
                await self.refresh_catalog()
            except TelegramError as exc:
                if exc.status == 409:
                    return
                delay = exc.retry_after or 30
            else:
                delay = self.CATALOG_TTL

    async def refresh_catalog(self):
        client, account = await self._pinned(None)
        snapshot = self._catalog
        seed = self._directory
        incremental = (not snapshot and seed is not None and seed.client is client and seed.account == account)
        directory = seed if incremental else DialogDirectory(client, account)
        cursor = directory.first
        while cursor:
            async with self._directory_lock:
                page = await directory.page(cursor, self._rpc)
            cursor = page['next']
            if cursor:
                await asyncio.sleep(page.get('retry_after') or .25)
        async with self._directory_lock:
            await directory.folder_page({'items': [], 'next': None}, self._rpc)
        data = directory.catalog()
        if data is None:
            raise TelegramError('Не удалось обновить папки Telegram.', 503,
                                _wait_seconds(self._retry_at, monotonic()))
        if self._client is not client or self._account != account:
            raise TelegramError('Аккаунт Telegram изменился.', 409)
        self._publish_catalog(account, client, directory, data)

    async def sources(self, expected_account=None):
        account = await self.account() if expected_account is None else expected_account
        page = await self.source_page(account)
        sources = list(page["items"])
        while page["next"]:
            page = await self.source_page(account, page["next"])
            sources.extend(page["items"])
        return sources

    async def avatar(self, peer, *, expected_account):
        reads = await self._pinned_reads(expected_account)
        client, account = reads.client, reads.account
        directory = self._catalog_directory or self._directory
        if directory and directory.client is client and directory.account == account and peer in directory.entities:
            data = await directory.avatar(peer, self._source_rpc)
        else:
            # Older clients may have kept an avatar URL across a directory refresh or restart.
            with self._source_rpc(client):
                target, _, _, _ = await dialog_info(client, peer, guard=lambda: self._guard(reads))
                self._guard(reads)
                data = await client.download_profile_photo(target, file=bytes, download_big=True)
        return data if self._client is client and self._account == account else None

    async def boundary(self, peer, *, expected_account, item=None):
        scan = await self._scan(peer, expected_account)
        return await scan.boundary(item)

    async def messages(self, peer, after, *, expected_account, include_outgoing=False):
        scan = await self._scan(peer, expected_account, include_outgoing=include_outgoing)
        if include_outgoing:
            async for item in scan.messages(after, include_outgoing=True):
                yield item
            return
        iterator = aiter(scan.reads.client.iter_messages(scan.target, min_id=after, reverse=True))
        index = 0
        while True:
            self._ensure_current(scan.reads)
            if index % 100 == 0:
                message = await self._read(scan.reads, "GetHistory", lambda: anext(iterator, None))
            else:
                with self._source_rpc(scan.reads.client):
                    message = await anext(iterator, None)
            if message is None:
                return
            index += 1
            item = metadata(message, scan.forum, include_outgoing=include_outgoing)
            yield replace(item, link=message_link(scan.target, scan.username, item))

    async def download(self, peer, message_id, path, *, expected_account, expected_item: Media | None = None,
                       include_outgoing=False):
        scan = await self._scan(peer, expected_account, include_outgoing=include_outgoing)
        client = scan.reads.client
        message = await self._message(scan, message_id)
        with self._source_rpc(client):
            item = metadata(message, scan.forum, include_outgoing=include_outgoing) if message else None
            if not item or not item.kind:
                raise TelegramError("Вложение больше недоступно.", 404)
            if expected_item is not None and expected_item != item:
                raise TelegramError("Параметры вложения изменились. Обновите очередь.", 409)
            # Supplying an open stream prevents Telethon from changing the filename.
            sink = nullcontext(path) if hasattr(path, "write") else Path(path).open("wb")
            with sink as destination:
                destination.seek(0)
                destination.truncate(0)
                options = {}
                if isinstance(message.media, types.MessageMediaPhoto):
                    # Telethon otherwise prefers an animated photo's video size over its JPEG.
                    options["thumb"] = photo_size(message.media.photo)[1]
                start = monotonic()
                outcome = "error"
                try:
                    result = await client.download_media(message, file=destination, **options)
                    self._ensure_current(scan.reads)
                    outcome = "ok"
                except errors.FloodError:
                    outcome = "flood"
                    raise
                finally:
                    diagnostic_metric("telegram", "DownloadMedia", outcome, (monotonic() - start) * 1000)
                if result is None or destination.tell() == 0:
                    raise TelegramError("Telegram не передал вложение.", 404)
                if item.size and destination.tell() != item.size:
                    raise TelegramError("Telegram передал вложение не полностью.")

    async def _message(self, scan, message_id):
        async def fetch(ids):
            if len(ids) == 1:
                message = await scan.reads.client.get_messages(scan.target, ids=ids[0])
                return {message.id: message} if message else {}
            messages = await scan.reads.client.get_messages(scan.target, ids=ids)
            return {message.id: message for message in messages if message}

        return await self._read(scan.reads, "GetMessages", fetch, key=(scan.peer, scan.include_outgoing),
                                message_id=message_id)

    async def _attachment(self, scan, message_id, *, include_outgoing=False):
        message = await self._message(scan, message_id)
        if message:
            item = metadata(message, scan.forum, include_outgoing=include_outgoing)
            return replace(item, link=message_link(scan.target, scan.username, item))

    async def attachment(self, peer, message_id, *, expected_account, include_outgoing=False):
        scan = await self._scan(peer, expected_account, include_outgoing=include_outgoing)
        return await self._attachment(scan, message_id, include_outgoing=include_outgoing)

    async def check_attachment(self, peer, item, *, expected_account, replay=False):
        scan = await self._scan(peer, expected_account)
        if not replay and item.id <= await scan.boundary(item):
            return False, None
        return True, await self._attachment(scan, item.id)

    async def _publish_channel(self, client, peer):
        try:
            channel = await client.get_entity(int(peer))
        except (ValueError, errors.ChannelPrivateError, errors.ChannelInvalidError):
            raise TelegramError('Канал для репостов недоступен', 403) from None
        if not can_publish(channel):
            raise TelegramError('Нет права публикации в выбранный канал', 403)
        return channel

    async def repost_channel(self, peer, *, expected_account):
        client, account = await self._pinned(expected_account)
        with self._rpc(client):
            channel = await self._publish_channel(client, peer)
        if (client, account) != (self._client, self._account):
            raise TelegramError('Аккаунт Telegram сменился', 409)
        return channel.title

    async def repost(self, peer, item: Media, destination, token, *, expected_account, authorize):
        reads = await self._pinned_reads(expected_account)
        client = reads.client
        with self._rpc(client):
            channel = await self._publish_channel(client, destination)
            self._guard(reads)
            with self._source_rpc(client):
                source, _, forum, _ = await dialog_info(client, peer, guard=lambda: self._guard(reads))
            self._guard(reads)
            # Keep the Telegram random ID stable across retries after a lost response.
            digest = blake2b(f'{token}:{destination}'.encode(), digest_size=8).digest()
            request = functions.messages.ForwardMessagesRequest(
                from_peer=source, id=[item.id], to_peer=utils.get_input_peer(channel),
                drop_author=True, drop_media_captions=True, random_id=[int.from_bytes(digest, 'little', signed=True)])
            def authorize_send():
                self._guard(reads)
                authorize()

            async def validate_send():
                authorize_send()
                original = await client.get_messages(source, ids=item.id)
                self._guard(reads)
                if not original or metadata(original, forum) != item:
                    raise TelegramError('Вложение удалено или изменилось в Telegram', 409)
                if original.noforwards:
                    raise TelegramError('Источник запретил пересылку этого медиа', 403)
                authorize_send()

            # Telethon 1.46 has no per-attempt hook. Guard only this RPC's sender across SDK retries.
            sender = RepostSender(client._sender, validate_send)
            try:
                await client._call(sender, request)
            except errors.ChatForwardsRestrictedError:
                raise TelegramError('Источник запретил пересылку этого медиа', 403) from None
            except (errors.MessageIdInvalidError, errors.MsgIdInvalidError):
                raise TelegramError('Вложение удалено или изменилось в Telegram', 409) from None
            except (errors.ForbiddenError, errors.ChannelPrivateError):
                raise TelegramError('Telegram запретил публикацию этого медиа в выбранный канал', 403) from None

    async def mark_read(self, peer, message_id, *, expected_account, topic=None):
        scan = await self._scan(peer, expected_account)
        if scan.forum != (topic is not None):
            raise TelegramError("Тема сохранённого прочтения не совпадает с режимом источника.", 409)

        async def send():
            if scan.forum:
                return await scan.reads.client(functions.messages.ReadDiscussionRequest(scan.target, topic, message_id))
            return await scan.reads.client.send_read_acknowledge(scan.target, max_id=message_id)

        if not await self._read(scan.reads, "mark_read", send):
            raise TelegramError("Telegram не подтвердил прочтение.")

    async def close(self):
        if self._catalog_task:
            self._catalog_task.cancel()
            await asyncio.gather(self._catalog_task, return_exceptions=True)
        async with self._lock:
            if self._client:
                await self._client.disconnect()
                self._client = self._account = None
                self._checked = False
                self._clear_challenge()
