"""Project Telegram dialog filter rules onto the sources in the account catalog."""
from dataclasses import dataclass
from datetime import datetime, timezone

from telethon import functions, types, utils


ARCHIVE = {"id": "archive", "title": "Архив"}
_CATEGORIES = ("contacts", "non_contacts", "bots", "groups", "broadcasts")
_NOTIFY_PEERS = (types.InputNotifyUsers, types.InputNotifyChats, types.InputNotifyBroadcasts)


@dataclass(frozen=True)
class FolderDialog:
    category: str | None
    archived: bool
    unread: bool
    mentioned: bool
    mute_until: datetime | None

    @classmethod
    def from_dialog(cls, dialog):
        entity, raw = dialog.entity, dialog.dialog
        category = None
        if isinstance(entity, types.User):
            if entity.bot:
                category = "bots"
            else:
                category = "contacts" if entity.contact or entity.mutual_contact else "non_contacts"
        elif isinstance(entity, types.Channel):
            category = "broadcasts" if entity.broadcast else "groups"
        elif isinstance(entity, types.Chat):
            category = "groups"
        mentioned = bool(getattr(raw, "unread_mentions_count", 0))
        unread = bool(getattr(raw, "unread_count", 0) or getattr(raw, "unread_mark", False) or mentioned)
        notify = getattr(raw, "notify_settings", None)
        return cls(category, getattr(raw, "folder_id", None) == 1, unread, mentioned,
                   getattr(notify, "mute_until", None))


@dataclass(frozen=True)
class DialogFolder:
    id: str
    title: str
    included: frozenset[str]
    excluded: frozenset[str]
    categories: frozenset[str]
    exclude_archived: bool
    exclude_read: bool
    exclude_muted: bool

    @classmethod
    def from_filter(cls, rule, account):
        def ids(peers):
            return frozenset(account if isinstance(peer, types.InputPeerSelf) else str(utils.get_peer_id(peer))
                             for peer in peers or () if not isinstance(peer, types.InputPeerEmpty))

        return cls(str(rule.id), rule.title.text, ids([*(rule.include_peers or ()), *(rule.pinned_peers or ())]),
                   ids(getattr(rule, "exclude_peers", [])),
                   frozenset(kind for kind in _CATEGORIES if getattr(rule, kind, False)),
                   bool(getattr(rule, "exclude_archived", False)), bool(getattr(rule, "exclude_read", False)),
                   bool(getattr(rule, "exclude_muted", False)))

    def includes(self, peer, dialog, muted):
        if peer in self.excluded:
            return False
        if peer in self.included:
            return True
        return (dialog.category in self.categories and not (self.exclude_archived and dialog.archived)
                and not (self.exclude_read and not dialog.unread)
                and not (self.exclude_muted and muted and (not dialog.mentioned or dialog.archived)))


class FolderRules:
    def __init__(self, folders, mute_defaults):
        self.folders = folders
        self.mute_defaults = mute_defaults

    @classmethod
    async def load(cls, client, account):
        result = await client(functions.messages.GetDialogFiltersRequest())
        folders = [DialogFolder.from_filter(rule, account) for rule in result.filters
                   if isinstance(rule, (types.DialogFilter, types.DialogFilterChatlist))]
        defaults = {}
        if any(folder.exclude_muted for folder in folders):
            for peer in _NOTIFY_PEERS:
                settings = await client(functions.account.GetNotifySettingsRequest(peer()))
                defaults[peer] = getattr(settings, "mute_until", None)
        return cls(folders, defaults)

    def describe(self):
        return [ARCHIVE, *({"id": folder.id, "title": folder.title} for folder in self.folders)]

    def memberships(self, peer, dialog, now):
        scope = {"groups": types.InputNotifyChats, "broadcasts": types.InputNotifyBroadcasts}.get(
            dialog.category, types.InputNotifyUsers)
        mute_until = dialog.mute_until if dialog.mute_until is not None else self.mute_defaults.get(scope)
        muted = mute_until is not None and mute_until > now
        folder_ids = [ARCHIVE["id"]] if dialog.archived else []
        folder_ids.extend(folder.id for folder in self.folders if folder.includes(peer, dialog, muted))
        return folder_ids

    def page(self, page, dialogs):
        now = datetime.now(timezone.utc)
        return {**page, "folders": self.describe(),
                "items": [{**item, "folders": self.memberships(item["id"], dialogs[item["id"]], now)}
                          for item in page["items"]]}
