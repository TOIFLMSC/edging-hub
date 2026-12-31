"""Server-selected, read-only channel for an isolated Diagnostics Lab player."""
from contextlib import aclosing

from telethon import types, utils

from .telegram import Telegram, TelegramError


class DiagnosticTelegram:
    """One immutable source per isolated player, sharing Telegram's real access checks and cooldown."""

    def __init__(self, telegram, *, account: str, peer: str):
        if (not isinstance(account, str) or not account.isdecimal() or not isinstance(peer, str)
                or not peer.startswith("-") or not peer[1:].isdecimal()
                or utils.resolve_id(int(peer))[1] is not types.PeerChannel or str(int(peer)) != peer):
            raise ValueError("Для диагностики нужен выделенный канал Telegram")
        self._telegram = telegram
        self._account = account
        self._peer = peer
        # Synthetic transports expose already-classified Media and do not parse Telegram's out flag.
        self._options = {"include_outgoing": True} if isinstance(telegram, Telegram) else {}

    def media(self, settings):
        return settings.model_copy(update={"sources": [f"tg:{self._account}:{self._peer}"]})

    def linked_account(self):
        return self._account if self._telegram.linked_account() == self._account else None

    async def account(self):
        if await self._telegram.account() != self._account:
            raise TelegramError("Аккаунт Telegram сменился", 409)
        return self._account

    def _check(self, peer, expected_account):
        if peer != self._peer or expected_account != self._account or self.linked_account() is None:
            raise TelegramError("Источник диагностики недоступен", 403)

    async def boundary(self, peer, *, expected_account, item=None):
        self._check(peer, expected_account)
        return 0  # Read status does not affect the test library.

    async def messages(self, peer, after, *, expected_account):
        self._check(peer, expected_account)
        source = self._telegram.messages(peer, after, expected_account=expected_account, **self._options)
        async with aclosing(source):
            async for item in source:
                self._check(peer, expected_account)
                yield item

    async def attachment(self, peer, message_id, *, expected_account):
        self._check(peer, expected_account)
        item = await self._telegram.attachment(peer, message_id, expected_account=expected_account, **self._options)
        self._check(peer, expected_account)
        return item

    async def download(self, peer, message_id, stream, *, expected_account, expected_item=None):
        self._check(peer, expected_account)
        await self._telegram.download(peer, message_id, stream, expected_account=expected_account,
                                      expected_item=expected_item, **self._options)
        self._check(peer, expected_account)


class DiagnosticPlan:
    """No saved queue, receipts, deduplication against real history, or read outbox."""

    def __init__(self, settings):
        self.settings = settings

    def media_plan(self, key, state=None):
        return None

    def last_shown(self, account):
        return None

    def already_shown(self, account, peer, message, *, origin=None):
        return False

    def planned_unseen_media(self):
        return ()

    def confirm_shown(self, *args, **kwargs):
        pass
