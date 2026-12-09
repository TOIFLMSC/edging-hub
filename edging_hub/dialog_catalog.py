"""Persist the last complete, account-bound directory without Telegram entities."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from secrets import token_hex
from time import time


@dataclass(frozen=True)
class DialogCatalog:
    account: str
    authorization: str | None
    generation: str
    updated: float
    items: list
    folders: list

    @classmethod
    def read(cls, path):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            snapshot = cls(**data)
            if isinstance(snapshot.items, list) and isinstance(snapshot.folders, list):
                return snapshot
        except (OSError, TypeError, ValueError):
            pass
        return None

    @staticmethod
    def authorization_for(client):
        session = getattr(client, 'session', None)
        auth = getattr(session, 'auth_key', None)
        return sha256(auth.key).hexdigest() if auth and auth.key else None

    @classmethod
    def from_directory(cls, account, client, directory, previous):
        authorization = cls.authorization_for(client)
        items, folders = directory['items'], directory['folders']
        generation = token_hex(12)
        if (previous and (previous.account, previous.authorization) == (account, authorization)
                and previous.items == items and previous.folders == folders):
            generation = previous.generation
        return cls(account, authorization, generation, time(), items, folders)

    def payload(self):
        return dict(account=self.account, generation=self.generation, items=self.items, folders=self.folders)

    def write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(asdict(self), ensure_ascii=False), encoding='utf-8')
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
