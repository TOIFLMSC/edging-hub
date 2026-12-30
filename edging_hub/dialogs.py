"""One incremental Telethon dialog enumeration shared by the account's open pickers."""
import asyncio
from collections import OrderedDict
from math import ceil
from secrets import token_hex
from time import monotonic

from telethon import types

from .dialog_folders import FolderDialog, FolderRules
from .telegram_errors import TelegramError


def can_publish(entity):
    return bool(isinstance(entity, types.Channel) and entity.broadcast and not entity.left
                and (entity.creator or getattr(entity.admin_rights, "post_messages", False)))


class DialogDirectory:
    page_size = 32

    def __init__(self, client, account):
        self.client, self.account = client, account
        self.iterator = aiter(client.iter_dialogs(ignore_migrated=True))
        self.first = token_hex(12)
        self.pages = {}
        self.tail = self.first
        self.resume_at = 0.
        self.entities = {}
        self.folder_dialogs = {}
        self.folder_rules = None
        self.avatars = OrderedDict()
        self.avatar_lock = asyncio.Lock()
        self.created = monotonic()
        self.last_access = self.created

    def expired(self, retry_at):
        timestamp = self.last_access if self.tail is not None else self.created
        return monotonic() - max(timestamp, retry_at) > 300

    def describe(self, dialog):
        entity = dialog.entity
        if isinstance(entity, (types.ChannelForbidden, types.ChatForbidden)) or getattr(entity, "monoforum", False):
            return None
        peer = str(dialog.id)
        self.folder_dialogs[peer] = FolderDialog.from_dialog(dialog)
        photo = getattr(entity, "photo", None)
        avatar = None
        if getattr(photo, "photo_id", None):
            self.entities[peer] = entity
            avatar = f"/api/telegram/avatar/{peer}?account={self.account}&photo={photo.photo_id}"
        return {"id": peer, "title": getattr(dialog, "name", None) or peer, "avatar": avatar,
                "kind": "user" if dialog.is_user else "group" if dialog.is_group else "channel",
                "can_post": can_publish(entity)}

    def response(self, key):
        page = self.pages[key]
        remaining = ceil(self.resume_at - monotonic())
        if remaining > 0 and page["next"] == self.tail and self.tail is not None:
            return {**page, "retry_after": remaining}
        return page

    async def page(self, cursor, rpc):
        self.last_access = monotonic()
        key = cursor or self.first
        if key in self.pages:
            return self.response(key)
        if key != self.tail:
            raise TelegramError("Список источников обновился. Откройте его заново.", 409)
        items = []
        exhausted = False
        try:
            with rpc(self.client):
                for _ in range(self.page_size):
                    dialog = await anext(self.iterator, None)
                    if dialog is None:
                        exhausted = True
                        break
                    item = self.describe(dialog)
                    if item:
                        items.append(item)
        except TelegramError as exc:
            if not items or exc.status not in (429, 503):
                raise
            # Publish what was received before a later chunk failed; retry from this iterator.
            if exc.status == 429:
                self.resume_at = monotonic() + exc.retry_after
        self.tail = None if exhausted else token_hex(12)
        page = {"items": items, "next": self.tail}
        self.pages[key] = page
        return self.response(key)

    async def folder_page(self, page, rpc):
        try:
            if self.folder_rules is None:
                with rpc(self.client):
                    self.folder_rules = await FolderRules.load(self.client, self.account)
        except TelegramError as exc:
            if exc.status == 409:
                raise
            fallback = {**page, "folders_unavailable": True}
            if page["next"] and exc.retry_after:
                fallback["retry_after"] = max(page.get("retry_after", 0), exc.retry_after)
            return fallback
        return self.folder_rules.page(page, self.folder_dialogs)

    def catalog(self):
        if self.tail is not None or self.folder_rules is None:
            return None
        items = {item['id']: item for page in self.pages.values() for item in page['items']}
        return self.folder_rules.page({'items': list(items.values())}, self.folder_dialogs)

    async def avatar(self, peer, rpc):
        entity = self.entities[peer]
        async with self.avatar_lock:
            if peer in self.avatars:
                self.avatars.move_to_end(peer)
                return self.avatars[peer]
            with rpc(self.client):
                data = await self.client.download_profile_photo(entity, file=bytes, download_big=True)
            self.avatars[peer] = data
            if len(self.avatars) > 128:
                self.avatars.popitem(last=False)
            return data
